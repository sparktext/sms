"""Billing: text prices and account charges read from Twilio (mocked), per brand and per campaign."""
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from campaigns.models import Campaign, CampaignRecipient
from contacts.models import Contact
from core.models import Organization, User
from messaging import billing
from messaging.models import Conversation, Message, PhoneNumber, TwilioUsage

USAGE = [  # Twilio nests categories: "sms" includes sms-outbound, sms-inbound and the carrier fees
    ("totalprice", "Total Price", "-30.65"),
    ("sms", "SMS", "-10.00"),
    ("sms-outbound", "Outbound SMS", "-7.00"),
    ("sms-inbound", "Inbound SMS", "-1.00"),
    ("sms-messages-carrierfees", "SMS carrier fees", "-2.00"),
    ("a2p-registration-fees", "A2P registration", "-19.50"),
    ("phonenumbers", "Phone Numbers", "-1.15"),
    ("phonenumbers-local", "Local Phone Numbers", "-1.15"),
    ("calls", "Calls", "0"),
]


def fake_client(messages=(), usage=USAGE):
    client = MagicMock()
    client.api.v2010.account.messages.list.return_value = [
        SimpleNamespace(sid=sid, price=price, price_unit="USD") for sid, price in messages]
    records = [SimpleNamespace(category=c, description=d, price=p, price_unit="usd", count="1", count_unit="")
               for c, d, p in usage]
    for period in ("all_time", "this_month", "last_month"):
        getattr(client.api.v2010.account.usage.records, period).list.return_value = records
    return client


class BillingTests(TestCase):
    def setUp(self):
        on = patch("messaging.billing.twilio_enabled", return_value=True)
        on.start()
        self.addCleanup(on.stop)
        self.org = Organization.objects.create(name="Pacific Haven", slug="ph")
        self.owner = User.objects.create_user(email="owner@example.com", password="pw123456", organization=self.org,
                                              role=User.Role.OWNER)
        self.admin = User.objects.create_user(email="admin@example.com", password="pw123456",
                                              organization=self.org, role=User.Role.ADMIN)
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14153796901", is_active=True)
        self.camp = Campaign.objects.create(organization=self.org, created_by=self.owner, name="Auto Campaign",
                                            phone_number=self.phone, message_template="Hi",
                                            status=Campaign.Status.COMPLETED, started_at=timezone.now())
        self.day1 = Campaign.objects.create(organization=self.org, created_by=self.owner, name="Auto · Day 1",
                                            parent=self.camp, followup_day=1, phone_number=self.phone,
                                            message_template="Hi", status=Campaign.Status.COMPLETED)
        self.n = 0
        self.a = self._lead("+14155550001")
        self.b = self._lead("+14155550002")
        self.m1 = self._text(self.camp, self.a, "0.0079")
        self.m2 = self._text(self.camp, self.b, "0.0079")
        self.m3 = self._text(self.day1, self.a, "0.0158", segments=2)
        self.m4 = self._text(self.day1, self.b, None)                      # Twilio hasn't priced it yet

    def _lead(self, phone):
        c = Contact.objects.create(organization=self.org, phone=phone, sms_status=Contact.SMSStatus.OPTED_IN)
        Conversation.objects.create(organization=self.org, contact=c, phone_number=self.phone)
        return c

    def _text(self, campaign, contact, price, segments=1, direction="outbound", sender="campaign"):
        self.n += 1
        conv = Conversation.objects.get(contact=contact)
        m = Message.objects.create(conversation=conv, organization=self.org, direction=direction,
                                   sender_type=sender, body="x", status="delivered", provider="twilio",
                                   provider_message_sid=f"SM{self.n:032d}", num_segments=segments,
                                   price=Decimal(price) if price else None)
        if campaign:
            CampaignRecipient.objects.create(campaign=campaign, contact=contact, message=m,
                                             status=CampaignRecipient.Status.DELIVERED)
        return m

    # --- reading from Twilio -----------------------------------------------------------------------------------

    def test_prices_are_read_from_twilio_and_stored_positive(self):
        Message.objects.filter(pk=self.m4.pk).update(created_at=timezone.now() - timedelta(minutes=10))
        client = fake_client(messages=[(self.m4.provider_message_sid, "-0.00790"), ("SMother", "-0.01")])
        with patch("messaging.billing._client", return_value=client):
            self.assertEqual(billing.sync_message_prices(), 1)
        self.m4.refresh_from_db()
        self.assertEqual(self.m4.price, Decimal("0.0079"))
        self.assertEqual(self.m4.price_unit, "USD")

    def test_a_text_twilio_hasnt_priced_stays_pending(self):
        Message.objects.filter(pk=self.m4.pk).update(created_at=timezone.now() - timedelta(minutes=10))
        client = fake_client(messages=[(self.m4.provider_message_sid, None)])
        with patch("messaging.billing._client", return_value=client):
            self.assertEqual(billing.sync_message_prices(), 0)
        self.m4.refresh_from_db()
        self.assertIsNone(self.m4.price)
        self.assertIsNotNone(self.m4.price_checked_at)

    def test_worker_reads_twilio_at_most_every_few_minutes(self):
        client = fake_client()
        with patch("messaging.billing._client", return_value=client):
            now = timezone.now()
            billing.run_billing_sync(now)
            billing.run_billing_sync(now + timedelta(minutes=1))
            self.assertEqual(client.api.v2010.account.usage.records.all_time.list.call_count, 1)
            billing.run_billing_sync(now + timedelta(minutes=31))
            self.assertEqual(client.api.v2010.account.usage.records.all_time.list.call_count, 2)

    def _usage(self):
        with patch("messaging.billing._client", return_value=fake_client()):
            billing.refresh_usage()

    def test_breakdown_lists_each_charge_once_and_matches_twilios_total(self):
        self._usage()
        b = billing.usage_breakdown("all_time")
        self.assertEqual(b["total"], Decimal("30.65"))
        items = {i["category"]: i["price"] for g in b["groups"] for i in g["items"]}
        self.assertEqual(set(items), {"sms-outbound", "sms-inbound", "sms-messages-carrierfees",
                                      "a2p-registration-fees", "phonenumbers-local"})
        self.assertEqual(sum(items.values()), Decimal("30.65"))              # nothing counted twice
        groups = {g["name"]: g["total"] for g in b["groups"]}
        self.assertEqual(groups["Registration & compliance"], Decimal("19.50"))
        self.assertEqual(groups["Carrier fees"], Decimal("2.00"))

    # --- one brand's costs -------------------------------------------------------------------------------------

    def test_campaign_costs_include_follow_ups_and_cost_per_lead(self):
        rows = billing.campaign_costs(self.org)
        self.assertEqual(len(rows), 1)                                        # Day 1 counts with its campaign
        r = rows[0]
        self.assertEqual((r["texts"], r["leads"], r["pending"]), (4, 2, 1))
        self.assertEqual(r["cost"], Decimal("0.0316"))
        self.assertEqual(r["per_lead"], Decimal("0.0158"))

    def test_carrier_fees_are_estimated_per_segment_for_a_single_brand(self):
        self._usage()                                         # $2.00 carrier fees over 5 segments sent = $0.40 each
        r = billing.campaign_costs(self.org)[0]
        self.assertEqual(r["carrier_fees"], Decimal("2.0000"))
        self.assertEqual(billing.campaign_totals(self.org)["total"], Decimal("2.0316"))

    def test_shared_twilio_account_hides_account_charges(self):
        other = Organization.objects.create(name="Other", slug="other")
        PhoneNumber.objects.create(organization=other, e164="+16505550000", is_active=True)
        self._usage()
        self.assertFalse(billing.single_brand(self.org))
        self.assertEqual(billing.campaign_costs(self.org)[0]["carrier_fees"], Decimal("0"))
        c = Client()
        c.force_login(self.owner)
        page = c.get(reverse("messaging:billing"))
        self.assertNotContains(page, "A2P 10DLC registration")
        self.assertContains(page, "shared with other brands")

    def test_texts_by_kind(self):
        self._text(None, self.a, "0.0079", direction="inbound", sender="customer")
        self._text(None, self.a, "0.0079", sender="ai")
        rows = {r["name"]: r for r in billing.brand_messaging(self.org)["rows"]}
        self.assertEqual(rows["Campaign texts"]["texts"], 4)
        self.assertEqual(rows["Conversation replies (AI and agents)"]["cost"], Decimal("0.0079"))
        self.assertEqual(rows["Texts received from leads"]["texts"], 1)

    # --- pages -------------------------------------------------------------------------------------------------

    def test_billing_page_for_owners_only(self):
        self._usage()
        c = Client()
        c.force_login(self.owner)
        page = c.get(reverse("messaging:billing"))
        self.assertEqual(page.status_code, 200)
        for text in ("$30.65", "A2P 10DLC registration", "Auto Campaign", 'id="campaigns"'):
            self.assertContains(page, text)
        c.force_login(self.admin)
        self.assertEqual(c.get(reverse("messaging:billing")).status_code, 302)

    def test_owner_dashboard_shows_campaign_cost_and_links_to_billing(self):
        c = Client()
        c.force_login(self.owner)
        dash = c.get(reverse("messaging:dashboard"))
        self.assertContains(dash, "Total cost")
        self.assertContains(dash, "Cost per lead")
        self.assertContains(dash, reverse("messaging:billing") + "#campaigns")
        self.assertContains(dash, "$0.03")
        c.force_login(self.admin)
        self.assertNotContains(c.get(reverse("messaging:dashboard")), 'id="kpi-total-cost"')

    def test_refresh_button(self):
        c = Client()
        c.force_login(self.owner)
        with patch("messaging.billing._client", return_value=fake_client()):
            res = c.post(reverse("messaging:billing_refresh"), {"period": "this_month"})
        self.assertRedirects(res, reverse("messaging:billing") + "?period=this_month", fetch_redirect_response=False)
        self.assertTrue(TwilioUsage.objects.filter(period="this_month").exists())

"""Billing: one brand's costs from Twilio (mocked) when several brands share the Twilio account."""
from datetime import UTC, date, datetime, timedelta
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
from messaging.models import Conversation, Message, PhoneNumber, TwilioAccountInfo, TwilioDailyUsage

D = date.fromisoformat
MINE, OTHER = "BN" + "1" * 32, "BN" + "2" * 32
A2P = {
    "brands": [
        {"sid": MINE, "created": "2026-11-20", "vettings": ["2026-11-21"]},
        {"sid": OTHER, "created": "2026-11-20", "vettings": ["2026-11-25"]},      # registered the same day
    ],
    "campaigns": [
        {"sid": "CM1", "brand": MINE, "created": "2026-11-22", "numbers": ["+14153796901"]},
        {"sid": "CM2", "brand": OTHER, "created": "2026-11-26", "numbers": ["+19995550000"]},
    ],
}
REGISTRATION_DAYS = [            # what Twilio charged for A2P registration each day (the whole account)
    ("2026-11-20", "8.00"),      # both brands registered: half each
    ("2026-11-21", "41.50"),     # this brand's vetting
    ("2026-11-22", "15.00"),     # this brand's campaign
    ("2026-11-25", "41.50"),     # the other brand's vetting
    ("2026-11-26", "15.00"),     # the other brand's campaign
    ("2026-12-01", "3.00"),      # no event that day: split by the 2 campaigns active
]
TEXT_DAY = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)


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
        info = TwilioAccountInfo.current()
        info.a2p, info.number_count = A2P, 2
        info.save()
        for day, price in REGISTRATION_DAYS:
            TwilioDailyUsage.objects.create(day=D(day), category=billing.REGISTRATION, price=Decimal(price), count=1)
        TwilioDailyUsage.objects.create(day=D("2026-12-05"), category=billing.CARRIER_FEES, price=Decimal("0.30"))
        TwilioDailyUsage.objects.create(day=D("2026-12-05"), category=billing.SMS_OUT, price=Decimal("0.83"),
                                        count=100)
        TwilioDailyUsage.objects.create(day=D("2026-12-01"), category=billing.NUMBERS, price=Decimal("2.30"), count=2)

        self.camp = Campaign.objects.create(organization=self.org, created_by=self.owner, name="Auto Campaign",
                                            phone_number=self.phone, message_template="Hi",
                                            status=Campaign.Status.COMPLETED, started_at=TEXT_DAY)
        self.day1 = Campaign.objects.create(organization=self.org, created_by=self.owner, name="Auto · Day 1",
                                            parent=self.camp, followup_day=1, phone_number=self.phone,
                                            message_template="Hi", status=Campaign.Status.COMPLETED)
        self.n = 0
        self.a = self._lead("+14155550001")
        self.b = self._lead("+14155550002")
        self.m1 = self._text(self.camp, self.a, "0.0083")
        self.m2 = self._text(self.camp, self.b, "0.0083")
        self.m3 = self._text(self.day1, self.a, "0.0166", segments=2)
        self.m4 = self._text(self.day1, self.b, None)                      # Twilio hasn't priced it yet
        self.r1 = self._text(None, self.a, "0.0083", direction="inbound", sender="customer")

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
        Message.objects.filter(pk=m.pk).update(created_at=TEXT_DAY)
        if campaign:
            CampaignRecipient.objects.create(campaign=campaign, contact=contact, message=m,
                                             status=CampaignRecipient.Status.DELIVERED)
        return m

    # --- only this brand ---------------------------------------------------------------------------------------

    def test_registration_counts_only_this_brands_charges(self):
        reg = billing.registration_costs(self.org, D("2026-11-01"), D("2026-12-07"))
        self.assertTrue(reg["found"])
        self.assertEqual(reg["cost"], Decimal("62"))          # 4 (shared day) + 41.50 + 15 + 1.50 (monthly split)
        labels = {(i["label"], i["day"].isoformat()): i["cost"] for i in reg["items"]}
        self.assertEqual(labels[("Brand registration", "2026-11-20")], Decimal("4"))
        self.assertEqual(labels[("Brand vetting", "2026-11-21")], Decimal("41.5"))
        self.assertEqual(labels[("Campaign registration & vetting", "2026-11-22")], Decimal("15"))
        self.assertEqual(labels[("Campaign monthly fee", "2026-12-01")], Decimal("1.5"))
        self.assertNotIn(("Brand vetting", "2026-11-25"), labels)                  # the other brand's

    def test_a_brand_whose_numbers_have_no_campaign_has_no_registration(self):
        self.phone.e164 = "+14155550999"
        self.phone.save()
        reg = billing.registration_costs(self.org, D("2026-11-01"), D("2026-12-07"))
        self.assertFalse(reg["found"])
        self.assertEqual(reg["cost"], Decimal("0"))

    def test_brand_bill_lines_and_separate_per_text_costs(self):
        c = billing.brand_costs(self.org, D("2026-11-01"), D("2026-12-07"))
        self.assertEqual(c["sent"]["cost"], Decimal("0.0332"))
        self.assertEqual(c["sent"]["per_text"], Decimal("0.0332") / 3)           # the 3 texts priced so far
        self.assertEqual(c["received"]["per_text"], Decimal("0.0083"))
        self.assertEqual(c["carrier"]["rate"], Decimal("0.003"))                 # $0.30 / 100 segments
        self.assertEqual(c["carrier"]["cost"], Decimal("0.015"))                 # 5 segments sent
        self.assertEqual(c["numbers"]["cost"], Decimal("1.15"))                  # 1 of the account's 2 numbers
        self.assertEqual(c["total"], Decimal("0.0332") + Decimal("0.0083") + Decimal("0.015") + Decimal("1.15")
                         + Decimal("62"))
        self.assertEqual(sum((d["total"] for d in c["days"]), Decimal("0")), c["total"])     # days add up

    def test_date_range(self):
        one_day = billing.brand_costs(self.org, D("2026-12-05"), D("2026-12-05"))
        self.assertEqual(one_day["registration"]["cost"], Decimal("0"))
        self.assertEqual(one_day["sent"]["texts"], 4)
        self.assertEqual([d["day"] for d in one_day["days"]], [D("2026-12-05")])
        before = billing.brand_costs(self.org, D("2026-11-20"), D("2026-11-21"))
        self.assertEqual(before["sent"]["texts"], 0)
        self.assertEqual(before["registration"]["cost"], Decimal("45.5"))

    def test_campaign_costs_include_follow_ups_and_cost_per_lead(self):
        rows = billing.campaign_costs(self.org, D("2026-12-01"), D("2026-12-07"))
        self.assertEqual(len(rows), 1)                                        # Day 1 counts with its campaign
        r = rows[0]
        self.assertEqual((r["texts"], r["leads"], r["pending"]), (4, 2, 1))
        self.assertEqual(r["cost"], Decimal("0.0332"))
        self.assertEqual(r["carrier_fees"], Decimal("0.015"))
        self.assertEqual(r["per_lead"], Decimal("0.0482") / 2)
        self.assertEqual(billing.campaign_costs(self.org, D("2026-11-01"), D("2026-11-30")), [])

    # --- reading Twilio ----------------------------------------------------------------------------------------

    def test_prices_are_read_from_twilio_and_stored_positive(self):
        Message.objects.filter(pk=self.m4.pk).update(created_at=timezone.now() - timedelta(minutes=10))
        client = MagicMock()
        client.api.v2010.account.messages.list.return_value = [
            SimpleNamespace(sid=self.m4.provider_message_sid, price="-0.00830", price_unit="USD")]
        with patch("messaging.billing._client", return_value=client):
            self.assertEqual(billing.sync_message_prices(), 1)
        self.m4.refresh_from_db()
        self.assertEqual(self.m4.price, Decimal("0.0083"))

    def test_daily_usage_is_read_per_category(self):
        TwilioDailyUsage.objects.all().delete()
        client = MagicMock()
        client.api.v2010.account.usage.records.daily.list.side_effect = lambda category, **kw: [
            SimpleNamespace(start_date=date(2026, 12, 6), price="-1.25", count="10")] \
            if category == billing.REGISTRATION else []
        with patch("messaging.billing._client", return_value=client):
            billing.sync_daily_usage()
        row = TwilioDailyUsage.objects.get(category=billing.REGISTRATION)
        self.assertEqual((row.day, row.price), (date(2026, 12, 6), Decimal("1.25")))

    def test_a2p_brands_and_campaigns_are_read_from_twilio(self):
        client = MagicMock()
        msg = client.messaging.v1
        when = datetime(2026, 11, 20, 15, tzinfo=UTC)
        msg.brand_registrations.list.return_value = [SimpleNamespace(sid=MINE, date_created=when, status="APPROVED")]
        msg.brand_registrations.return_value.brand_vettings.list.return_value = [SimpleNamespace(date_created=when)]
        msg.services.list.return_value = [SimpleNamespace(sid="MG1")]
        msg.services.return_value.phone_numbers.list.return_value = [SimpleNamespace(phone_number="+14153796901")]
        msg.services.return_value.us_app_to_person.list.return_value = [
            SimpleNamespace(sid="QE1", brand_registration_sid=MINE, date_created=when, campaign_status="VERIFIED")]
        client.api.v2010.account.incoming_phone_numbers.list.return_value = [1, 2, 3]
        with patch("messaging.billing._client", return_value=client):
            billing.sync_account_info()
        info = TwilioAccountInfo.current()
        self.assertEqual(info.number_count, 3)
        self.assertEqual(info.a2p["campaigns"][0]["numbers"], ["+14153796901"])
        self.assertEqual(billing.brand_registrations(self.org, info.a2p), {MINE})

    # --- pages -------------------------------------------------------------------------------------------------

    def test_billing_page_for_owners_only_with_a_calendar(self):
        c = Client()
        c.force_login(self.owner)
        page = c.get(reverse("messaging:billing"), {"from": "2026-11-01", "to": "2026-12-07"})
        self.assertEqual(page.status_code, 200)
        for text in ('type="date"', 'value="2026-11-01"', "Brand vetting", "$62.000", "Auto Campaign",
                     'id="campaigns"', "Per text sent", "Per text received", "Day by day"):
            self.assertContains(page, text)
        self.assertNotContains(page, "Nov 25, 2026")                               # the other brand's vetting
        self.assertEqual(c.get(reverse("messaging:billing"), {"range": "last_month"}).status_code, 200)
        c.force_login(self.admin)
        self.assertEqual(c.get(reverse("messaging:billing")).status_code, 302)

    def test_owner_dashboard_costs_with_three_decimals(self):
        c = Client()
        c.force_login(self.owner)
        dash = c.get(reverse("messaging:dashboard"))
        for text in ("Total cost", "Cost per lead", "Cost per text", reverse("messaging:billing") + "#campaigns"):
            self.assertContains(dash, text)
        self.assertContains(dash, "$0.010</p>")                    # per text: (0.0332 + 0.0083) / 4 priced texts
        c.force_login(self.admin)
        self.assertNotContains(c.get(reverse("messaging:dashboard")), 'id="kpi-total-cost"')

    def test_refresh_keeps_the_dates(self):
        c = Client()
        c.force_login(self.owner)
        with patch("messaging.billing.run_billing_sync", return_value=0):
            res = c.post(reverse("messaging:billing_refresh"), {"query": "from=2026-11-01&to=2026-12-07"})
            self.assertRedirects(res, reverse("messaging:billing") + "?from=2026-11-01&to=2026-12-07",
                                 fetch_redirect_response=False)
            res = c.post(reverse("messaging:billing_refresh"), {"query": "x=https://evil.example/"})
        self.assertRedirects(res, reverse("messaging:billing"), fetch_redirect_response=False)

"""Campaign analytics: replies credited to the right text, positive = anything but STOP, owner only."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from campaigns import analytics as an
from campaigns.models import Campaign, CampaignRecipient, CampaignTemplate
from compliance.models import ConsentEvent, OptOut
from contacts.models import Contact
from core.models import Organization, User
from messaging.models import Conversation, Message, PhoneNumber

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)          # Tue Dec 1, 10 AM in California: the first send
TEXT = "Hi {{ first_name }}, still looking for auto insurance? Reply YES and I'll send you a quote."


class AnalyticsBase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific Haven", slug="ph-an")
        self.owner = User.objects.create_user(email="owner@an.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER)
        self.admin = User.objects.create_user(email="admin@an.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.ADMIN)
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14153796901", is_active=True)
        CampaignTemplate.objects.create(organization=self.org, name="Quote 1", body=TEXT)
        self.root = Campaign.objects.create(organization=self.org, created_by=self.owner, name="Auto Nov",
                                            phone_number=self.phone, message_template=TEXT,
                                            status=Campaign.Status.COMPLETED, started_at=T0, completed_at=T0)
        self.day1 = Campaign.objects.create(organization=self.org, created_by=self.owner, name="Auto Nov · Day 1",
                                            phone_number=self.phone, message_template="Just checking in {{ first_name }}",
                                            status=Campaign.Status.COMPLETED, parent=self.root, followup_day=1)
        self.n = 0

    def lead(self, name, *, sent_at=T0, campaign=None, status=CampaignRecipient.Status.DELIVERED, price=None,
             fields=None):
        self.n += 1
        c = Contact.objects.create(organization=self.org, phone=f"+1415555{self.n:04d}", first_name=name,
                                   sms_status=Contact.SMSStatus.OPTED_IN, source="Ricochet",
                                   custom_fields=fields or {"state": "CA", "lead_type": "Auto"})
        Conversation.objects.create(organization=self.org, contact=c, phone_number=self.phone)
        self.text(c, campaign or self.root, sent_at, status, price)
        return c

    def text(self, contact, campaign, sent_at, status=CampaignRecipient.Status.DELIVERED, price=None):
        conv = Conversation.objects.get(contact=contact)
        msg = Message.objects.create(conversation=conv, organization=self.org, direction=Message.Direction.OUTBOUND,
                                     sender_type=Message.SenderType.CAMPAIGN, body="campaign", status="delivered",
                                     price=price)
        CampaignRecipient.objects.create(campaign=campaign, contact=contact, message=msg, sent_at=sent_at, status=status)

    def reply(self, contact, when, body):
        conv = Conversation.objects.get(contact=contact)
        m = Message.objects.create(conversation=conv, organization=self.org, direction=Message.Direction.INBOUND,
                                   sender_type=Message.SenderType.CUSTOMER, body=body, status="received")
        Message.objects.filter(pk=m.pk).update(created_at=when)


class CreditingTests(AnalyticsBase):
    def test_each_reply_goes_to_the_text_that_caused_it(self):
        asks = self.lead("Ann", price=Decimal("-0.0079"))
        self.reply(asks, T0 + timedelta(hours=2), "how much would it be?")          # positive: not STOP
        stops = self.lead("Bo", price=Decimal("-0.0079"))
        self.reply(stops, T0 + timedelta(hours=1), "STOP")                           # replied, opted out
        later = self.lead("Cy")
        self.text(later, self.day1, T0 + timedelta(days=1))
        self.reply(later, T0 + timedelta(days=1, hours=1), "yes")                    # Day 1 gets this one
        listed = self.lead("Di")
        OptOut.objects.create(organization=self.org, phone=listed.phone, source=ConsentEvent.Source.MANUAL,
                              opted_out_at=T0 + timedelta(hours=3))                  # opted out without a text
        slow = self.lead("Ed")
        self.reply(slow, T0 + timedelta(days=5), "who is this")                      # after the 3-day window
        helps = self.lead("Flo")
        self.reply(helps, T0 + timedelta(minutes=5), "HELP")                         # carrier keyword: not positive
        self.lead("Gus", status=CampaignRecipient.Status.FAILED)                     # never reached them: not counted

        items = an.outcomes(self.org)
        first = an.summarize([o for o in items if o.day == 0])
        self.assertEqual((first["sent"], first["replied"], first["positive"], first["opted_out"]), (6, 3, 1, 2))
        self.assertEqual(first["positive_rate"], 16.7)
        self.assertEqual(first["cost"], Decimal("0.0158"))
        self.assertEqual(first["cost_per_positive"], Decimal("0.0158"))
        self.assertEqual(first["median_reply_minutes"], 60)                          # 5 min, 60 min, 120 min
        day1 = an.summarize([o for o in items if o.day == 1])
        self.assertEqual((day1["sent"], day1["positive"]), (1, 1))
        self.assertEqual([r["label"] for r in an.by_day(items)], ["First send", "Day 1"])

    def test_texts_are_compared_by_what_they_said_and_named_after_their_template(self):
        a = self.lead("Ann")
        self.reply(a, T0 + timedelta(hours=1), "sure")
        self.lead("Bo")
        rows = an.by_text(an.outcomes(self.org), self.org)
        self.assertEqual(rows[0]["template_name"], "Quote 1")
        self.assertEqual((rows[0]["sent"], rows[0]["positive"], rows[0]["campaign_count"]), (2, 1, 1))
        self.assertTrue(rows[0]["few"])

    def test_send_time_is_in_the_leads_own_time(self):
        for i in range(an.HEATMAP_MIN_TEXTS):
            lead = self.lead(f"L{i}")
            if i < 5:
                self.reply(lead, T0 + timedelta(hours=1), "ok")
        heat = an.send_time_heatmap(an.outcomes(self.org))
        tuesday = next(r for r in heat["rows"] if r["day"] == "Tue")
        cell = next(c for c in tuesday["cells"] if c["hour"] == 10)                 # 18:00 UTC = 10 AM in CA
        self.assertEqual((cell["sent"], cell["rate"], cell["enough"]), (20, 25.0, True))

    def test_wait_labels(self):
        self.assertEqual([an.wait_label(m) for m in (None, 12, 90, 60 * 30, 60 * 72)],
                         ["—", "12 min", "1.5 h", "30 h", "3 days"])


class PageTests(AnalyticsBase):
    def setUp(self):
        super().setUp()
        lead = self.lead("Ann")
        self.reply(lead, T0 + timedelta(hours=1), "how much?")

    def test_owner_sees_the_analytics_page(self):
        self.client.force_login(self.owner)
        html = self.client.get(reverse("campaigns:analytics") + "?range=all").content.decode()
        for part in ("Campaign analytics", "Auto Nov", "Quote 1", "Best time to send", "Follow-up days", "100.0%"):
            self.assertIn(part, html)
        self.assertIn(reverse("campaigns:analytics"), self.client.get(reverse("campaigns:list")).content.decode())

    def test_an_empty_range_says_so(self):
        CampaignRecipient.objects.all().delete()
        self.client.force_login(self.owner)
        html = self.client.get(reverse("campaigns:analytics") + "?range=30").content.decode()
        self.assertIn("No campaign texts sent in this period", html)

    def test_admins_and_agents_cant(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("campaigns:analytics")).status_code, 403)
        self.assertNotIn(reverse("campaigns:analytics"), self.client.get(reverse("campaigns:list")).content.decode())
        html = self.client.get(reverse("campaigns:detail", args=[self.root.id])).content.decode()
        self.assertNotIn("Compare campaigns", html)

    def test_the_campaign_page_shows_its_results_to_the_owner(self):
        self.client.force_login(self.owner)
        html = self.client.get(reverse("campaigns:detail", args=[self.root.id])).content.decode()
        self.assertIn("Compare campaigns", html)
        self.assertIn("1 of 1 lead", html)

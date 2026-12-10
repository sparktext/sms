"""Campaign results: replies credited to the right text, positive = anything but STOP, owner only."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from campaigns import analytics as an
from campaigns.models import Campaign, CampaignRecipient
from compliance.models import ConsentEvent, OptOut
from contacts.models import Contact
from core.models import Organization, User
from messaging.models import Conversation, Message, PhoneNumber
from scheduling.models import CalendarEvent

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

        items = an.outcomes(self.org, [self.root.id, self.day1.id])
        first = an.summarize([o for o in items if o.day == 0])
        self.assertEqual((first["sent"], first["replied"], first["positive"], first["opted_out"]), (6, 3, 1, 2))
        self.assertEqual(first["positive_rate"], 16.7)
        day1 = an.summarize([o for o in items if o.day == 1])
        self.assertEqual((day1["sent"], day1["positive"]), (1, 1))
        self.assertEqual([r["label"] for r in an.by_day(items)], ["First send", "Day 1"])

    def test_talked_and_sold(self):
        called = self.lead("Ann")                                                    # the call was marked Talked
        CalendarEvent.objects.create(organization=self.org, title="Call Ann", contact=called,
                                     kind=CalendarEvent.Kind.CALL, start_at=T0 + timedelta(days=1),
                                     end_at=T0 + timedelta(days=1), answered_at=T0 + timedelta(days=1),
                                     call_stage="Talked")
        missed = self.lead("Bo")                                                     # called, no answer: not talked
        CalendarEvent.objects.create(organization=self.org, title="Call Bo", contact=missed,
                                     kind=CalendarEvent.Kind.CALL, start_at=T0 + timedelta(days=1),
                                     end_at=T0 + timedelta(days=1), answered_at=T0 + timedelta(days=1),
                                     call_stage="No Answer")
        self.lead("Cy", fields={"state": "CA", "stage": "Quote Sent"})               # later stage: they talked
        self.lead("Di", fields={"state": "CA", "stage": "Sold"})                     # sold: talked too
        self.lead("Ed", fields={"state": "CA", "stage": "New Lead"})
        report = an.campaign_report(self.root)
        self.assertEqual((report["leads"], report["talked_leads"], report["sold_leads"]), (5, 3, 1))
        self.assertEqual((report["talked_pct"], report["sold_pct"]), (60.0, 20.0))


class SaidNoTests(AnalyticsBase):
    """A no ("no thank you", "I'm good") isn't a positive reply; a no in the middle of a real conversation
    doesn't undo it."""

    def test_reply_kinds(self):
        cases = {
            "No thank you": "no", "I'm good": "no", "Im good thanks": "no", "Nope": "no", "no": "no",
            "Not interested": "no", "wrong number": "no", "I already have insurance through work": "no",
            "No thanks, I'm all set": "no",
            "No, I need a quote for 2 cars and my wife's": "other",       # a real message that starts with no
            "how much?": "other", "Yes": "other", "Who is this?": "other", "Nissan like car need": "other",
            "Thanks": "sign_off", "ok": "sign_off", "👍👌": "sign_off", "": "sign_off",
            "STOP": "stop", "please stop texting me": "stop", "HELP": "help",
        }
        self.assertEqual({text: an.reply_kind(text) for text in cases}, cases)

    def conversation(self, name, *replies):
        lead = self.lead(name)
        for i, body in enumerate(replies):
            self.reply(lead, T0 + timedelta(hours=1 + i), body)
        return lead

    def test_who_counts_as_positive_and_who_said_no(self):
        self.conversation("Leo", "I'm good")                                          # said no
        self.conversation("Mike", "No thank you", "Thanks")                           # no, then a sign-off: said no
        self.conversation("Ana", "how much for 2 cars?", "no thanks, too expensive")  # real first: positive
        self.conversation("Bo", "No thanks", "actually, how much?")                   # changed their mind
        self.conversation("Cy", "Yes I need it", "No")                                # "No" answers Gemma
        self.conversation("Di", "👍")                                                 # just answered: positive
        self.conversation("Ed", "wrong number", "STOP")                               # opting out wins
        report = an.campaign_report(self.root)
        people = report["people"]
        self.assertEqual({p["name"] for p in people["positive"]["rows"]}, {"Ana", "Bo", "Cy", "Di"})
        self.assertEqual({(p["name"], p["said"]) for p in people["said_no"]["rows"]},
                         {("Leo", "I'm good"), ("Mike", "No thank you")})
        self.assertEqual((report["positive_leads"], report["said_no_leads"], report["opted_out_leads"]), (4, 2, 1))
        self.assertEqual((report["total"]["positive"], report["total"]["said_no"]), (4, 2))   # per text too
        self.assertIn(("Said no", 2, 28.6), [(r["label"], r["value"], r["pct"]) for r in report["breakdown"]])

    def test_a_no_to_the_first_text_then_yes_to_a_follow_up_is_positive(self):
        lead = self.conversation("Leo", "not now")
        self.text(lead, self.day1, T0 + timedelta(days=1))
        self.reply(lead, T0 + timedelta(days=1, hours=1), "ok call me tomorrow")
        report = an.campaign_report(self.root)
        self.assertEqual((report["positive_leads"], report["said_no_leads"]), (1, 0))
        self.assertEqual([(d["label"], d["positive"], d["said_no"]) for d in report["days"]],
                         [("First send", 0, 1), ("Day 1", 1, 0)])

    def test_the_page_shows_said_no(self):
        self.conversation("Leo", "I'm good")
        self.client.force_login(self.owner)
        html = self.client.get(reverse("campaigns:detail", args=[self.root.id])).content.decode()
        self.assertIn('data-cr-people-btn="said_no"', html)
        self.assertIn("“I&#x27;m good”", html)


class PageTests(AnalyticsBase):
    def setUp(self):
        super().setUp()
        lead = self.lead("Ann")
        self.reply(lead, T0 + timedelta(hours=1), "how much?")

    def page(self, user, query=""):
        self.client.force_login(user)
        return self.client.get(reverse("campaigns:detail", args=[self.root.id]) + query).content.decode()

    def test_admins_get_no_analytics_tab(self):
        html = self.page(self.admin)
        self.assertNotIn('data-cd-tab="analytics"', html)
        self.assertNotIn("Positive replies", html)
        self.assertIn("Message Template", html)                                 # the details, without tabs

    def test_owner_gets_analytics_and_details_tabs(self):
        html = self.page(self.owner)
        self.assertIn('data-cd-tab="analytics"', html)
        self.assertIn('data-cd-tab="details"', html)
        self.assertIn('data-initial="analytics"', html)
        for words in ("Total audience", "Talked", "Sold", "Positive replies", "Calls booked", "Opted out",
                      "Message Template"):
            self.assertIn(words, html)
        for gone in ("metric-no-receipt-count", "metric-failed-count", "metric-sent-count", "metric-skipped-count",
                     "Typical reply time", "Cost / positive"):
            self.assertNotIn(gone, html)

    def test_filtering_the_recipients_opens_the_details_tab(self):
        self.assertIn('data-initial="details"', self.page(self.owner, "?status=failed"))
        self.assertIn('data-initial="details"', self.page(self.owner, "?page=1"))

    def test_audience_leaves_out_the_skipped(self):
        Campaign.objects.filter(pk=self.root.pk).update(total_recipients=10, skipped_count=3)
        html = self.page(self.owner)
        self.assertRegex(html, r'id="metric-total-audience"[^>]*>7<')

    def book(self, contact, booked_at, **kw):
        e = CalendarEvent.objects.create(organization=self.org, title="Call", contact=contact,
                                         kind=CalendarEvent.Kind.CALL, start_at=booked_at + timedelta(days=1),
                                         end_at=booked_at + timedelta(days=1, minutes=15), **kw)
        CalendarEvent.objects.filter(pk=e.pk).update(created_at=booked_at)

    def test_calls_booked_and_opted_out_after_the_send(self):
        self.book(self.lead("Bo"), T0 + timedelta(days=1), source=CalendarEvent.Source.AI)      # Gemma booked it
        self.book(self.lead("Cy"), T0 + timedelta(days=3))                                      # an agent did
        self.book(self.lead("Di"), T0 - timedelta(days=2))                       # before the text: not this campaign
        self.book(self.lead("Ed"), T0 + timedelta(days=1), status=CalendarEvent.Status.CANCELLED)   # cancelled
        late = self.lead("Flo")                                                   # opted out a week later: still counts
        OptOut.objects.create(organization=self.org, phone=late.phone, source=ConsentEvent.Source.MANUAL,
                              opted_out_at=T0 + timedelta(days=7))
        report = an.campaign_report(self.root)
        self.assertEqual((report["leads"], report["booked_leads"], report["gemma_booked_leads"],
                          report["opted_out_leads"], report["positive_leads"]), (6, 2, 1, 1, 1))
        new = [{v["key"]: v["value"] for v in p["values"]} for p in report["chart"]["daily"]["points"]]
        self.assertEqual((new[1]["booked"], new[3]["booked"]), (1, 1))            # on the day each was booked
        self.assertIn("· 1 by Gemma", self.page(self.owner))

    def test_a_lead_who_opts_out_isnt_a_positive_reply(self):
        who = self.lead("Bo")
        self.reply(who, T0 + timedelta(hours=2), "who is this?")
        self.reply(who, T0 + timedelta(hours=3), "STOP")                          # same day: not positive
        later = self.lead("Cy")
        self.reply(later, T0 + timedelta(hours=2), "wrong number")
        OptOut.objects.create(organization=self.org, phone=later.phone, source=ConsentEvent.Source.MANUAL,
                              opted_out_at=T0 + timedelta(days=6))               # opted out later: not positive either
        report = an.campaign_report(self.root)
        self.assertEqual((report["positive_leads"], report["opted_out_leads"]), (1, 2))   # only Ann ("how much?")
        self.assertEqual((report["total"]["positive"], report["positive_pct"]), (1, 33.3))
        self.assertEqual([(p["name"], p["said"]) for p in report["people"]["positive"]["rows"]], [("Ann", "how much?")])
        self.assertEqual({p["name"] for p in report["people"]["opted_out"]["rows"]}, {"Bo", "Cy"})

    def test_every_tile_shows_a_percentage_and_opens_its_leads(self):
        Campaign.objects.filter(pk=self.root.pk).update(total_recipients=2, skipped_count=1)
        html = self.page(self.owner)
        self.assertRegex(html, r'id="metric-total-audience"[^>]*>1<')            # 2 minus the 1 skipped
        self.assertNotIn("of the leads picked", html)                             # no percentage on the audience
        for key in ("talked", "sold", "positive", "booked", "opted_out"):
            self.assertIn(f'data-cr-people-btn="{key}"', html)
            self.assertIn(f'data-cr-people="{key}"', html)
        self.assertIn("100.0% of 1 lead texted", html)
        self.assertIn("&ldquo;how much?&rdquo;".replace("&ldquo;", "“").replace("&rdquo;", "”"), html)

    def test_chart_types_per_day_and_breakdown(self):
        bo = self.lead("Bo")
        self.reply(bo, T0 + timedelta(days=2, hours=1), "sure")                      # positive on day 3
        out = self.lead("Cy")                                                        # opted out on day 5
        OptOut.objects.create(organization=self.org, phone=out.phone, source=ConsentEvent.Source.MANUAL,
                              opted_out_at=T0 + timedelta(days=4))
        report = an.campaign_report(self.root)
        daily = report["chart"]["daily"]["points"]
        new = [{v["key"]: v["value"] for v in p["values"]} for p in daily]
        self.assertEqual((new[0]["positive"], new[2]["positive"], new[4]["opted_out"]), (1, 1, 1))
        self.assertEqual(sum(n["positive"] for n in new), 2)                         # new each day, not running
        self.assertEqual(len(report["chart"]["daily"]["bars"]), 3)                   # no bar for a zero
        self.assertEqual([(r["label"], r["value"], r["pct"]) for r in report["breakdown"]],
                         [("Leads texted", 3, 100.0), ("Positive replies", 2, 66.7), ("Said no", 0, 0.0), ("Calls booked", 0, 0.0),
                          ("Talked", 0, 0.0), ("Sold", 0, 0.0), ("Opted out", 1, 33.3)])
        html = self.page(self.owner)
        for words in ("Running total", "Per day", "Breakdown", 'id="cr-points-total"', 'id="cr-points-daily"'):
            self.assertIn(words, html)

    def test_the_report_covers_the_follow_up_days(self):
        lead = self.lead("Bo")
        self.text(lead, self.day1, T0 + timedelta(days=1))
        self.reply(lead, T0 + timedelta(days=1, hours=2), "call me")
        report = an.campaign_report(self.root)
        self.assertEqual([(d["label"], d["sent"], d["positive"]) for d in report["days"]],
                         [("First send", 2, 1), ("Day 1", 1, 1)])
        self.assertEqual(an.campaign_report(self.day1)["total"]["sent"], 1)     # a follow-up day's own page
        draft = Campaign.objects.create(organization=self.org, name="Draft", message_template="x", phone_number=self.phone)
        self.assertIsNone(an.campaign_report(draft))

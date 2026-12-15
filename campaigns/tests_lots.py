"""Campaign cost (total, per lead, per text sent) and a continuous campaign's lots (leads by the day of their first
text, followed through each follow-up day, with what they cost)."""
from datetime import date, timedelta
from decimal import Decimal

from django.urls import reverse

from campaigns import analytics as an
from campaigns.models import Campaign, CampaignFollowUp, CampaignRecipient
from campaigns.tests_analytics import T0, AnalyticsBase
from messaging import billing
from messaging.models import TwilioDailyUsage

PRICE = Decimal("0.0079")
RATE = Decimal("0.003")              # carrier fees per segment: $0.30 for 100 texts
EACH = PRICE + RATE                  # one text, one segment
DEC1, DEC3 = date(2026, 12, 1), date(2026, 12, 3)
S = CampaignRecipient.Status


class LotsTests(AnalyticsBase):
    def setUp(self):
        super().setUp()
        TwilioDailyUsage.objects.create(day=DEC1, category=billing.CARRIER_FEES, price=Decimal("0.30"))
        TwilioDailyUsage.objects.create(day=DEC1, category=billing.SMS_OUT, price=Decimal("0.79"), count=100)
        Campaign.objects.filter(pk=self.root.pk).update(kind=Campaign.Kind.CONTINUOUS, status=Campaign.Status.SENDING,
                                                        followups_launched_at=T0)
        self.root.refresh_from_db()
        self.day1.followup_day = 1
        self.day1.save()
        self.day4 = Campaign.objects.create(organization=self.org, created_by=self.owner, name="Auto Nov · Day 4",
                                            phone_number=self.phone, parent=self.root, followup_day=4,
                                            status=Campaign.Status.SENDING)
        for position, day, run in ((1, 1, self.day1), (2, 4, self.day4), (3, 9, None)):
            CampaignFollowUp.objects.create(campaign=self.root, position=position, day=day, run=run)
        # Lot 1: Tue Dec 1 (10 AM in California), 3 leads. Lot 2: Thu Dec 3, 2 leads.
        self.a = [self.lead(n, price=PRICE) for n in ("Ann", "Bo", "Cy")]
        self.b = [self.lead(n, sent_at=T0 + timedelta(days=2), price=PRICE) for n in ("Di", "Ed")]
        self.text(self.a[0], self.day1, T0 + timedelta(days=1), price=PRICE)
        self.text(self.a[1], self.day1, T0 + timedelta(days=1), price=PRICE)
        CampaignRecipient.objects.create(campaign=self.day1, contact=self.a[2], status=S.SKIPPED,
                                         skip_reason="Replied")
        self.text(self.a[0], self.day4, T0 + timedelta(days=6), price=PRICE)
        self.text(self.b[0], self.day1, T0 + timedelta(days=3), price=PRICE)

    def test_lots_are_the_days_of_the_first_text(self):
        lots = an.continuous_lots(self.root)
        self.assertEqual([(x["number"], x["day"], x["leads"]) for x in lots], [(1, DEC1, 3), (2, DEC3, 2)])
        self.assertEqual(lots[0]["label"], "Lot 1 · Tue, Dec 1, 2026 · 3 leads")

    def test_one_lot_through_its_follow_ups_with_cost(self):
        report = an.lot_report(self.root, DEC1)
        rows = {r["label"]: r for r in report["rows"]}
        self.assertEqual(list(rows), ["First send", "Day 1", "Day 4", "Day 9"])
        self.assertEqual((rows["First send"]["sent"], rows["Day 1"]["sent"], rows["Day 4"]["sent"],
                          rows["Day 9"]["sent"]), (3, 2, 1, 0))
        self.assertEqual((rows["Day 1"]["stopped"], rows["Day 1"]["later"]), (1, 0))
        self.assertEqual(rows["Day 1"]["stopped_why"], "Replied (1)")
        self.assertEqual((rows["Day 4"]["later"], rows["Day 9"]["later"]), (2, 3))
        self.assertEqual(rows["Day 9"]["due"], date(2026, 12, 10))
        self.assertEqual(rows["Day 4"]["due"], date(2026, 12, 7))         # Sat Dec 5: the next Monday
        cost = report["cost"]
        self.assertEqual((cost["texts"], report["leads"]), (6, 3))         # Lot 2's Day 1 isn't in it
        self.assertEqual(cost["total"], EACH * 6)
        self.assertEqual(report["per_lead"], EACH * 6 / 3)
        self.assertEqual(cost["per_text"], EACH)
        self.assertEqual(rows["Day 1"]["cost"]["total"], EACH * 2)

    def test_overview_costs_each_lot(self):
        overview = an.lots_overview(self.root)
        lots = {x["number"]: x for x in overview["lots"]}
        self.assertEqual([x["number"] for x in overview["lots"]], [2, 1])     # newest first
        self.assertEqual((lots[1]["texts"], lots[1]["total"]), (6, EACH * 6))
        self.assertEqual((lots[2]["texts"], lots[2]["total"], lots[2]["per_lead"]), (3, EACH * 3, EACH * 3 / 2))
        self.assertEqual(overview["total"]["total"], EACH * 9)

    def test_campaign_report_has_cost_per_lead_and_per_text(self):
        report = an.campaign_report(self.root)
        self.assertEqual(report["cost"]["total"], EACH * 9)
        self.assertEqual(report["cost"]["leads"], 5)
        self.assertEqual(report["cost"]["per_lead"], EACH * 9 / 5)
        self.assertEqual(report["cost"]["per_text"], EACH)
        days = {d["key"]: d["cost"]["texts"] for d in report["days"]}
        self.assertEqual(days, {0: 5, 1: 3, 4: 1})

    def test_unpriced_texts_are_flagged(self):
        self.text(self.b[1], self.day1, T0 + timedelta(days=3))            # Twilio hasn't priced it yet
        cost = an.lot_report(self.root, DEC3)["cost"]
        self.assertEqual((cost["texts"], cost["pending"]), (4, 1))

    def test_lot_page_is_owner_only(self):
        url = reverse("campaigns:continuous_lot", args=[self.root.id])
        self.client.force_login(self.owner)
        page = self.client.get(url, {"lot": "2026-12-01"})
        self.assertContains(page, "Lot 1")
        self.assertContains(page, "Day 4")
        self.assertContains(page, "What it cost")
        self.assertContains(self.client.get(url, {"lot": "all"}), "Every lot together")
        self.assertEqual(self.client.get(url, {"lot": "2026-11-30"}).status_code, 404)
        self.assertEqual(self.client.get(url, {"lot": "junk"}).status_code, 400)
        detail = self.client.get(reverse("campaigns:detail", args=[self.root.id]))
        self.assertContains(detail, "Lot 2 · Thu, Dec 3, 2026 · 2 leads")
        self.assertContains(detail, 'data-cost="per-text"')
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url, {"lot": "all"}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("campaigns:detail", args=[self.root.id])), "lot-pick")

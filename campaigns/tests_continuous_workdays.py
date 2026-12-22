"""Continuous campaigns: follow-ups skip weekends (next working day), the countdown to the next text, the detailed
time zone picker, and saved templates in the Relaunch rows."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.urls import reverse

from campaigns import followups as fu
from campaigns import send_window
from campaigns.countdown import next_send
from campaigns.models import Campaign, CampaignFollowUp, CampaignRecipient
from contacts.models import Contact

from .tests_continuous_age import AgedBase

NY = ZoneInfo("America/New_York")
FRI = datetime(2026, 12, 11, 12, 30, tzinfo=NY)      # Friday
SAT = datetime(2026, 12, 12, 12, 30, tzinfo=NY)
MON = datetime(2026, 12, 14, 9, 0, tzinfo=NY)


class WorkdayBase(AgedBase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def launch(self, **extra):
        """A live continuous campaign with Relaunch on, follow-ups at noon Eastern."""
        data = {"source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "lead_age_days": "0", "message": "Hi!",
                "mode": "launch", "relaunch": "1", "followup_hour": "12", "followup_zone": "America/New_York"}
        for i, (day, _job, text) in enumerate(fu.DEFAULT_STEPS, start=1):
            data.update({f"enabled_{i}": "1", f"day_{i}": str(day), f"text_{i}": text})
        data.update(extra)
        resp = self.web.post(reverse("campaigns:continuous_save"), data)
        self.assertEqual(resp.status_code, 200, resp.content)
        return Campaign.objects.get(id=resp.json()["campaign_id"])

    def texted(self, root, sent_at, phone="+14155550123"):
        contact = Contact.objects.create(organization=self.org, phone=phone, first_name="Ann",
                                         sms_status=Contact.SMSStatus.OPTED_IN)
        CampaignRecipient.objects.create(campaign=root, contact=contact, status=CampaignRecipient.Status.SENT,
                                         sent_at=sent_at)
        return contact


class WorkdayTests(WorkdayBase):
    def test_next_workday(self):
        weekdays = fu.WORKDAYS
        self.assertEqual(fu.next_workday(date(2026, 12, 12), weekdays), date(2026, 12, 14))   # Sat -> Mon
        self.assertEqual(fu.next_workday(date(2026, 12, 13), weekdays), date(2026, 12, 14))   # Sun -> Mon
        self.assertEqual(fu.next_workday(date(2026, 12, 11), weekdays), date(2026, 12, 11))   # Fri stays
        self.assertEqual(fu.next_workday(date(2026, 12, 8), {0, 2, 4}), date(2026, 12, 9))    # Tue -> Wed
        self.assertEqual(fu.workdays_between(date(2026, 12, 11), date(2026, 12, 14), weekdays), 1)

    def test_schedule_days_are_the_working_days(self):
        root = self.launch()
        self.assertEqual(fu.followup_weekdays(root), fu.WORKDAYS)
        root.send_weekdays, root.send_time, root.send_zone = [0, 2, 4], time(10, 0), "America/New_York"
        self.assertEqual(fu.followup_weekdays(root), frozenset({0, 2, 4}))

    def test_a_followup_landing_on_saturday_goes_out_monday(self):
        root = self.launch()
        contact = self.texted(root, FRI - timedelta(hours=2))            # Day 0 Friday -> Day 1 Saturday
        self.assertEqual(fu.run_continuous_followups(SAT, force=True), 0)
        self.assertEqual(fu.run_continuous_followups(SAT + timedelta(days=1), force=True), 0)   # Sunday
        self.assertEqual(fu.run_continuous_followups(MON, force=True), 1)
        r = CampaignRecipient.objects.get(campaign__followup_of__position=1, contact=contact)
        self.assertEqual(r.send_after.astimezone(NY).date(), date(2026, 12, 14))
        self.assertEqual(r.send_after.astimezone(NY).hour, 12)

    def test_a_missed_hour_on_friday_rolls_to_monday(self):
        root = self.launch()
        contact = self.texted(root, FRI - timedelta(days=1, hours=2))    # Day 1 is Friday
        fu.run_continuous_followups(FRI - timedelta(hours=1), force=True)
        r = CampaignRecipient.objects.get(campaign__followup_of__position=1, contact=contact)
        self.assertEqual(r.send_after.astimezone(NY).date(), date(2026, 12, 11))
        fu.roll_missed(r.campaign, FRI + timedelta(hours=2))              # 2:30 PM: noon hour missed
        r.refresh_from_db()
        self.assertEqual(r.status, CampaignRecipient.Status.PENDING)
        self.assertEqual(r.send_after.astimezone(NY).date(), date(2026, 12, 14))

    def test_wizard_says_followups_skip_weekends_and_offers_templates(self):
        page = self.web.get(reverse("campaigns:continuous_create"))
        self.assertContains(page, "One that lands on a weekend goes out on the next working day")
        self.assertContains(page, "rl-tpl")
        self.assertContains(page, "fillTemplateSelect")


class CountdownTests(WorkdayBase):
    def test_paused_and_idle(self):
        root = self.launch(mode="save")
        self.assertEqual(next_send(root)["state"], "paused")
        root = self.continuous("Home")
        state = next_send(root)
        self.assertEqual(state["state"], "idle")
        self.assertIn("new Home lead", state["idle_label"])

    def test_next_followup_is_counted_down_to_monday_noon(self):
        root = self.launch()
        self.texted(root, FRI - timedelta(hours=2))
        self.texted(root, FRI - timedelta(hours=1), phone="+14155550124")
        state = next_send(root, now=SAT)
        self.assertEqual(state["state"], "scheduled")
        self.assertEqual(state["what"], "Day 1 follow-up")
        self.assertEqual(state["count"], 2)
        self.assertEqual(datetime.fromisoformat(state["at"]), datetime(2026, 12, 14, 12, 0, tzinfo=NY))

    def test_a_lead_who_replied_gets_no_countdown(self):
        root = self.launch()
        contact = self.texted(root, FRI - timedelta(hours=2))
        contact.sms_status = Contact.SMSStatus.OPTED_OUT
        contact.save()
        self.assertEqual(next_send(root, now=SAT)["state"], "idle")

    def test_queued_first_texts_wait_for_the_weekly_window(self):
        root = self.continuous()
        self.fake.add(5001)
        self.sync()
        root.send_weekdays, root.send_time, root.send_zone = [0], time(10, 0), "America/New_York"
        root.save()
        state = next_send(root, now=SAT)
        self.assertEqual(state["what"], "First text")
        self.assertEqual(datetime.fromisoformat(state["at"]), datetime(2026, 12, 14, 10, 0, tzinfo=NY))
        sending = next_send(root, now=datetime(2026, 12, 14, 10, 5, tzinfo=NY),
                            waiting={"sendable_now": 1, "held": []})
        self.assertEqual(sending["state"], "now")

    def test_live_snapshot_has_the_countdown(self):
        root = self.launch()
        snap = self.web.get(reverse("campaigns:continuous_live", args=[root.id])).json()
        self.assertIn(snap["next_send"]["state"], {"idle", "now", "scheduled"})
        page = self.web.get(reverse("campaigns:detail", args=[root.id]))
        self.assertContains(page, 'id="next-send"')


class TimeZoneTests(WorkdayBase):
    def test_labels_have_places_abbreviation_and_offset(self):
        winter = datetime(2026, 12, 11, 12, 0, tzinfo=NY)
        self.assertEqual(send_window.zone_label("America/New_York", winter),
                         "Eastern Time · New York, Florida, Georgia, Ohio · EST, UTC−05:00")
        self.assertIn("UTC+05:30", send_window.zone_label("Asia/Kolkata", winter))
        groups = send_window.zone_groups(winter)
        self.assertEqual([g["name"] for g in groups], ["United States", "Canada", "All other time zones"])
        self.assertGreater(len(groups[2]["zones"]), 300)

    def test_any_real_zone_can_be_scheduled(self):
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi!", "mode": "schedule",
            "send_weekdays": "0,1,2,3,4", "send_time": "09:30", "send_zone": "America/Toronto"})
        self.assertEqual(resp.status_code, 200, resp.content)
        camp = Campaign.objects.get(id=resp.json()["campaign_id"])
        self.assertEqual(camp.send_zone, "America/Toronto")
        self.assertRegex(send_window.window_label(camp), r"^Mon–Fri at 9:30 AM Toronto \(E[SD]T\)$")

    def test_wizard_groups_the_zones(self):
        page = self.web.get(reverse("campaigns:continuous_create"))
        self.assertContains(page, '<optgroup label="United States">')
        self.assertContains(page, '<optgroup label="Canada">')
        self.assertContains(page, "Eastern Time · New York")
        self.assertContains(page, 'id="zone-clock"')


class FollowupPlanUntouchedTests(WorkdayBase):
    def test_default_plan_rows_are_created(self):
        root = self.launch()
        self.assertEqual(CampaignFollowUp.objects.filter(campaign=root, enabled=True).count(), 4)

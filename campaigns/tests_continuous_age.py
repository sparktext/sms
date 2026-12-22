"""Continuous campaigns: leads that are exactly N days old (any CRM status), weekly send windows, and Relaunch
(follow-ups) where each lead's Day 0 is its own first text. Ricochet is mocked (FakeRicochet)."""
from datetime import datetime, time, timedelta

from django.urls import reverse
from django.utils import timezone

from campaigns import followups as fu
from campaigns import send_window
from campaigns.lead_sources.sync import due_day, today_for
from campaigns.models import Campaign, CampaignFollowUp, CampaignRecipient, RemoteLead
from campaigns.services import process_campaign_batch
from contacts.models import Contact

from .tests_continuous import LA, ContinuousBase


class AgedBase(ContinuousBase):
    def setUp(self):
        super().setUp()
        self.source.auto_create_campaigns = False
        self.source.save()
        self.next_id = 1000

    def lead(self, days_ago, **kw):
        """A lead that came in `days_ago` days ago at noon (workspace time). Ids grow with time, like the CRM's."""
        self.next_id += 1
        noon = datetime.combine(today_for(self.source) - timedelta(days=days_ago), time(12, 0), tzinfo=LA)
        self.fake.add(self.next_id, when=noon, **kw)
        return self.next_id

    def sync_until_done(self, passes=6):
        for _ in range(passes):
            from campaigns.lead_sources.sync import sync_source
            sync_source(self.source, budget_seconds=30)
            self.source.refresh_from_db()

    def aged(self, days=30, category="Auto", **kw):
        return self.continuous(category, lead_age_days=days, **kw)


class LeadAgeRoutingTests(AgedBase):
    def test_leads_exactly_n_days_old_in_any_status_are_queued(self):
        self.lead(31)                                               # older than 30 days (lower id: came in first)
        sold = self.lead(30, status_id=42)                         # not "new" any more: still counts
        new = self.lead(30)
        self.lead(30, do_not_text="1")
        self.lead(30, do_not_call="1")
        self.lead(30, phone=" ")                                    # no phone number
        home = self.lead(30, lead_type="Home")
        self.lead(29)                                               # not 30 days old today
        camp = self.aged(30)
        self.sync_until_done()

        queued = set(camp.recipients.values_list("contact__custom_fields__ricochet_lead_id", flat=True))
        self.assertEqual(queued, {str(sold), str(new)})
        self.assertIn(due_day(self.source, 30).isoformat(), self.source.listed_days)
        notes = set(RemoteLead.objects.filter(textable=False, checked_on__isnull=False).values_list("note", flat=True))
        self.assertIn("Marked Do Not Text in Ricochet", notes)
        self.assertIn("Marked Do Not Call in Ricochet", notes)
        self.assertIn("No phone number in Ricochet", notes)
        # Home leads are not in the Auto campaign; a non-new lead never enters the new-lead flow
        self.assertFalse(camp.recipients.filter(contact__custom_fields__ricochet_lead_id=str(home)).exists())
        self.assertEqual(RemoteLead.objects.get(remote_id=sold).state, RemoteLead.State.SEEN)

    def test_each_lead_is_checked_once_a_day(self):
        self.lead(30)
        self.aged(30)
        self.sync_until_done()
        calls = len(self.fake.detail_calls)
        self.sync_until_done(passes=2)
        self.assertEqual(len(self.fake.detail_calls), calls)

    def test_new_and_aged_campaigns_for_the_same_category_coexist(self):
        new_camp = self.continuous("Auto")
        aged_camp = self.aged(30)
        old = self.lead(30)                                          # came in first: lower id
        fresh = self.lead(0)
        self.sync_until_done()

        def ids(c):
            return set(c.recipients.values_list("contact__custom_fields__ricochet_lead_id", flat=True))
        self.assertEqual(ids(new_camp), {str(fresh)})
        self.assertEqual(ids(aged_camp), {str(old)})

    def test_the_date_is_found_by_jumping_not_by_reading_every_page(self):
        for days_ago in range(90, -1, -1):                          # 91 days x 10 leads = 19 pages of 50
            for _ in range(10):
                self.lead(days_ago, status_id=42)
        target = {self.next_id - 10 * 30 - i for i in range(10)}   # the 10 leads from 30 days ago
        self.aged(30)
        self.fake.list_calls = 0
        from campaigns.lead_sources.sync import _list_day
        found = _list_day(self.fake, self.source, due_day(self.source, 30))
        self.assertEqual(found, 10)
        self.assertLessEqual(self.fake.list_calls, 14)              # 2 rounds of parallel reads + the day's pages
        self.assertEqual(self.source.lookup_progress["stage"], "listed")
        on_day = set(RemoteLead.objects.filter(remote_created_at__date__isnull=False)
                     .values_list("remote_id", flat=True))
        self.assertEqual(on_day, target)

    def test_progress_goes_from_waiting_to_checking_to_done(self):
        from campaigns.lead_sources.sync import lookup_status
        for _ in range(3):
            self.lead(30)
        camp = self.aged(30)
        self.assertEqual(lookup_status(camp)["stage"], "waiting")
        from unittest.mock import patch
        with patch("campaigns.lead_sources.sync.check_age_day", return_value=(0, 3, 0)):   # found, not checked
            self.sync_until_done(passes=1)
        self.source.refresh_from_db()
        camp.lead_source = self.source
        status = lookup_status(camp)
        self.assertEqual((status["stage"], status["total"], status["checked"]), ("checking", 3, 0))
        self.sync_until_done(passes=1)
        camp.lead_source = self.source
        status = lookup_status(camp)
        self.assertEqual((status["stage"], status["matched"], status["percent"]), ("done", 3, 100))
        snap = self.web.get(reverse("campaigns:continuous_live", args=[camp.id])).json()
        self.assertEqual(snap["lookup"]["stage"], "done")
        page = self.web.get(reverse("campaigns:detail", args=[camp.id]))
        self.assertContains(page, 'id="lookup-bar"')

    def test_a_date_is_looked_up_once(self):
        self.lead(30)
        self.aged(30)
        self.sync_until_done(passes=1)
        calls = self.fake.list_calls
        self.sync_until_done(passes=3)
        # later passes only read the top of the list for new leads (1 page each), never look the date up again
        self.assertLessEqual(self.fake.list_calls - calls, 3)


class WizardAgeTests(AgedBase):
    def test_preview_lists_categories_instantly_without_calling_the_crm(self):
        RemoteLead.objects.create(source=self.source, remote_id=1, category="Boat", state=RemoteLead.State.READY)
        from campaigns.services import ensure_default_campaign_templates
        ensure_default_campaign_templates(self.org)                  # (opening the wizard does this)
        url = reverse("campaigns:source_age", args=[self.source.id])
        data = self.web.get(url, {"days": 30}).json()
        self.assertTrue(data["ready"])
        names = {c["name"] for c in data["categories"]}
        self.assertIn("Boat", names)                                # seen in this CRM
        self.assertIn("Auto", names)                                # has templates
        self.assertEqual(data["day"], due_day(self.source, 30).isoformat())
        self.assertEqual((self.fake.list_calls, self.fake.detail_calls), (0, []))
        self.assertEqual(self.web.get(url, {"days": 0}).status_code, 400)
        self.assertEqual(self.web.get(url, {"days": 91}).status_code, 400)

    def test_after_launch_the_worker_finds_and_queues_that_dates_leads(self):
        self.lead(30)
        self.lead(30, status_id=42)
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "lead_age_days": "30", "message": "Hi!",
            "phone_number_id": self.phone.id, "mode": "launch"})
        self.assertEqual(resp.status_code, 200, resp.content)
        camp = Campaign.objects.get(id=resp.json()["campaign_id"])
        self.assertEqual((camp.lead_age_days, camp.status), (30, Campaign.Status.SENDING))
        self.source.refresh_from_db()
        self.assertLessEqual(self.source.next_sync_at, timezone.now())      # the worker picks it up right away
        self.sync_until_done(passes=1)
        self.assertEqual(camp.recipients.count(), 2)
        self.assertIn("30 Days Old", camp.name)
        dup = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "lead_age_days": "30", "message": "x"})
        self.assertEqual(dup.status_code, 409)
        other_age = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "lead_age_days": "45", "message": "x"})
        self.assertEqual(other_age.status_code, 200, other_age.content)

    def test_wizard_page_has_the_new_steps(self):
        page = self.web.get(reverse("campaigns:continuous_create"))
        self.assertContains(page, 'id="age-days"')
        self.assertContains(page, 'id="relaunch"')
        self.assertContains(page, 'id="launchModal"')


class SendWindowTests(AgedBase):
    def _window(self, camp, days, at, zone="America/New_York"):
        camp.send_weekdays, camp.send_time, camp.send_zone = days, at, zone
        camp.save()
        return camp

    def test_in_window_and_labels(self):
        camp = self._window(self.continuous(), [0, 1, 2, 3, 4], time(10, 0))
        ny = send_window.ZoneInfo("America/New_York")
        monday_1030 = datetime(2026, 12, 7, 10, 30, tzinfo=ny)
        self.assertTrue(send_window.in_window(camp, monday_1030))
        self.assertFalse(send_window.in_window(camp, monday_1030 + timedelta(hours=1)))
        self.assertFalse(send_window.in_window(camp, datetime(2026, 12, 12, 10, 30, tzinfo=ny)))    # Saturday
        self.assertEqual(send_window.next_window(camp, datetime(2026, 12, 12, 10, 30, tzinfo=ny)),
                         datetime(2026, 12, 14, 10, 0, tzinfo=ny))                                # next Monday
        self.assertEqual(send_window.window_label(camp), "Mon–Fri at 10:00 AM Eastern (ET)")
        self.assertEqual(send_window.days_label([0, 2, 4]), "Mon, Wed, Fri")
        self.assertEqual(send_window.days_label(range(7)), "Every day")

    def test_queued_leads_wait_for_the_window(self):
        camp = self.continuous()
        self.fake.add(5001)
        self.sync()
        self.assertEqual(camp.recipients.count(), 1)
        now = timezone.localtime(timezone.now(), send_window.ZoneInfo("America/New_York"))
        closed = (now + timedelta(hours=3)).time().replace(second=0, microsecond=0)
        self._window(camp, [now.weekday()], closed)
        self.assertEqual(process_campaign_batch(camp, limit=10), 0)
        opened = (now - timedelta(minutes=5)).time().replace(second=0, microsecond=0)
        self._window(camp, [(now - timedelta(minutes=5)).weekday()], opened)
        self.assertEqual(process_campaign_batch(camp, limit=10), 1)

    def test_schedule_mode_saves_a_live_campaign_with_a_window(self):
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi!", "mode": "schedule",
            "send_weekdays": "0,1,2,3,4", "send_time": "10:00", "send_zone": "America/Chicago"})
        self.assertEqual(resp.status_code, 200, resp.content)
        camp = Campaign.objects.get(id=resp.json()["campaign_id"])
        self.assertEqual(camp.status, Campaign.Status.SENDING)
        self.assertEqual((camp.send_weekdays, camp.send_time, camp.send_zone),
                         ([0, 1, 2, 3, 4], time(10, 0), "America/Chicago"))
        snap = self.web.get(reverse("campaigns:continuous_live", args=[camp.id])).json()
        self.assertIn("Mon–Fri", snap["window_label"])

    def test_schedule_needs_days_time_and_zone(self):
        base = {"source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi!", "mode": "schedule",
                "send_weekdays": "0", "send_time": "10:00", "send_zone": "America/Chicago"}
        for bad in ({"send_weekdays": ""}, {"send_time": "x"}, {"send_zone": "Mars/Base"}):
            resp = self.web.post(reverse("campaigns:continuous_save"), {**base, **bad})
            self.assertEqual(resp.status_code, 400, bad)
        self.assertFalse(Campaign.objects.exists())


class ContinuousRelaunchTests(AgedBase):
    def _post(self, age=0, **rows):
        data = {"source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "lead_age_days": str(age), "message": "Hi!",
                "mode": "launch", "relaunch": "1", "followup_hour": "12", "followup_zone": ""}
        for i, (day, _job, text) in enumerate(fu.DEFAULT_STEPS, start=1):
            data.update({f"enabled_{i}": "1", f"day_{i}": str(day), f"text_{i}": text})
        data.update(rows)
        return self.web.post(reverse("campaigns:continuous_save"), data)

    def test_relaunch_is_off_unless_ticked(self):
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi!", "mode": "launch",
            "day_1": "999"})                                        # rows are ignored without the tick
        self.assertEqual(resp.status_code, 200, resp.content)
        camp = Campaign.objects.get(id=resp.json()["campaign_id"])
        self.assertIsNone(camp.followups_launched_at)
        self.assertFalse(camp.followups.exists())

    def test_relaunch_plan_is_saved_with_the_campaign(self):
        resp = self._post(day_2="5", enabled_4="")
        self.assertEqual(resp.status_code, 200, resp.content)
        camp = Campaign.objects.get(id=resp.json()["campaign_id"])
        self.assertIsNotNone(camp.followups_launched_at)
        self.assertEqual(camp.followup_hour, 12)
        plan = {r.position: (r.day, r.enabled) for r in camp.followups.all()}
        self.assertEqual(plan, {1: (1, True), 2: (5, True), 3: (9, True), 4: (45, False)})

    def test_followup_days_must_fit_in_the_consent_window(self):
        resp = self._post(age=60)                                   # Day 45 + 60 days old > 90
        self.assertEqual(resp.status_code, 400)
        self.assertIn("4", resp.json()["followup_errors"])
        self.assertFalse(Campaign.objects.exists())
        self.assertEqual(self._post(age=60, enabled_4="").status_code, 200)

    def test_each_lead_gets_its_followup_on_its_own_day(self):
        resp = self._post()
        root = Campaign.objects.get(id=resp.json()["campaign_id"])
        contact = Contact.objects.create(organization=self.org, phone="+14155550123", first_name="Ann",
                                         sms_status=Contact.SMSStatus.OPTED_IN)
        other = Contact.objects.create(organization=self.org, phone="+14155550124", first_name="Bo",
                                       sms_status=Contact.SMSStatus.OPTED_IN)
        # Midday on a Wednesday in the US: "an hour ago" is still today wherever the lead is, and Day 1 (today)
        # and the next day are working days (follow-ups skip weekends)
        now = datetime(2026, 12, 9, 12, 0, tzinfo=LA)
        CampaignRecipient.objects.create(campaign=root, contact=contact, status=CampaignRecipient.Status.SENT,
                                         sent_at=now - timedelta(days=1, hours=1))
        CampaignRecipient.objects.create(campaign=root, contact=other, status=CampaignRecipient.Status.SENT,
                                         sent_at=now - timedelta(hours=1))   # texted today: Day 1 is tomorrow
        fu.run_continuous_followups(now, force=True)
        day1 = CampaignFollowUp.objects.get(campaign=root, position=1)
        self.assertIsNotNone(day1.run_id)
        run = day1.run
        self.assertEqual(run.parent_id, root.id)
        self.assertEqual(list(run.recipients.values_list("contact_id", flat=True)), [contact.id])
        # Again: nobody added twice
        fu.run_continuous_followups(now, force=True)
        self.assertEqual(run.recipients.count(), 1)
        # Next day, the second lead joins the same Day 1 campaign
        fu.run_continuous_followups(now + timedelta(days=1), force=True)
        self.assertEqual(run.recipients.count(), 2)
        # A follow-up day of a continuous campaign never completes, and waits while the campaign is paused
        CampaignRecipient.objects.filter(campaign=run).update(status=CampaignRecipient.Status.SENT)
        process_campaign_batch(run)
        run.refresh_from_db()
        self.assertEqual(run.status, Campaign.Status.SENDING)
        Campaign.objects.filter(pk=root.pk).update(status=Campaign.Status.PAUSED)
        CampaignRecipient.objects.filter(campaign=run).update(status=CampaignRecipient.Status.PENDING,
                                                              send_after=None, send_before=None)
        run.refresh_from_db()
        self.assertEqual(process_campaign_batch(run), 0)

    def test_standard_relaunch_ignores_continuous_campaigns(self):
        resp = self._post()
        root = Campaign.objects.get(id=resp.json()["campaign_id"])
        Campaign.objects.filter(pk=root.pk).update(started_at=timezone.now() - timedelta(days=50))
        self.assertEqual(fu.run_due_followups(), 0)

    def test_stop_followups_from_the_live_page(self):
        root = Campaign.objects.get(id=self._post().json()["campaign_id"])
        page = self.web.get(reverse("campaigns:detail", args=[root.id]))
        self.assertContains(page, "Stop follow-ups")
        resp = self.web.post(reverse("campaigns:continuous_action", args=[root.id]), {"action": "stop_followups"},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp.status_code, 200)
        root.refresh_from_db()
        self.assertIsNotNone(root.followups_stopped_at)

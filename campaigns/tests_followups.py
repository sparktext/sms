"""Relaunch: follow-up days (1 / 4 / 9 / 45) to the leads of a completed campaign that stay silent."""
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from campaigns import followups as fu
from campaigns.models import Campaign, CampaignRecipient
from campaigns.services import process_campaign_batch, render_campaign_message
from contacts.models import Contact
from core.models import Organization, User
from messaging.models import Conversation, Message, PhoneNumber

UTC = ZoneInfo("UTC")
LA = ZoneInfo("America/Los_Angeles")
NY = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)          # 1 PM ET / 10 AM PT on Tue Dec 1: the first send


@override_settings(MESSAGING_PROVIDER="fake")
class FollowUpTests(TestCase):
    def setUp(self):
        quiet = patch("campaigns.services.can_text_now", return_value=True)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.org = Organization.objects.create(name="Pacific Haven", slug="ph")
        self.user = User.objects.create_user(email="owner@example.com", password="pw123456", organization=self.org,
                                             role=User.Role.ADMIN)
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14153796901", is_active=True)
        self.root = Campaign.objects.create(organization=self.org, created_by=self.user, name="Auto Campaign",
                                            phone_number=self.phone, message_template="Hi {{ first_name }}",
                                            status=Campaign.Status.COMPLETED, started_at=T0, completed_at=T0)
        asked = (T0 - timedelta(days=3)).date().isoformat()
        self.silent = self._lead("+14155550001", "Sam", {"state": "CA", "lead_created_at": asked,
                                                          "vehicle_make": "HONDA", "vehicle_model": "CIVIC",
                                                          "city": "millbrae", "zip": "94030-1234"})
        self.no_answer = self._lead("+14155550002", "Nia", {"state": "NY", "stage": "No Answer",
                                                             "lead_created_at": asked})
        self.replied = self._lead("+14155550003", "Ray", {"state": "CA", "lead_created_at": asked})
        self.stopped = self._lead("+14155550004", "Stu", {"state": "CA", "lead_created_at": asked},
                                  status=Contact.SMSStatus.OPTED_OUT)
        self.talked = self._lead("+14155550005", "Tal", {"state": "CA", "stage": "Talked", "lead_created_at": asked})
        self.failed = self._lead("+14155550006", "Fay", {"state": "CA", "lead_created_at": asked}, failed=True)
        self._inbound(self.replied, T0 + timedelta(hours=2), "who is this?")

    def _lead(self, phone, name, fields, status=Contact.SMSStatus.OPTED_IN, failed=False):
        c = Contact.objects.create(organization=self.org, phone=phone, first_name=name, sms_status=status,
                                   custom_fields=fields)
        conv = Conversation.objects.create(organization=self.org, contact=c, phone_number=self.phone)
        msg = Message.objects.create(conversation=conv, organization=self.org, direction=Message.Direction.OUTBOUND,
                                     sender_type=Message.SenderType.CAMPAIGN, body="first", status="delivered")
        Message.objects.filter(pk=msg.pk).update(created_at=T0)
        CampaignRecipient.objects.create(
            campaign=self.root, contact=c, message=msg, sent_at=T0,
            status=CampaignRecipient.Status.FAILED if failed else CampaignRecipient.Status.DELIVERED)
        return c

    def _inbound(self, contact, when, body):
        conv = Conversation.objects.get(contact=contact)
        m = Message.objects.create(conversation=conv, organization=self.org, direction=Message.Direction.INBOUND,
                                   sender_type=Message.SenderType.CUSTOMER, body=body, status="received")
        Message.objects.filter(pk=m.pk).update(created_at=when)

    def _launch(self, hour=12, zone=""):
        fu.ensure_plan(self.root)
        self.root.followup_hour, self.root.followup_zone = hour, zone
        self.root.followups_launched_at = T0 + timedelta(hours=3)
        self.root.save()

    # --- the plan --------------------------------------------------------------------------------------------

    def test_default_plan_is_day_1_4_9_45_with_texts(self):
        rows = fu.ensure_plan(self.root)
        self.assertEqual([r.day for r in rows], [1, 4, 9, 45])
        self.assertTrue(all(r.enabled and r.message_template for r in rows))
        self.assertEqual(len(fu.ensure_plan(self.root)), 4)              # never duplicated

    def test_max_day_is_90_days_after_the_oldest_lead_asked(self):
        self.assertEqual(fu.max_day(self.root), 87)                       # leads asked 3 days before day 0
        old = (T0 - timedelta(days=60)).date().isoformat()
        self.silent.custom_fields["lead_created_at"] = old
        self.silent.save()
        self.assertEqual(fu.max_day(self.root), 30)
        errors = fu.validate_days(self.root, [
            {"position": 1, "enabled": True, "day": 1, "message_template": "a"},
            {"position": 2, "enabled": True, "day": 45, "message_template": "b"},
        ])
        self.assertIn("90 days after they opt in", errors[2])
        self.assertIn("Day 30", errors[2])

    def test_days_must_go_up_and_have_text(self):
        errors = fu.validate_days(self.root, [
            {"position": 1, "enabled": True, "day": 4, "message_template": "a"},
            {"position": 2, "enabled": True, "day": 4, "message_template": "b"},
            {"position": 3, "enabled": True, "day": 9, "message_template": " "},
            {"position": 4, "enabled": False, "day": 999, "message_template": ""},   # off: not checked
        ])
        self.assertEqual(set(errors), {2, 3})

    # --- building a day ----------------------------------------------------------------------------------------

    def test_day_1_texts_only_silent_leads_and_says_why_others_stopped(self):
        self._launch()
        step = self.root.followups.get(position=1)
        run = fu.build_followup_run(self.root, step, now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
        self.assertEqual(run.parent, self.root)
        self.assertEqual(run.followup_day, 1)
        pending = set(run.recipients.filter(status="pending").values_list("contact_id", flat=True))
        self.assertEqual(pending, {self.silent.id, self.no_answer.id})
        reasons = dict(run.recipients.filter(status="skipped").values_list("contact_id", "skip_reason"))
        self.assertIn("Replied", reasons[self.replied.id])
        self.assertIn("Opted out", reasons[self.stopped.id])
        self.assertIn("Talked", reasons[self.talked.id])
        self.assertNotIn(self.failed.id, reasons)                  # failed the first text: never in the follow-ups

    def test_the_follow_up_doesnt_repeat_the_opt_out_line_from_the_first_text(self):
        Message.objects.filter(conversation__contact=self.silent).update(
            body="Hi Sam, your quote is ready. Reply STOP to opt out.")
        self._launch()
        run = fu.build_followup_run(self.root, self.root.followups.get(position=1),
                                    now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
        sam = run.recipients.get(contact=self.silent).personalized_body
        nia = run.recipients.get(contact=self.no_answer).personalized_body    # her first text never said it
        self.assertNotIn("STOP", sam)
        self.assertTrue(nia.endswith("Reply STOP to opt out."))

    def test_each_lead_gets_it_in_the_chosen_hour_of_their_own_time_spread_over_10_minutes(self):
        self._launch(hour=12)
        run = fu.build_followup_run(self.root, self.root.followups.get(position=1),
                                    now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
        ca = run.recipients.get(contact=self.silent)
        ny = run.recipients.get(contact=self.no_answer)
        self.assertEqual(ca.send_after.astimezone(LA).replace(tzinfo=None), datetime(2026, 12, 2, 12, 0))
        self.assertEqual(ny.send_after.astimezone(NY).replace(tzinfo=None), datetime(2026, 12, 2, 12, 0))
        self.assertEqual(ca.send_before - ca.send_after, timedelta(hours=1))

    def test_one_zone_for_everyone_spreads_the_texts_over_the_first_10_minutes(self):
        self._launch(hour=13, zone="America/Chicago")
        run = fu.build_followup_run(self.root, self.root.followups.get(position=1),
                                    now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
        times = sorted(run.recipients.filter(status="pending").values_list("send_after", flat=True))
        start = datetime(2026, 12, 2, 13, 0, tzinfo=ZoneInfo("America/Chicago"))
        self.assertEqual(times[0], start)
        self.assertEqual(times[1], start + timedelta(minutes=5))          # 2 leads over 10 minutes
        self.assertTrue(all(t < start + fu.SEND_SPREAD for t in times))

    def test_worker_builds_a_day_once_when_its_day_comes(self):
        self._launch()
        self.assertEqual(fu.run_due_followups(datetime(2026, 12, 2, 4, 0, tzinfo=UTC)), 0)     # 11 PM ET Dec 1
        self.assertEqual(fu.run_due_followups(datetime(2026, 12, 2, 6, 0, tzinfo=UTC)), 1)     # 1 AM ET Dec 2
        self.assertEqual(fu.run_due_followups(datetime(2026, 12, 2, 7, 0, tzinfo=UTC)), 0)
        self.assertEqual(self.root.followup_runs.count(), 1)

    def test_stopped_or_unlaunched_plans_send_nothing(self):
        fu.ensure_plan(self.root)
        self.assertEqual(fu.run_due_followups(datetime(2026, 12, 3, 6, 0, tzinfo=UTC)), 0)
        self._launch()
        fu.stop_followups(self.root)
        self.assertEqual(fu.run_due_followups(datetime(2026, 12, 3, 6, 0, tzinfo=UTC)), 0)

    def test_later_days_drop_leads_who_replied_since(self):
        self._launch()
        fu.build_followup_run(self.root, self.root.followups.get(position=1),
                              now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
        self._inbound(self.silent, datetime(2026, 12, 3, 18, 0, tzinfo=UTC), "yes call me")
        run4 = fu.build_followup_run(self.root, self.root.followups.get(position=2),
                                     now=datetime(2026, 12, 5, 5, 0, tzinfo=UTC))
        self.assertEqual(set(run4.recipients.filter(status="pending").values_list("contact_id", flat=True)),
                         {self.no_answer.id})

    # --- sending -----------------------------------------------------------------------------------------------

    def _run_day1(self):
        self._launch(hour=12, zone="America/Los_Angeles")
        return fu.build_followup_run(self.root, self.root.followups.get(position=1),
                                     now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))

    def test_nothing_goes_out_before_the_hour_then_all_of_it(self):
        run = self._run_day1()
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 19, 59, tzinfo=UTC)):
            self.assertEqual(process_campaign_batch(run), 0)               # 11:59 AM PT
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 20, 11, tzinfo=UTC)):
            self.assertEqual(process_campaign_batch(run), 2)               # 12:11 PM PT
            process_campaign_batch(run)
        run.refresh_from_db()
        self.assertEqual(run.status, Campaign.Status.COMPLETED)

    def test_a_reply_after_the_day_was_built_stops_the_text(self):
        run = self._run_day1()
        self._inbound(self.no_answer, datetime(2026, 12, 2, 16, 0, tzinfo=UTC), "STOP")
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 20, 11, tzinfo=UTC)):
            process_campaign_batch(run)
        r = run.recipients.get(contact=self.no_answer)
        self.assertEqual(r.status, CampaignRecipient.Status.SKIPPED)
        self.assertIn("Replied", r.skip_reason)

    def test_no_24_hour_or_monthly_cap_on_follow_ups(self):
        run = self._run_day1()
        conv = Conversation.objects.get(contact=self.silent)
        for i in range(8):                                   # 8 other campaign texts this month, one an hour ago
            m = Message.objects.create(conversation=conv, organization=self.org, direction="outbound",
                                       sender_type="campaign", body=f"other {i}", status="delivered")
            Message.objects.filter(pk=m.pk).update(created_at=datetime(2026, 12, 2, 19, 0, tzinfo=UTC)
                                                   - timedelta(days=i))
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 20, 11, tzinfo=UTC)):
            process_campaign_batch(run)
        self.assertEqual(run.recipients.get(contact=self.silent).status, CampaignRecipient.Status.SENT)

    def test_state_hour_rules_dont_hold_follow_ups(self):
        run = self._run_day1()
        with patch("campaigns.services.can_text_now", return_value=False),                 patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 20, 11, tzinfo=UTC)):
            self.assertEqual(process_campaign_batch(run), 2)

    def test_federal_hours_still_apply_in_the_leads_own_time(self):
        # One zone for everyone (Eastern, 8-9 AM): 8 AM ET is 5 AM in California, so the CA lead waits
        self._launch(hour=8, zone="America/New_York")
        run = fu.build_followup_run(self.root, self.root.followups.get(position=2),
                                    now=datetime(2026, 12, 4, 5, 0, tzinfo=UTC))
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 5, 13, 9, tzinfo=UTC)):
            process_campaign_batch(run)
        self.assertEqual(run.recipients.get(contact=self.no_answer).status, CampaignRecipient.Status.SENT)
        self.assertEqual(run.recipients.get(contact=self.silent).status, CampaignRecipient.Status.PENDING)

    def test_a_missed_hour_moves_to_the_next_day(self):
        run = self._run_day1()
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 23, 0, tzinfo=UTC)):  # 3 PM PT
            self.assertEqual(process_campaign_batch(run), 0)
        r = run.recipients.get(contact=self.silent)
        self.assertEqual(r.send_after.astimezone(LA).date().isoformat(), "2026-12-03")
        self.assertEqual(r.status, CampaignRecipient.Status.PENDING)

    # --- merge tags --------------------------------------------------------------------------------------------

    def test_new_merge_tags(self):
        text = render_campaign_message(
            "{{ first_name }}: your {{ insurance_type }} quote for the {{ vehicle }} from {{ asked_ago }}, "
            "{{ city }}, {{ state }} {{ zip }}", self.silent, self.org, auto_append_opt_out=False,
            today=(T0 + timedelta(days=9)).date())
        self.assertEqual(text, "Sam: your auto quote for the Honda Civic from last week, Millbrae, California 94030")

    def test_campaign_page_has_no_tag_buttons_but_other_editors_do(self):
        self.client.force_login(self.user)
        page = self.client.get("/campaigns/new/").content.decode()
        self.assertNotIn("data-merge-tag=", page)                      # no "+ tag" buttons at all
        self.assertIn('id="merge-tag-samples"', page)                  # the preview still fills typed tags
        self.assertIn('"assistant_name"', page)
        templates = self.client.get("/templates/").content.decode()
        self.assertIn('data-merge-tag="first_name"', templates)

    def test_asked_ago_words(self):
        d = datetime(2026, 12, 1).date()
        self.assertEqual(fu.asked_ago(d, d + timedelta(days=1)), "yesterday")
        self.assertEqual(fu.asked_ago(d, d + timedelta(days=4)), "a few days ago")
        self.assertEqual(fu.asked_ago(d, d + timedelta(days=21)), "3 weeks ago")
        self.assertEqual(fu.asked_ago(d, d + timedelta(days=48)), "last month")
        self.assertEqual(fu.asked_ago(None, d), "recently")

    # --- pages -------------------------------------------------------------------------------------------------

    def _client(self):
        c = Client()
        c.force_login(self.user)
        return c

    def _form(self, **over):
        data = {}
        for pos, day in ((1, 1), (2, 4), (3, 9), (4, 45)):
            data[f"enabled_{pos}"] = "1"
            data[f"day_{pos}"] = str(day)
            data[f"text_{pos}"] = f"Hi {{{{ first_name }}}} day {day}"
        data.update(over)
        return data

    def test_relaunch_button_and_page_after_the_first_send(self):
        c = self._client()
        detail = c.get(reverse("campaigns:detail", args=[self.root.id]))
        self.assertContains(detail, reverse("campaigns:relaunch", args=[self.root.id]))
        page = c.get(reverse("campaigns:relaunch", args=[self.root.id]))
        self.assertContains(page, "12 PM - 1 PM")
        self.assertContains(page, "Lunch")
        self.assertContains(page, 'max="87"')                                  # the 90-day limit (day inputs)

    def test_relaunch_days_offer_saved_templates_and_no_tag_buttons(self):
        from campaigns.models import MessageTemplate
        MessageTemplate.objects.create(organization=self.org, name="Gentle nudge",
                                       body="Hi {{ first_name }}, still want that quote? Reply STOP to opt out.")
        page = self._client().get(reverse("campaigns:relaunch", args=[self.root.id])).content.decode()
        self.assertIn('class="rl-template', page)
        self.assertIn(">Gentle nudge</option>", page)
        self.assertIn('data-body="Hi {{ first_name }}, still want that quote?"', page)   # opt-out line added on send
        self.assertNotIn("rl-tag", page)                                               # no "+ tag" chips

    def test_no_relaunch_before_the_first_send_completes(self):
        self.root.status = Campaign.Status.SENDING
        self.root.save()
        c = self._client()
        self.assertNotContains(c.get(reverse("campaigns:detail", args=[self.root.id])), "Relaunch")
        self.assertEqual(c.get(reverse("campaigns:relaunch", args=[self.root.id])).status_code, 302)

    def test_autosave_keeps_text_and_rejects_a_day_past_90(self):
        c = self._client()
        c.get(reverse("campaigns:relaunch", args=[self.root.id]))
        res = c.post(reverse("campaigns:relaunch_save", args=[self.root.id]),
                     self._form(day_4="120", text_4="Changed text"))
        self.assertEqual(res.status_code, 200)
        self.assertIn("4", res.json()["errors"])
        row = self.root.followups.get(position=4)
        self.assertEqual(row.message_template, "Changed text")
        self.assertEqual(row.day, 45)                                          # the bad day isn't saved

    def test_launch_saves_hour_and_zone(self):
        c = self._client()
        res = c.post(reverse("campaigns:relaunch_launch", args=[self.root.id]),
                     self._form(hour="17", zone="America/Chicago"))
        self.assertEqual(res.status_code, 200, res.content)
        self.root.refresh_from_db()
        self.assertEqual((self.root.followup_hour, self.root.followup_zone), (17, "America/Chicago"))
        self.assertIsNotNone(self.root.followups_launched_at)

    def test_launch_refuses_hours_outside_8_to_6(self):
        c = self._client()
        for hour in ("7", "18", "x"):
            res = c.post(reverse("campaigns:relaunch_launch", args=[self.root.id]), self._form(hour=hour, zone=""))
            self.assertEqual(res.status_code, 400)
        self.root.refresh_from_db()
        self.assertIsNone(self.root.followups_launched_at)

    def test_follow_up_days_are_listed_on_their_first_campaign_not_the_list(self):
        self._launch()
        run = fu.build_followup_run(self.root, self.root.followups.get(position=1),
                                    now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
        c = self._client()
        listing = c.get(reverse("campaigns:list"))
        self.assertNotContains(listing, run.name)
        self.assertContains(c.get(reverse("campaigns:detail", args=[self.root.id])),
                            reverse("campaigns:detail", args=[run.id]))
        self.assertContains(c.get(reverse("campaigns:detail", args=[run.id])), "Day 1 follow-up of")

    # --- lead side panel ---------------------------------------------------------------------------------------

    def test_clicking_a_lead_opens_their_full_information(self):
        self.silent.custom_fields["detail"] = '{"vertical": "auto", "applicant": {"firstName": "Sam", "occupation": "Nurse"}}'
        self.silent.save()
        self._launch()
        fu.build_followup_run(self.root, self.root.followups.get(position=1),
                              now=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
        c = self._client()
        detail = c.get(reverse("campaigns:detail", args=[self.root.id]))
        url = reverse("campaigns:lead_panel", args=[self.root.id, self.silent.id])
        self.assertContains(detail, f'data-lead-panel="{url}"')
        panel = c.get(url)
        self.assertEqual(panel.status_code, 200)
        for text in ("Sam", "+14155550001", "Nurse", "millbrae", "Day 0", "Day 1", "Open lead page"):
            self.assertContains(panel, text)

    def test_lead_panel_only_for_leads_of_that_campaign_and_workspace(self):
        stranger = Contact.objects.create(organization=self.org, phone="+14155559999", first_name="X")
        c = self._client()
        self.assertEqual(c.get(reverse("campaigns:lead_panel", args=[self.root.id, stranger.id])).status_code, 404)
        other = Organization.objects.create(name="Other", slug="other")
        outsider = User.objects.create_user(email="o@example.com", password="pw123456", organization=other,
                                            role=User.Role.ADMIN)
        c2 = Client()
        c2.force_login(outsider)
        self.assertEqual(c2.get(reverse("campaigns:lead_panel", args=[self.root.id, self.silent.id])).status_code,
                         404)

    def test_continuous_campaign_leads_open_the_same_panel(self):
        from campaigns.views_continuous import live_snapshot
        cont = Campaign.objects.create(organization=self.org, created_by=self.user, name="Auto (Ricochet)",
                                       kind=Campaign.Kind.CONTINUOUS, phone_number=self.phone,
                                       message_template="Hi", status=Campaign.Status.SENDING, started_at=T0)
        CampaignRecipient.objects.create(campaign=cont, contact=self.silent, status=CampaignRecipient.Status.PENDING)
        CampaignRecipient.objects.create(campaign=cont, contact=self.no_answer, status=CampaignRecipient.Status.SENT,
                                         sent_at=T0)
        snap = live_snapshot(cont)
        self.assertEqual(snap["queue"][0]["contact_id"], self.silent.id)       # In queue
        self.assertEqual(snap["done"][0]["contact_id"], self.no_answer.id)     # Sent & delivered
        c = self._client()
        self.assertContains(c.get(reverse("campaigns:detail", args=[cont.id])), 'id="lead-panel"')
        for lead in (self.silent, self.no_answer):
            panel = c.get(reverse("campaigns:lead_panel", args=[cont.id, lead.id]))
            self.assertContains(panel, lead.phone)
            self.assertContains(panel, "Auto (Ricochet)")

    # --- the same {{ tags }} in every SMS editor ----------------------------------------------------------------

    def test_every_sms_editor_offers_the_lead_tags(self):
        # The campaign page and Relaunch have no "+ tag" buttons (texts come from templates there), but the campaign
        # preview still knows every tag; the other editors offer them as buttons
        c = self._client()
        for name in ("campaigns:create", "campaigns:templates", "campaigns:continuous_create",
                     "campaigns:automation_create"):
            page = c.get(reverse(name))
            self.assertEqual(page.status_code, 200, name)
            for key in ("insurance_type", "vehicle", "asked_ago", "city", "state", "zip"):
                self.assertContains(page, f'"{key}"', msg_prefix=f"{name} misses {key}")

    def test_every_tag_fills_in_for_a_lead(self):
        from campaigns.merge_tags import KEYS
        text = render_campaign_message(" ".join("{{ " + k + " }}" for k in KEYS), self.silent, self.org,
                                       auto_append_opt_out=False)
        self.assertNotIn("{{", text)
        for value in ("Sam", "auto", "Honda Civic", "Millbrae", "California", "94030"):
            self.assertIn(value, text)

    def test_inbox_quick_reply_tags_filled_without_the_stop_line(self):
        c = self._client()
        res = c.post(reverse("campaigns:preview_message"),
                     {"lead": self.silent.id, "text": "Hi Sam, still in {{ city }}?", "opt_out": "0"})
        self.assertEqual(res.json()["text"], "Hi Sam, still in Millbrae?")
        res = c.post(reverse("campaigns:preview_message"), {"lead": self.silent.id, "text": "Hi {{ city }}"})
        self.assertIn("STOP", res.json()["text"])                                # campaign previews keep it

"""A lead replied in a chat an agent took over: reminders at 5, 7, 9 min, owner/admins at 11; Gemma after hours."""
import importlib
from datetime import timedelta
from unittest.mock import patch

from django.apps import apps
from django.test import TestCase, override_settings
from django.utils import timezone

from contacts.models import Contact
from core import slack
from core.models import Organization, User
from messaging import reply_watch
from messaging.ai.fake_client import FakeAIClient
from messaging.ai.pipeline import process_ai_job
from messaging.models import AIAssistantConfig, AIJob, Conversation, Message, PhoneNumber
from messaging.services import send_message


@override_settings(MESSAGING_PROVIDER="fake", AI_CLIENT="fake")
class ReminderBase(TestCase):
    def setUp(self):
        FakeAIClient.reset()
        self.org = Organization.objects.create(name="Watch Org", slug="watch-org",
                                               slack_webhook_url="https://hooks.slack.com/services/T0/B0/x")
        self.owner = User.objects.create_user(email="o@watch.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER)
        self.admin = User.objects.create_user(email="a@watch.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.ADMIN)
        self.agent = User.objects.create_user(email="x@watch.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.AGENT, first_name="Xander")
        AIAssistantConfig.objects.create(organization=self.org, mode="auto")
        phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550900", is_active=True)
        self.lead = Contact.objects.create(organization=self.org, phone="+14155550901", first_name="Christopher",
                                           last_name="Lewis", sms_status=Contact.SMSStatus.OPTED_IN)
        self.conv = Conversation.objects.create(organization=self.org, contact=self.lead, phone_number=phone)
        self.pushed, self.slacked = [], []
        self.patches = [
            patch("messaging.ws_broadcast.broadcast_user_event", side_effect=lambda uid, p: self.pushed.append((uid, p))),
            patch.object(slack, "notify", side_effect=lambda org, key, title, *a, **k: self.slacked.append(
                (key, title, list(a[0] if a else k.get("lines", ()))))),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def take_over(self):
        send_message(self.conv, "Hey Christopher, this is Xander.", user=self.agent)
        Conversation.objects.filter(pk=self.conv.pk).update(ai_mode=Conversation.AIMode.OFF)
        self.conv.refresh_from_db()

    def lead_says(self, text, at):
        msg = Message.objects.create(conversation=self.conv, organization=self.org, direction="inbound", body=text,
                                     sender_type=Message.SenderType.CUSTOMER, status="received")
        Message.objects.filter(pk=msg.pk).update(created_at=at)
        msg.refresh_from_db()
        reply_watch.on_lead_reply(self.conv, msg)
        self.conv.refresh_from_db()
        return msg

    def tick(self, at):
        self.pushed.clear()
        self.slacked.clear()
        return reply_watch.send_due_reply_reminders(at)


class ReplyRemindersTests(ReminderBase):
    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_reminders_at_5_7_9_then_owner_and_admins_at_11(self, _):
        self.take_over()
        t0 = timezone.now()
        self.lead_says("I needed auto insurance", t0)
        self.assertEqual(self.tick(t0 + timedelta(minutes=4)), 0)                   # agent still has time
        for minute in (5, 7, 9):
            self.assertEqual(self.tick(t0 + timedelta(minutes=minute)), 1, minute)
            self.assertEqual([uid for uid, _ in self.pushed], [self.agent.id])      # the agent who took it over
            self.assertEqual(self.slacked[0][0], "reply_waiting")
            self.assertIn("Christopher Lewis is waiting for your reply", self.slacked[0][1])
            self.assertEqual(self.tick(t0 + timedelta(minutes=minute, seconds=70)), 0)   # 2-minute gaps
        self.assertEqual(self.tick(t0 + timedelta(minutes=11)), 1)
        self.assertEqual(sorted(uid for uid, _ in self.pushed), sorted([self.owner.id, self.admin.id]))
        self.assertEqual(self.slacked[0][0], "reply_unanswered")
        self.assertEqual(self.tick(t0 + timedelta(minutes=20)), 0)                  # nothing more after that

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_opening_the_chat_doesnt_stop_them_only_a_reply_does(self, _):
        self.take_over()
        t0 = timezone.now()
        self.lead_says("hello?", t0)
        self.tick(t0 + timedelta(minutes=5))
        self.client.force_login(self.agent)
        self.client.get(f"/inbox/{self.conv.id}/")                                   # seen, not answered
        self.assertEqual(self.tick(t0 + timedelta(minutes=7)), 1)
        send_message(self.conv, "Sorry, here now!", user=self.agent)                 # replied
        self.conv.refresh_from_db()
        self.assertIsNone(self.conv.awaiting_reply_since)
        self.assertEqual(self.tick(t0 + timedelta(minutes=11)), 0)

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_chats_gemma_is_handling_are_left_alone(self, _):
        t0 = timezone.now()
        self.lead_says("hi", t0)                                                     # nobody took it over
        self.assertIsNone(self.conv.awaiting_reply_since)
        self.assertEqual(self.tick(t0 + timedelta(minutes=30)), 0)

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_closed_chat_or_ai_resumed_stops_them(self, _):
        self.take_over()
        t0 = timezone.now()
        self.lead_says("hi", t0)
        Conversation.objects.filter(pk=self.conv.pk).update(ai_mode=Conversation.AIMode.DEFAULT)   # AI resumed
        self.assertEqual(self.tick(t0 + timedelta(minutes=5)), 0)
        self.conv.refresh_from_db()
        self.assertIsNone(self.conv.awaiting_reply_since)

    def test_a_text_just_before_closing_gets_the_full_schedule_after_opening(self):
        """4:58 PM text, office 9-5: nothing overnight; at 9 AM the morning list, then 5, 7, 9 min reminders and
        owner/admins at 11 from 9 AM (it used to fire everything at once at 9:00 and escalate at 9:06)."""
        from datetime import datetime, time
        from zoneinfo import ZoneInfo
        Organization.objects.filter(pk=self.org.pk).update(timezone="America/Los_Angeles", call_start=time(9),
                                                           call_end=time(17), call_days=[0, 1, 2, 3, 4])
        self.org.refresh_from_db()
        self.conv.organization = self.org
        self.take_over()
        la = ZoneInfo("America/Los_Angeles")
        tue = lambda h, m, s=0: datetime(2026, 12, 8, h, m, s, tzinfo=la)       # noqa: E731
        wed = lambda h, m, s=0: datetime(2026, 12, 9, h, m, s, tzinfo=la)       # noqa: E731
        self.lead_says("still interested, can someone call?", tue(16, 58))
        self.assertIsNotNone(self.conv.awaiting_reply_since)                     # in hours: the clock started
        self.assertEqual(self.tick(tue(17, 10)), 0)                              # closed: held
        self.assertEqual(self.tick(wed(3, 0)), 0)
        self.assertEqual(self.tick(wed(9, 0, 10)), 1)                            # opened: the morning list
        self.assertEqual([(uid, p["reminder"]["stage"]) for uid, p in self.pushed], [(self.agent.id, "overnight")])
        self.assertEqual(self.pushed[0][1]["reminder"]["title"], "🌅 1 lead waited for you overnight")
        self.assertEqual(self.tick(wed(9, 1)), 0)                                # ...once
        self.conv.refresh_from_db()                                              # and the clock restarts at 9:00
        self.assertEqual(self.conv.awaiting_reply_since, wed(9, 0))
        self.assertEqual(self.tick(wed(9, 4)), 0)
        for minute in (5, 7, 9):
            self.assertEqual(self.tick(wed(9, minute)), 1, minute)
            self.assertEqual([uid for uid, _ in self.pushed], [self.agent.id])
        self.assertEqual(self.tick(wed(9, 10)), 0)
        self.assertEqual(self.tick(wed(9, 11)), 1)
        self.assertEqual(self.slacked[0][0], "reply_unanswered")
        self.assertIn("waited 11 min", self.slacked[0][1])

    def test_one_failing_reminder_check_doesnt_stop_the_other(self):
        from io import StringIO

        from django.core.management import call_command
        with patch("scheduling.reminders.send_due_reminders", side_effect=RuntimeError("calendar down")), \
                patch("scheduling.management.commands.send_call_reminders.send_due_reminders",
                      side_effect=RuntimeError("calendar down")), \
                patch("scheduling.management.commands.send_call_reminders.send_due_reply_reminders",
                      return_value=2) as replies, self.assertLogs(level="ERROR"):
            out = StringIO()
            call_command("send_call_reminders", stdout=out)
        replies.assert_called_once()
        self.assertIn("Sent 2 reminder(s)", out.getvalue())

        from messaging.management.commands.run_ai_worker import Command
        cmd = Command(stdout=StringIO())
        with patch("scheduling.reminders.send_due_reminders", side_effect=RuntimeError("calendar down")), \
                patch("messaging.reply_watch.send_due_reply_reminders", return_value=1) as worker_replies, \
                self.assertLogs(level="ERROR"):
            cmd._send_reminders()
        worker_replies.assert_called_once()

    def test_after_hours_gemma_answers_and_the_chat_stays_the_agents(self):
        self.take_over()
        with patch("messaging.reply_watch.in_working_hours", return_value=False):
            msg = self.lead_says("are you there?", timezone.now())
            self.assertIsNotNone(self.conv.awaiting_reply_since)    # waits for opening (the agent follows up then)
            self.assertEqual(self.tick(timezone.now() + timedelta(hours=1)), 0)     # ...nothing after hours
            FakeAIClient.push_response({"reply": "We're closed now; Xander will follow up when we open!",
                                        "intent": "answer", "collected": {}, "needs_human": False,
                                        "handoff_reason": None, "checks": {}})
            process_ai_job(AIJob.objects.create(conversation=self.conv, trigger_message=msg, status="pending",
                                                run_after=timezone.now()))
        self.assertTrue(Message.objects.filter(conversation=self.conv, sender_type=Message.SenderType.AI).exists())
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.ai_mode, Conversation.AIMode.OFF)                 # still the agent's chat

    def test_during_hours_gemma_stays_quiet(self):
        self.take_over()
        with patch("messaging.reply_watch.in_working_hours", return_value=True):
            msg = self.lead_says("are you there?", timezone.now())
            process_ai_job(AIJob.objects.create(conversation=self.conv, trigger_message=msg, status="pending",
                                                run_after=timezone.now()))
        self.assertFalse(Message.objects.filter(conversation=self.conv, sender_type=Message.SenderType.AI).exists())

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_the_bell_shows_them_after_a_page_load(self, _):
        self.take_over()
        t0 = timezone.now()
        self.lead_says("hi", t0)
        self.tick(t0 + timedelta(minutes=5))
        items = reply_watch.waiting_items_for(self.agent, t0 + timedelta(minutes=6))
        self.assertEqual([i["stage"] for i in items], ["reply_waiting"])
        self.assertEqual(reply_watch.waiting_items_for(self.owner, t0 + timedelta(minutes=6)), [])

    def test_real_hours_even_for_a_local_test_number(self):
        """Test mode (TEST_NUMBERS) lifts time limits, but 6 AM must still be "after hours" here, or Gemma stays quiet."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from core.testmode import _test_lead
        Organization.objects.filter(pk=self.org.pk).update(timezone="America/Los_Angeles", call_days=[0, 1, 2, 3, 4])
        self.org.refresh_from_db()
        early = datetime(2026, 12, 2, 6, 0, tzinfo=ZoneInfo("America/Los_Angeles"))      # a Wednesday, 6 AM
        token = _test_lead.set(True)
        try:
            self.assertFalse(reply_watch.in_working_hours(self.org, early))
            self.assertTrue(reply_watch.in_working_hours(self.org, early.replace(hour=11)))
        finally:
            _test_lead.reset(token)

    def test_slack_alerts_on_by_default_and_for_saved_choices(self):
        from core.models import default_slack_events
        self.assertIn("reply_waiting", default_slack_events())
        Organization.objects.filter(pk=self.org.pk).update(slack_events=["hot_lead"])
        importlib.import_module("messaging.migrations.0014_reply_reminders").switch_on_new_slack_alerts(apps, None)
        self.org.refresh_from_db()
        self.assertEqual(self.org.slack_events, ["hot_lead", "reply_waiting", "reply_unanswered"])


class NoSecondCallAfterTheyWereReachedTests(TestCase):
    """The lead was called (stage Talked), then texted "perfect": Gemma's repeated "Wants a call" flag must not
    book another call (it booked one for 1:45 that then sent "Call coming up" / "Time to call")."""

    def setUp(self):
        from scheduling.models import CalendarEvent
        self.org = Organization.objects.create(name="Called Org", slug="called-org")
        phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550950", is_active=True)
        self.lead = Contact.objects.create(organization=self.org, phone="+19256993532", first_name="Ranjit")
        self.conv = Conversation.objects.create(organization=self.org, contact=self.lead, phone_number=phone)
        now = timezone.now()
        started = now - timedelta(minutes=10)                    # the "call me now" call, already made
        self.call = CalendarEvent.objects.create(organization=self.org, title="Call Ranjit", start_at=started,
                                                 end_at=started + timedelta(minutes=15), contact=self.lead,
                                                 conversation=self.conv, urgent=True,
                                                 answered_at=now - timedelta(minutes=2), call_stage="Talked",
                                                 status=CalendarEvent.Status.COMPLETED)   # Talked: call done
        self.flag = {"needs_human": True, "handoff_reason": "Wants a call - best time: now"}

    def wanted(self, text):
        from messaging.ai.pipeline import _call_time_wanted
        msg = Message.objects.create(conversation=self.conv, organization=self.org, direction="inbound", body=text,
                                     sender_type=Message.SenderType.CUSTOMER, status="received")
        return _call_time_wanted(self.conv, msg, self.flag)

    def test_thanks_after_the_call_books_nothing(self):
        for text in ("perfect", "thanks!", "ok great"):
            self.assertFalse(self.wanted(text), text)

    def test_asking_again_still_books(self):
        self.assertTrue(self.wanted("sorry I missed it, can you call me back?"))
        self.assertTrue(self.wanted("tomorrow at 3pm works"))

    def test_without_a_recent_call_it_works_as_before(self):
        self.call.answered_at = timezone.now() - timedelta(hours=20)
        self.call.save(update_fields=["answered_at"])
        self.assertTrue(self.wanted("perfect"))

    def test_thanking_for_the_call_isnt_a_new_request(self):
        for text in ("thanks for the call!", "great call, thank you", "you just called me", "nice talking to you",
                     "got your call, thanks"):
            self.assertFalse(self.wanted(text), text)
        for text in ("sorry I missed your call", "thanks! can you call me again tomorrow?", "please call me"):
            self.assertTrue(self.wanted(text), text)


class HandoffRemindersTests(ReminderBase):
    """Gemma handed the chat to a person and nobody has answered the lead: 5, 15, 30 min, then owner/admins at 60."""
    def setUp(self):
        super().setUp()
        self.t0 = timezone.now().replace(microsecond=0)
        User.objects.filter(organization=self.org).update(is_available_for_leads=False)
        self.hours = patch("messaging.reply_watch.in_working_hours", return_value=True)
        self.hours.start()
        self.addCleanup(lambda: self.hours.stop() if self.hours_on else None)
        self.hours_on = True

    def hand_off(self, assigned=None):
        Conversation.objects.filter(pk=self.conv.pk).update(status=Conversation.Status.NEEDS_HUMAN,
                                                            assigned_to=assigned, handoff_reason="Wants a quote")
        self.conv.refresh_from_db()
        reply_watch.on_handoff(self.conv, self.t0)
        self.conv.refresh_from_db()

    def at(self, minutes, seconds=0):
        return self.t0 + timedelta(minutes=minutes, seconds=seconds)

    def test_the_agent_at_5_15_and_30_then_owner_and_admins_at_60(self):
        self.hand_off(assigned=self.agent)
        self.assertEqual(self.conv.awaiting_kind, "handoff")
        self.assertEqual(self.tick(self.at(4)), 0)
        for minute in (5, 15, 30):
            self.assertEqual(self.tick(self.at(minute)), 1, minute)
            self.assertEqual([uid for uid, _ in self.pushed], [self.agent.id])
            self.assertEqual(self.pushed[0][1]["reminder"]["title"], "⚠️ Christopher Lewis is waiting for you")
            self.assertEqual(self.slacked[0][0], "reply_waiting")
            self.assertEqual(self.tick(self.at(minute, 30)), 0)
        self.assertEqual(self.tick(self.at(59)), 0)
        self.assertEqual(self.tick(self.at(60)), 1)
        self.assertEqual(sorted(uid for uid, _ in self.pushed), sorted([self.owner.id, self.admin.id]))
        self.assertIn("waited 60 min for a person · assigned to Xander", self.pushed[0][1]["reminder"]["title"])
        self.assertEqual(self.slacked[0][0], "reply_unanswered")
        self.assertEqual(self.tick(self.at(90)), 0)                              # once

    def test_nobody_has_it_everyone_available_is_reminded(self):
        # Manual Team Queue (or everyone was full): the chat waits unassigned for someone to pick it up
        User.objects.filter(pk__in=[self.agent.pk, self.admin.pk]).update(is_available_for_leads=True)
        self.hand_off(assigned=None)
        self.assertEqual(self.tick(self.at(5)), 1)
        self.assertEqual(sorted(uid for uid, _ in self.pushed), sorted([self.agent.id, self.admin.id]))
        self.assertEqual(self.pushed[0][1]["reminder"]["title"],
                         "⚠️ Christopher Lewis needs a person · nobody has picked it up")
        User.objects.filter(organization=self.org).update(is_available_for_leads=False)
        self.assertEqual(self.tick(self.at(15)), 1)                             # nobody Available: the whole team
        self.assertEqual(len(self.pushed), 3)
        Conversation.objects.filter(pk=self.conv.pk).update(assigned_to=self.agent)   # someone picks it up
        self.assertEqual(self.tick(self.at(30)), 1)
        self.assertEqual([uid for uid, _ in self.pushed], [self.agent.id])

    def test_a_new_text_from_the_lead_reminds_right_away(self):
        self.hand_off(assigned=self.agent)
        self.lead_says("hello??", self.at(2))
        Conversation.objects.filter(pk=self.conv.pk).update(last_inbound_at=self.at(2))
        self.assertEqual(self.tick(self.at(2, 5)), 1)
        self.assertEqual(self.pushed[0][1]["reminder"]["title"],
                         "💬 Christopher Lewis texted again and is still waiting for a person")
        self.assertEqual(self.pushed[0][1]["reminder"]["body"], "hello??")
        self.assertEqual(self.tick(self.at(2, 10)), 0)                          # once per new text
        self.assertEqual(self.tick(self.at(5)), 1)                              # the schedule carries on

    def test_a_reply_resolving_or_closing_stops_them(self):
        self.hand_off(assigned=self.agent)
        send_message(self.conv, "Hi Christopher, Xander here!", user=self.agent)
        self.conv.refresh_from_db()
        self.assertIsNone(self.conv.awaiting_reply_since)
        self.assertEqual(self.tick(self.at(5)), 0)
        for status in (Conversation.Status.OPEN, Conversation.Status.CLOSED):   # resolved / closed without a reply
            Conversation.objects.filter(pk=self.conv.pk).update(awaiting_reply_since=None)
            self.hand_off(assigned=self.agent)
            Conversation.objects.filter(pk=self.conv.pk).update(status=status)
            self.assertEqual(self.tick(self.at(5)), 0, status)
            self.conv.refresh_from_db()
            self.assertIsNone(self.conv.awaiting_reply_since, status)

    def test_gemma_handing_over_starts_it_but_not_for_a_call(self):
        Organization.objects.filter(pk=self.org.pk).update(lead_routing_strategy="disabled")   # Manual Team Queue
        for reason, started in (("Customer is upset and wants a manager", True),
                                ("Wants a call - best time: not given", False)):
            Conversation.objects.filter(pk=self.conv.pk).update(status="open", awaiting_reply_since=None,
                                                                awaiting_kind="reply")
            self.conv.refresh_from_db()
            msg = self.lead_says("how much for 2 cars?", timezone.now())
            FakeAIClient.push_response({"reply": "Let me get an agent for you.", "intent": "handoff", "collected": {},
                                        "needs_human": True, "handoff_reason": reason, "checks": {}})
            process_ai_job(AIJob.objects.create(conversation=self.conv, trigger_message=msg, status="pending",
                                                run_after=timezone.now()))
            self.conv.refresh_from_db()
            self.assertEqual(self.conv.status, "needs_human", reason)
            self.assertIsNone(self.conv.assigned_to)                             # manual queue: unassigned
            self.assertEqual((self.conv.awaiting_reply_since is not None, self.conv.awaiting_kind),
                             (started, "handoff" if started else "reply"), reason)

    def test_overnight_chats_come_as_one_list_per_person(self):
        from datetime import datetime, time
        from zoneinfo import ZoneInfo
        self.hours.stop()                                                        # the real office hours
        self.hours_on = False
        Organization.objects.filter(pk=self.org.pk).update(timezone="America/Los_Angeles", call_start=time(9),
                                                           call_end=time(17), call_days=[0, 1, 2, 3, 4])
        la = ZoneInfo("America/Los_Angeles")
        self.t0 = datetime(2026, 12, 8, 22, 0, tzinfo=la)                       # Tue 10 PM: closed
        self.hand_off(assigned=self.agent)
        other = Contact.objects.create(organization=self.org, phone="+14155550902", first_name="Maria")
        conv2 = Conversation.objects.create(organization=self.org, contact=other, phone_number=self.conv.phone_number,
                                            status=Conversation.Status.NEEDS_HUMAN, assigned_to=self.agent)
        reply_watch.on_handoff(conv2, self.t0 + timedelta(hours=2))
        self.assertEqual(self.tick(datetime(2026, 12, 9, 6, 0, tzinfo=la)), 0)   # still closed
        self.assertEqual(self.tick(datetime(2026, 12, 9, 9, 0, 20, tzinfo=la)), 1)
        item = self.pushed[0][1]["reminder"]
        self.assertEqual((self.pushed[0][0], item["stage"], item["title"]),
                         (self.agent.id, "overnight", "🌅 2 leads waited for you overnight"))
        self.assertEqual(item["body"], "Christopher Lewis, Maria")
        [(key, title, lines)] = self.slacked                                    # one Slack message, by agent
        self.assertEqual((key, title, lines), ("reply_waiting", "🌅 2 leads waited overnight for a person",
                                               ["Xander: Christopher Lewis, Maria"]))
        self.assertEqual(self.tick(datetime(2026, 12, 9, 9, 4, tzinfo=la)), 0)
        self.assertEqual(self.tick(datetime(2026, 12, 9, 9, 5, tzinfo=la)), 2)  # then each, counted from 9:00


class UnansweredRemindersTests(ReminderBase):
    """AI Assistant on Suggest (drafts only) or Off: a lead's text nobody answers gets the 5/15/30-minute reminders,
    and the first one (and the owner/admin alert) goes to each person's email too."""

    def setUp(self):
        super().setUp()
        AIAssistantConfig.objects.filter(organization=self.org).update(mode="suggest")
        self.conv.organization.refresh_from_db()
        self.conv = Conversation.objects.select_related("organization__ai_config").get(pk=self.conv.pk)

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_suggest_mode_text_reminds_everyone_available_then_owner_and_admins(self, _):
        from django.core import mail
        t0 = timezone.now() - timedelta(hours=2)
        self.lead_says("Hi, how much for full coverage?", t0)
        self.assertEqual(self.conv.awaiting_kind, reply_watch.UNANSWERED)
        mail.outbox.clear()
        self.tick(t0 + timedelta(minutes=4))
        self.assertEqual(self.pushed, [])
        self.tick(t0 + timedelta(minutes=5))
        told = {uid for uid, _ in self.pushed}
        self.assertIn(self.agent.id, told)                                   # nobody has it: everyone available
        self.assertEqual(self.pushed[0][1]["reminder"]["title"],
                         "💬 Christopher Lewis texted and is waiting for a reply · nobody has picked it up")
        self.assertEqual(self.slacked[0][1], "💬 Nobody has picked it up: Christopher Lewis is waiting for a reply "
                                             "(5 min)")
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), sorted(
            User.objects.filter(organization=self.org, is_available_for_leads=True).values_list("email", flat=True)))
        self.assertIn("They texted: “Hi, how much for full coverage?”", mail.outbox[0].body)
        self.assertIn(f"/inbox/{self.conv.id}/", mail.outbox[0].body)
        mail.outbox.clear()
        self.tick(t0 + timedelta(minutes=15))
        self.assertTrue(self.pushed)
        self.assertEqual(mail.outbox, [])                                    # repeats: no more emails
        self.tick(t0 + timedelta(minutes=30))
        self.tick(t0 + timedelta(minutes=60))
        self.assertEqual({uid for uid, _ in self.pushed}, {self.owner.id, self.admin.id})
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["a@watch.test", "o@watch.test"])
        self.assertIn("has waited 60 min with no reply", mail.outbox[0].subject)

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_off_mode_goes_to_whoever_texted_them_and_a_reply_stops_it(self, _):
        AIAssistantConfig.objects.filter(organization=self.org).update(mode="off")
        self.conv = Conversation.objects.select_related("organization__ai_config").get(pk=self.conv.pk)
        t0 = timezone.now() - timedelta(hours=1)
        first = send_message(self.conv, "Hi Christopher, Xander here.", user=self.agent)
        Message.objects.filter(pk=first.pk).update(created_at=t0 - timedelta(minutes=10))     # before their text
        self.lead_says("ok what do you need", t0)
        self.tick(t0 + timedelta(minutes=5))
        self.assertEqual({uid for uid, _ in self.pushed}, {self.agent.id})
        self.assertEqual(self.pushed[0][1]["reminder"]["title"], "💬 Christopher Lewis texted and is waiting for a reply")
        send_message(self.conv, "Just your date of birth please", user=self.agent)
        self.tick(t0 + timedelta(minutes=15))
        self.assertEqual(self.pushed, [])
        self.conv.refresh_from_db()
        self.assertIsNone(self.conv.awaiting_reply_since)

    def test_gemma_answering_needs_no_reminder(self):
        AIAssistantConfig.objects.filter(organization=self.org).update(mode="auto")
        self.conv = Conversation.objects.select_related("organization__ai_config").get(pk=self.conv.pk)
        self.lead_says("Hi", timezone.now())
        self.assertIsNone(self.conv.awaiting_reply_since)

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_no_email_for_someone_who_turned_it_off(self, _):
        from django.core import mail
        User.objects.filter(organization=self.org).update(email_waiting_leads=False)
        t0 = timezone.now() - timedelta(hours=1)
        self.lead_says("Hello?", t0)
        mail.outbox.clear()
        self.tick(t0 + timedelta(minutes=5))
        self.assertTrue(self.pushed)
        self.assertEqual(mail.outbox, [])

    def test_my_account_switch(self):
        self.client.force_login(self.agent)
        page = self.client.get("/accounts/settings/account/").content.decode()
        self.assertIn("Email me when a lead is waiting for my reply", page)
        self.client.post("/accounts/settings/account/", {"action": "update_profile", "email_waiting_leads_shown": "1"})
        self.agent.refresh_from_db()
        self.assertFalse(self.agent.email_waiting_leads)
        self.client.post("/accounts/settings/account/", {"action": "update_profile", "email_waiting_leads_shown": "1",
                                                         "email_waiting_leads": "on"})
        self.agent.refresh_from_db()
        self.assertTrue(self.agent.email_waiting_leads)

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
        self.assertEqual(self.pushed[0][1]["reminder"]["title"], "🌅 1 lead still waiting for you")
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

    def test_a_call_stops_them(self):
        from scheduling import calls
        self.hand_off(assigned=self.agent)
        event, _ = calls.book_call(contact=self.lead, user=self.agent, conversation=self.conv, start=self.at(1))
        self.assertEqual(calls.answer_call(event, self.agent), (True, ""))         # Call clicked
        self.conv.refresh_from_db()
        self.assertIsNone(self.conv.awaiting_reply_since)
        self.assertEqual(self.tick(self.at(60)), 0)                                # no "waited 60 min" to the bosses

    def test_a_new_text_gemma_is_still_answering_waits_for_it(self):
        self.hand_off(assigned=self.agent)
        msg = self.lead_says("5pm works", self.at(20))
        Conversation.objects.filter(pk=self.conv.pk).update(last_inbound_at=self.at(20))
        AIJob.objects.create(conversation=self.conv, trigger_message=msg, status="pending", run_after=self.at(20))
        self.assertEqual(self.tick(self.at(20, 10)), 0)                  # Gemma may book a call from it
        self.assertEqual(self.tick(self.at(21, 59)), 0)
        self.assertEqual(self.tick(self.at(22, 1)), 1)                   # a stuck job doesn't hold it back for long
        self.assertIn("texted again", self.pushed[0][1]["reminder"]["title"])
        reply_watch.on_call(self.conv)                                   # Gemma booked one: its alerts take over
        self.assertEqual(self.tick(self.at(60)), 0)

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
                         (self.agent.id, "overnight", "🌅 2 leads still waiting for you"))
        self.assertEqual(item["body"], "Christopher Lewis, Maria")
        [(key, title, lines)] = self.slacked                                    # one Slack message, by agent
        self.assertEqual((key, title, lines), ("reply_waiting", "🌅 2 leads still waiting for a person",
                                               ["Xander: Christopher Lewis, Maria"]))
        self.assertEqual(self.tick(datetime(2026, 12, 9, 9, 4, tzinfo=la)), 0)
        self.assertEqual(self.tick(datetime(2026, 12, 9, 9, 5, tzinfo=la)), 2)  # then each, counted from 9:00


    def office(self):
        """Real office hours: Mon-Fri 9-5 Pacific."""
        from datetime import time
        from zoneinfo import ZoneInfo
        self.hours.stop()
        self.hours_on = False
        Organization.objects.filter(pk=self.org.pk).update(timezone="America/Los_Angeles", call_start=time(9),
                                                           call_end=time(17), call_days=[0, 1, 2, 3, 4])
        return ZoneInfo("America/Los_Angeles")

    def full_round(self, la, day, hour=14, minute=51):
        """Handed over that day and nobody answers: 5, 15, 30 min, then owner/admins at 60."""
        from datetime import datetime
        self.t0 = datetime(2026, 12, day, hour, minute, tzinfo=la)
        self.hand_off(assigned=self.agent)
        for minute in (5, 15, 30, 60):
            self.assertEqual(self.tick(self.at(minute)), 1, minute)
        self.conv.refresh_from_db()
        self.assertIsNotNone(self.conv.reply_escalated_at)

    def test_a_chat_left_waiting_is_only_on_the_morning_list_after_its_round(self):
        # Live (Isaias): handed over Wed, nobody answered; every morning the list plus 5, 15, 30 and 60 min again
        from datetime import datetime
        la = self.office()
        self.full_round(la, 16)                                                  # Wed Dec 16, 2:51 PM
        for day in (17, 18, 21):                                                 # Thu, Fri, (weekend), Mon
            self.assertEqual(self.tick(datetime(2026, 12, day, 9, 0, 20, tzinfo=la)), 1, day)
            self.assertEqual([(uid, p["reminder"]["stage"]) for uid, p in self.pushed], [(self.agent.id, "overnight")])
            self.assertEqual([t for _, t, _ in self.slacked], ["🌅 1 lead still waiting for a person"])
            for hour, minute in ((9, 0), (9, 5), (9, 15), (9, 30), (10, 0), (16, 59)):
                self.assertEqual(self.tick(datetime(2026, 12, day, hour, minute, 40, tzinfo=la)), 0, (day, hour))
        self.assertEqual(self.tick(datetime(2026, 12, 19, 9, 0, 20, tzinfo=la)), 0)   # Saturday: closed

    def test_a_new_text_starts_a_new_round(self):
        from datetime import datetime
        la = self.office()
        self.full_round(la, 16)
        self.assertEqual(self.tick(datetime(2026, 12, 17, 9, 0, 20, tzinfo=la)), 1)   # Thu: the list only
        text_at = datetime(2026, 12, 17, 11, 0, tzinfo=la)
        self.lead_says("Are you there?", text_at)
        Conversation.objects.filter(pk=self.conv.pk).update(last_inbound_at=text_at)
        self.t0 = text_at
        self.assertEqual(self.tick(self.at(0, 10)), 0)
        self.assertEqual(self.tick(self.at(4)), 0)
        for minute in (5, 15, 30, 60):                                           # a new round from the text
            self.assertEqual(self.tick(self.at(minute)), 1, minute)
        self.assertEqual(self.slacked[0][0], "reply_unanswered")                 # owner/admins at 60
        self.assertEqual(self.tick(self.at(120)), 0)
        self.assertEqual(self.tick(datetime(2026, 12, 18, 9, 0, 20, tzinfo=la)), 1)   # Fri: the list only
        self.assertEqual(self.tick(datetime(2026, 12, 18, 9, 30, tzinfo=la)), 0)

    def test_a_text_overnight_after_its_round_gets_a_new_round_from_opening(self):
        from datetime import datetime
        la = self.office()
        self.full_round(la, 16)
        self.lead_says("hello?", datetime(2026, 12, 16, 21, 0, tzinfo=la))     # Wed 9 PM: closed
        self.assertEqual(self.tick(datetime(2026, 12, 16, 21, 0, 30, tzinfo=la)), 0)
        self.assertEqual(self.tick(datetime(2026, 12, 17, 9, 0, 20, tzinfo=la)), 1)   # the list
        for minute in (5, 15, 30, 60):                                           # and a new round from 9:00
            self.assertEqual(self.tick(datetime(2026, 12, 17, 9 + minute // 60, minute % 60, 1, tzinfo=la)), 1)
        self.assertEqual(self.tick(datetime(2026, 12, 18, 9, 0, 20, tzinfo=la)), 1)   # Fri: the list only
        self.assertEqual(self.tick(datetime(2026, 12, 18, 9, 5, 1, tzinfo=la)), 0)

    def test_a_lead_who_texts_after_closing_is_on_the_morning_list(self):
        # In Needs Agent, the agent had stopped the reminders (stage set); then the lead texts at 9 PM
        from datetime import datetime

        from contacts.stages import post_stage_note
        la = self.office()
        self.full_round(la, 16)
        post_stage_note(self.lead, "New Lead", "Quote Sent", self.agent)
        self.lead_says("Can you send the quote again?", datetime(2026, 12, 16, 21, 0, tzinfo=la))
        self.assertEqual(self.tick(datetime(2026, 12, 16, 21, 0, 30, tzinfo=la)), 0)    # nothing at night
        self.assertEqual(self.tick(datetime(2026, 12, 17, 8, 59, tzinfo=la)), 0)
        self.assertEqual(self.tick(datetime(2026, 12, 17, 9, 0, 20, tzinfo=la)), 1)     # the morning list
        self.assertEqual(self.pushed[0][1]["reminder"]["title"], "🌅 1 lead still waiting for you")
        self.assertEqual([(t, lines) for _, t, lines in self.slacked],
                         [("🌅 1 lead still waiting for a person", ["Xander: Christopher Lewis"])])
        for minute in (5, 15, 30, 60):                                                # then a round from 9:00
            self.assertEqual(self.tick(datetime(2026, 12, 17, 9 + minute // 60, minute % 60, 1, tzinfo=la)), 1)

    def test_a_round_cut_short_by_closing_time_finishes_next_morning(self):
        # handed over at 4:40 PM: 4:45 and 4:55 went out, the rest didn't before 5 PM
        from datetime import datetime
        la = self.office()
        self.t0 = datetime(2026, 12, 16, 16, 40, tzinfo=la)
        self.hand_off(assigned=self.agent)
        self.assertEqual(self.tick(self.at(5)), 1)
        self.assertEqual(self.tick(self.at(15)), 1)
        self.assertEqual(self.tick(self.at(30)), 0)                              # 5:10 PM: closed
        self.assertEqual(self.tick(datetime(2026, 12, 17, 9, 0, 20, tzinfo=la)), 1)   # the list
        for minute in (5, 15, 30, 60):                                           # a whole round from 9:00
            self.assertEqual(self.tick(datetime(2026, 12, 17, 9 + minute // 60, minute % 60, 1, tzinfo=la)), 1)
        self.assertEqual(self.tick(datetime(2026, 12, 18, 9, 0, 20, tzinfo=la)), 1)   # then the list only
        self.assertEqual(self.tick(datetime(2026, 12, 18, 9, 5, 1, tzinfo=la)), 0)

    def test_the_stage_or_a_call_ends_it_for_good(self):
        # Isaias again: the agent called (or set his stage): no list the next morning either
        from datetime import datetime

        from contacts.stages import post_stage_note
        la = self.office()
        self.full_round(la, 16)
        post_stage_note(self.lead, "New Lead", "No Answer", self.agent)
        self.assertEqual(self.tick(datetime(2026, 12, 17, 9, 0, 20, tzinfo=la)), 0)
        self.assertEqual(self.tick(datetime(2026, 12, 17, 10, 0, tzinfo=la)), 0)
        self.lead_says("Any news on my quote", datetime(2026, 12, 17, 11, 0, tzinfo=la))   # they text: a new clock
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.awaiting_kind, "handoff")
        self.t0 = datetime(2026, 12, 17, 11, 0, tzinfo=la)
        self.assertEqual(self.tick(self.at(5)), 1)

    # An "ok", "thanks", "👍" to a text of ours that asked nothing needs no answer: no reminder for it (live: Isaias's
    # "Ok" brought a "texted again" alert; an "ok thanks" after the agent's reply started a whole new round)

    def we_say(self, text, at, sender=Message.SenderType.AI, user=None):
        msg = Message.objects.create(conversation=self.conv, organization=self.org, direction="outbound", body=text,
                                     sender_type=sender, status="delivered", sent_by=user)
        Message.objects.filter(pk=msg.pk).update(created_at=at)

    def says(self, text, at):
        msg = self.lead_says(text, at)
        Conversation.objects.filter(pk=self.conv.pk).update(last_inbound_at=at)
        self.conv.refresh_from_db()
        return msg

    def test_the_words(self):
        self.we_say("Our agent will reach out shortly.", self.at(0))
        for text, thanks in (("ok", True), ("Ok thanks!", True), ("thank you so much", True), ("got it", True),
                             ("sounds good", True), ("👍", True), ("🙏🙏", True), ("Great, thank you!", True),
                             ("k", True), ("will do", True), ("Thanks for the info", True),
                             ("😡", False), ("do it", False), ("no", False), ("yes", False), ("sure", False),
                             ("ok?", False), ("call me at 3", False), ("ok but how much is it", False),
                             ("Can you call me", False)):
            msg = Message(conversation=self.conv, body=text, created_at=self.at(1))
            self.assertEqual(reply_watch.just_thanks(self.conv, msg), thanks, text)

    def test_an_ok_to_a_statement_doesnt_remind_again(self):
        self.hand_off(assigned=self.agent)
        self.we_say("Got it, an agent will reach out to you shortly.", self.at(0))
        self.says("Ok thanks", self.at(2))
        self.assertEqual(self.tick(self.at(2, 5)), 0)                    # no "texted again"
        self.assertEqual(self.tick(self.at(5)), 1)                       # the usual ones carry on
        self.assertNotIn("texted again", self.pushed[0][1]["reminder"]["title"])
        self.says("Actually, can you also quote my boat?", self.at(6))
        self.assertEqual(self.tick(self.at(6, 5)), 1)                    # a real text: right away
        self.assertIn("texted again", self.pushed[0][1]["reminder"]["title"])

    def test_an_ok_to_a_question_is_an_answer(self):
        self.hand_off(assigned=self.agent)
        self.we_say("Want our agent to call you now?", self.at(0))
        self.says("ok", self.at(2))
        self.assertEqual(self.tick(self.at(2, 5)), 1)
        self.assertIn("texted again", self.pushed[0][1]["reminder"]["title"])

    def test_thanks_after_the_agent_replied_starts_nothing(self):
        self.hand_off(assigned=self.agent)
        send_message(self.conv, "Hi Christopher, I'll email your quote tonight.", user=self.agent)
        Message.objects.filter(conversation=self.conv, sender_type="human").update(created_at=self.at(3))
        self.conv.refresh_from_db()
        self.assertIsNone(self.conv.awaiting_reply_since)
        self.says("Thank you!", self.at(4))
        self.assertIsNone(self.conv.awaiting_reply_since)
        self.assertEqual(self.tick(self.at(60)), 0)
        self.says("Does it include rental car cover", self.at(70))       # a question (no "?" even): a new clock
        self.assertIsNotNone(self.conv.awaiting_reply_since)

    def test_taken_over_thumbs_up_starts_nothing(self):
        self.take_over()
        Message.objects.filter(conversation=self.conv, sender_type="human").update(created_at=self.at(0))
        self.says("👍", self.at(1))
        self.assertIsNone(self.conv.awaiting_reply_since)
        self.says("When will I get it", self.at(2))
        self.assertEqual(self.conv.awaiting_kind, "reply")

    def test_an_ok_thanks_overnight_doesnt_start_a_new_round(self):
        from datetime import datetime
        la = self.office()
        self.full_round(la, 16)
        self.we_say("An agent will text you back soon.", datetime(2026, 12, 16, 14, 51, tzinfo=la))
        self.says("ok thank you", datetime(2026, 12, 16, 21, 0, tzinfo=la))
        self.assertEqual(self.tick(datetime(2026, 12, 17, 9, 0, 20, tzinfo=la)), 1)   # the list
        self.assertEqual(self.tick(datetime(2026, 12, 17, 9, 5, 1, tzinfo=la)), 0)    # no new round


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


class AWeekOfRemindersTests(ReminderBase):
    """A whole week (Wed Dec 16 to Mon Dec 21, office Mon-Fri 9-5 Pacific), the worker ticking every minute in office
    hours and every 30 minutes outside them, seven leads in the situations seen live. Every Slack message is checked:
    nothing goes out that nobody needs."""

    def setUp(self):
        from datetime import time
        from zoneinfo import ZoneInfo
        super().setUp()
        User.objects.filter(organization=self.org).update(is_available_for_leads=False)
        Organization.objects.filter(pk=self.org.pk).update(timezone="America/Los_Angeles", call_start=time(9),
                                                           call_end=time(17), call_days=[0, 1, 2, 3, 4])
        self.org.refresh_from_db()
        self.la = ZoneInfo("America/Los_Angeles")
        self.chats = {}

    def t(self, day, hour, minute=0):
        from datetime import datetime
        return datetime(2026, 12, day, hour, minute, tzinfo=self.la)

    def chat(self, name):
        if name not in self.chats:
            n = len(self.chats) + 10
            lead = Contact.objects.create(organization=self.org, phone=f"+141555509{n}", first_name=name,
                                          last_name="Lead", sms_status=Contact.SMSStatus.OPTED_IN,
                                          custom_fields={"stage": "Quote Sent"})
            self.chats[name] = Conversation.objects.create(organization=self.org, contact=lead,
                                                           phone_number=self.conv.phone_number, assigned_to=self.agent)
        conv = self.chats[name]
        conv.refresh_from_db()
        return conv

    # what happens in a chat
    def hand_off(self, name, at):
        conv = self.chat(name)
        Conversation.objects.filter(pk=conv.pk).update(status=Conversation.Status.NEEDS_HUMAN)
        conv.refresh_from_db()
        reply_watch.on_handoff(conv, at)

    def text(self, name, body, at, sender=Message.SenderType.AI, user=None):
        conv = self.chat(name)
        msg = Message.objects.create(conversation=conv, organization=self.org, direction="outbound", body=body,
                                     sender_type=sender, status="delivered", sent_by=user)
        Message.objects.filter(pk=msg.pk).update(created_at=at)

    def agent_texts(self, name, body, at):
        conv = self.chat(name)
        send_message(conv, body, user=self.agent)                     # the real path: it stops the reminders
        Message.objects.filter(conversation=conv, sender_type="human", body=body).update(created_at=at)

    def lead_texts(self, name, body, at):
        conv = self.chat(name)
        msg = Message.objects.create(conversation=conv, organization=self.org, direction="inbound", body=body,
                                     sender_type=Message.SenderType.CUSTOMER, status="received")
        Message.objects.filter(pk=msg.pk).update(created_at=at)
        Conversation.objects.filter(pk=conv.pk).update(last_inbound_at=at)
        msg.refresh_from_db()
        conv.refresh_from_db()
        reply_watch.on_lead_reply(conv, msg)

    def calls(self, name, at):
        from scheduling import calls
        conv = self.chat(name)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv, start=at)
        self.assertEqual(calls.answer_call(event, self.agent, now=at), (True, ""))

    def keeps_stage(self, name, at):
        from contacts.stages import keep_stage
        keep_stage(self.chat(name).contact, self.agent)

    def closes(self, name, at):
        Conversation.objects.filter(pk=self.chat(name).pk).update(status=Conversation.Status.CLOSED)

    def take_over(self, name, body, at):
        self.agent_texts(name, body, at)
        Conversation.objects.filter(pk=self.chat(name).pk).update(ai_mode=Conversation.AIMode.OFF)

    def run_week(self, events):
        """Ticks Wed 2 PM to Mon noon; returns [(when "Thu 09:05", title, lines)] of every Slack message."""
        from datetime import timedelta
        events = sorted(events, key=lambda e: e[0])
        sent, now, end = [], self.t(16, 14), self.t(21, 12)
        while now <= end:
            while events and events[0][0] <= now:
                at, action, args = events.pop(0)
                action(*args, at)
            self.slacked.clear()
            reply_watch.send_due_reply_reminders(now + timedelta(seconds=1))
            sent += [(now.strftime("%a %H:%M"), title, lines) for _, title, lines in self.slacked]
            office = now.weekday() < 5 and 9 <= now.hour < 17
            now += timedelta(minutes=1 if office else 30)
        return sent

    def test_a_week(self):
        t = self.t
        sent = self.run_week([
            # Isaias: handed over, says "Ok" to a statement, the agent calls: 3 reminders, then nothing ever
            (t(16, 14, 51), self.hand_off, ("Isaias",)),
            (t(16, 14, 51), self.text, ("Isaias", "Got it, an agent will reach out to you shortly.")),
            (t(16, 15, 44), self.lead_texts, ("Isaias", "Ok")),
            (t(16, 15, 46), self.calls, ("Isaias",)),
            # Jared: "Quotes please" at night, nobody ever answers: a round on Thursday, then the morning list only
            (t(16, 22), self.lead_texts, ("Jared", "Quotes please")),
            (t(16, 22), self.hand_off, ("Jared",)),
            # Maria: "Keep as" stops it; her new question starts a new round
            (t(17, 10), self.hand_off, ("Maria",)),
            (t(17, 10, 20), self.keeps_stage, ("Maria",)),
            (t(17, 14), self.lead_texts, ("Maria", "Can you also quote my boat")),
            (t(17, 15, 10), self.agent_texts, ("Maria", "Sure, sending it over today.")),
            (t(17, 15, 11), self.lead_texts, ("Maria", "Thank you!")),
            # Tom: taken over; "thanks!" needs nothing, a question does, the agent answers
            (t(17, 11), self.take_over, ("Tom", "Hi Tom, I'll send your quote in a bit.")),
            (t(17, 11, 2), self.lead_texts, ("Tom", "thanks!")),
            (t(17, 11, 30), self.lead_texts, ("Tom", "Does it include a rental car")),
            (t(17, 11, 38), self.agent_texts, ("Tom", "Yes it does.")),
            (t(17, 11, 39), self.lead_texts, ("Tom", "👍")),
            # Ana: handed over, the chat closed 10 minutes later
            (t(17, 13), self.hand_off, ("Ana",)),
            (t(17, 13, 10), self.closes, ("Ana",)),
            # Ben: handed over at 4:40 PM: the rest of his round on Friday morning, then the list only
            (t(17, 16, 40), self.hand_off, ("Ben",)),
            # Leo: a 👍 while waiting, nobody answers; an "ok thanks" at night brings no new round
            (t(17, 9, 30), self.hand_off, ("Leo",)),
            (t(17, 9, 30), self.text, ("Leo", "An agent will text you back soon.")),
            (t(17, 9, 33), self.lead_texts, ("Leo", "👍")),
            (t(17, 20), self.lead_texts, ("Leo", "ok thank you")),
        ])
        def of(name):
            return [when for when, title, _ in sent if f"{name} Lead" in title]
        def lists():
            return [(when, sorted(n for line in lines for n in line.split(": ", 1)[1].split(", ")))
                    for when, title, lines in sent if title.startswith("🌅")]

        self.assertEqual(of("Isaias"), ["Wed 14:56", "Wed 15:06", "Wed 15:21"])
        self.assertEqual(of("Jared"), ["Thu 09:05", "Thu 09:15", "Thu 09:30", "Thu 10:00"])
        self.assertEqual(of("Maria"), ["Thu 10:05", "Thu 10:15", "Thu 14:05", "Thu 14:15", "Thu 14:30", "Thu 15:00"])
        self.assertEqual(of("Tom"), ["Thu 11:35", "Thu 11:37"])
        self.assertEqual(of("Ana"), ["Thu 13:05"])
        self.assertEqual(of("Ben"), ["Thu 16:45", "Thu 16:55", "Fri 09:05", "Fri 09:15", "Fri 09:30", "Fri 10:00"])
        self.assertEqual(of("Leo"), ["Thu 09:35", "Thu 09:45", "Thu 10:00", "Thu 10:30"])
        self.assertEqual(lists(), [
            ("Thu 09:00", ["Jared Lead"]),
            ("Fri 09:00", ["Ben Lead", "Jared Lead", "Leo Lead"]),
            ("Mon 09:00", ["Ben Lead", "Jared Lead", "Leo Lead"]),
        ])
        self.assertEqual(len(sent), sum(len(of(n)) for n in self.chats) + len(lists()))   # nothing else at all
        self.assertFalse([w for w, _, _ in sent if w.startswith(("Sat", "Sun")) or not ("09:00" <= w[4:] < "17:00")])

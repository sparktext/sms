"""Calls asked for "in 20 min" / "after 2 hrs" (read by code, booked without a "just to confirm"), "contact me" counting
as a call request, and booked calls nobody marked as called: owners/admins are told 10 minutes after the time."""
from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from messaging.ai.fake_client import FakeAIClient
from messaging.ai.pipeline import _asks_for_call, _relative_delay, _relative_moment, process_ai_job
from messaging.models import AIJob, Conversation, Message
from scheduling import calls
from scheduling.models import CalendarEvent
from scheduling.reminders import send_due_reminders
from scheduling.tests_agent_help import CALL_NOW_OR_LATER, AgentHelpTestCase
from scheduling.tests_calls import LA

_real_now = timezone.now
WEDNESDAY = datetime(2027, 1, 6, 10, 0, tzinfo=LA)          # a work day, mid-morning in California


class Clock:
    """A ticking "now" that starts at `at` (so messages still get increasing times)."""

    def __init__(self, at):
        self.offset = at - _real_now()

    def __call__(self):
        return _real_now() + self.offset


class ClockTestCase(AgentHelpTestCase):
    start = WEDNESDAY

    def setUp(self):
        super().setUp()
        self.set_clock(self.start)

    def set_clock(self, at):
        patcher = patch("django.utils.timezone.now", side_effect=Clock(at))
        patcher.start()
        self.addCleanup(patcher.stop)

    def gemma_read_the_time(self):
        return any("wants_call" in ((c["schema"] or {}).get("properties") or {}) for c in FakeAIClient.calls)


class ReadingRelativeTimesTests(AgentHelpTestCase):
    def test_what_counts(self):
        for text, expected in (("call me in 20 min", timedelta(minutes=20)), ("contact me after 2 hrs", timedelta(hours=2)),
                               ("in half an hour", timedelta(minutes=30)), ("in an hour and a half", timedelta(hours=1.5)),
                               ("in 1.5 hours", timedelta(hours=1.5)), ("45 minutes from now", timedelta(minutes=45)),
                               ("in a couple of hours", timedelta(hours=2)), ("in twenty minutes", timedelta(minutes=20)),
                               ("within the hour? no, in an hour", timedelta(hours=1)), ("in 20min", timedelta(minutes=20))):
            self.assertEqual(_relative_delay(text), expected, text)
        for text in ("call me at 2", "in 2 days", "call me in 20", "i've waited 2 hours", "after 2pm", "in 500 hours"):
            self.assertIsNone(_relative_delay(text), text)

    def test_the_time_lands_on_a_five_minute_mark(self):
        base = datetime(2027, 1, 6, 10, 0, 30, tzinfo=LA)
        self.assertEqual(_relative_moment(base, timedelta(minutes=20)), datetime(2027, 1, 6, 10, 20, tzinfo=LA))
        self.assertEqual(_relative_moment(base + timedelta(minutes=3), timedelta(minutes=20)),
                         datetime(2027, 1, 6, 10, 25, tzinfo=LA))
        self.assertEqual(_relative_moment(base, timedelta(minutes=1)), datetime(2027, 1, 6, 10, 5, tzinfo=LA))

    def test_contact_me_counts_as_a_call_request(self):
        for text in ("contact me in 20 min", "can someone contact me?", "reach me at 3", "please reach out to me",
                     "get back to me tomorrow", "can you get in touch"):
            self.assertTrue(_asks_for_call(text), text)
        for text in ("contact me by text", "just email me", "text me later", "how do i contact you?"):
            self.assertFalse(_asks_for_call(text), text)


class BookingRelativeTimesTests(ClockTestCase):
    def assert_booked(self, conv, at):
        event = CalendarEvent.objects.get(conversation=conv)
        self.assertEqual((event.start_at, event.urgent), (at, False))
        conv.refresh_from_db()
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)

    def test_call_me_in_20_min_is_booked_straight_away(self):
        conv = self.conv("CA")
        reply = self.lead_says(conv, "call me in 20 min", reply="Sure!", needs_human=True,
                               reason="Wants a call - best time: in 20 min")
        self.assert_booked(conv, WEDNESDAY + timedelta(minutes=20))
        self.assertIn("10:20 AM today", reply)                           # no "just to confirm"
        self.assertNotIn("?", reply)
        self.assertFalse(self.gemma_read_the_time())                     # code read it, not Gemma

    def test_contact_me_after_2_hrs_is_booked_too(self):
        conv = self.conv("CA")
        reply = self.lead_says(conv, "contact me after 2 hrs", reply="Sure! An agent will reach out in 2 hours.",
                               needs_human=True, reason="Customer requested contact in 2 hours")
        self.assert_booked(conv, WEDNESDAY + timedelta(hours=2))
        self.assertIn("12 PM today", reply)

    def test_in_an_hour_answering_our_call_question(self):
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW_OR_LATER)
        self.lead_says(conv, "in an hour")
        self.assert_booked(conv, WEDNESDAY + timedelta(hours=1))

    def test_by_text_is_not_a_call(self):
        conv = self.conv("CA")
        self.lead_says(conv, "can you contact me by text in 20 min", reply="Sure!")
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())

    def test_a_ringing_call_me_now_that_becomes_in_20_min_stops_ringing(self):
        conv = self.conv("CA")
        with patch("scheduling.calls.can_call_now", return_value=(True, "")):
            self.ours(conv, CALL_NOW_OR_LATER)
            self.lead_says(conv, "now")
        self.assertTrue(CalendarEvent.objects.get(conversation=conv).urgent)
        self.lead_says(conv, "actually can you call me in 20 min instead")
        event = CalendarEvent.objects.get(conversation=conv)
        self.assertFalse(event.urgent)                                   # a normal booked call: no ringing, no banner
        self.assertEqual(event.start_at, _relative_moment(timezone.now(), timedelta(minutes=20)))


class RelativeTimesAtNightTests(ClockTestCase):
    start = datetime(2027, 1, 6, 0, 35, tzinfo=LA)

    def test_in_2_hours_at_night_suggests_the_morning_not_the_afternoon(self):
        conv = self.conv("CA")
        reply = self.lead_says(conv, "call me in 2 hours", reply="Sure!", needs_human=True,
                               reason="Wants a call - best time: in 2 hours")
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertIn("?", reply)
        self.assertNotIn("2:35 PM", reply)                               # what it used to suggest
        proposal = datetime.fromisoformat(self.last_output(conv)["call_proposal"]).astimezone(LA)
        self.assertEqual(proposal.date(), self.start.date())
        self.assertLess(proposal.hour, 12)                               # the morning opening


class TestNumbersTests(ClockTestCase):
    """TEST_NUMBERS (local only): texts from your own phone get no time limits; nobody else's do."""
    start = datetime(2027, 1, 6, 0, 35, tzinfo=LA)            # night in California

    def test_only_the_test_number_skips_the_time_limits(self):
        mine, theirs = self.conv("CA"), self.conv("CA")
        with override_settings(TEST_NUMBERS=["+1 (650) 555-" + mine.contact.phone[-4:]]):   # any formatting
            self.ours(mine, CALL_NOW_OR_LATER)
            self.lead_says(mine, "in 20 minutes")
            self.ours(theirs, CALL_NOW_OR_LATER)
            reply = self.lead_says(theirs, "in 20 minutes")
            ringing = self.conv("CA")
            with override_settings(TEST_NUMBERS=[ringing.contact.phone]):
                self.ours(ringing, CALL_NOW_OR_LATER)
                self.lead_says(ringing, "now", webhook=True)
        self.assertEqual(CalendarEvent.objects.get(conversation=mine).start_at, self.start + timedelta(minutes=20))
        self.assertFalse(CalendarEvent.objects.filter(conversation=theirs).exists())     # real rules: 1 AM
        self.assertIn("?", reply)
        self.assertTrue(CalendarEvent.objects.get(conversation=ringing).urgent)          # "now" rings at night
        from core.testmode import time_limits_off
        self.assertFalse(time_limits_off())                                              # nothing left switched on


class MissedCallTests(ClockTestCase):
    def booked(self, minutes_ago, **extra):
        conv = self.conv("CA", assigned=self.agent)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                                   start=timezone.now() - timedelta(minutes=minutes_ago))
        if extra:
            CalendarEvent.objects.filter(pk=event.pk).update(**extra)
            event.refresh_from_db()
        return conv, event

    def missed_alerts(self):
        return [(uid, p["reminder"]) for uid, p in self.sent
                if p.get("event") == "call_reminder" and p["reminder"]["stage"] == "missed"]

    def test_owners_and_admins_hear_10_minutes_after_the_time(self):
        conv, event = self.booked(minutes_ago=5)
        self.assertEqual(calls.escalate_missed_calls(), 0)               # not yet
        conv, event = self.booked(minutes_ago=11)
        send_due_reminders()                                             # the worker's loop runs it
        [(uid, alert)] = self.missed_alerts()
        self.assertEqual(uid, self.owner.id)
        self.assertIn("nobody has marked it as called", alert["body"])
        self.assertEqual(alert["event_id"], event.id)
        self.assertTrue(Message.objects.filter(conversation=conv, sender_type=Message.SenderType.SYSTEM,
                                               body__contains="as called 10 minutes after its time").exists())
        self.assertEqual(calls.escalate_missed_calls(), 0)               # once per call

    def test_a_call_marked_called_completed_or_old_is_left_alone(self):
        self.booked(minutes_ago=15, answered_at=timezone.now())
        self.booked(minutes_ago=15, status=CalendarEvent.Status.COMPLETED)
        self.booked(minutes_ago=15, status=CalendarEvent.Status.MISSED)
        self.booked(minutes_ago=120)                                     # long past: not dug up later
        self.booked(minutes_ago=15, urgent=True)                         # "call me now" has its own alert
        self.assertEqual(calls.escalate_missed_calls(), 0)

    def test_mark_called_button(self):
        conv, event = self.booked(minutes_ago=2)
        url = f"/calendar/calls/{event.id}/called/"
        self.client.force_login(self.agent2)
        self.assertEqual(self.client.post(url).status_code, 409)         # someone else's call
        self.client.force_login(self.agent)
        r = self.client.post(url)
        self.assertEqual((r.status_code, r.json()["phone"]), (200, conv.contact.phone))
        self.assertEqual(self.client.post(url).status_code, 200)         # a second click is fine
        event.refresh_from_db()
        self.assertIsNotNone(event.answered_at)
        self.assertEqual(Message.objects.filter(conversation=conv, body__contains="is calling the lead").count(), 1)
        self.set_clock(timezone.now() + timedelta(minutes=10))
        self.assertEqual(calls.escalate_missed_calls(), 0)

    def test_an_owner_can_take_it_over_after_the_alert(self):
        conv, event = self.booked(minutes_ago=11)
        calls.escalate_missed_calls()
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(f"/calendar/calls/{event.id}/called/").status_code, 200)
        event.refresh_from_db()
        self.assertEqual(event.user, self.owner)

    def test_another_workspace_cant_mark_it(self):
        from core.models import Organization, User
        other = Organization.objects.create(name="Other", slug="other-calls")
        outsider = User.objects.create_user(email="x@other.test", password="pw-123456789", organization=other,
                                            role=User.Role.OWNER)
        _, event = self.booked(minutes_ago=2)
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(f"/calendar/calls/{event.id}/called/").status_code, 404)

    def test_moving_a_call_starts_its_called_mark_over(self):
        conv, event = self.booked(minutes_ago=11, answered_at=timezone.now(), escalated_at=timezone.now())
        calls.book_call(contact=conv.contact, user=self.agent, conversation=conv, event=event,
                        start=timezone.now() + timedelta(hours=1))
        event.refresh_from_db()
        self.assertEqual((event.answered_at, event.escalated_at), (None, None))

    def test_the_chat_banner_has_the_button(self):
        conv, event = self.booked(minutes_ago=-30)                       # in 30 minutes
        self.client.force_login(self.agent)
        page = self.client.get(f"/inbox/{conv.id}/").content.decode()
        self.assertIn(f'data-upcoming-call-event="{event.id}"', page)
        self.assertIn("✓ Mark called", page)
        CalendarEvent.objects.filter(pk=event.pk).update(answered_at=timezone.now())
        self.assertIn("✓ Called</button>", self.client.get(f"/inbox/{conv.id}/").content.decode())


class TimesWithoutAColonTests(TestCase):
    def test_415_pm_is_4_15_pm(self):
        # Live: "call me back after 415 pm" -> Gemma read 16:15, code saw no "pm", made it 4:15 AM, booked 12:45 PM
        from messaging.ai.pipeline import _settle_what_they_said, _with_colons
        for said, read, time in (("Yes can you call me back after 415 pm pacific standard", "16:15", "16:15"),
                                 ("1030am works", "10:30", "10:30"), ("how about 1230 p.m.", "12:30", "12:30"),
                                 ("at 4 pm", "16:00", "16:00")):
            when = {"time": read, "date": "", "part_of_day": "", "asap": False}
            _settle_what_they_said(when, said, None, "America/Los_Angeles")
            self.assertEqual((when["time"], when["am_pm_said"]), (time, True), said)
        self.assertEqual(_with_colons("my zip is 94030 and I have 2015 pm"), "my zip is 94030 and I have 2015 pm")
        # ...and the reader's own time in any shape (live it sent "415")
        for read in ("415", "4:15", "4.15", "16:15", "4:15 PM", "4:15pm"):
            when = {"time": read, "date": "", "part_of_day": "", "asap": False}
            _settle_what_they_said(when, "call me back after 415 pm", None, "America/Los_Angeles")
            self.assertEqual(when["time"], "16:15", read)


class YesToACallTests(ClockTestCase):
    """A plain "yes" to a call, no time named: an agent who can call right now is rung (like "call me now"), in
    whatever words we asked. A "yes" to anything else isn't. Nobody can call now: the next open slot, 5-20 minutes
    away, counted from when they texted (live: Isaias's "Yes" at 3:04:49 was booked for 3:30)."""
    SHORTLY = "Awesome! An agent will be calling you shortly."

    def yes(self, conv, ours, text="Yes"):
        if ours:
            self.ours(conv, ours)
        reply = self.lead_says(conv, text, reply=self.SHORTLY, needs_human=True,
                               reason="Wants a call - best time: not given",
                               read={"asap": True, "day_said": False, "am_pm_said": False})
        return reply, CalendarEvent.objects.filter(conversation=conv).order_by("-id").first()

    def missed_call(self, conv, minutes_ago):
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                                   start=timezone.now() - timedelta(minutes=minutes_ago + 5))
        CalendarEvent.objects.filter(pk=event.pk).update(answered_at=timezone.now() - timedelta(minutes=minutes_ago),
                                                         call_stage="No Answer",
                                                         end_at=timezone.now() - timedelta(minutes=minutes_ago))

    @patch("scheduling.calls.can_call_now", return_value=(True, ""))
    def test_a_yes_to_a_call_in_any_words_rings_now(self, _):
        for ours in ("Want a licensed agent to call you with options? What time works?",
                     "When's a good time for our agent to reach you?",
                     "Can our agent give you a quick ring?",
                     "Would you like to talk to someone about your quote?",
                     "Is now a good time to speak with one of us?",
                     "Let me know when you're ready for that call with our agent."):
            for text in ("Yes", "ok", "sure"):
                conv = self.conv("CA")
                reply, event = self.yes(conv, ours, text)
                self.assertTrue(event is not None and event.urgent, (ours, text))
                self.assertLess(abs(event.start_at - timezone.now()), timedelta(minutes=2), (ours, text))
                self.assertRegex(reply, "few minutes|shortly|right away", (ours, text))

    @patch("scheduling.calls.can_call_now", return_value=(True, ""))
    def test_a_yes_right_after_a_missed_call_rings_now(self, _):
        conv = self.conv("CA")
        self.missed_call(conv, minutes_ago=13)                  # Isaias: No Answer at 2:51, "Yes" at 3:04
        reply, event = self.yes(conv, "Your Nissan Kicks is a great choice!")
        self.assertTrue(event.urgent)
        conv = self.conv("CA")                                  # a missed call hours ago doesn't count
        self.missed_call(conv, minutes_ago=90)
        reply, event = self.yes(conv, "Your Nissan Kicks is a great choice!")
        self.assertFalse(event.urgent)

    @patch("scheduling.calls.can_call_now", return_value=(True, ""))
    def test_a_yes_to_anything_else_never_rings(self, _):
        for ours, text in (("Is your car the 2022 Nissan Kicks?", "Yes"),
                           ("We're at 475 El Camino Real, Millbrae.", "ok"),
                           ("Have you talked to your current insurer about it?", "yes"),
                           ("Do you have any other questions?", "ok")):
            conv = self.conv("CA")
            reply, event = self.yes(conv, ours, text)
            self.assertFalse(event is not None and event.urgent, (ours, text))

    @patch("scheduling.calls.can_call_now", return_value=(False, "nobody is available right now"))
    def test_nobody_can_call_now_the_next_slot_counts_from_their_text(self, _):
        conv = self.conv("CA")
        self.ours(conv, "Your Nissan Kicks is a great choice!")               # Gemma reads a call "asap" from it
        msg = Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.INBOUND,
                                     sender_type=Message.SenderType.CUSTOMER, body="Yes",
                                     status=Message.Status.RECEIVED)
        Message.objects.filter(pk=msg.pk).update(created_at=WEDNESDAY + timedelta(minutes=9, seconds=50))
        msg.refresh_from_db()
        self.set_clock(WEDNESDAY + timedelta(minutes=10, seconds=12))          # Gemma took 22 seconds
        FakeAIClient.push_response({"reply": self.SHORTLY, "intent": "handoff", "collected": {}, "needs_human": True,
                                    "handoff_reason": "Wants a call - best time: not given"})
        FakeAIClient.push_response({"wants_call": True, "date": "", "time": "", "part_of_day": "", "asap": True,
                                    "their_words": "", "day_said": False, "am_pm_said": False})
        process_ai_job(AIJob.objects.create(conversation=conv, trigger_message=msg, status=AIJob.Status.PENDING,
                                            run_after=timezone.now()))
        event = CalendarEvent.objects.get(conversation=conv)
        self.assertFalse(event.urgent)
        self.assertEqual(event.start_at, WEDNESDAY + timedelta(minutes=15))     # not 10:30

    @patch("scheduling.calls.can_call_now", return_value=(True, ""))
    def test_a_clock_time_that_cant_be_read_is_never_booked_as_soon_as_possible(self, _):
        conv = self.conv("CA")
        self.lead_says(conv, "call me back after 415 pm", reply="Perfect, an agent will call you after 4:15 PM!",
                       needs_human=True, reason="Wants a call - best time: after 4:15 PM",
                       read={"time": "after four", "asap": False, "day_said": False, "am_pm_said": False})
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertTrue(Message.objects.filter(conversation=conv, body__contains="couldn't be pinned").exists())

    def test_the_next_slot_is_5_to_20_minutes_away(self):
        for after, slot in (((4, 49), 15), ((5, 12), 15), ((10, 0), 15), ((10, 1), 30), ((0, 0), 5 + 10)):
            now = WEDNESDAY + timedelta(minutes=after[0], seconds=after[1])
            self.assertEqual(calls._next_call_slot(now, "America/Los_Angeles", self.org),
                             WEDNESDAY + timedelta(minutes=slot), after)


class RunTogetherRelativeTimesTests(TestCase):
    """"can you schedule it for afteran hour" (typed together) is read as an hour from now, like "after an hour"."""

    def test_run_together(self):
        from messaging.ai.pipeline import _relative_delay
        for text in ("can you schedule it for afteran hour", "inan hour", "afteran hour pls"):
            self.assertEqual(_relative_delay(text), timedelta(hours=1), text)
        self.assertIsNone(_relative_delay("whatever works"))


class AgentCallRemindersTests(ClockTestCase):
    """The agent's own nudge 5 minutes after a call's time, and the next try after No Answer / Voicemail."""
    def booked(self, minutes_ago, **extra):
        conv = self.conv("CA", assigned=self.agent)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                                   start=timezone.now() - timedelta(minutes=minutes_ago))
        if extra:
            CalendarEvent.objects.filter(pk=event.pk).update(**extra)
            event.refresh_from_db()
        return conv, event

    def alerts(self, stage):
        return [(uid, p["reminder"]) for uid, p in self.sent
                if p.get("event") == "call_reminder" and p["reminder"]["stage"] == stage]

    def test_did_you_make_this_call_goes_to_the_agent_5_minutes_after(self):
        self.booked(minutes_ago=4)
        self.assertEqual(calls.remind_unmarked_calls(), 0)              # not yet
        conv, event = self.booked(minutes_ago=6)
        from core import slack
        with patch.object(slack, "notify") as slacked:
            send_due_reminders()                                         # the worker's loop runs it
        [unmarked] = [c for c in slacked.call_args_list if c.args[1] == "call_unmarked"]
        agent = self.agent.get_full_name() or self.agent.email
        self.assertEqual(unmarked.args[2], f"📞 {agent}: did you call {calls.contact_name(conv.contact)}?")
        [(uid, alert)] = self.alerts("unmarked")
        self.assertEqual((uid, alert["event_id"], alert["title"]), (self.agent.id, event.id,
                                                                     "📞 Did you make this call?"))
        self.assertIn("Mark it as called", alert["body"])
        self.assertEqual(calls.remind_unmarked_calls(), 0)               # once per call
        calls.book_call(contact=conv.contact, user=self.agent, conversation=conv, event=event,
                        start=timezone.now() - timedelta(minutes=7))     # moved: asked again for the new time
        self.assertEqual(calls.remind_unmarked_calls(), 1)

    def test_calls_marked_done_urgent_or_old_are_left_alone(self):
        self.booked(minutes_ago=8, answered_at=timezone.now())
        self.booked(minutes_ago=8, status=CalendarEvent.Status.COMPLETED)
        self.booked(minutes_ago=8, urgent=True)                          # "call me now" has its own alerts
        self.booked(minutes_ago=120)                                     # long past
        self.assertEqual(calls.remind_unmarked_calls(), 0)

    def outcome(self, event, stage):
        self.client.force_login(self.agent)
        r = self.client.post(f"/calls/{event.id}/outcome/", {"stage": stage})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def notes(self, conv):
        return list(Message.objects.filter(conversation=conv, sender_type=Message.SenderType.SYSTEM)
                    .values_list("body", flat=True))

    def test_no_answer_books_the_next_try_up_to_three(self):
        conv, first = self.booked(minutes_ago=1)
        retry_id = self.outcome(first, "No Answer")["retry_id"]
        second = CalendarEvent.objects.get(pk=retry_id)
        self.assertEqual((second.user, second.contact, second.conversation, second.status),
                         (self.agent, conv.contact, conv, CalendarEvent.Status.SCHEDULED))
        self.assertGreaterEqual(second.start_at, timezone.now() + timedelta(hours=2) - timedelta(minutes=1))
        self.assertTrue(calls.can_call_at(second.start_at, calls.lead_timezone(conv.contact, self.org), self.org))
        self.assertTrue(any("try 2 of 3 is booked" in n and "just tried calling" in n for n in self.notes(conv)))
        self.assertTrue(self.alerts("booked"))                           # the agent sees it on their screen

        third = CalendarEvent.objects.get(pk=self.outcome(second, "Voicemail")["retry_id"])
        self.assertGreater(third.start_at, timezone.now() + timedelta(hours=20))        # the next day
        self.assertIsNone(self.outcome(third, "No Answer")["retry_id"])                 # three in a row: stop
        self.assertTrue(any("3 calls in a row didn't reach" in n for n in self.notes(conv)))

    def test_no_retry_when_they_talked_or_a_call_is_already_booked(self):
        conv, event = self.booked(minutes_ago=1)
        self.assertIsNone(self.outcome(event, "Talked")["retry_id"])
        conv, event = self.booked(minutes_ago=1)
        calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                        start=timezone.now() + timedelta(days=1))           # already on the calendar
        self.assertIsNone(self.outcome(event, "No Answer")["retry_id"])
        self.assertEqual(CalendarEvent.objects.filter(contact=conv.contact).count(), 2)

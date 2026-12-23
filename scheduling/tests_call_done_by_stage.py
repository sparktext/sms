"""A booked call is made when a person sets the lead's stage after it was booked (around its time), and an automatic
retry call goes when the lead texts back: no "did you call?" / "nobody marked the call" for either (both seen live)."""
from datetime import timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.urls import reverse
from django.utils import timezone

from messaging.models import Conversation, Message
from messaging.views_webhooks import _handle_inbound_sms
from scheduling import calls
from scheduling.models import CalendarEvent
from scheduling.reminders import send_due_reminders
from scheduling.tests_call_timing import ClockTestCase

LA = ZoneInfo("America/Los_Angeles")


class CallDoneByStageTests(ClockTestCase):
    def booked(self, at, conv=None):
        conv = conv or self.conv("CA", assigned=self.agent)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv, start=at)
        return conv, event

    def stage(self, conv, stage, keep=False):
        self.client.force_login(self.agent)
        r = self.client.post(reverse("messaging:update_contact_stage", args=[conv.contact_id]),
                             {"stage": stage, **({"keep": "1"} if keep else {})})
        self.assertEqual(r.status_code, 200, r.content)

    def later(self, minutes):
        self.set_clock(timezone.now() + timedelta(minutes=minutes))

    def notes(self, conv):
        return list(Message.objects.filter(conversation=conv, sender_type=Message.SenderType.SYSTEM)
                    .values_list("body", flat=True))

    def slack_events(self):
        from core import slack
        with patch.object(slack, "notify") as slacked:
            send_due_reminders()
        return [c.args[1] for c in slacked.call_args_list]

    def test_called_from_her_phone_then_set_voicemail_no_call_alerts(self):
        # Live: a 1:20 PM call booked by Gemma; the agent called, set Voicemail at 1:23, still "did you call?" at 1:25
        # and owners/admins at 1:30
        conv, event = self.booked(timezone.now() + timedelta(minutes=60))
        self.later(63)
        self.stage(conv, "Voicemail")
        event.refresh_from_db()
        self.assertIsNotNone(event.answered_at)
        self.assertEqual((event.call_stage, event.status), ("Voicemail", CalendarEvent.Status.SCHEDULED))
        self.assertTrue(any("counts as made: Aaron set the stage to Voicemail" in n for n in self.notes(conv)))
        self.later(3)                                                    # 1:26: the agent's "did you call?" time
        self.assertNotIn("call_unmarked", self.slack_events())
        self.later(5)                                                    # 1:31: the owners/admins alert time
        self.assertNotIn("call_missed", self.slack_events())
        self.assertEqual(calls.escalate_missed_calls(), 0)
        self.assertFalse(CalendarEvent.objects.filter(contact=conv.contact).exclude(pk=event.pk).exists())  # no retry

    def test_a_stage_just_before_the_call_counts_and_its_alerts_never_come(self):
        conv, event = self.booked(timezone.now() + timedelta(minutes=20))         # they called a bit early
        self.stage(conv, "Quoted")
        event.refresh_from_db()
        self.assertEqual(event.status, CalendarEvent.Status.COMPLETED)
        self.later(25)
        send_due_reminders()
        self.assertEqual(self.reminders_sent(), [])                      # no heads-up, no "time to call"
        self.later(15)
        self.assertEqual(calls.remind_unmarked_calls() + calls.escalate_missed_calls(), 0)

    def test_a_later_call_keeps_its_reminders(self):
        conv, soon = self.booked(timezone.now() + timedelta(hours=2))               # later today
        _, tomorrow = self.booked(timezone.now() + timedelta(days=1), conv=conv)    # a follow-up
        self.stage(conv, "Quoted")
        for event in (soon, tomorrow):
            event.refresh_from_db()
            self.assertIsNone(event.answered_at)
            self.assertEqual(event.status, CalendarEvent.Status.SCHEDULED)
        self.assertFalse(any("counts as made" in n for n in self.notes(conv)))

    def test_keep_as_counts_too(self):
        conv, event = self.booked(timezone.now() + timedelta(minutes=5))
        conv.contact.custom_fields = {**conv.contact.custom_fields, "stage": "Quote Sent"}
        conv.contact.save(update_fields=["custom_fields"])
        self.later(8)
        self.stage(conv, "Quote Sent", keep=True)
        event.refresh_from_db()
        self.assertEqual((event.call_stage, event.status), ("Quote Sent", CalendarEvent.Status.COMPLETED))
        self.assertEqual(calls.remind_unmarked_calls(), 0)

    def test_a_call_already_marked_or_booked_after_the_stage_is_untouched(self):
        conv, event = self.booked(timezone.now() - timedelta(minutes=1))
        calls.answer_call(event, self.agent)
        self.stage(conv, "Talked")
        self.assertFalse(any("counts as made" in n for n in self.notes(conv)))     # already marked: no 2nd line
        conv2 = self.conv("CA", assigned=self.agent)
        self.stage(conv2, "No Answer")
        self.later(1)
        _, booked_after = self.booked(timezone.now() + timedelta(minutes=10), conv=conv2)
        self.later(15)
        self.assertEqual(calls.remind_unmarked_calls(), 1)                          # a new call: reminded as usual
        booked_after.refresh_from_db()
        self.assertIsNone(booked_after.answered_at)


class RetryCancelledWhenTheyTextBackTests(ClockTestCase):
    def texts(self, conv, body):
        self.n += 1
        return _handle_inbound_sms(conv.contact.phone, self.phone.e164, body, f"SMretry{self.n}", "twilio")

    def no_answer(self, conv):
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                                   start=timezone.now() - timedelta(minutes=1))
        self.client.force_login(self.agent)
        r = self.client.post(f"/calls/{event.id}/outcome/", {"stage": "No Answer"})
        return CalendarEvent.objects.get(pk=r.json()["retry_id"])

    def test_they_text_back_so_try_2_is_cancelled_and_never_asks_did_you_call(self):
        # Live: No Answer at 12:54 booked try 2 for 2:54; the lead and the agent texted from 1:36; "did you call?" at
        # 2:59 and owners/admins at 3:04 anyway
        conv = self.conv("CA", assigned=self.agent)
        retry = self.no_answer(conv)
        self.set_clock(timezone.now() + timedelta(minutes=40))
        self.texts(conv, "Yes")
        retry.refresh_from_db()
        self.assertEqual(retry.status, CalendarEvent.Status.CANCELLED)
        notes = list(Message.objects.filter(conversation=conv, sender_type=Message.SenderType.SYSTEM)
                     .values_list("body", flat=True))
        self.assertTrue(any("Maria texted back, so the automatic call try at" in n and "is cancelled" in n
                            for n in notes), notes)
        self.set_clock(retry.start_at + timedelta(minutes=11))
        self.assertEqual(calls.remind_unmarked_calls() + calls.escalate_missed_calls(), 0)

    def test_they_text_back_free_now_so_the_retry_goes_and_the_call_now_rings(self):
        # Reminder walkthrough: "sorry missed your call, im free now" rang Amanda (the "call me now" step took the
        # retry over and moved it to now), then that same ringing call was cancelled as "the automatic call try"
        conv = self.conv("CA", assigned=self.agent)
        retry = self.no_answer(conv)
        self.set_clock(timezone.now() + timedelta(minutes=40))
        with patch("scheduling.calls.can_call_now", return_value=(True, "")):
            self.texts(conv, "sorry missed your call, im free now")
        retry.refresh_from_db()
        self.assertEqual(retry.status, CalendarEvent.Status.CANCELLED)
        ringing = CalendarEvent.objects.filter(contact=conv.contact, status=CalendarEvent.Status.SCHEDULED, call_stage="")
        if ringing.exists():                                   # the "call me now" step booked its own call
            self.assertTrue(all(e.urgent for e in ringing))
        notes = list(Message.objects.filter(conversation=conv, sender_type=Message.SenderType.SYSTEM)
                     .order_by("created_at").values_list("body", flat=True))
        cancelled = [n for n in notes if "is cancelled" in n]
        self.assertEqual(len(cancelled), 1, notes)
        self.assertIn(calls.fmt_time(retry.start_at.astimezone(LA)), cancelled[0])     # the retry's own time

    def test_a_ringing_call_is_never_cancelled_as_a_retry(self):
        conv = self.conv("CA", assigned=self.agent)
        retry = self.no_answer(conv)
        CalendarEvent.objects.filter(pk=retry.pk).update(urgent=True)
        self.set_clock(timezone.now() + timedelta(minutes=40))
        self.assertEqual(calls.cancel_retries_on_reply(conv, Message(conversation=conv, created_at=timezone.now())),
                         0)

    def test_calls_a_person_or_gemma_booked_stay(self):
        conv = self.conv("CA", assigned=self.agent)
        booked, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                                    start=timezone.now() + timedelta(hours=1))
        self.texts(conv, "ok see you then")
        booked.refresh_from_db()
        self.assertEqual(booked.status, CalendarEvent.Status.SCHEDULED)

    def test_a_retry_booked_after_their_last_text_stays(self):
        conv = self.conv("CA", assigned=self.agent)
        self.texts(conv, "Hi")
        self.set_clock(timezone.now() + timedelta(minutes=5))
        retry = self.no_answer(conv)
        retry.refresh_from_db()
        self.assertEqual(retry.status, CalendarEvent.Status.SCHEDULED)


class AfterTheCallTests(ClockTestCase):
    """Seen live: a call went to voicemail, try 2 was booked, the lead texted "book a call for 12.25"; Gemma said
    "your call is still set for 12:30" (the call just made), couldn't read 12.25, and the bar still showed try 2."""

    def test_a_call_with_its_result_is_not_the_booked_call_anymore(self):
        conv = self.conv("CA", assigned=self.agent, status=Conversation.Status.NEEDS_HUMAN)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                                   start=timezone.now() - timedelta(minutes=1))
        self.assertEqual(calls.upcoming_call(conversation=conv), event)          # on now: still the call
        calls.answer_call(event, self.agent)
        self.assertEqual(calls.upcoming_call(conversation=conv), event)          # being made
        self.client.force_login(self.agent)
        retry_id = self.client.post(f"/calls/{event.id}/outcome/", {"stage": "Voicemail"}).json()["retry_id"]
        self.assertEqual(calls.upcoming_call(conversation=conv).pk, retry_id)    # try 2, not the voicemail one
        self.assertEqual(calls.call_options(conv)["booked"].pk, retry_id)        # what Gemma is told
        conv.refresh_from_db()
        self.assertIn(" · next try ", conv.handoff_reason)
        self.set_clock(timezone.now() + timedelta(minutes=1))
        _handle_inbound_sms(conv.contact.phone, self.phone.e164, "book a call for 12.25", "SMafter1", "twilio")
        self.assertIsNone(calls.upcoming_call(conversation=conv))                # try 2 cancelled: nothing booked
        conv.refresh_from_db()
        self.assertEqual(conv.handoff_reason, "📞 Called · Voicemail (Aaron)")  # no "next try" anymore

    def test_a_time_with_a_dot_reads_like_a_time(self):
        from messaging.ai.pipeline import _with_colons
        for text, out in (("book a call for 12.25", "book a call for 12:25"), ("call at 9.30am", "call at 9:30am"),
                          ("3.45 pm works", "3:45 pm works"), ("12.25 works", "12:25 works")):
            self.assertEqual(_with_colons(text), out)
        for text in ("I pay $12.25", "it's 12.25 dollars", "rate 4.15%", "version 1.2.3", "150.50 a month",
                     "2.5k miles", "on 12/25"):
            self.assertEqual(_with_colons(text), text)


class NeedsAgentBarTests(ClockTestCase):
    """Live: the yellow bar still said "Called · Voicemail · next try Wed 9:00 AM" after the agent and the lead had
    talked and the agent set the stage to Talked."""

    def post_stage(self, conv, stage, keep=False):
        self.client.force_login(self.agent)
        r = self.client.post(reverse("messaging:update_contact_stage", args=[conv.contact_id]),
                             {"stage": stage, **({"keep": "1"} if keep else {})})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_a_stage_change_is_the_latest_news_in_the_bar(self):
        conv = self.conv("CA", assigned=self.agent, status=Conversation.Status.NEEDS_HUMAN)
        Conversation.objects.filter(pk=conv.pk).update(
            handoff_reason="📞 Called · Voicemail (Aaron) · next try Wed, Dec 23 at 9:00 AM PST")
        data = self.post_stage(conv, "Talked")
        conv.refresh_from_db()
        self.assertEqual(conv.handoff_reason, "🏷️ Talked (Aaron)")
        self.assertEqual(data["handoff_reason"], "🏷️ Talked (Aaron)")       # the page updates the bar at once
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)       # still waits until someone moves it
        data = self.post_stage(conv, "Talked", keep=True)
        self.assertEqual(data["handoff_reason"], "🏷️ Talked (Aaron)")

    def test_chats_not_waiting_for_an_agent_are_untouched(self):
        conv = self.conv("CA", assigned=self.agent)                          # Open
        Conversation.objects.filter(pk=conv.pk).update(handoff_reason="old")
        self.assertEqual(self.post_stage(conv, "Quoted")["handoff_reason"], "")
        conv.refresh_from_db()
        self.assertEqual(conv.handoff_reason, "old")

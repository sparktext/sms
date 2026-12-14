"""A phone call sells more than a text chat. A lead who is only busy ("No I am working") gets one friendly try for a
better time instead of "want to keep texting?"; a lead who really doesn't want calls is left alone."""
from datetime import datetime, timedelta
from datetime import time as time_cls
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

from messaging.ai.pipeline import _busy_now, _declines_calls, _offers_texting, _settle_what_they_said
from messaging.ai.prompt import build_system_prompt
from messaging.models import AIReply, Conversation
from scheduling.models import CalendarEvent
from scheduling.tests_agent_help import AgentHelpTestCase

KEEP_TEXTING = "No problem at all! Would you prefer to keep chatting here via text instead?"
NINE_AM = "We can help find better rates! Would 9 AM on Mon, Dec 14 work for a quick call?"


class WordingTests(SimpleTestCase):
    def test_busy_is_not_now_rather_than_no(self):
        for text in ("No I am working", "I cannot be on a phone call at work", "I’m driving", "busy", "Working",
                     "in a meeting", "can't talk", "don't call me right now", "not a good time", "no, at work"):
            self.assertTrue(_busy_now(text), text)
            self.assertFalse(_declines_calls(text), text)

    def test_these_are_not_just_busy(self):
        for text in ("No", "not interested, I'm busy", "I'm working with State Farm already", "stop, I'm at work",
                     "I'm at work quit bothering me", "my link is not working", "Don't call us we'll call you !"):
            self.assertFalse(_busy_now(text), text)

    def test_a_real_no_to_calls(self):
        for text in ("Don't call us we'll call you !", "don’t call me", "text me", "we'll call you", "no calls please",
                     "I'm at work, can you text me", "I'd rather chat here", "stop calling"):
            self.assertTrue(_declines_calls(text), text)
        for text in ("call me at 5", "I will call my insurance first", "yes", "what does it cost"):
            self.assertFalse(_declines_calls(text), text)

    def test_spotting_an_offer_to_text(self):
        for text in (KEEP_TEXTING, "Want to keep texting?", "We can go over it by text if that's easier!",
                     "Would you rather text?"):
            self.assertTrue(_offers_texting(text), text)
        for text in ("Just text us a time that works for you!", "What time works better for a quick call?",
                     "No problem! A call with our agent only takes about 5 minutes. What time works better for you?",
                     "Happy to help! We offer home and auto insurance."):
            self.assertFalse(_offers_texting(text), text)

    def test_lunch_and_after_work_are_call_times(self):
        for said, time in (("my lunch break", "12:00"), ("after work is better", "17:30"), ("after work, at 6", "06:00"),
                           ("after lunch", "")):
            when = {"wants_call": True, "date": "", "time": "06:00" if "6" in said else "", "part_of_day": ""}
            _settle_what_they_said(when, said, None, "America/Los_Angeles")
            self.assertEqual(when["time"], time, said)


class TryForACallTests(AgentHelpTestCase):
    def tries_again(self, reply):
        self.assertIn("5 minutes", reply)
        self.assertIn("?", reply)
        self.assertFalse(_offers_texting(reply), reply)

    def test_working_gets_a_better_time_not_an_offer_to_text(self):
        conv = self.conv("CA")
        self.ours(conv, NINE_AM)
        self.tries_again(self.lead_says(conv, "No I am working", reply=KEEP_TEXTING))
        self.assertEqual(conv.status, Conversation.Status.OPEN)
        self.assertTrue(self.last_output(conv)["busy_call_ask"])
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())

    def test_cannot_be_on_a_call_at_work(self):
        conv = self.conv("CA")
        self.ours(conv, "Hi! Can an agent go over your quote with you?")
        self.tries_again(self.lead_says(conv, "I cannot be on a phone call at work", reply=KEEP_TEXTING,
                                        needs_human=True, reason="Question requires sales agent assistance"))

    def test_gemmas_own_words_are_kept_when_they_do_the_job(self):
        conv = self.conv("CA")
        self.ours(conv, NINE_AM)
        own = "Totally get it! Our agent's call is just 5 minutes. Is lunchtime or the evening easier?"
        self.assertEqual(self.lead_says(conv, "No I am working", reply=own), own)

    def test_only_times_we_can_call_are_suggested(self):
        for hours, has, hasnt in (((time_cls(9), time_cls(17)), "lunch break", "after work"),
                                  ((time_cls(13), time_cls(20)), "after work", "lunch"),
                                  ((time_cls(13), time_cls(17)), "What time works better", "lunch")):
            conv = self.conv("CA")
            self.ours(conv, NINE_AM)
            with patch("scheduling.calls.lead_window", return_value=hours):
                reply = self.lead_says(conv, "I'm at work", reply=KEEP_TEXTING)
            self.assertIn(has, reply)
            self.assertNotIn(hasnt, reply)

    def test_asked_once_a_day_and_still_no_offer_to_text(self):
        conv = self.conv("CA")
        self.ours(conv, NINE_AM)
        self.lead_says(conv, "No I am working", reply=KEEP_TEXTING)
        second = self.lead_says(conv, "I'm busy", reply=KEEP_TEXTING)
        self.assertNotIn("5 minutes", second)
        self.assertFalse(_offers_texting(second), second)
        self.assertNotIn("busy_call_ask", self.last_output(conv))
        AIReply.objects.filter(conversation=conv).update(created_at=timezone.now() - timedelta(days=2))
        self.ours(conv, "Hi again! Is now a good time for a quick call with our agent?")
        self.tries_again(self.lead_says(conv, "at work", reply=KEEP_TEXTING))

    def test_no_to_the_time_we_suggested_asks_for_another(self):
        conv = self.conv("CA")
        nine = self.tomorrow_at(9)
        with patch("scheduling.calls.can_call_now", return_value=(False, "closed")), \
                patch("scheduling.calls.next_call_slot", return_value=nine):
            self.asks_for_pricing(conv)
            self.tries_again(self.lead_says(conv, "no", reply=KEEP_TEXTING))

    def test_after_work_is_checked_with_them(self):
        conv = self.conv("CA")
        self.ours(conv, NINE_AM)
        self.lead_says(conv, "No I am working", reply=KEEP_TEXTING)
        self.lead_says(conv, "after work", read={"part_of_day": "evening", "their_words": "after work",
                                                 "day_said": False})
        proposal = datetime.fromisoformat(self.last_output(conv)["call_proposal"])
        self.assertGreater(proposal, timezone.now())

    def test_dont_call_us_is_respected(self):
        conv = self.conv("CA")
        self.ours(conv, "Just tell me your preferred time for a quick call.")
        reply = self.lead_says(conv, "Don't call us we'll call you !", reply=KEEP_TEXTING)
        self.assertNotIn("5 minutes", reply)                             # (which number they get: tests_will_call.py)
        self.assertNotIn("?", reply)
        later = "We do! Home and auto."
        self.assertEqual(self.lead_says(conv, "I'm at work, do you do home insurance? no call", reply=later), later)
        self.assertNotIn("busy_call_ask", self.last_output(conv))

    def test_a_lead_who_asked_for_text_can_have_it(self):
        conv = self.conv("CA")
        self.ours(conv, NINE_AM)
        ok = "Sure, we can keep it to text! What would you like to know?"
        self.assertEqual(self.lead_says(conv, "I'd rather text", reply=ok), ok)

    def test_busy_about_something_else_is_left_to_gemma(self):
        conv = self.conv("CA")
        self.ours(conv, "Thanks! What ZIP code are you in?")
        self.assertEqual(self.lead_says(conv, "busy, will send it", reply="No rush!"), "No rush!")

    def test_a_booked_call_stays(self):
        from scheduling import calls
        conv = self.conv("CA", assigned=self.agent)
        calls.book_call(contact=conv.contact, user=self.agent, start=self.tomorrow_at(10), conversation=conv)
        self.ours(conv, "Your call with our agent is set for 10 AM tomorrow.")
        self.lead_says(conv, "ok I'm at work", reply="Got it, talk tomorrow!")
        self.assertNotIn("busy_call_ask", self.last_output(conv))

    def test_the_prompt_says_so_too(self):
        conv = self.conv("CA")
        prompt = build_system_prompt(self.config, conv)
        self.assertIn("NEVER suggest texting", prompt)

"""Live chat (Efren, Dec 15): "u have a quote then we talk?" -> a call was pushed with a 9 AM Gemma made up itself (not
remembered, so his "Great!" got the same question again), "If the quote is sounds correct we talk ?" BOOKED the 9 AM,
his "?" got "Got any questions on your mind?", and "I see" got "A licensed agent can go over that with you!".

Now: only a licensed agent can go over a quote, so a condition / "quote first" gets that said and the call asked for
again (never booked on it); a time Gemma offers is remembered (his yes books it); "?" gets the booking or the
question said plainly; and "I see" gets no "A licensed agent can go over that" in front."""
from unittest.mock import patch

from messaging.ai.pipeline import _asks_something, _wants_quote_first
from messaging.models import Conversation
from scheduling import calls
from scheduling.models import CalendarEvent
from scheduling.tests_agent_help import SALES, AgentHelpTestCase

OFFER = "Got it, thanks for that info! Want a licensed agent to call you with options? What time works?"
QUOTE_FIRST = "Do u have my info, u have a quote then we talk?"
IF_QUOTE = "If the quote  is sounds  correct  we talk ?"


class WordsTests(AgentHelpTestCase):
    def test_wanting_the_quote_first(self):
        for text in (QUOTE_FIRST, IF_QUOTE, "send me the quote first", "price first then we talk", "show me the rates",
                     "ok if the price is good", "depends on the price"):
            self.assertTrue(_wants_quote_first(text), text)
        for text in ("yes", "Great!", "if you can call at 3pm", "tomorrow at 10 if possible", "what if I have 2 cars?",
                     "sure, if it's quick", "how much is it?"):
            self.assertFalse(_wants_quote_first(text), text)

    def test_just_taking_note(self):
        for text in ("I see", "got it", "Oh ok I see", "thanks!", "Thank you", "hmm"):
            self.assertFalse(_asks_something(text), text)
        for text in ("yes please", "ok", "how much?", "I need a quote", "Great!"):
            self.assertTrue(_asks_something(text), text)


@patch("scheduling.calls.can_call_now", return_value=(False, "our agents aren't available to call right now"))
class EfrenTests(AgentHelpTestCase):
    def earliest(self, conv):
        opts = calls.call_options(conv)
        return opts["next"], calls.proposal_text(opts["next"], opts["lead_tz"])

    def test_quote_first_gets_the_licensed_agent_and_the_earliest_time_and_great_books_it(self, _):
        conv = self.conv("CA")
        self.ours(conv, OFFER)
        moment, when = self.earliest(conv)
        reply = self.lead_says(conv, QUOTE_FIRST, reply="Yes! Here's your quote: $89/month.", needs_human=True,
                               reason=SALES)
        self.assertIn("licensed agent", reply)
        self.assertIn(when, reply)
        self.assertNotIn("$", reply)
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertEqual(conv.status, Conversation.Status.OPEN)           # handed over with their answer
        self.lead_says(conv, "Great!", reply="Great!")
        self.assertEqual(CalendarEvent.objects.get(conversation=conv).start_at, moment)

    def test_an_if_after_our_time_books_nothing(self, _):
        conv = self.conv("CA")
        self.ours(conv, OFFER)
        moment, when = self.earliest(conv)
        self.lead_says(conv, QUOTE_FIRST)                                  # we suggest the earliest time
        local = moment.astimezone(__import__("zoneinfo").ZoneInfo(calls.call_options(conv)["lead_tz"]))
        reply = self.lead_says(conv, IF_QUOTE, reply=f"Perfect, you're all set for a call at {when}. Talk soon!",
                               read={"date": local.date().isoformat(), "time": f"{local:%H:%M}", "day_said": True,
                                     "am_pm_said": True})
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertNotIn("all set", reply)
        self.assertIn("licensed agent", reply)
        self.assertIn(when, reply)
        # a question that isn't a yes doesn't book it either
        self.lead_says(conv, "will the agent have my info?", reply="Yes, they will!",
                       read={"date": local.date().isoformat(), "time": f"{local:%H:%M}", "day_said": True,
                             "am_pm_said": True})
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())

    def test_a_time_gemma_offers_in_its_own_words_is_the_one_a_yes_books(self, _):
        conv = self.conv("CA")
        self.ours(conv, OFFER)
        moment, when = self.earliest(conv)
        reply = self.lead_says(conv, "Way under under,under",
                               reply=f"Got it! Would {when} work for a quick call with our agent?")
        self.assertIn(when, reply)
        self.assertEqual(self.last_output(conv)["call_proposal"], moment.isoformat())
        self.lead_says(conv, "Great!", reply="Great!")
        self.assertEqual(CalendarEvent.objects.get(conversation=conv).start_at, moment)

    def test_a_question_mark_right_after_a_booking_says_it_plainly(self, _):
        conv = self.conv("CA", assigned=self.agent)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, start=self.tomorrow_at(9), conversation=conv)
        when = calls.proposal_text(event.start_at, calls.lead_timezone(conv.contact, self.org))
        self.ours(conv, f"Perfect, you're all set for a call at {when}. Talk soon!")
        reply = self.lead_says(conv, "?", reply="Got any questions on your mind? Happy to help clarify anything!")
        self.assertIn(when, reply)
        self.assertIn("licensed agent", reply)
        self.assertIn("?", reply)

    def test_a_question_mark_after_our_suggested_time_asks_it_plainly(self, _):
        conv = self.conv("CA")
        self.ours(conv, OFFER)
        _, when = self.earliest(conv)
        self.lead_says(conv, QUOTE_FIRST)
        reply = self.lead_says(conv, "?", reply="Got any questions on your mind?")
        self.assertIn("Sorry if that was unclear", reply)
        self.assertIn(when, reply)

    def test_i_see_gets_the_booked_time_without_a_licensed_agent_line_in_front(self, _):
        conv = self.conv("CA", assigned=self.agent, status=Conversation.Status.NEEDS_HUMAN)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, start=self.tomorrow_at(9), conversation=conv)
        when = calls.proposal_text(event.start_at, calls.lead_timezone(conv.contact, self.org))
        self.ours(conv, "We're located at 475 El Camino Real, Ste 301, Millbrae, CA 94030.")
        reply = self.lead_says(conv, "I see", reply="Our agent will connect with you shortly to assist with that!",
                               needs_human=True, reason=SALES)
        self.assertEqual(reply, f"Your call with our agent is set for {when}.")

"""A lead who needs an agent (a price, a quote, "yes" to seeing options): instead of "our agent will reach out", Gemma
asks when the agent should call. "Yes" / "now" rings the team (the hot-lead system), another time is checked like any
call time (call hours, work days, closed days), and when nobody can call right now the earliest open time is offered."""
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from messaging.ai.fake_client import FakeAIClient
from messaging.ai.pipeline import (
    _AGENT_HELP_REASON_RE,
    _NOT_AGENT_HELP_RE,
    TEXT_ONLY_REASON,
    TEXT_PUSH_FALLBACK,
    _offers_call_now,
    _yes_to_call_now,
    process_ai_job,
    start_hot_lead,
)
from messaging.ai.prompt import build_system_prompt
from messaging.models import AIJob, AIReply, Conversation, Message
from scheduling import calls
from scheduling.models import CalendarEvent
from scheduling.tests_team_calendar import TeamCallTestCase

DEAD_END = "Our agent will connect with you shortly to assist with that!"
SALES = "Question requires sales agent assistance"
FOLLOW_UP = "No problem! A licensed agent will follow up with you in a few minutes."
CALL_NOW_OR_LATER = "A licensed agent can go over that with you! Want them to call you now, or is another time better?"


class AgentHelpTestCase(TeamCallTestCase):
    def ours(self, conv, body):
        Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.OUTBOUND,
                               sender_type=Message.SenderType.AI, status=Message.Status.DELIVERED, body=body)

    def lead_says(self, conv, body, reply="Great!", needs_human=False, reason=None, read=None, webhook=False):
        """The lead's text, Gemma's reply to it (queued), and the AI job. Returns what we texted back."""
        msg = Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.INBOUND,
                                     sender_type=Message.SenderType.CUSTOMER, body=body,
                                     status=Message.Status.RECEIVED)
        if webhook:
            start_hot_lead(conv, msg)                  # what the SMS webhook does the moment a text arrives
        FakeAIClient.push_response({"reply": reply, "intent": "inquiry", "collected": {}, "needs_human": needs_human,
                                    "handoff_reason": reason if needs_human else None})
        if read is not None:
            FakeAIClient.push_response({"wants_call": True, "date": "", "time": "", "part_of_day": "", "asap": False,
                                        "their_words": "", "day_said": True, "am_pm_said": True, **read})
        process_ai_job(AIJob.objects.create(conversation=conv, trigger_message=msg, status=AIJob.Status.PENDING,
                                            run_after=timezone.now()))
        conv.refresh_from_db()
        return Message.objects.filter(conversation=conv, sender_type=Message.SenderType.AI).order_by(
            "-created_at").values_list("body", flat=True).first()

    def asks_for_pricing(self, conv, reply=DEAD_END):
        self.ours(conv, "We offer home, auto and commercial insurance. Want to see some options?")
        return self.lead_says(conv, "yes please", reply=reply, needs_human=True, reason=SALES)

    def last_output(self, conv):
        return AIReply.objects.filter(conversation=conv).order_by("-created_at").first().parsed_output


@patch("scheduling.calls.can_call_now", return_value=(True, ""))
class WhenSomeoneCanCallNowTests(AgentHelpTestCase):
    def test_instead_of_an_agent_will_reach_out_they_are_asked_now_or_later(self, _):
        conv = self.conv("CA")
        reply = self.asks_for_pricing(conv)
        self.assertEqual(reply, CALL_NOW_OR_LATER)        # Gemma's rewrite didn't fit: the plain version went out
        conv.refresh_from_db()
        self.assertEqual(conv.status, Conversation.Status.OPEN)          # the hand-off comes with their answer
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertNotIn("call_proposal", self.last_output(conv))

    def test_gemmas_own_question_is_kept_without_a_rewrite(self, _):
        conv = self.conv("CA")
        own = "Our agents can go over pricing with you! Want an agent to call you now, or is another time better?"
        self.assertEqual(self.asks_for_pricing(conv, reply=own), own)
        replies = [c for c in FakeAIClient.calls if "reply" in ((c["schema"] or {}).get("properties") or {})]
        self.assertEqual(len(replies), 1)

    def test_yes_rings_the_team_right_away(self, _):
        conv = self.conv("CA")
        self.asks_for_pricing(conv)
        with patch("scheduling.calls.refresh_urgent") as refresh:
            reply = self.lead_says(conv, "yes", webhook=True)
        [event] = CalendarEvent.objects.filter(conversation=conv)
        self.assertTrue(event.urgent)
        self.assertLess(abs(event.start_at - timezone.now()), timedelta(minutes=2))
        self.assertTrue(refresh.called)                                  # every open screen re-checks at once
        self.assertIn("few minutes", reply)
        self.assertEqual((conv.status, conv.handoff_reason),
                         (Conversation.Status.NEEDS_HUMAN, "🔥 Wants a call right now"))

    def test_now_and_im_free_ring_too(self, _):
        for answer in ("now", "I'm free", "go ahead", "sure, call me now"):
            conv = self.conv("CA")
            self.asks_for_pricing(conv)
            self.lead_says(conv, answer)
            self.assertTrue(CalendarEvent.objects.get(conversation=conv).urgent, answer)

    def test_another_time_is_checked_like_any_call_time(self, _):
        conv = self.conv("CA")
        self.asks_for_pricing(conv)
        early = self.tomorrow_at(7)                                      # before 8 AM their time: not allowed
        reply = self.lead_says(conv, "tomorrow at 7am", read={"date": early.date().isoformat(), "time": "07:00",
                                                                "their_words": "tomorrow at 7am"})
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertIn("?", reply)                                        # a time we CAN call is suggested instead
        ten = self.tomorrow_at(10)
        self.lead_says(conv, "ok 10am then", read={"date": ten.date().isoformat(), "time": "10:00",
                                                    "their_words": "10am"})
        event = CalendarEvent.objects.get(conversation=conv)
        self.assertEqual((event.start_at, event.urgent), (ten, False))

    def test_a_booked_call_is_pointed_to_and_yes_brings_it_forward(self, _):
        conv = self.conv("CA", assigned=self.agent)
        booked, _created = calls.book_call(contact=conv.contact, user=self.agent, start=self.tomorrow_at(10),
                                           conversation=conv)
        reply = self.asks_for_pricing(conv)
        self.assertIn("10 AM tomorrow", reply)
        self.assertTrue(reply.endswith("Want them to call you now instead?"))
        self.lead_says(conv, "yes please")
        booked.refresh_from_db()
        self.assertTrue(booked.urgent)                                   # the same call, moved to now
        self.assertLess(abs(booked.start_at - timezone.now()), timedelta(minutes=2))
        self.assertEqual(CalendarEvent.objects.filter(conversation=conv).count(), 1)


@patch("scheduling.calls.can_call_now", return_value=(False, "our agents aren't available to call right now"))
class WhenNobodyCanCallNowTests(AgentHelpTestCase):
    def test_the_earliest_open_time_is_offered_and_yes_books_it(self, _):
        conv = self.conv("CA")
        nine = self.tomorrow_at(9)
        with patch("scheduling.calls.next_call_slot", return_value=nine):
            reply = self.asks_for_pricing(conv)
            self.assertIn("9 AM tomorrow", reply)
            self.assertNotIn(" now", reply)
            self.assertEqual(self.last_output(conv)["call_proposal"], nine.isoformat())
            self.assertEqual(conv.status, Conversation.Status.OPEN)
            self.lead_says(conv, "yes")
        event = CalendarEvent.objects.get(conversation=conv)
        self.assertEqual((event.start_at, event.urgent), (nine, False))
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)

    def test_a_booked_call_is_pointed_to(self, _):
        conv = self.conv("CA", assigned=self.agent, status=Conversation.Status.NEEDS_HUMAN)
        calls.book_call(contact=conv.contact, user=self.agent, start=self.tomorrow_at(17), conversation=conv)
        reply = self.asks_for_pricing(conv)
        self.assertIn("5 PM tomorrow", reply)
        self.assertNotIn("?", reply)
        conv.refresh_from_db()
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)  # already with an agent: stays there


@patch("scheduling.calls.can_call_now", return_value=(True, ""))
class StillHandedOffTests(AgentHelpTestCase):
    def test_upset_leads_go_straight_to_a_person(self, _):
        conv = self.conv("CA")
        sorry = "So sorry about that! Let me have a team member take over to help you directly."
        self.assertEqual(self.lead_says(conv, "this is useless", reply=sorry, needs_human=True,
                                        reason="Customer expressed frustration"), sorry)
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)

    def test_a_lead_who_wants_to_text_gets_one_try_for_a_call(self, _):
        conv = self.conv("CA")
        reply = self.lead_says(conv, "just text me the price please", reply=DEAD_END, needs_human=True, reason=SALES)
        self.assertEqual(reply, TEXT_PUSH_FALLBACK)
        self.assertEqual(conv.status, Conversation.Status.OPEN)       # handed off with their answer
        self.assertTrue(self.last_output(conv)["text_only_call_ask"])
        reply = self.lead_says(conv, "text only please", reply=DEAD_END, needs_human=True, reason=SALES)
        self.assertEqual(reply, FOLLOW_UP)
        self.assertEqual((conv.status, conv.handoff_reason), (Conversation.Status.NEEDS_HUMAN, TEXT_ONLY_REASON))

    def test_no_calls_is_not_pushed(self, _):
        conv = self.conv("CA")                         # Gemma offered a call anyway: that's taken out
        reply = self.lead_says(conv, "no calls please, just text me the price", reply=CALL_NOW_OR_LATER,
                               needs_human=True, reason=SALES)
        self.assertEqual(reply, FOLLOW_UP)
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)

    def test_no_calls_text_me_is_handed_off_by_text_even_if_gemma_didnt_flag_it(self, _):
        conv = self.conv("CA")
        self.ours(conv, "We offer home, auto and commercial insurance. Want to see some options?")
        reply = self.lead_says(conv, "yes but no calls please, text me",
                               reply="Hey Alex! Want a licensed agent to call you with options? What time works?")
        self.assertEqual(reply, FOLLOW_UP)
        self.assertEqual((conv.status, conv.handoff_reason), (Conversation.Status.NEEDS_HUMAN, TEXT_ONLY_REASON))
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())

    def test_not_asked_again_right_after_a_call_offer(self, _):
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW_OR_LATER)
        reply = self.lead_says(conv, "how much is it though?", reply=DEAD_END, needs_human=True, reason=SALES)
        self.assertEqual(reply, DEAD_END)
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)

    def test_a_question_while_they_wait_is_just_answered(self, _):
        conv = self.conv("CA", status=Conversation.Status.NEEDS_HUMAN)
        hours = "We're open Monday through Friday, 9am to 6pm!"
        self.assertEqual(self.lead_says(conv, "what are your hours?", reply=hours, needs_human=True,
                                        reason="Customer asked question while awaiting agent"), hours)


class CallNowWordsTests(AgentHelpTestCase):
    def test_which_hand_offs_get_the_call_question(self):
        def asks(reason):
            return bool(_AGENT_HELP_REASON_RE.search(reason)) and not _NOT_AGENT_HELP_RE.search(reason)
        for reason in (SALES, "Specific pricing/quote question requires sales agent", "Customer wants a quote",
                       "Customer wants to speak with an agent", "Customer requested a human"):
            self.assertTrue(asks(reason), reason)
        for reason in ("Customer expressed frustration", "Customer asked question while awaiting agent",
                       "Answered hours while in human review queue", "Content safety check failed: price/discount topic",
                       "Wants a call - best time: not given", "Prompt injection attempt", "Customer wants to opt out"):
            self.assertFalse(asks(reason), reason)

    def test_what_counts_as_offering_a_call_now(self):
        for text in (CALL_NOW_OR_LATER, "Our agent will go over that on your call at 5 PM today. Want them to call you "
                     "now instead?", "Want our agent to call you right now?"):
            self.assertTrue(_offers_call_now(text), text)
        for text in ("Want a licensed agent to call you with options? What time works?",
                     "Nobody can call right now, but would 9 AM tomorrow work for a quick call with our agent?",
                     "Our agent will call you now."):                                   # not a question
            self.assertFalse(_offers_call_now(text), text)

    def test_what_counts_as_yes_to_now(self):
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW_OR_LATER)
        for text, expected in (("yes", True), ("Yes please!", True), ("sure", True), ("go ahead", True),
                               ("i'm free", True), ("yes at 3pm", False), ("sure, tomorrow", False),
                               ("yes but not now", False), ("no thanks", False), ("later", False)):
            msg = Message.objects.create(organization=self.org, conversation=conv, body=text,
                                         direction=Message.Direction.INBOUND, sender_type=Message.SenderType.CUSTOMER)
            self.assertEqual(_yes_to_call_now(conv, msg), expected, text)


class GemmaIsToldWhatToAskTests(AgentHelpTestCase):
    def test_the_prompt_says_what_to_ask_right_now(self):
        conv = self.conv("CA")
        with patch("scheduling.calls.can_call_now", return_value=(True, "")):
            self.assertIn('If they need an agent: an agent can call them right now, so ask: "Want our agent to call '
                          'you now, or is another time better?"', build_system_prompt(self.config, conv))
        nine = self.tomorrow_at(9)
        with patch("scheduling.calls.can_call_now", return_value=(False, "closed")), \
                patch("scheduling.calls.next_call_slot", return_value=nine):
            prompt = build_system_prompt(self.config, conv)
        self.assertIn("If they need an agent: nobody can call them right now; the earliest is 9 AM tomorrow", prompt)
        self.assertNotIn("Our agent will connect with you shortly", prompt)

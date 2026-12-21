"""A lead who needs an agent (a price, a quote, "yes" to seeing options): instead of "our agent will reach out", Gemma
asks when the agent should call. "Yes" / "now" rings the team (the hot-lead system), another time is checked like any
call time (call hours, work days, closed days), and when nobody can call right now the earliest open time is offered."""
from datetime import datetime, timedelta
from unittest.mock import patch

from django.utils import timezone

from messaging.ai.fake_client import FakeAIClient
from messaging.ai.pipeline import (
    _AGENT_HELP_REASON_RE,
    _NOT_AGENT_HELP_RE,
    CALL_NOW_QUESTION,
    NOTED_FOR_AGENT_REPLY,
    PASS_TO_TEAM_REPLY,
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
from scheduling.tests_calls import LA
from scheduling.tests_team_calendar import TeamCallTestCase

DEAD_END = "Our agent will connect with you shortly to assist with that!"
SALES = "Question requires sales agent assistance"
FOLLOW_UP = "No problem! A licensed agent will follow up with you in a few minutes."
CALL_NOW_OR_LATER = "A licensed agent can go over that with you! Want them to call you now, or is another time better?"


class AgentHelpTestCase(TeamCallTestCase):
    def ours(self, conv, body):
        Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.OUTBOUND,
                               sender_type=Message.SenderType.AI, status=Message.Status.DELIVERED, body=body)

    def lead_says(self, conv, body, reply="Great!", needs_human=False, reason=None, read=None, webhook=False,
                  intent="inquiry"):
        """The lead's text, Gemma's reply to it (queued), and the AI job. Returns what we texted back."""
        msg = Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.INBOUND,
                                     sender_type=Message.SenderType.CUSTOMER, body=body,
                                     status=Message.Status.RECEIVED)
        if webhook:
            start_hot_lead(conv, msg)                  # what the SMS webhook does the moment a text arrives
        FakeAIClient.push_response({"reply": reply, "intent": intent, "collected": {}, "needs_human": needs_human,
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

    def test_a_comment_after_a_call_offer_isnt_handed_over(self, _):
        """Isaias: "Let me know when you're ready for that call" then "I like car small nice", flagged for sales:
        nothing new to hand over, the offer stands. So does a first price question: it gets the call offer, and the
        hand-off comes with their answer. Asking for a person, or another kind of hand-off, still goes ahead."""
        for text, handed in (("I like car small nice", False), ("Happy", False), ("my son drives it too", False),
                             ("how much would it be", False), ("I needed auto insurance", False),
                             ("can I talk to a real person", True), ("can I lower my premium on my policy", True),
                             ("I got in an accident", None)):
            conv = self.conv("CA")
            self.ours(conv, "That's great to hear! Let me know when you're ready for that call with our agent.")
            gemma = "Your Nissan Kicks is a great choice! Ready for that agent call now?"
            reason = "Customer reported an accident" if handed is None else SALES
            self.lead_says(conv, text, reply=gemma, needs_human=True, reason=reason)
            self.assertEqual(conv.status == Conversation.Status.NEEDS_HUMAN, handed is not False, text)
        conv = self.conv("CA")                         # a price question asked twice: they want it by text
        self.ours(conv, CALL_NOW_OR_LATER)
        reply = self.lead_says(conv, "how much would it be", reply=DEAD_END, needs_human=True, reason=SALES)
        self.assertEqual(conv.status, Conversation.Status.OPEN)
        self.assertTrue(_offers_call_now(reply), reply)                  # asked when, not "an agent will reach out"
        self.lead_says(conv, "just tell me the price", reply="A licensed agent will go over it with you shortly!",
                       needs_human=True, reason=SALES)
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)
        conv = self.conv("CA")                         # no call offer before it: the usual "ask when" step
        reply = self.lead_says(conv, "I like car small nice", reply=DEAD_END, needs_human=True, reason=SALES)
        self.assertEqual(conv.status, Conversation.Status.OPEN)
        self.assertTrue(_offers_call_now(reply), reply)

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

    def test_a_price_question_after_a_call_offer_gets_the_offer_not_a_hand_off(self, _):
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW_OR_LATER)
        reply = self.lead_says(conv, "how much is it though?", reply=DEAD_END, needs_human=True, reason=SALES)
        self.assertNotEqual(reply, DEAD_END)                              # never "an agent will reach out"
        self.assertTrue(_offers_call_now(reply), reply)
        self.assertEqual(conv.status, Conversation.Status.OPEN)          # the hand-off comes with their answer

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


@patch("scheduling.calls.can_call_now", return_value=(True, ""))
class ToldUsSomethingTests(AgentHelpTestCase):
    """Live (Gelberto): "I have no camry" and "Honda shadows vt 750cc Qx56" both got "A licensed agent can go over that
    with you! Want them to call you now...?": an answer to a question nobody asked. What they told us is acknowledged
    now; a real question still gets "A licensed agent can go over that"."""

    def test_which_messages_only_tell_us_something(self, _):
        from messaging.ai.pipeline import _tells_us_something
        for text in ("I have no camry", "Honda shadows vt 750cc Qx56", "2019 honda shadow vt750 and a 2012 infiniti qx56",
                     "my car is a 2015 camry", "Way under under,under"):
            self.assertTrue(_tells_us_something(text), text)
        for text in ("how much is it?", "I need a quote", "yes please", "can you send me options", "what about home",
                     "I see", "thanks", "ok", "price for full coverage", ""):
            self.assertFalse(_tells_us_something(text), text)

    def test_a_vehicle_list_gets_got_it_not_go_over_that(self, _):
        conv = self.conv("CA")
        self.ours(conv, "Thanks! What vehicles do you need covered?")
        reply = self.lead_says(conv, "2019 honda shadow vt750 and a 2012 infiniti qx56", reply=CALL_NOW_OR_LATER,
                               needs_human=True, reason=SALES)
        self.assertEqual(reply, "Got it! Want our agent to call you now, or is another time better?")

    def test_gemmas_own_acknowledgement_is_kept(self, _):
        conv = self.conv("CA")
        self.ours(conv, "Thanks! What vehicles do you need covered?")
        own = "Got it, the Honda Shadow and the QX56! Want our agent to call you now, or is another time better?"
        reply = self.lead_says(conv, "Honda shadows vt 750cc Qx56", reply=own, needs_human=True, reason=SALES)
        self.assertEqual(reply, own)

    def test_a_question_still_gets_go_over_that(self, _):
        conv = self.conv("CA")
        reply = self.lead_says(conv, "how much would full coverage be?", reply=DEAD_END, needs_human=True, reason=SALES)
        self.assertEqual(reply, CALL_NOW_OR_LATER)

    def test_no_promise_to_update_their_details(self, _):
        # Bench (real Gemma): "I have no camry" -> "Oh, my apologies for that! I'll make sure to update that for you."
        from messaging.ai.pipeline import _claims_a_change
        self.assertTrue(_claims_a_change("Oh, my apologies for that! I'll make sure to update that for you."))
        self.assertFalse(_claims_a_change("Got it! I'll make sure our agent calls you at 9 AM."))
        conv = self.conv("CA")
        self.ours(conv, "Hi! Want a licensed agent to call you with options? What time works?")
        reply = self.lead_says(conv, "I have no camry", needs_human=True, reason=SALES,
                               reply="Oh, my apologies for that! I'll make sure to update that for you. Want a licensed "
                                     "agent to call you now, or is another time better?")
        # the false sentence is gone; Gemma's apology and the call question stay (no hand-off for a quote detail)
        self.assertEqual(reply, "Oh, my apologies for that! Want a licensed agent to call you now, or is another time "
                                "better?")


@patch("scheduling.calls.can_call_now", return_value=(True, ""))
class QuoteDetailsAreNotPolicyChangesTests(AgentHelpTestCase):
    """Gemma can't change anything, so "I'll update that for you" never goes out. A lead telling us details for their
    quote (a vehicle, a year, a ZIP, a driver, an address) isn't handed to the team for it, though (bench, Gelberto:
    "I have no camry" -> "I'll pass that to our team so they can take care of it" and the chat was handed off): only
    the false sentence goes. A real change (policy, coverage, payments, or someone who's already a customer) still is."""

    def says(self, conv, lead, gemma):
        reply = self.lead_says(conv, lead, reply=gemma)
        conv.refresh_from_db()
        return reply, conv.status

    def test_a_leads_quote_details_keep_the_rest_of_the_reply(self, _):
        cases = [
            ("I have no camry", "Oh, my apologies for that! I'll make sure to update that for you. Want a licensed "
                                "agent to call you now, or is another time better?",
             "Oh, my apologies for that! Want a licensed agent to call you now, or is another time better?"),
            ("its a 2018 not 2015", "Got it, I've changed the year to 2018! Want a licensed agent to call you with "
                                    "options? What time works?",
             CALL_NOW_QUESTION),                      # an agent can call now: "now, or another time?"
            ("my zip is actually 94030", "Thanks! I've updated your ZIP code to 94030.", NOTED_FOR_AGENT_REPLY),
            ("I have no camry", "I'm sorry about that! Our records showed a Toyota Camry, but I'll make sure the team "
                                "updates that for your quote.", NOTED_FOR_AGENT_REPLY),          # bench, 1 run in 4
            ("add my wife as a driver", "Sure! I've added your wife as a driver.", NOTED_FOR_AGENT_REPLY),
            ("I moved, new address is 12 Oak St", "Thanks! I'll update your address.", NOTED_FOR_AGENT_REPLY),
        ]
        for lead, gemma, expected in cases:
            with self.subTest(lead=lead):
                reply, status = self.says(self.conv("CA"), lead, gemma)
                self.assertEqual(reply, expected)
                self.assertNotEqual(status, Conversation.Status.NEEDS_HUMAN)

    def test_real_changes_are_still_handed_to_the_team(self, _):
        for lead, gemma in (("can you change my payment date to the 15th", "Done! I've updated your payment date."),
                            ("please add roadside", "Got it! I've added roadside assistance for you."),
                            ("switch me to a lower deductible", "Sure, I've switched you to a lower deductible.")):
            with self.subTest(lead=lead):
                reply, status = self.says(self.conv("CA"), lead, gemma)
                self.assertEqual(reply, PASS_TO_TEAM_REPLY)
                self.assertEqual(status, Conversation.Status.NEEDS_HUMAN)

    def test_a_customers_change_is_handed_to_the_team(self, _):
        conv = self.conv("CA")
        conv.contact.custom_fields = {**conv.contact.custom_fields, "stage": "Sold"}
        conv.contact.save(update_fields=["custom_fields"])
        reply, status = self.says(conv, "add my wife as a driver", "Sure! I've added your wife as a driver.")
        self.assertEqual(reply, PASS_TO_TEAM_REPLY)
        self.assertEqual(status, Conversation.Status.NEEDS_HUMAN)


@patch("scheduling.calls.can_call_now", return_value=(True, ""))
class PlainAnswersTests(AgentHelpTestCase):
    """A plain question Gemma answered from the knowledge keeps its answer, even when Gemma also flagged it for sales
    (live replay, Efren: "where are u located?" -> the address, flagged -> "A licensed agent can go over that", 5 in 6)."""

    def test_a_question_from_the_knowledge_keeps_its_answer(self, _):
        for lead, answer in (("Oh ,where are u located ?", "We're located at 475 El Camino Real, Millbrae, CA 94030."),
                             ("what are your office hours?", "We're open Monday-Friday, 9 AM to 6 PM.")):
            with self.subTest(lead=lead):
                conv = self.conv("CA")
                reply = self.lead_says(conv, lead, reply=answer, needs_human=True, reason=SALES, intent="answer")
                self.assertEqual(reply, answer)
                self.assertNotEqual(conv.status, Conversation.Status.NEEDS_HUMAN)

    def test_a_sales_question_still_goes_to_an_agent(self, _):
        for lead, answer in (("how much would it cost?", "We have some great rates for you today!"),
                             ("do you cover boats?", "Yes, we can help with boat insurance too!"),
                             ("can I talk to someone?", "Sure thing, happy to help with that today!")):
            with self.subTest(lead=lead):
                reply = self.lead_says(self.conv("CA"), lead, reply=answer, needs_human=True, reason=SALES,
                                       intent="answer")
                self.assertNotEqual(reply, answer)
                self.assertIn("agent", reply.lower())


@patch("scheduling.calls.can_call_now", return_value=(True, ""))
class PlainYesNamesNoTimeTests(AgentHelpTestCase):
    def test_a_time_the_reader_made_up_is_ignored(self, _):
        """Live replay, Isaias: "Yes" to "An agent will call you in the next few minutes" was read as the time it was,
        which had just passed, so the reply was 'Just to confirm, is 3:04 PM tomorrow (Fri, Dec 4) good for you?'"""
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW_OR_LATER)
        Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.INBOUND,
                               sender_type=Message.SenderType.CUSTOMER, body="Ok", status=Message.Status.RECEIVED)
        self.ours(conv, "Great! An agent will call you in the next few minutes.")
        today = timezone.now().astimezone(LA).date().isoformat()
        self.lead_says(conv, "Yes", reply="Perfect!", needs_human=True, reason="Wants a call",
                       read={"date": today, "time": "16:47", "their_words": ""})          # nobody said 4:47
        proposal = self.last_output(conv).get("call_proposal")
        times = list(CalendarEvent.objects.filter(conversation=conv).values_list("start_at", flat=True))
        times += [datetime.fromisoformat(proposal)] if proposal else []
        self.assertFalse([t for t in times if t.astimezone(LA).minute == 47], times)    # booked slots are :00/:15...


@patch("scheduling.calls.can_call_now", return_value=(True, ""))
class CallNowOfferTests(AgentHelpTestCase):
    """When an agent can call right now, a call offer asks "now, or is another time better?" (live: that question got
    "Now" / "Yes" and an instant call from Alexander, Kevin and ranjit; "What time works?" leaves the lead to pick)."""
    OFFER = "Got it! Want a licensed agent to call you with options? What time works?"
    LATER_OFFER = "No problem! What time works best for a quick call with our agent?"

    def test_what_time_works_becomes_call_now(self, _):
        for gemma, expected in (
                (self.OFFER, f"Got it! {CALL_NOW_QUESTION}"),
                ("That's great to hear! Would you like a licensed agent to give you a call?",
                 f"That's great to hear! {CALL_NOW_QUESTION}")):
            with self.subTest(gemma=gemma):
                self.assertEqual(self.lead_says(self.conv("CA"), "Yes", reply=gemma), expected)

    def test_a_yes_to_it_rings_the_team(self, _):
        conv = self.conv("CA")
        self.lead_says(conv, "Yes", reply=self.OFFER)
        self.lead_says(conv, "yes", reply="Great!", webhook=True)
        self.assertTrue(CalendarEvent.objects.get(conversation=conv).urgent)

    def test_left_alone(self, can_now):
        named = "Would 9 AM tomorrow (Fri, Dec 18) work for a quick call with our agent, or is another time better?"
        self.assertEqual(self.lead_says(self.conv("CA"), "Yes", reply=named), named)            # it names a time
        for mixed in ("I'm an AI assistant for Pacific Haven, want a licensed agent to call you? What time works?",
                      "Great! Since you're looking for coverage for your 2022 Nissan Kicks, want a licensed agent to "
                      "call you with options? What time works?"):
            self.assertEqual(self.lead_says(self.conv("CA"), "Yes", reply=mixed), mixed)    # nothing else is lost
        self.assertEqual(self.lead_says(self.conv("CA"), "I'm in Millbrae", reply="Thanks, good to know!"),
                         "Thanks, good to know!")                                                 # not a call offer
        for later in ("Another time", "later please", "not right now"):                  # they said not now
            self.assertEqual(self.lead_says(self.conv("CA"), later, reply=self.LATER_OFFER),
                             self.LATER_OFFER)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW_QUESTION)                                       # we already offered now
        self.assertEqual(self.lead_says(conv, "hmm", reply=self.OFFER), self.OFFER)
        reply = self.lead_says(self.conv("CA"), "at work rn", reply=self.OFFER)
        self.assertNotIn("now", reply.lower())                                                    # busy right now
        can_now.return_value = (False, "our agents aren't available right now")
        self.assertNotIn("call you now", self.lead_says(self.conv("CA"), "Yes", reply=self.OFFER))  # nobody can

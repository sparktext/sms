"""Live chat (Dec 23): "Want a licensed agent to call you now, or is another time better?" / "let me check" /
"Just let me know when you're ready and we can set that up." / "what about 2" got "Are you asking about 2 vehicles?",
and when Gemma did book the call, the "Call booked" banner and the yellow bar only changed after a page refresh."""
from datetime import datetime, timedelta
from datetime import time as time_cls
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from messaging.ai.fake_client import FakeAIClient
from messaging.ai.pipeline import _asks_about_call, _last_ask_was_about_call, process_ai_job
from messaging.models import AIAssistantConfig, AIJob, Conversation, Message
from scheduling import calls
from scheduling.models import CalendarEvent
from scheduling.tests_calls import LA, Base

CALL_NOW = "Want a licensed agent to call you now, or is another time better?"
WHEN_READY = "No problem! Just let me know when you're ready and we can set that up."


class ChatTests(Base):
    def setUp(self):
        super().setUp()
        AIAssistantConfig.objects.create(organization=self.org, business_name="Pacific Test",
                                         mode=AIAssistantConfig.Mode.AUTO)
        patcher = patch("scheduling.calls.can_call_now", return_value=(False, "our agents aren't available"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.chat_events = []           # what open chat pages were told: (conversation_id, payload)
        patcher = patch("messaging.ws_broadcast.broadcast_chat_event",
                        side_effect=lambda cid, payload: self.chat_events.append((cid, payload)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def at_clock(self, hour, minute=0):
        target = datetime.combine(timezone.now().astimezone(LA).date(), time_cls(hour, minute), tzinfo=LA)
        offset = target - timezone.now()
        real_now = timezone.now
        patcher = patch("django.utils.timezone.now", side_effect=lambda: real_now() + offset)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ours(self, conv, body):
        Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.OUTBOUND,
                               sender_type=Message.SenderType.AI, status=Message.Status.DELIVERED, body=body)

    def theirs(self, conv, body, reply, read=None, needs_human=False, reason=""):
        msg = Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.INBOUND,
                                     sender_type=Message.SenderType.CUSTOMER, body=body,
                                     status=Message.Status.RECEIVED)
        FakeAIClient.push_response({"reply": reply, "intent": "answer", "collected": {}, "needs_human": needs_human,
                                    "handoff_reason": reason or None, "checks": {}})
        if read is not None:
            FakeAIClient.push_response({"wants_call": True, "date": "", "time": "", "part_of_day": "", "asap": False,
                                        "their_words": "", "day_said": False, "am_pm_said": False, **read})
        process_ai_job(AIJob.objects.create(conversation=conv, trigger_message=msg, status=AIJob.Status.PENDING,
                                            run_after=timezone.now()))
        conv.refresh_from_db()

    def banner_pushes(self, conv):
        return [p for cid, p in self.chat_events if cid == conv.id and p.get("event") == "call_banner"]


class TimeAfterLetMeKnowTests(ChatTests):
    def test_what_about_2_after_let_me_know_when_youre_ready_books_2_pm(self):
        self.at_clock(10)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        self.ours(conv, WHEN_READY)                         # "let me check" got this: no "?" in it
        self.theirs(conv, "what about 2", "Are you asking about 2 vehicles or something else?",
                    read={"time": "14:00", "their_words": "2"}, needs_human=True, reason="Wants a call at 2")
        event = CalendarEvent.objects.get(conversation=conv)
        local = event.start_at.astimezone(LA)
        self.assertEqual((local.date(), local.hour, local.minute), (timezone.now().astimezone(LA).date(), 14, 0))
        reply = Message.objects.filter(conversation=conv, sender_type=Message.SenderType.AI).latest("created_at").body
        self.assertNotIn("vehicles", reply)

    def test_friendly_texts_after_the_call_question_dont_hide_it(self):
        self.at_clock(10)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        for body in ["Sure, take your time!", "No rush at all.", "We're here whenever you're ready."]:
            self.ours(conv, body)
        self.theirs(conv, "what about 2", "Great!", read={"time": "14:00", "their_words": "2"},
                    needs_human=True, reason="Wants a call at 2")
        self.assertEqual(CalendarEvent.objects.get(conversation=conv).start_at.astimezone(LA).hour, 14)

    def test_another_question_after_the_call_offer_means_2_answers_it(self):
        self.at_clock(10)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        self.ours(conv, "Sure! Meanwhile, how many vehicles are on the policy?")
        self.theirs(conv, "2", "Thanks!")            # no time reading queued: the reader must not be asked
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertFalse(_last_ask_was_about_call(conv, None))

    def test_asking_about_the_call_again_later_counts_again(self):
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        self.ours(conv, "How many vehicles are on the policy?")
        self.ours(conv, "Got it, 2 vehicles. Let us know when works best for the call.")
        self.assertTrue(_last_ask_was_about_call(conv, None))
        self.ours(conv, "Let me know if you have any questions!")
        self.assertFalse(_last_ask_was_about_call(conv, None))

    def test_our_call_offer_two_texts_back_still_counts(self):
        self.at_clock(10)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        self.ours(conv, "Sure, take your time!")
        self.theirs(conv, "3 works", "Great!", read={"time": "15:00", "their_words": "3"},
                    needs_human=True, reason="Wants a call at 3")
        self.assertEqual(CalendarEvent.objects.get(conversation=conv).start_at.astimezone(LA).hour, 15)

    def test_a_number_after_unrelated_texts_is_not_read_as_a_time(self):
        self.at_clock(10)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        self.ours(conv, "Thanks! How many vehicles are on the policy?")
        self.ours(conv, "Got it. Who is your current insurer?")
        self.theirs(conv, "2", "Thanks!")            # no time reading queued: the reader must not be asked
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())

    def test_which_of_our_texts_ask_about_the_call(self):
        for text in [WHEN_READY.lower(), "let us know when works best.", CALL_NOW.lower(), "what time works?"]:
            self.assertTrue(_asks_about_call(text), text)
        for text in ["thanks! how many vehicles are on the policy?", "got it, i'll let you know."]:
            self.assertFalse(_asks_about_call(text), text)


class LiveCallBannerTests(ChatTests):
    def test_gemma_booking_tells_the_open_chat_to_update_its_banner(self):
        self.at_clock(10)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        self.theirs(conv, "2 oclock", "Got it!", read={"time": "14:00", "their_words": "2 oclock"},
                    needs_human=True, reason="Wants a call at 2")
        self.assertTrue(self.banner_pushes(conv))
        # what the page then fetches: the banner in the viewer's time and the yellow bar's text
        self.client.force_login(self.agent)
        data = self.client.get(reverse("messaging:call_banner", args=[conv.id])).json()
        event = CalendarEvent.objects.get(conversation=conv)
        self.assertEqual(data["call"]["event_id"], event.id)
        self.assertIn("today at 2:00 PM", data["call"]["text"])
        self.assertTrue(data["call"]["by_ai"])
        self.assertEqual(data["status"], Conversation.Status.NEEDS_HUMAN)

    def test_a_new_booking_replaces_the_old_stage_line_in_the_yellow_bar(self):
        # Live: after "Talked", Gemma booked a new call but the bar still said "🏷️ Talked (info@...)"
        self.at_clock(10)
        conv = self.conv("CA", assigned=self.agent, status=Conversation.Status.NEEDS_HUMAN)
        conv.handoff_reason = "🏷️ Talked (Aaron)"
        conv.save()
        self.ours(conv, CALL_NOW)
        self.theirs(conv, "2 oclock", "Got it!", read={"time": "14:00", "their_words": "2 oclock"},
                    needs_human=True, reason="Wants a call at 2")
        conv.refresh_from_db()
        self.assertTrue(conv.handoff_reason.startswith("Wants a call - booked for"), conv.handoff_reason)
        self.assertIn("2:00 PM", conv.handoff_reason)

    def test_any_booking_or_call_note_pushes_the_banner(self):
        conv = self.conv("CA", assigned=self.agent)
        calls.book_call(contact=conv.contact, user=self.agent, conversation=conv,
                        start=timezone.now() + timedelta(hours=2))
        self.assertEqual(len(self.banner_pushes(conv)), 1)
        calls.post_chat_note(conv, "📞 Called")
        self.assertEqual(len(self.banner_pushes(conv)), 2)

    def test_no_call_hides_the_banner_and_other_orgs_cannot_read_it(self):
        conv = self.conv("CA")
        self.client.force_login(self.agent)
        self.assertIsNone(self.client.get(reverse("messaging:call_banner", args=[conv.id])).json()["call"])
        from core.models import Organization, User
        other = Organization.objects.create(name="Other", slug="other-org")
        stranger = User.objects.create_user(email="x@other.test", password="pw-123456789", organization=other)
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(reverse("messaging:call_banner", args=[conv.id])).status_code, 404)


class TimeMinutesAwayTests(ChatTests):
    """Live (Dec 23, 3:07 AM, a test number): "make it 3.10 am" booked 3:10 AM tomorrow and "3.05" became 3:05 PM: a
    time under 5 minutes away counted as passed. A time still ahead is today; one that has passed is the next day."""

    def read(self, hour, minute, said, am_pm_said=True):
        now = datetime.combine(timezone.now().astimezone(LA).date(), time_cls(hour, minute), tzinfo=LA)
        moment, how = calls.resolve_call_time({"time": said, "am_pm_said": am_pm_said}, "America/Los_Angeles",
                                              now=now, org=self.org)
        return moment.astimezone(LA), now.date()

    def test_a_time_minutes_away_is_today(self):
        moment, today = self.read(3, 7, "03:10")                        # "3.10 am" at 3:07 AM
        self.assertEqual((moment.date(), moment.hour, moment.minute), (today, 3, 10))
        moment, today = self.read(14, 57, "15:00")                      # "3pm" at 2:57 PM
        self.assertEqual((moment.date(), moment.hour), (today, 15))
        moment, today = self.read(14, 57, "03:00", am_pm_said=False)    # "3" at 2:57 PM
        self.assertEqual((moment.date(), moment.hour), (today, 15))

    def test_a_time_that_has_passed_is_the_next_day(self):
        moment, today = self.read(3, 6, "03:05")                        # "3.05 am" at 3:06 AM
        self.assertEqual((moment.date(), moment.hour, moment.minute), (today + timedelta(days=1), 3, 5))
        moment, today = self.read(15, 1, "15:00")                       # "3pm" at 3:01 PM
        self.assertEqual((moment.date(), moment.hour), (today + timedelta(days=1), 15))

    def test_3pm_said_at_2_57_books_today_straight_away(self):
        self.at_clock(14, 57)
        conv = self.conv("CA")
        self.ours(conv, CALL_NOW)
        self.theirs(conv, "3pm works", "Great!", read={"time": "15:00", "their_words": "3pm", "am_pm_said": True},
                    needs_human=True, reason="Wants a call at 3pm")
        local = CalendarEvent.objects.get(conversation=conv).start_at.astimezone(LA)
        self.assertEqual((local.date(), local.hour), (timezone.now().astimezone(LA).date(), 15))


class MoveBookedCallTimeOnlyTests(ChatTests):
    """Live (Dec 23, 3:11 AM): a call booked for 3:10 AM, "make it 3.20" got "Just to confirm, is 3:20 AM today?"."""

    def booked_at(self, conv, hour, minute=0, day=0):
        start = datetime.combine(timezone.now().astimezone(LA).date() + timedelta(days=day), time_cls(hour, minute),
                                 tzinfo=LA)
        return calls.book_call(contact=conv.contact, user=self.agent, conversation=conv, start=start,
                               source=CalendarEvent.Source.AI)[0]

    def test_a_new_time_today_moves_the_booked_call_straight_away(self):
        self.at_clock(7)
        conv = self.conv("CA", assigned=self.agent, status=Conversation.Status.NEEDS_HUMAN)
        event = self.booked_at(conv, 10)
        self.ours(conv, "You're all set for a call at 10 AM today!")
        self.theirs(conv, "make it 8.30", "Sure!", read={"time": "08:30", "their_words": "8.30"},
                    needs_human=True, reason="Wants a call at 8:30")
        event.refresh_from_db()
        local = event.start_at.astimezone(LA)
        self.assertEqual((local.date(), local.hour, local.minute), (timezone.now().astimezone(LA).date(), 8, 30))
        self.assertFalse(conv.ai_replies.order_by("-created_at").first().parsed_output.get("call_proposal"))
        reply = Message.objects.filter(conversation=conv, sender_type=Message.SenderType.AI).latest("created_at").body
        self.assertNotIn("just to confirm", reply.lower())

    def test_a_new_time_for_a_call_booked_tomorrow_is_still_checked(self):
        self.at_clock(7)
        conv = self.conv("CA", assigned=self.agent, status=Conversation.Status.NEEDS_HUMAN)
        event = self.booked_at(conv, 10, day=1)
        self.ours(conv, "You're all set for a call at 10 AM tomorrow!")
        self.theirs(conv, "make it 8.30", "Sure!", read={"time": "08:30", "their_words": "8.30"},
                    needs_human=True, reason="Wants a call at 8:30")
        event.refresh_from_db()
        self.assertEqual(event.start_at.astimezone(LA).hour, 10)          # not moved yet: asked first
        self.assertTrue(conv.ai_replies.order_by("-created_at").first().parsed_output.get("call_proposal"))


class ColdOpenerTests(ChatTests):
    """Live (Dec 23): the lead texted "hh" first and got "Hi Arjun! It's the team at Pacific Haven Insurance. Want a
    licensed agent to call you now, or is another time better?"."""
    OPENER = "This is Pacific Test. We help with home, auto, condo insurance and more. How can I help you today?"

    def conv(self, *args, **kwargs):
        conv = super().conv(*args, **kwargs)
        conv.contact.source = "inbound"                       # they texted us first: a new number
        conv.contact.save()
        return conv

    def test_a_lead_from_a_form_keeps_gemmas_reply(self):
        conv = super().conv("CA")                               # added by import / the API: we know what they want
        self.gemma_offers_call(conv, "hh")
        self.assertNotIn("How can I help you today", self.last_reply(conv))

    def last_reply(self, conv):
        return Message.objects.filter(conversation=conv, sender_type=Message.SenderType.AI).latest("created_at").body

    def gemma_offers_call(self, conv, text):
        self.theirs(conv, text, "Hi Maria! It's the team at Pacific Test. Want a licensed agent to give you a quick "
                                "call with options? What time works?")

    def test_a_lead_who_texts_first_gets_who_we_are_and_how_can_we_help(self):
        conv = self.conv("CA")
        self.gemma_offers_call(conv, "hh")
        self.assertEqual(self.last_reply(conv), f"Hi Maria! {self.OPENER}")
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())

    def test_no_first_name_says_hi_there(self):
        conv = self.conv("CA")
        conv.contact.first_name = ""
        conv.contact.save()
        self.gemma_offers_call(conv, "hello")
        self.assertEqual(self.last_reply(conv), f"Hi there! {self.OPENER}")

    def test_a_reply_to_our_campaign_keeps_its_own_opener(self):
        conv = self.conv("CA")
        Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.OUTBOUND,
                               sender_type=Message.SenderType.CAMPAIGN, status=Message.Status.DELIVERED,
                               body="Hi Maria, Pacific Test. Your auto insurance quote request came in.")
        self.gemma_offers_call(conv, "hh")
        self.assertNotIn("How can I help you today", self.last_reply(conv))

    def test_a_first_text_that_says_what_they_want_gets_gemmas_answer(self):
        conv = self.conv("CA")
        self.theirs(conv, "hi i need auto insurance for my car", "Hi Maria! We can help with auto insurance. Want a "
                                                                 "licensed agent to call you with options?")
        self.assertNotIn("How can I help you today", self.last_reply(conv))

    def test_a_first_question_or_statement_keeps_gemmas_answer(self):
        for text, answer in [("what are your office hours?", "We're open Monday-Friday, 9 AM to 6 PM."),
                             ("I have no camry", "Got it, thanks for letting us know!")]:
            conv = self.conv("CA")
            self.theirs(conv, text, answer)
            self.assertEqual(self.last_reply(conv), answer, text)

    def test_who_is_this_gets_the_opener(self):
        conv = self.conv("CA")
        self.gemma_offers_call(conv, "who is this??")
        self.assertEqual(self.last_reply(conv), f"Hi Maria! {self.OPENER}")

    def test_only_the_first_reply(self):
        conv = self.conv("CA")
        self.gemma_offers_call(conv, "hh")
        self.theirs(conv, "ok", "Great! Anything I can help with?")
        self.assertEqual(self.last_reply(conv), "Great! Anything I can help with?")

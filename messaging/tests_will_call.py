"""A lead who says they'll call us gets our number, and their agent is told whose call to expect."""
from datetime import time
from importlib import import_module
from unittest.mock import patch

from django.test import SimpleTestCase

from core.models import Organization, default_slack_events
from messaging.models import Conversation, Message, PhoneNumber
from messaging.views_webhooks import _handle_inbound_sms
from messaging.will_call import ASKS_NUMBER, WILL_CALL, answer_hours, intent, our_number, pretty
from scheduling.models import CalendarEvent
from scheduling.tests_agent_help import AgentHelpTestCase

KNOWLEDGE = "Open 9-6. Fax: 415-379-6999. Phone: 415-379-6901 (direct), 415-379-6900 (office line)."
NO_NUMBER = "No problem at all! Just give us a call whenever you're ready and we'll be happy to help."
DONT_CALL = "Don't call us we'll call you !"


class WordingTests(SimpleTestCase):
    def test_theyll_call(self):
        for text in (DONT_CALL, "I’ll call you later", "ill call u", "I will call you back", "I'll give you a call tomorrow",
                     "I'll call when I get home", "im gonna call you", "let me call you after work", "I'll call back",
                     "We will call", "I'd rather call you"):
            self.assertEqual(intent(text), WILL_CALL, text)

    def test_they_ask_for_a_number(self):
        for text in ("can I call you?", "what's your number", "What is your phone number?", "what number can I call",
                     "is there a number I can call?", "Can I call now?", "send me your number", "whats the best number",
                     "should i call?"):
            self.assertEqual(intent(text), ASKS_NUMBER, text)

    def test_neither(self):
        for text in ("call me at 5", "I'll call my insurance first", "I will call the police", "can you call me?",
                     "my policy number is 12", "what's my policy number", "not interested, I'll call you if I am",
                     "you have the wrong number", "I won't call you", "yes", "text me", "I have your number"):
            self.assertEqual(intent(text), "", text)

    def test_pretty(self):
        self.assertEqual([pretty(n) for n in ("+14153796901", "(415) 379-6901", "4153796901")], ["415-379-6901"] * 3)


class WhichNumberTests(AgentHelpTestCase):
    def test_company_profile_then_our_texts_then_the_ai_knowledge_then_none(self):
        conv = self.conv("CA")
        self.assertEqual(our_number(conv), "")
        self.config.knowledge = KNOWLEDGE
        self.config.save()
        self.assertEqual(our_number(conv), "415-379-6901")                       # not the fax
        self.ours(conv, "Hi Eric. Your quote is ready. Call 4153796902 or reply 1. Reply STOP to opt out.")
        self.assertEqual(our_number(conv), "415-379-6902")                       # what we already told them
        self.org.support_phone = "(415) 379-6903"
        self.org.save()
        conv.refresh_from_db()
        self.assertEqual(our_number(conv), "415-379-6903")

    def test_never_the_number_we_text_from_theirs_or_another_companys(self):
        conv = self.conv("CA")
        line = PhoneNumber.objects.filter(organization=self.org).first()
        self.config.knowledge = f"Text us: {pretty(line.e164)}. Progressive claims: 800-776-4737."
        self.config.save()
        self.ours(conv, f"Is {pretty(conv.contact.phone)} right? Call Progressive at 800-776-4737 for that.")
        self.ours(conv, f"We'll call {conv.contact.phone}")
        self.assertEqual(our_number(conv), "")


class ReplyTests(AgentHelpTestCase):
    def setUp(self):
        super().setUp()
        self.org.support_phone = "415-379-6901"
        self.org.save()

    def test_eric_gets_the_number_and_the_hours(self):
        self.org.call_start, self.org.call_end = time(9), time(18)
        self.org.save()
        conv = self.conv("CA")
        self.ours(conv, "Just tell me your preferred time for a quick call.")
        reply = self.lead_says(conv, DONT_CALL, reply=NO_NUMBER)
        self.assertIn("415-379-6901", reply)
        self.assertRegex(reply, r"(every day|Monday-\w+) 9 AM-6 PM")
        self.assertEqual(conv.status, Conversation.Status.OPEN)

    def test_the_default_hours_arent_given_as_office_hours(self):
        self.org.call_start, self.org.call_end = time(8), time(21)                # what every workspace starts with
        self.org.save()
        reply = self.lead_says(self.conv("CA"), DONT_CALL, reply=NO_NUMBER)
        self.assertIn("415-379-6901", reply)
        self.assertNotIn("9 PM", reply)

    def test_office_hours_in_the_ai_knowledge_come_first_in_the_leads_time(self):
        self.org.call_start, self.org.call_end = time(8), time(21)
        self.org.save()
        for written in ("Monday-Friday 9:00 AM - 6:00 PM. Closed Saturday", "Mon to Fri: 9am-6pm"):
            self.config.knowledge = f"Office hours: {written}."
            self.config.save()
            self.assertEqual(answer_hours(self.conv("CA")), "Monday-Friday 9 AM-6 PM")
            self.assertEqual(answer_hours(self.conv("NY")), "Monday-Friday 12 PM-9 PM your time")
        self.assertIn("Monday-Friday 9 AM-6 PM", self.lead_says(self.conv("CA"), DONT_CALL, reply=NO_NUMBER))

    def test_gemmas_own_words_are_kept(self):
        conv = self.conv("CA")
        with patch("messaging.ai.pipeline.answer_hours", return_value="Monday-Friday 9 AM-6 PM"):
            own = "Sounds good! We're at 415-379-6901, Mon-Fri 9am to 6pm."
            self.assertEqual(self.lead_says(conv, "I'll call you later", reply=own), own)
            wrong = self.lead_says(conv, "ok I'll call you", reply="Great! Call us at 415-555-1234, 9 AM-6 PM.")
        self.assertIn("415-379-6901", wrong)
        self.assertNotIn("555-1234", wrong)

    def test_calling_us_at_three_books_nothing(self):
        conv = self.conv("CA")
        self.ours(conv, "Want a licensed agent to call you with options? What time works?")
        self.assertIn("415-379-6901", self.lead_says(conv, "I'll call you tomorrow at 3pm", reply="Great, talk then!",
                                                     needs_human=True, reason="Wants a call"))
        self.assertFalse(CalendarEvent.objects.filter(conversation=conv).exists())

    def test_cancelling_a_booked_call_to_call_us(self):
        from scheduling import calls
        conv = self.conv("CA", assigned=self.agent)
        event, _ = calls.book_call(contact=conv.contact, user=self.agent, start=self.tomorrow_at(10), conversation=conv)
        reply = self.lead_says(conv, "please cancel the call, I'll call you", reply="Sure!")
        self.assertIn("cancel", reply)
        self.assertIn("415-379-6901", reply)
        event.refresh_from_db()
        self.assertEqual(event.status, CalendarEvent.Status.CANCELLED)

    def test_no_number_anywhere_never_says_call_us(self):
        self.org.support_phone = ""
        self.org.save()
        conv = self.conv("CA")
        reply = self.lead_says(conv, DONT_CALL, reply=NO_NUMBER)
        self.assertIn("whenever you're ready", reply)
        self.assertNotIn("give us a call", reply)
        self.assertEqual(conv.status, Conversation.Status.OPEN)
        reply = self.lead_says(conv, "what's your number?", reply="It's 415-555-1234!")
        self.assertEqual(reply, "Sure! A team member will text you the best number to call.")
        self.assertEqual(conv.status, Conversation.Status.NEEDS_HUMAN)            # ...so a person does
        self.assertIn("number to call", conv.handoff_reason)


class AgentAlertTests(AgentHelpTestCase):
    def setUp(self):
        super().setUp()
        self.org.support_phone = "415-379-6901"
        self.org.save()
        self.lead = self.conv("CA", assigned=self.agent)
        self.phone = self.lead.phone_number
        self.slacked = []
        p = patch("core.slack.notify", side_effect=lambda org, key, title, lines=(), *a, **k: self.slacked.append(
            (key, title, [x for x in lines if x])))
        p.start()
        self.addCleanup(p.stop)

    def text_in(self, body, sid):
        return _handle_inbound_sms(self.lead.contact.phone, self.phone.e164, body, sid, "twilio")

    def notes(self):
        return list(Message.objects.filter(conversation=self.lead, sender_type=Message.SenderType.SYSTEM,
                                           body__startswith="📞 Watch").values_list("body", flat=True))

    def alerts(self):
        return [s for s in self.slacked if s[0] == "lead_will_call"]

    def test_a_note_and_one_alert_with_the_leads_number(self):
        self.text_in(DONT_CALL, "SM_w1")
        shown = f"+1 {pretty(self.lead.contact.phone)}"
        [note] = self.notes()
        self.assertIn(shown, note)
        [(_, title, lines)] = self.alerts()
        self.assertIn("says they will call", title)
        self.assertEqual(lines[0], f"Watch for a call from {shown}")
        self.assertIn(self.agent.get_full_name() or self.agent.email, lines[2])
        self.text_in("I'll call you tomorrow", "SM_w2")                           # said again: no second alert
        self.assertEqual((len(self.notes()), len(self.alerts())), (1, 1))

    def test_no_number_set_tells_the_agent(self):
        self.org.support_phone = ""
        self.org.save()
        self.text_in("what's your number?", "SM_w3")
        self.assertIn("Company Profile", self.notes()[0])
        self.assertIn("Company Profile", self.alerts()[0][2][-1])

    def test_not_for_other_texts(self):
        for i, body in enumerate(("can you call me?", "text me", "STOP", "not interested")):
            self.text_in(body, f"SM_n{i}")
        self.assertEqual((self.notes(), self.alerts()), ([], []))

    def test_calling_us_right_now_doesnt_ring_our_agents(self):
        self.text_in("Can I call you right now?", "SM_w4")
        self.assertFalse(CalendarEvent.objects.filter(conversation=self.lead).exists())
        self.assertEqual(len(self.alerts()), 1)

    def test_existing_workspaces_get_the_alert_unless_slack_is_off(self):
        on = Organization.objects.create(name="On", slug="wc-on", slack_events=["hot_lead"])
        off = Organization.objects.create(name="Off", slug="wc-off", slack_events=[])
        from django.apps import apps
        import_module("core.migrations.0024_slack_lead_will_call").add_will_call(apps, None)
        on.refresh_from_db()
        off.refresh_from_db()
        self.assertEqual((on.slack_events, off.slack_events), (["hot_lead", "lead_will_call"], []))
        self.assertIn("lead_will_call", default_slack_events())

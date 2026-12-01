"""Translating a chat for a team member who doesn't speak the lead's language."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from contacts.models import Contact
from core.models import Organization, User
from messaging.ai import FakeAIClient
from messaging.models import Conversation, Message, PhoneNumber
from messaging.translation import reading_language, translation_hint

PW = "pw-123456789"
AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


@override_settings(AI_CLIENT="fake", MESSAGING_PROVIDER="fake")
class TranslateChatTests(TestCase):
    def setUp(self):
        FakeAIClient.reset()
        self.org = Organization.objects.create(name="Pacific", slug="pacific")
        self.agent = User.objects.create_user(email="a@p.test", password=PW, role=User.Role.AGENT,
                                              organization=self.org, languages=["en"])
        phone = PhoneNumber.objects.create(organization=self.org, e164="+16505550100", is_default=True)
        contact = Contact.objects.create(organization=self.org, phone="+16505550001")
        self.conv = Conversation.objects.create(organization=self.org, contact=contact, phone_number=phone)
        self.client.force_login(self.agent)

    def msg(self, body, sender=Message.SenderType.CUSTOMER):
        direction = Message.Direction.INBOUND if sender == Message.SenderType.CUSTOMER else Message.Direction.OUTBOUND
        return Message.objects.create(conversation=self.conv, organization=self.org, body=body,
                                      direction=direction, sender_type=sender)

    def translate(self, *msgs):
        return self.client.post(f"/inbox/{self.conv.id}/translate/", {"ids": [m.id for m in msgs]}, **AJAX)

    def test_translates_the_leads_text_and_saves_it(self):
        m = self.msg("Hola, quiero un seguro para mi carro")
        FakeAIClient.push_response("Hi, I want insurance for my car")
        r = self.translate(m)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["translations"][str(m.id)]["text"], "Hi, I want insurance for my car")
        self.assertEqual(data["translations"][str(m.id)]["from_label"], "Spanish")
        m.refresh_from_db()
        self.assertEqual(m.translations, {"en": "Hi, I want insurance for my car"})
        self.assertEqual(m.body, "Hola, quiero un seguro para mi carro")      # the original never changes
        prompt = FakeAIClient.calls[-1]["system_prompt"]
        self.assertIn("from Spanish to English", prompt)

    def test_second_time_uses_the_saved_translation(self):
        m = self.msg("Hola, gracias")
        FakeAIClient.push_response("Hello, thanks")
        self.translate(m)
        calls = len(FakeAIClient.calls)
        r = self.translate(m)
        self.assertEqual(r.json()["translations"][str(m.id)]["text"], "Hello, thanks")
        self.assertEqual(len(FakeAIClient.calls), calls)

    def test_texts_already_in_my_language_and_system_notes_are_skipped(self):
        english = self.msg("Hi, I need a quote for my car")
        note = self.msg("Lead automatically assigned", sender=Message.SenderType.SYSTEM)
        r = self.translate(english, note)
        self.assertEqual(r.json()["translations"], {})
        self.assertEqual(FakeAIClient.calls, [])

    def test_ai_replies_in_the_leads_language_are_translated_too(self):
        m = self.msg("¿Cuál es su código postal?", sender=Message.SenderType.AI)
        FakeAIClient.push_response('"What is your zip code?"')
        self.assertEqual(self.translate(m).json()["translations"][str(m.id)]["text"], "What is your zip code?")

    def test_ai_server_down_gives_a_clear_error(self):
        m = self.msg("Hola, gracias")
        FakeAIClient.push_response(RuntimeError("connection refused"))
        r = self.translate(m)
        self.assertEqual(r.status_code, 503)
        self.assertIn("isn't available", r.json()["message"])
        m.refresh_from_db()
        self.assertEqual(m.translations, {})

    def test_cannot_translate_another_workspaces_chat(self):
        other = Organization.objects.create(name="Other", slug="other")
        intruder = User.objects.create_user(email="x@o.test", password=PW, organization=other)
        self.client.force_login(intruder)
        self.assertEqual(self.translate(self.msg("Hola")).status_code, 404)

    @patch("messaging.translation._ai_translate", return_value="Hello")
    def test_reads_in_their_own_language_when_they_dont_speak_english(self, fake):
        self.agent.languages = ["es"]
        self.agent.save()
        m = self.msg("Bonjour, je voudrais une assurance")
        r = self.translate(m)
        self.assertEqual(r.json()["target"], "es")
        self.assertEqual(fake.call_args.args[2:], ("fr", "es"))

    def test_reading_language(self):
        self.assertEqual(reading_language(User(languages=[])), "en")
        self.assertEqual(reading_language(User(languages=["es", "en"])), "en")
        self.assertEqual(reading_language(User(languages=["vi", "zh"])), "vi")

    def test_header_highlights_translate_when_agent_doesnt_speak_the_leads_language(self):
        self.msg("Hola, quiero un seguro para mi carro")
        self.assertEqual(translation_hint(self.conv, self.agent),
                         {"needed": True, "lead_label": "Spanish", "target_label": "English"})
        page = self.client.get(f"/inbox/{self.conv.id}/?ajax=1", **AJAX).content.decode()
        self.assertIn('id="translate-btn"', page)
        self.assertIn("Translate Spanish → English", page)

        self.agent.languages = ["en", "es"]
        self.agent.save()
        self.assertFalse(translation_hint(self.conv, self.agent)["needed"])

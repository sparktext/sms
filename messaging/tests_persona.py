"""The assistant's name by the lead's gender ({{ assistant_name }}, Gemma's name), kept for the whole chat; no name
when the campaign texts didn't show one."""
import importlib
import json

from django.apps import apps
from django.test import TestCase, override_settings

from campaigns.models import CampaignTemplate
from campaigns.services import render_campaign_message
from contacts.gender import gender_from_name, lead_gender
from contacts.models import Contact
from core.models import Organization, User
from messaging.ai.prompt import build_system_prompt
from messaging.models import AIAssistantConfig, Conversation, Message, PhoneNumber
from messaging.persona import assistant_name_for
from messaging.services import send_message


@override_settings(MESSAGING_PROVIDER="fake")
class AssistantNameTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific Test", slug="pacific-test")
        self.owner = User.objects.create_user(email="o@persona.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER)
        self.config = AIAssistantConfig.objects.create(organization=self.org, mode="auto", business_name="Pacific Test",
                                                       assistant_name="Emma", assistant_name_male_leads="Sofia",
                                                       assistant_name_female_leads="James")
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550800", is_active=True)

    def lead(self, first, phone, sms_status=Contact.SMSStatus.OPTED_IN, **fields):
        return Contact.objects.create(organization=self.org, phone=phone, first_name=first, sms_status=sms_status,
                                      custom_fields=fields)

    def test_gender_from_the_data_then_the_first_name(self):
        self.assertEqual(lead_gender(self.lead("Pat", "+14155550801", gender="M")), "male")
        detail = json.dumps({"person": {"firstName": "Ronda", "gender": "female"}})
        self.assertEqual(lead_gender(self.lead("Ronda", "+14155550802", detail=detail)), "female")
        self.assertEqual((gender_from_name("Maria"), gender_from_name("JOSE"), gender_from_name("Jordan"),
                          gender_from_name("Abelardo"), gender_from_name("")), ("female", "male", None, None, None))

    def test_the_tag_follows_the_gender_rule(self):
        text = "Hi {{ first_name }}, it's {{ assistant_name }} from Pacific Test."
        self.assertTrue(render_campaign_message(text, self.lead("Maria", "+14155550803"), self.org)
                        .startswith("Hi Maria, it's James from Pacific Test."))
        self.assertTrue(render_campaign_message(text, self.lead("Jose", "+14155550804"), self.org)
                        .startswith("Hi Jose, it's Sofia from Pacific Test."))
        self.assertTrue(render_campaign_message(text, self.lead("Jordan", "+14155550805"), self.org)
                        .startswith("Hi Jordan, it's Emma from Pacific Test."))           # no guess: default
        self.config.assistant_name_male_leads = ""
        self.config.save()
        self.org.refresh_from_db()
        self.assertIn("it's Emma", render_campaign_message(text, self.lead("Juan", "+14155550806"), self.org))

    def test_a_chat_keeps_its_name(self):
        maria = self.lead("Maria", "+14155550807")
        conv = Conversation.objects.create(organization=self.org, contact=maria, phone_number=self.phone)
        text = render_campaign_message("Hi {{ first_name }}, it's {{ assistant_name }}!", maria, self.org)
        send_message(conv, text, sender_type=Message.SenderType.CAMPAIGN)
        conv.refresh_from_db()
        self.assertEqual(conv.assistant_name, "James")
        self.config.assistant_name_female_leads = "Mike"                                 # renamed later
        self.config.save()
        self.assertEqual(assistant_name_for(maria, self.org, conv), "James")            # this chat keeps James
        new = self.lead("Ana", "+14155550808")
        self.assertEqual(assistant_name_for(new, AIAssistantConfig.objects.get(pk=self.config.pk).organization), "Mike")

    def test_chats_texted_before_names_keep_the_default(self):
        maria = self.lead("Maria", "+14155550809")
        conv = Conversation.objects.create(organization=self.org, contact=maria, phone_number=self.phone)
        Message.objects.create(conversation=conv, organization=self.org, direction="outbound", body="Hi, it's Emma",
                               sender_type=Message.SenderType.CAMPAIGN, status="delivered")
        self.assertEqual(assistant_name_for(maria, self.org, conv), "Emma")              # not suddenly James

    def test_a_campaign_without_a_name_leaves_the_chat_nameless(self):
        maria = self.lead("Maria", "+14155550812")
        conv = Conversation.objects.create(organization=self.org, contact=maria, phone_number=self.phone)
        send_message(conv, render_campaign_message("Hi {{ first_name }}, thanks for your quote request!", maria,
                                                   self.org), sender_type=Message.SenderType.CAMPAIGN)
        conv.refresh_from_db()
        self.assertEqual(conv.assistant_name, "")
        self.assertEqual(assistant_name_for(maria, self.org, conv), "")                  # not James
        send_message(conv, "Happy to help!", sender_type=Message.SenderType.AI)          # Gemma's reply: still none
        conv.refresh_from_db()
        self.assertEqual(conv.assistant_name, "")
        prompt = build_system_prompt(self.config, conv)
        self.assertIn("You have no personal name in this chat: never make one up", prompt)
        self.assertNotIn("Your name:", prompt)
        # A later campaign text that does name the assistant: from then on the chat has that name
        send_message(conv, render_campaign_message("{{ first_name }}, {{ assistant_name }} here again.", maria,
                                                   self.org), sender_type=Message.SenderType.CAMPAIGN)
        conv.refresh_from_db()
        self.assertEqual(conv.assistant_name, "James")

    def test_a_name_typed_into_the_text_counts(self):
        jose = self.lead("Jose", "+14155550813")                                         # male lead -> Sofia
        conv = Conversation.objects.create(organization=self.org, contact=jose, phone_number=self.phone)
        send_message(conv, "Hi Jose, it's Emma from Pacific Test!", sender_type=Message.SenderType.CAMPAIGN)
        conv.refresh_from_db()
        self.assertEqual(conv.assistant_name, "Emma")                                    # what he read, not Sofia

    def test_the_leads_own_name_isnt_taken_for_the_assistants(self):
        emma = self.lead("Emma", "+14155550814")                                         # lead named like the default
        conv = Conversation.objects.create(organization=self.org, contact=emma, phone_number=self.phone)
        send_message(conv, "Hi Emma, thanks for your request!", sender_type=Message.SenderType.CAMPAIGN)
        conv.refresh_from_db()
        self.assertEqual(conv.assistant_name, "")
        other = Conversation.objects.create(organization=self.org, contact=self.lead("Emma", "+14155550815"),
                                            phone_number=self.phone)
        send_message(other, "Hi Emma, it's Emma from Pacific Test!", sender_type=Message.SenderType.CAMPAIGN)
        other.refresh_from_db()
        self.assertEqual(other.assistant_name, "Emma")

    def test_a_chat_gemma_starts_uses_the_gender_name(self):
        maria = self.lead("Maria", "+14155550816")                                       # she texted first
        conv = Conversation.objects.create(organization=self.org, contact=maria, phone_number=self.phone)
        send_message(conv, "Hi! How can I help?", sender_type=Message.SenderType.AI)
        conv.refresh_from_db()
        self.assertEqual(conv.assistant_name, "James")

    def test_gemma_uses_the_chats_name_and_is_truthful_only_if_asked(self):
        maria = self.lead("Maria", "+14155550810")
        conv = Conversation.objects.create(organization=self.org, contact=maria, phone_number=self.phone,
                                           assistant_name="James")
        prompt = build_system_prompt(self.config, conv)
        self.assertIn("- Your name: James (from Pacific Test)", prompt)
        self.assertIn("answer truthfully: you're an AI assistant for Pacific Test", prompt)
        self.assertIn("Don't bring it up otherwise", prompt)
        self.assertNotIn("virtual assistant", prompt.lower())

    def test_settings_save_the_names(self):
        self.client.force_login(self.owner)
        self.client.post("/ai-assistant/", {"mode": "auto", "assistant_name": "", "assistant_name_male_leads": " Sofia ",
                                            "assistant_name_female_leads": "James"})
        self.config.refresh_from_db()
        self.assertEqual((self.config.assistant_name, self.config.assistant_name_male_leads,
                          self.config.assistant_name_female_leads), ("Emma", "Sofia", "James"))  # empty default -> Emma
        page = self.client.get("/ai-assistant/").content.decode()
        self.assertIn('name="assistant_name_female_leads"', page)

    def test_inbox_shows_the_chats_name(self):
        maria = self.lead("Maria", "+14155550811")
        conv = Conversation.objects.create(organization=self.org, contact=maria, phone_number=self.phone,
                                           assistant_name="James")
        self.client.force_login(self.owner)
        self.assertIn("Assistant: <strong", self.client.get(f"/inbox/{conv.id}/").content.decode())

    def test_migration_switches_emma_in_templates(self):
        a = CampaignTemplate.objects.create(organization=self.org, name="A",
                                            body="Hi {{ first_name }}, it's Emma, virtual assistant for Pacific Haven.")
        b = CampaignTemplate.objects.create(organization=self.org, name="B",
                                            body="Hi {{ first_name }}, Emma (virtual assistant) from Pacific Haven, x.")
        c = CampaignTemplate.objects.create(organization=self.org, name="C", body="Emma will call you.")
        importlib.import_module("messaging.migrations.0013_assistant_name_by_gender").use_assistant_name_tag(apps, None)
        for t in (a, b, c):
            t.refresh_from_db()
        self.assertEqual(a.body, "Hi {{ first_name }}, it's {{ assistant_name }} from Pacific Haven.")
        self.assertEqual(b.body, "Hi {{ first_name }}, {{ assistant_name }} from Pacific Haven, x.")
        self.assertEqual(c.body, "Emma will call you.")                                  # other wording untouched

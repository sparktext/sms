"""Offering Spanish or Chinese to a lead who struggles with English (messaging/language_offer.py)."""
from django.test import TestCase, override_settings
from django.utils import timezone

from contacts.models import Contact
from core.models import Organization, User
from messaging import language_offer as lo
from messaging.ai.fake_client import FakeAIClient
from messaging.ai.pipeline import process_ai_job
from messaging.models import AIAssistantConfig, AIJob, Conversation, Message, PhoneNumber

OFFER = "Happy to text in Español or 中文 too! Just reply ESPAÑOL or 中文."


@override_settings(MESSAGING_PROVIDER="fake", AI_CLIENT="fake")
class LanguageOfferTests(TestCase):
    def setUp(self):
        FakeAIClient.reset()
        self.org = Organization.objects.create(name="Lang Org", slug="lang-org")
        self.agent = User.objects.create_user(email="x@lang.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.AGENT, first_name="Xander", languages=["en", "es"])
        self.li = User.objects.create_user(email="li@lang.test", password="pw-123456789", organization=self.org,
                                           role=User.Role.AGENT, first_name="Li", languages=["en", "yue"])
        AIAssistantConfig.objects.create(organization=self.org, mode="auto")
        phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550600", is_active=True)
        self.lead = Contact.objects.create(organization=self.org, phone="+14155550601", first_name="Isaias",
                                           sms_status=Contact.SMSStatus.OPTED_IN)
        self.conv = Conversation.objects.create(organization=self.org, contact=self.lead, phone_number=phone)

    def says(self, text, hard=False, reply="Got it! What car do you drive?"):
        """The lead texts; Gemma (fake) answers with `reply` and judges their English as `hard`."""
        msg = Message.objects.create(conversation=self.conv, organization=self.org, direction="inbound", body=text,
                                     sender_type=Message.SenderType.CUSTOMER, status="received")
        FakeAIClient.push_response({"reply": reply, "intent": "answer", "collected": {}, "needs_human": False,
                                    "handoff_reason": None, "english_hard": hard})
        process_ai_job(AIJob.objects.create(conversation_id=self.conv.pk, trigger_message=msg, status="pending",
                                            run_after=timezone.now()))      # (loads the chat and settings fresh)
        FakeAIClient.canned_responses.clear()          # (unused when we asked their language instead of Gemma)
        self.conv.refresh_from_db()
        sent = (Message.objects.filter(conversation=self.conv, sender_type=Message.SenderType.AI)
                .order_by("-created_at").first())
        return sent.body if sent else ""

    def ai_texts(self, n):
        """Our last n texts to the lead, oldest first."""
        rows = (Message.objects.filter(conversation=self.conv, sender_type=Message.SenderType.AI)
                .order_by("-created_at", "-id").values_list("body", flat=True)[:n])
        return list(reversed(rows))

    def asked_gemma(self):
        call = [c for c in FakeAIClient.calls if "english_hard" in ((c.get("schema") or {}).get("properties") or {})
                or "ENGLISH CHECK" in c["system_prompt"]]
        return bool(call) and FakeAIClient.calls[-1] in call

    def notes(self):
        return list(Message.objects.filter(conversation=self.conv, sender_type=Message.SenderType.SYSTEM,
                                           body__startswith="🌐").values_list("body", flat=True))

    # --- when it's offered -------------------------------------------------------------------------------------

    def test_offered_after_two_hard_texts_once(self):
        self.assertEqual(self.says("I am. Need. It. Id. Card. Or. Driver lic.", hard=True),
                         "Got it! What car do you drive?")                            # one isn't enough
        self.assertTrue(self.asked_gemma())
        self.assertEqual(self.says("Yes car have. Nissan. Me. Sorry. Tell me", hard=True), OFFER)
        self.assertEqual(self.ai_texts(2), ["Got it! What car do you drive?", OFFER])   # its own text, after the reply
        self.assertEqual(self.notes(), ["🌐 Offered texting in Spanish or Chinese: English looked hard for the lead."])
        self.says("Card. Own. Me.", hard=True)
        self.assertFalse(self.asked_gemma())                                          # offered: no more checking
        self.assertNotIn("Español", self.says("Need quote now", hard=True))

    def test_offered_straight_away_if_they_say_their_english_isnt_good(self):
        for text in ("sorry my english no good", "My English is not good, I need insurance", "no hablo ingles"):
            Conversation.objects.filter(pk=self.conv.pk).update(language_offered_at=None, english_hard_texts=0)
            self.conv.refresh_from_db()
            if text == "no hablo ingles":
                continue                                    # (written in Spanish: Gemma just answers in Spanish)
            self.assertIn(OFFER, self.says(text), text)

    def test_the_offer_is_its_own_one_segment_text(self):
        self.says("sorry my english no good. i need insurance for car", reply="Sure! What car do you drive?")
        reply, offer = Message.objects.filter(conversation=self.conv, sender_type=Message.SenderType.AI).order_by("id")
        self.assertEqual((reply.body, offer.body), ("Sure! What car do you drive?", OFFER))
        self.assertLessEqual(len(offer.body), 70)            # 中文 makes an SMS hold 70 characters: one segment
        self.assertFalse(any(ord(c) > 0x7F and c not in "ñÑ" for c in reply.body))   # the reply stays plain text
        self.assertIsNotNone(self.conv.language_offered_at)

    def test_not_offered_when_the_reply_wasnt_sent_so_it_comes_next_time(self):
        Contact.objects.filter(pk=self.lead.pk).update(sms_status=Contact.SMSStatus.OPTED_OUT)
        self.says("sorry my english no good. i need insurance for car")
        self.assertEqual(self.ai_texts(5), [])
        self.assertIsNone(self.conv.language_offered_at)
        self.assertEqual(self.notes(), [])

    def test_suggest_mode_puts_the_offer_under_the_draft(self):
        AIAssistantConfig.objects.filter(organization=self.org).update(mode="suggest")
        self.says("sorry my english no good. i need insurance for car", reply="Sure! What car do you drive?")
        self.assertEqual(self.conv.ai_draft_reply, f"Sure! What car do you drive?\n\n{OFFER}")
        self.assertIsNotNone(self.conv.language_offered_at)

    def test_their_answer_after_the_offer_still_answers_our_question(self):
        from messaging.ai.pipeline import _accepted_call_offer, _last_outbound_text
        from messaging.reply_watch import just_thanks
        self.says("sorry my english no good", reply="Want a licensed agent to call you? What time works?")
        self.assertEqual(self.ai_texts(1), [OFFER])
        yes = Message.objects.create(conversation=self.conv, organization=self.org, direction="inbound", body="yes",
                                     sender_type=Message.SenderType.CUSTOMER, status="received")
        self.assertEqual(_last_outbound_text(self.conv, yes), "Want a licensed agent to call you? What time works?")
        self.assertTrue(_accepted_call_offer(self.conv, yes))            # a yes to the call, not to the offer
        thanks = Message.objects.create(conversation=self.conv, organization=self.org, direction="inbound",
                                        body="thanks", sender_type=Message.SenderType.CUSTOMER, status="received")
        self.assertFalse(just_thanks(self.conv, thanks))                 # our question is still open

    def test_never_for_typos_slang_or_short_replies(self):
        for text in ("i need insurnce for my car asap", "wat time u call", "ok", "yes 3pm",
                     "I already have Geico im just looking"):
            self.assertNotIn("Español", self.says(text, hard=False), text)
        self.assertIsNone(self.conv.language_offered_at)
        self.assertEqual(self.conv.english_hard_texts, 0)

    def test_one_or_two_word_texts_never_count_even_if_gemma_says_hard(self):
        # Seen on a real chat: after broken texts, Gemma also marked "Ok" and "Happy" as hard English
        for text in ("Ok", "Happy", "sure", "Ok. Good"):
            self.says(text, hard=True)
            self.assertFalse(self.asked_gemma(), text)        # too short: the check isn't even added (faster)
        self.assertEqual(self.conv.english_hard_texts, 0)
        self.assertIsNone(self.conv.language_offered_at)
        self.says("I like car small nice", hard=True)
        self.assertTrue(self.asked_gemma())
        self.assertEqual(self.conv.english_hard_texts, 1)

    def test_not_for_a_lead_who_writes_spanish_or_chinese(self):
        self.says("Hola, necesito seguro para mi carro por favor", hard=True, reply="¡Hola! ¿Qué carro tiene?")
        self.assertFalse(self.asked_gemma())
        self.says("我想要汽车保险的报价", hard=True, reply="好的！")
        self.assertIsNone(self.conv.language_offered_at)

    def test_only_languages_the_team_speaks_and_the_lead_file_one_first(self):
        Contact.objects.filter(pk=self.lead.pk).update(custom_fields={"language": "Chinese"})
        self.lead.refresh_from_db()
        self.assertEqual(lo.offer_line(self.conv),
                         "Happy to text in 中文 or Español too! Just reply 中文 or ESPAÑOL.")
        Contact.objects.filter(pk=self.lead.pk).update(custom_fields={"spanish_speaking": "Yes"})
        self.conv.contact.refresh_from_db()
        self.assertEqual(lo.offer_line(self.conv), OFFER)
        User.objects.filter(pk=self.li.pk).update(is_active=False)                    # nobody speaks Chinese
        self.assertEqual(lo.offer_line(self.conv), "Happy to text in Español too! Just reply ESPAÑOL.")
        User.objects.filter(pk=self.agent.pk).update(languages=["en"])               # nor Spanish
        self.assertEqual(lo.offer_line(self.conv), "")
        self.says("I am. Need. It.", hard=True)
        self.assertFalse(self.asked_gemma())                                         # nothing to offer: not asked
        self.assertNotIn("text in", self.says("Card. Own. Me.", hard=True))

    def test_the_lead_file_alone_never_switches_the_language(self):
        Contact.objects.filter(pk=self.lead.pk).update(custom_fields={"spanish_speaking": "Yes"})
        self.says("Hi, I need a quote for my car please", hard=False)
        self.conv.refresh_from_db()
        self.assertEqual((self.conv.language, self.conv.language_offered_at), ("", None))
        self.assertNotIn("Language: the customer chose", FakeAIClient.calls[-1]["system_prompt"])

    def test_lead_file_values(self):
        for fields, code in (({"spanish_speaking": "Yes"}, "es"), ({"spanish_speaking": "No"}, None),
                             ({"Language": "Spanish"}, "es"), ({"preferred_language": "Mandarin"}, "zh"),
                             ({"language": "English"}, None), ({"chinese_speaking": "true"}, "zh"), ({}, None)):
            self.assertEqual(lo.lead_file_language(Contact(custom_fields=fields)), code, fields)

    # --- their answer -----------------------------------------------------------------------------------------

    def offer(self):
        self.says("I am. Need. It.", hard=True)
        self.says("Card. Own. Me. Sorry.", hard=True)
        self.assertIsNotNone(self.conv.language_offered_at)

    def test_they_choose_spanish_and_gemma_texts_in_spanish(self):
        self.offer()
        self.says("Español", reply="¡Claro! Seguimos en español. ¿Qué carro tiene?")
        self.assertEqual(self.conv.language, "es")
        self.assertIn("🌐 Lead chose Spanish.", self.notes())
        self.assertIn("Language: the customer chose to text in Spanish", FakeAIClient.calls[-1]["system_prompt"])
        self.says("Nissan. Kicks. Me.", reply="¡Perfecto! ¿Cuál es su código postal?")
        self.assertIn("Language: the customer chose to text in Spanish", FakeAIClient.calls[-1]["system_prompt"])
        self.assertEqual(self.conv.language, "es")                                    # broken English: still Spanish

    def test_the_answers_they_can_give(self):
        for answers, code in ((["español"], "es"), (["Spanish please"], "es"), (["sí"], "es"),
                              (["中文"], "zh"), (["Chinese"], "zh"), (["Cantonese"], "zh"), (["我想用中文"], "zh"),
                              (["1"], "es"), (["2"], "zh"), (["no thanks"], "en"), (["English is fine"], "en"),
                              (["Need quote for Nissan car"], "en"),                  # carries on in English
                              (["ok", "2"], ""), (["ok", "Español"], "es"),          # a number only right away
                              (["no english"], ""), (["no english", "spanish"], "es"), (["little english"], "")):
            Conversation.objects.filter(pk=self.conv.pk).update(language="", language_offered_at=None,
                                                                english_hard_texts=0)
            Message.objects.filter(conversation=self.conv).delete()
            self.conv.refresh_from_db()
            self.offer()
            for text in answers:
                self.says(text)
            self.assertEqual(self.conv.language, code, answers)

    # --- "no english": the lead file's language, else we ask (never a guess) -----------------------------------

    def test_no_english_with_nothing_in_the_lead_file_asks_which_language(self):
        calls = len(FakeAIClient.calls)
        self.assertEqual(self.says("no english", reply="¡Hola! ¿Te gustaría hablar en español?"),
                         "Happy to text in Español or 中文! Just reply ESPAÑOL or 中文.")
        self.assertEqual(len(FakeAIClient.calls), calls)                 # no Gemma reply (no guessed Spanish)
        self.assertEqual(self.ai_texts(5), ["Happy to text in Español or 中文! Just reply ESPAÑOL or 中文."])
        self.assertEqual(self.conv.language, "")
        self.assertIsNotNone(self.conv.language_offered_at)
        self.assertEqual(self.notes(), ["🌐 Offered texting in Spanish or Chinese: the lead said they don't speak "
                                        "English."])
        self.says("2")                                                     # the answer to that question
        self.assertEqual(self.conv.language, "zh")

    def test_no_english_after_our_offer_asks_again_at_most_twice_in_all(self):
        self.offer()
        self.assertEqual(self.says("no english"), "Happy to text in Español or 中文! Just reply ESPAÑOL or 中文.")
        self.assertNotIn("Happy to text in", self.says("no english", reply="Sorry, what language do you speak?"))
        self.assertEqual(self.conv.language, "")

    def test_no_english_and_the_lead_file_says_spanish(self):
        Contact.objects.filter(pk=self.lead.pk).update(custom_fields={"spanish_speaking": "Yes"})
        self.assertEqual(self.says("Hi. No english.", reply="Le escribiremos en español. ¿Qué carro tiene?"),
                         "Le escribiremos en español. ¿Qué carro tiene?")
        self.assertEqual(self.conv.language, "es")
        prompt = FakeAIClient.calls[-1]["system_prompt"]
        self.assertIn("They told us they don't speak English, so we text them in Spanish", prompt)
        self.assertIn('usted', prompt)
        self.assertEqual(self.notes(), ["🌐 Lead doesn't speak English: texting in Spanish (from their lead file)."])

    def test_no_english_naming_a_language_or_written_in_it(self):
        self.says("no english, chinese please", reply="好的！")
        self.assertEqual(self.conv.language, "zh")
        Conversation.objects.filter(pk=self.conv.pk).update(language="")
        self.conv.refresh_from_db()
        self.assertEqual(lo.no_english(self.conv, Message(body="No hablo inglés")), "")   # written in Spanish

    def test_no_english_when_nobody_speaks_spanish_or_chinese_is_just_a_reply(self):
        User.objects.filter(pk__in=[self.agent.pk, self.li.pk]).update(languages=["en"])
        self.assertEqual(self.says("no english", reply="Got it! What car do you drive?"),
                         "Got it! What car do you drive?")
        self.assertEqual(self.conv.language, "")

    def test_spanish_always_polite_usted_and_never_a_guess_from_the_name(self):
        self.says("Need quote for Nissan car")
        prompt = FakeAIClient.calls[-1]["system_prompt"]
        self.assertIn('In Spanish, always use the polite "usted"', prompt)
        self.assertIn("Never guess their language from their name, their lead file", prompt)

    def test_staying_in_english_means_never_again(self):
        self.offer()
        self.says("No")
        self.assertEqual(self.conv.language, "en")
        self.says("I am. Need. It.", hard=True)
        self.assertFalse(self.asked_gemma())
        self.assertIn("🌐 Lead is staying in English.", self.notes())

    def test_english_please_switches_back(self):
        self.offer()
        self.says("Español")
        self.says("English please")
        self.assertEqual(self.conv.language, "en")
        self.assertNotIn("Language: the customer chose", FakeAIClient.calls[-1]["system_prompt"])

    def test_a_fixed_english_sentence_goes_out_in_their_language(self):
        class Translator:
            def generate(self, system_prompt, messages, schema=None):
                from messaging.ai.base import AIResponse
                self.asked = system_prompt
                return AIResponse(text="¡Genial! Un agente le llamará en los próximos minutos.", input_tokens=0,
                                  output_tokens=0, latency_ms=0)
        self.conv.language = "es"
        tr = Translator()
        self.assertEqual(lo.in_their_language(tr, self.conv, "Great! An agent will call you in the next few minutes."),
                         "¡Genial! Un agente le llamará en los próximos minutos.")
        self.assertIn("from English to Spanish", tr.asked)
        self.assertEqual(lo.in_their_language(tr, self.conv, "¡Perfecto! ¿Cuál es su código postal?"),
                         "¡Perfecto! ¿Cuál es su código postal?")                     # already Spanish: untouched
        self.conv.language = "en"
        self.assertEqual(lo.in_their_language(tr, self.conv, "Great!"), "Great!")

    def test_a_translation_that_turns_the_question_into_a_booking_is_not_sent(self):
        # Seen with Gemma: "Would 11:15 AM today work...?" became "Su llamada... está programada para las 11:15 AM."
        from messaging.ai.base import AIResponse

        class Translator:
            def __init__(self, answers):
                self.answers, self.calls = list(answers), 0

            def generate(self, system_prompt, messages, schema=None):
                self.calls += 1
                return AIResponse(text=self.answers.pop(0), input_tokens=0, output_tokens=0, latency_ms=0)
        self.conv.language = "es"
        english = "A licensed agent can go over that with you! Would 11:15 AM today work, or is another time better?"
        wrong = "¡Un agente puede revisarlo con usted! Su llamada está programada para hoy a las 11:15 AM."
        right = "¡Un agente puede revisarlo con usted! ¿Le funciona hoy a las 11:15 AM?"
        tr = Translator([wrong, right])
        self.assertEqual(lo.in_their_language(tr, self.conv, english), right)      # tried again
        tr = Translator([wrong, wrong])
        self.assertEqual(lo.in_their_language(tr, self.conv, english), english)    # English rather than wrong
        self.assertEqual(tr.calls, 2)

    def test_a_lead_who_writes_spanish_gets_fixed_sentences_in_spanish_too(self):
        # Seen with Gemma: "¿cuánto cuesta?" got the fixed English "A licensed agent can go over that with you!..."
        class Translator:
            def generate(self, system_prompt, messages, schema=None):
                from messaging.ai.base import AIResponse
                return AIResponse(text="¡Un agente con licencia puede revisarlo con usted! ¿Le funciona hoy a las "
                                       "11:15 AM?", input_tokens=0, output_tokens=0, latency_ms=0)
        english = "A licensed agent can go over that with you! Would 11:15 AM today work?"
        texted = lambda body: Message.objects.create(conversation=self.conv, organization=self.org, body=body,  # noqa: E731
                                                     direction="inbound", sender_type=Message.SenderType.CUSTOMER)
        msg = texted("¿cuánto cuesta?")
        self.assertEqual(self.conv.language, "")                          # never chose: they just write Spanish
        self.assertEqual(lo.in_their_language(Translator(), self.conv, english, msg),
                         "¡Un agente con licencia puede revisarlo con usted! ¿Le funciona hoy a las 11:15 AM?")
        msg = texted("Toyota 2019")                                        # no language in it: still Spanish
        self.assertEqual(lo.their_language(self.conv, msg), "es")
        msg = texted("Actually I can read English, what time can you call")
        self.assertEqual(lo.in_their_language(Translator(), self.conv, english, msg), english)
        self.assertEqual(lo.their_language(self.conv, texted("我想要报价")), "zh")

    def test_routing_follows_the_chosen_language(self):
        from messaging.routing import lead_language, pick_smart_assignee
        User.objects.filter(organization=self.org).update(is_available_for_leads=True)
        Conversation.objects.filter(pk=self.conv.pk).update(language="zh")
        self.conv.refresh_from_db()
        self.assertEqual(lead_language(self.conv), "zh")
        self.assertEqual(pick_smart_assignee(self.conv)[0], self.li)                  # Cantonese counts for Chinese
        Conversation.objects.filter(pk=self.conv.pk).update(language="es")
        self.conv.refresh_from_db()
        self.assertEqual(pick_smart_assignee(self.conv)[0], self.agent)

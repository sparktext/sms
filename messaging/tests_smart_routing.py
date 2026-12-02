"""Smart lead routing: lead's language first, then the Available agent idle the longest, then admin / owner."""
from datetime import timedelta
from importlib import import_module

from django.apps import apps as django_apps
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from contacts.models import Contact
from core.languages import detect_language
from core.models import Organization, User
from messaging.models import Conversation, Message, PhoneNumber
from messaging.routing import assign_qualified_lead

PW = "pw-123456789"


class DetectLanguageTests(SimpleTestCase):
    def test_detects_common_lead_languages(self):
        samples = {
            "Hi, I need a quote for my car": "en",
            "Hola, quiero un seguro para mi carro": "es",
            "Tôi muốn mua bảo hiểm": "vi",
            "我想要保险": "zh",
            "我想問下你哋嘅保險": "yue",
            "안녕하세요 보험 문의": "ko",
            "こんにちは、保険について": "ja",
            "Բարև ձեզ": "hy",
            "سلام، من بیمه می خواهم": "fa",
            "مرحبا أريد تأمين": "ar",
            "Здравствуйте, нужна страховка": "ru",
            "नमस्ते मुझे बीमा चाहिए": "hi",
            "ਸਤ ਸ੍ਰੀ ਅਕਾਲ": "pa",
            "Olá, eu quero um seguro, obrigado": "pt",
            "Bonjour, je voudrais une assurance": "fr",
            "Magkano po ang insurance? salamat": "tl",
            "mujhe insurance chahiye kya aap help karoge": "hi",
        }
        for text, code in samples.items():
            with self.subTest(text=text):
                self.assertEqual(detect_language(text), code)

    def test_unclear_text_gives_no_language(self):
        for text in ["", "ok", "123", "👍"]:
            self.assertIsNone(detect_language(text))


class SmartRoutingTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific", slug="pacific")  # default strategy = smart
        self.owner = self.make("owner@p.test", User.Role.OWNER, ["en"])
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+16505550100", is_default=True)
        self.n = 0

    def make(self, email, role, languages, available=True, idle_minutes=None):
        user = User.objects.create_user(
            email=email, password=PW, first_name=email.split("@")[0].title(), role=role,
            organization=self.org, languages=languages, is_available_for_leads=available,
        )
        if idle_minutes is not None:
            user.last_lead_assigned_at = timezone.now() - timedelta(minutes=idle_minutes)
            user.save(update_fields=["last_lead_assigned_at"])
        return user

    def lead(self, *texts):
        self.n += 1
        contact = Contact.objects.create(organization=self.org, phone=f"+1650555{self.n:04d}")
        conv = Conversation.objects.create(organization=self.org, contact=contact, phone_number=self.phone,
                                           status=Conversation.Status.NEEDS_HUMAN)
        for text in texts:
            Message.objects.create(conversation=conv, organization=self.org, body=text,
                                   direction=Message.Direction.INBOUND, sender_type=Message.SenderType.CUSTOMER)
        return conv

    def last_system_note(self, conv):
        return conv.messages.filter(sender_type=Message.SenderType.SYSTEM).latest("id").body

    def test_new_workspaces_use_smart_routing(self):
        self.assertEqual(self.org.lead_routing_strategy, Organization.LeadRoutingStrategy.SMART)

    def test_language_speaker_wins_even_if_someone_else_is_more_idle(self):
        self.make("idle@p.test", User.Role.AGENT, ["en"], idle_minutes=600)
        maria = self.make("maria@p.test", User.Role.AGENT, ["en", "es"], idle_minutes=1)
        conv = self.lead("Hola, quiero un seguro para mi carro")
        self.assertEqual(assign_qualified_lead(conv), maria)
        self.assertIn("speaks Spanish", self.last_system_note(conv))

    def test_language_speaker_must_be_available(self):
        idle = self.make("idle@p.test", User.Role.AGENT, ["en"], idle_minutes=600)
        self.make("maria@p.test", User.Role.AGENT, ["es"], available=False)
        self.assertEqual(assign_qualified_lead(self.lead("Hola, necesito un seguro")), idle)

    def test_english_leads_are_not_language_matched(self):
        # English is everyone's working language: the owner ticking English doesn't pull English leads
        agent = self.make("agent@p.test", User.Role.AGENT, ["es"], idle_minutes=1)
        self.assertEqual(assign_qualified_lead(self.lead("Hi, I need a quote for my car")), agent)

    def test_admin_before_owner_when_both_speak_it(self):  # admins are reps; the owner is the backstop
        self.make("agent@p.test", User.Role.AGENT, ["en"])
        admin = self.make("admin@p.test", User.Role.ADMIN, ["es"], idle_minutes=1)
        self.owner.languages = ["en", "es"]
        self.owner.save()
        self.assertEqual(assign_qualified_lead(self.lead("Hola, gracias")), admin)

    def test_most_idle_speaker_among_several(self):
        self.make("a@p.test", User.Role.AGENT, ["es"], idle_minutes=5)
        b = self.make("b@p.test", User.Role.AGENT, ["es"], idle_minutes=50)
        self.assertEqual(assign_qualified_lead(self.lead("Hola, gracias")), b)

    def test_admin_who_speaks_the_language_before_non_speaking_agents(self):
        self.make("agent@p.test", User.Role.AGENT, ["en"])
        admin = self.make("admin@p.test", User.Role.ADMIN, ["en", "vi"])
        self.assertEqual(assign_qualified_lead(self.lead("Tôi muốn mua bảo hiểm")), admin)

    def test_owner_who_speaks_the_language_when_no_agent_or_admin_does(self):
        self.make("agent@p.test", User.Role.AGENT, ["en"])
        self.owner.languages = ["en", "ko"]
        self.owner.save()
        self.assertEqual(assign_qualified_lead(self.lead("안녕하세요 보험 문의")), self.owner)

    def test_admins_take_leads_like_agents(self):
        self.make("agent@p.test", User.Role.AGENT, ["en"], idle_minutes=5)
        admin = self.make("admin@p.test", User.Role.ADMIN, ["en"], idle_minutes=60)
        conv = self.lead("hi")
        self.assertEqual(assign_qualified_lead(conv), admin)
        self.assertIn("idle the longest", self.last_system_note(conv))

    def test_no_language_match_goes_to_most_idle_available_agent(self):
        self.make("busy@p.test", User.Role.AGENT, ["en"], idle_minutes=2)
        idle = self.make("idle@p.test", User.Role.AGENT, ["en"], idle_minutes=90)
        self.make("away@p.test", User.Role.AGENT, ["en"], available=False, idle_minutes=900)
        conv = self.lead("안녕하세요")  # nobody speaks Korean
        self.assertEqual(assign_qualified_lead(conv), idle)
        self.assertIn("idle the longest", self.last_system_note(conv))

    def test_a_rep_who_just_texted_is_not_idle(self):
        texting = self.make("texting@p.test", User.Role.AGENT, ["en"], idle_minutes=500)
        other = self.make("other@p.test", User.Role.AGENT, ["en"], idle_minutes=60)
        conv = self.lead()
        Message.objects.create(conversation=conv, organization=self.org, body="On it!", sent_by=texting,
                               direction=Message.Direction.OUTBOUND, sender_type=Message.SenderType.HUMAN)
        self.assertEqual(assign_qualified_lead(self.lead("ok")), other)

    def test_leads_rotate_because_getting_a_lead_resets_idle_time(self):
        a = self.make("a@p.test", User.Role.AGENT, ["en"])
        b = self.make("b@p.test", User.Role.AGENT, ["en"])
        got = [assign_qualified_lead(self.lead("hi I need a quote")) for _ in range(4)]
        self.assertEqual(got, [a, b, a, b])

    def test_nobody_available_goes_to_the_owner(self):
        self.make("away@p.test", User.Role.AGENT, ["en"], available=False)
        self.make("admin@p.test", User.Role.ADMIN, ["en"], available=False)
        conv = self.lead("hi")
        self.assertEqual(assign_qualified_lead(conv), self.owner)
        self.assertIn("no agents or admins available, so it goes to the owner", self.last_system_note(conv))

    def test_no_agents_and_no_admin_goes_to_owner(self):
        conv = self.lead("hi")
        self.assertEqual(assign_qualified_lead(conv), self.owner)
        self.assertIn("owner", self.last_system_note(conv))

    def test_lead_is_never_left_unassigned_even_if_everyone_is_away(self):
        self.make("away@p.test", User.Role.AGENT, ["en"], available=False)
        self.owner.is_available_for_leads = False
        self.owner.save()
        self.assertEqual(assign_qualified_lead(self.lead("hi")), self.owner)

    def test_already_assigned_lead_is_left_alone(self):
        agent = self.make("a@p.test", User.Role.AGENT, ["en"])
        conv = self.lead("Hola")
        conv.assigned_to = self.owner
        conv.save()
        self.assertEqual(assign_qualified_lead(conv), self.owner)
        self.assertFalse(Conversation.objects.filter(assigned_to=agent).exists())

    def test_inactive_members_never_get_leads(self):
        gone = self.make("gone@p.test", User.Role.AGENT, ["es"])
        gone.is_active = False
        gone.save()
        self.assertEqual(assign_qualified_lead(self.lead("Hola, gracias")), self.owner)

    def test_switching_to_available_starts_idle_time_then(self):
        agent = self.make("a@p.test", User.Role.AGENT, ["en"], available=False)
        self.client.force_login(agent)
        self.client.post("/settings/availability/toggle/", {"is_available": "true"},
                         HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        agent.refresh_from_db()
        self.assertTrue(agent.is_available_for_leads)
        first = agent.available_since
        self.assertIsNotNone(first)
        # Saying "Available" again doesn't move it
        self.client.post("/settings/availability/toggle/", {"is_available": "true"},
                         HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        agent.refresh_from_db()
        self.assertEqual(agent.available_since, first)

    def test_back_from_a_break_is_not_the_most_idle(self):
        steady = self.make("steady@p.test", User.Role.AGENT, ["en"], idle_minutes=30)
        back = self.make("back@p.test", User.Role.AGENT, ["en"], idle_minutes=600)
        back.available_since = timezone.now()   # just came back from Away
        back.save()
        self.assertEqual(assign_qualified_lead(self.lead("hi")), steady)


class SmartRoutingMigrationTests(TestCase):
    def test_old_default_switches_to_smart_but_deliberate_choices_stay(self):
        default = Organization.objects.create(name="A", slug="a", lead_routing_strategy="workload_balanced")
        rr = Organization.objects.create(name="B", slug="b", lead_routing_strategy="round_robin")
        manual = Organization.objects.create(name="C", slug="c", lead_routing_strategy="disabled")
        import_module("core.migrations.0015_smart_lead_routing").use_smart_routing(django_apps, None)
        for org, expected in ((default, "smart"), (rr, "round_robin"), (manual, "disabled")):
            org.refresh_from_db()
            self.assertEqual(org.lead_routing_strategy, expected)

"""iPhone emoji reactions that arrive as texts (Liked “…”): shown as a reaction, never answered as a reply."""
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from contacts.models import Contact
from core.models import Organization, User
from messaging import reactions, reply_watch
from messaging.ai.prompt import build_conversation_messages
from messaging.models import AIAssistantConfig, AIJob, Conversation, Message, PhoneNumber
from messaging.views_webhooks import _handle_inbound_sms

OURS = "Awesome! I've got you down for a call today at 5 PM. Talk soon!"


class ParseTests(TestCase):
    def test_iphone_reactions(self):
        cases = {
            "Liked “Awesome!”": ("👍", "Awesome!", False),
            'Loved "See you then"': ("❤️", "See you then", False),
            "Laughed at “ha”": ("😂", "ha", False),
            "Emphasized “5 PM”": ("‼️", "5 PM", False),
            "Disliked “x”": ("👎", "x", False),
            "Questioned “Is 5 PM good?”": ("❓", "Is 5 PM good?", False),
            "Reacted 🙏 to “Thanks”": ("🙏", "Thanks", False),
            "Removed a like from “Awesome!”": ("👍", "Awesome!", True),
            "Removed 🙏 from “Thanks”": ("🙏", "Thanks", True),
            "Liked an image": ("👍", "", False),
        }
        for text, expected in cases.items():
            r = reactions.parse(text)
            self.assertEqual((r.emoji, r.quote, r.removed), expected, text)

    def test_ordinary_texts_are_not_reactions(self):
        for text in ("Yes!", "I liked the quote", "Liked", "Loved it, thanks", "liked “x”", "", "Reacted to “x”"):
            self.assertIsNone(reactions.parse(text), text)


@override_settings(MESSAGING_PROVIDER="fake", AI_CLIENT="fake", AI_DEBOUNCE_SECONDS=0)
class InboundReactionTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="React Org", slug="react-org")
        self.agent = User.objects.create_user(email="x@react.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.AGENT, first_name="Xander")
        AIAssistantConfig.objects.create(organization=self.org, mode="auto")
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550700", is_active=True)
        self.lead = Contact.objects.create(organization=self.org, phone="+14155550701", first_name="Andre",
                                           last_name="Slade", sms_status=Contact.SMSStatus.OPTED_IN)
        self.conv = Conversation.objects.create(organization=self.org, contact=self.lead, phone_number=self.phone)
        self.ours = self.say(OURS)

    def say(self, body, sender=Message.SenderType.AI):
        return Message.objects.create(organization=self.org, conversation=self.conv, body=body, sender_type=sender,
                                      direction=Message.Direction.OUTBOUND, status=Message.Status.DELIVERED)

    def text_in(self, body, sid):
        return _handle_inbound_sms(self.lead.phone, self.phone.e164, body, sid, "twilio")

    def test_a_thumbs_up_is_linked_to_our_text_and_gemma_doesnt_answer_it(self):
        msg = self.text_in(f"Liked “{OURS}”", "SM_r1")
        self.assertEqual((msg.reaction, msg.reaction_to), ("👍", self.ours))
        self.assertFalse(AIJob.objects.filter(conversation=self.conv).exists())
        self.conv.refresh_from_db()
        self.assertIsNotNone(self.conv.last_inbound_at)                # still counts as the lead being active
        self.text_in("Actually can we do 6?", "SM_r2")
        self.assertTrue(AIJob.objects.filter(conversation=self.conv).exists())   # a real text is answered

    def test_a_long_text_quoted_short(self):
        msg = self.text_in("Loved “Awesome! I've got you down for a call…”", "SM_r3")
        self.assertEqual((msg.reaction, msg.reaction_to), ("❤️", self.ours))

    def test_no_reminders_from_a_reaction(self):
        Conversation.objects.filter(pk=self.conv.pk).update(status=Conversation.Status.NEEDS_HUMAN,
                                                            assigned_to=self.agent)
        self.text_in(f"Liked “{OURS}”", "SM_r4")
        self.conv.refresh_from_db()
        self.assertIsNone(self.conv.awaiting_reply_since)              # no "waiting for a person" clock

    @patch("messaging.reply_watch.in_working_hours", return_value=True)
    def test_a_reaction_isnt_texting_again(self, _):
        Conversation.objects.filter(pk=self.conv.pk).update(status=Conversation.Status.NEEDS_HUMAN,
                                                            assigned_to=self.agent)
        self.conv.refresh_from_db()
        start = timezone.now() - timedelta(minutes=2)
        reply_watch.on_handoff(self.conv, start)
        self.text_in(f"Liked “{OURS}”", "SM_r5")
        pushed = []
        with patch("messaging.ws_broadcast.broadcast_user_event", side_effect=lambda uid, p: pushed.append(p)), \
                patch("core.slack.notify"):
            reply_watch.send_due_reply_reminders(timezone.now())
        self.assertEqual(pushed, [])                                   # not "texted again", and 5 min not up yet

    def test_the_chat_shows_it_as_a_reaction_with_a_badge_and_taking_it_back_clears_it(self):
        self.text_in(f"Liked “{OURS}”", "SM_r6")
        self.client.force_login(self.agent)
        html = self.client.get(f"/inbox/{self.conv.id}/").content.decode()
        self.assertIn("Reacted 👍 to “Awesome! I&#x27;ve got you down for a call today at 5 PM. Talk…”", html)
        self.assertIn('title="The lead reacted to this">👍</span>', html)
        self.text_in(f"Removed a like from “{OURS}”", "SM_r7")
        html = self.client.get(f"/inbox/{self.conv.id}/").content.decode()
        self.assertNotIn('title="The lead reacted to this">👍</span>', html)
        self.assertIn("Took back 👍 from", html)
        newer = self.client.get(f"/inbox/{self.conv.id}/messages/?after_id={self.ours.id}",
                                HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        rows = newer.json()["messages"]
        self.assertEqual([r.get("reaction") for r in rows], ["👍", "-👍"])
        self.assertEqual(rows[0]["reaction_to_id"], self.ours.id)

    def test_gemma_reads_it_as_a_reaction(self):
        self.text_in(f"Liked “{OURS}”", "SM_r8")
        last = build_conversation_messages(self.conv)[-1]
        self.assertEqual(last["role"], "user")
        self.assertIn("reacted 👍 to", last["content"])
        self.assertIn("an emoji reaction to your message, not a typed reply", last["content"])

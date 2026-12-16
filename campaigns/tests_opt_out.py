""""Reply STOP to opt out" goes on a lead's first text only: once we've told them how to stop, it's never added again
(not on follow-ups, not on a later campaign, however long ago it was)."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from campaigns.models import Campaign
from campaigns.services import build_campaign_recipients, render_campaign_message, saw_opt_out
from contacts.models import Contact, ContactList
from core.models import Organization, User
from messaging.models import Conversation, Message, PhoneNumber

LINE = "Reply STOP to opt out."


class OptOutOnceTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific Haven", slug="ph-optout")
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14153796901", is_active=True)
        self.new = self.lead("+14155550101", "Nina")
        self.old = self.lead("+14155550102", "Omar")

    def lead(self, phone, name, org=None):
        return Contact.objects.create(organization=org or self.org, phone=phone, first_name=name,
                                      sms_status=Contact.SMSStatus.OPTED_IN)

    def sent(self, contact, body, status="delivered", days_ago=0):
        line = PhoneNumber.objects.filter(organization=contact.organization).first() or PhoneNumber.objects.create(
            organization=contact.organization, e164="+16505550177", is_active=True)
        conv, _ = Conversation.objects.get_or_create(organization=contact.organization, contact=contact,
                                                     phone_number=line)
        m = Message.objects.create(conversation=conv, organization=contact.organization, body=body, status=status,
                                   direction=Message.Direction.OUTBOUND, sender_type=Message.SenderType.CAMPAIGN)
        Message.objects.filter(pk=m.pk).update(created_at=timezone.now() - timedelta(days=days_ago))

    def text(self, contact, template="Hi {{ first_name }}, is your commute under 100 miles? Reply YES or NO."):
        return render_campaign_message(template, contact, self.org)

    def test_the_first_text_says_how_to_stop(self):
        self.assertTrue(self.text(self.new).endswith(LINE))

    def test_never_again_once_they_had_it_even_long_ago(self):
        self.sent(self.old, f"Hi Omar, your quote is ready. {LINE}", days_ago=120)
        self.assertEqual(self.text(self.old), "Hi Omar, is your commute under 100 miles? Reply YES or NO.")
        self.sent(self.new, "Hi Nina. STOP to opt out")                 # any wording that tells them counts
        self.assertFalse(self.text(self.new).endswith(LINE))

    def test_only_a_text_that_reached_them_and_said_how_to_stop_counts(self):
        self.sent(self.new, f"Hi. {LINE}", status="failed")
        self.sent(self.new, "Stop by our office anytime!")
        self.sent(self.new, "Thanks for your reply!")
        self.assertTrue(self.text(self.new).endswith(LINE))

    def test_another_agencys_texts_dont_count(self):
        other = Organization.objects.create(name="Other", slug="other-optout")
        theirs = self.lead("+14155550101", "Nina", org=other)
        self.sent(theirs, f"Hi. {LINE}")
        self.assertEqual(saw_opt_out([self.new.pk, theirs.pk], self.org), set())
        self.assertTrue(self.text(self.new).endswith(LINE))

    def test_a_campaign_launch_adds_it_only_for_leads_who_never_had_it(self):
        self.sent(self.old, f"Hi Omar. {LINE}")
        user = User.objects.create_user(email="o@ph.test", password="pw-123456789", organization=self.org,
                                        role=User.Role.OWNER)
        leads = ContactList.objects.create(organization=self.org, name="Quotes")
        leads.contacts.add(self.new, self.old)
        camp = Campaign.objects.create(organization=self.org, created_by=user, name="Quotes", phone_number=self.phone,
                                       message_template="Hi {{ first_name }}, any cars financed?")
        camp.lists.add(leads)
        build_campaign_recipients(camp)
        bodies = dict(camp.recipients.values_list("contact_id", "personalized_body"))
        self.assertEqual(bodies[self.new.id], f"Hi Nina, any cars financed? {LINE}")
        self.assertEqual(bodies[self.old.id], "Hi Omar, any cars financed?")

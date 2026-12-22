"""The composer's "Text leads who were already contacted?" question: No skips leads another campaign, a one-on-one
text, AI or an automation already reached; Yes texts them again."""
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings

from campaigns.lead_sources.sync import add_lead
from campaigns.models import Campaign, CampaignRecipient
from campaigns.services import ALREADY_CONTACTED_REASON, build_campaign_recipients, contacted_before
from contacts.models import Contact, ContactList
from core.models import Organization, User
from messaging.models import Conversation, Message, PhoneNumber


@override_settings(MESSAGING_PROVIDER="fake")
class RecontactLeadsTests(TestCase):
    def setUp(self):
        quiet = patch("campaigns.services.can_text_now", return_value=True)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.org = Organization.objects.create(name="Recontact Co", slug="recontact", timezone="America/Los_Angeles")
        self.user = User.objects.create_user(email="owner@recontact.test", password="pw-123456789",
                                             organization=self.org, role=User.Role.OWNER)
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550900", is_active=True)
        self.lst = ContactList.objects.create(organization=self.org, name="Leads")
        self.client.force_login(self.user)

    def contact(self, n):
        c = Contact.objects.create(organization=self.org, phone=f"+1415556{n:04d}", first_name=f"Lead{n}",
                                   sms_status=Contact.SMSStatus.OPTED_IN)
        self.lst.contacts.add(c)
        return c

    def one_on_one(self, contact, status=Message.Status.DELIVERED):
        conv, _ = Conversation.objects.get_or_create(organization=self.org, contact=contact, phone_number=self.phone)
        return Message.objects.create(conversation=conv, organization=self.org, direction=Message.Direction.OUTBOUND,
                                      sender_type=Message.SenderType.HUMAN, body="Hi, it's Sam", status=status)

    def launch(self, name, recontact, send=True):
        data = {"name": name, "phone_number_id": self.phone.id, "lists": [self.lst.id],
                "message_template": "Hi {{ first_name }}! STOP to opt out.", "ai_mode": "default",
                "timing": "immediate"}
        if recontact is not None:
            data["recontact_leads"] = recontact
        response = self.client.post("/campaigns/new/", data)
        if send:
            call_command("run_campaign_worker", once=True)
        return response

    def statuses(self, name):
        return dict(CampaignRecipient.objects.filter(campaign__name=name)
                    .values_list("contact__first_name", "status"))

    def test_no_skips_leads_another_campaign_texted(self):
        self.contact(1)
        self.launch("First", "yes")
        self.contact(2)                                         # arrived after the first campaign
        self.launch("Second", "no")
        self.assertEqual(self.statuses("Second"), {"Lead1": "skipped", "Lead2": "sent"})
        skipped = CampaignRecipient.objects.get(campaign__name="Second", contact__first_name="Lead1")
        self.assertEqual(skipped.skip_reason, ALREADY_CONTACTED_REASON)

    def test_yes_texts_them_again(self):
        self.contact(1)
        self.launch("First", "yes")
        self.launch("Second", "yes")
        self.assertEqual(self.statuses("Second"), {"Lead1": "sent"})

    def test_a_one_on_one_text_counts_as_contacted_but_a_failed_one_does_not(self):
        self.one_on_one(self.contact(1))
        self.one_on_one(self.contact(2), status=Message.Status.FAILED)
        self.launch("Fresh only", "no")
        self.assertEqual(self.statuses("Fresh only"), {"Lead1": "skipped", "Lead2": "sent"})

    def test_texted_after_launch_is_skipped_at_send_time(self):
        lead = self.contact(1)
        self.launch("Later", "no", send=False)
        self.one_on_one(lead)                                   # someone texted them before the worker got there
        call_command("run_campaign_worker", once=True)
        self.assertEqual(self.statuses("Later"), {"Lead1": "skipped"})

    def test_launch_needs_an_answer_but_a_draft_does_not(self):
        self.contact(1)
        self.launch("Unanswered", None, send=False)
        self.assertFalse(Campaign.objects.filter(name="Unanswered").exists())
        self.client.post("/campaigns/new/", {"name": "Draft", "phone_number_id": self.phone.id,
                                             "lists": [self.lst.id], "message_template": "Hi!",
                                             "timing": "immediate", "save_draft": "1"})
        draft = Campaign.objects.get(name="Draft")
        self.assertIsNone(draft.recontact_leads)
        self.client.post(f"/campaigns/{draft.id}/action/", {"action": "launch"})
        draft.refresh_from_db()
        self.assertEqual(draft.status, Campaign.Status.DRAFT)    # can't launch until the question is answered

    def test_audience_preview_counts_already_contacted(self):
        self.one_on_one(self.contact(1))
        self.contact(2)
        data = self.client.get("/campaigns/api/audience-preview/", {"lists[]": [self.lst.id]}).json()
        self.assertEqual((data["will_send"], data["already_contacted"]), (2, 1))

    def test_own_texts_and_follow_up_days_are_not_skipped(self):
        lead = self.contact(1)
        self.launch("Root", "no")
        root = Campaign.objects.get(name="Root")
        self.assertEqual(contacted_before(self.org, [lead.id], root), set())       # its own text doesn't count
        run = Campaign.objects.create(organization=self.org, name="Root · day 3", phone_number=self.phone,
                                      message_template="Following up", parent=root, followup_day=3,
                                      recontact_leads=False)
        run.lists.add(self.lst)
        build_campaign_recipients(run)
        self.assertEqual(self.statuses("Root · day 3"), {"Lead1": "pending"})

    def test_continuous_campaign_skips_contacted_lead(self):
        texted, fresh = self.contact(1), self.contact(2)
        self.one_on_one(texted)
        camp = Campaign.objects.create(organization=self.org, name="CRM", phone_number=self.phone,
                                       message_template="Hi!", kind=Campaign.Kind.CONTINUOUS,
                                       status=Campaign.Status.SENDING, recontact_leads=False)
        self.assertEqual(add_lead(camp, texted, broadcast=False).status, CampaignRecipient.Status.SKIPPED)
        self.assertEqual(add_lead(camp, fresh, broadcast=False).status, CampaignRecipient.Status.PENDING)

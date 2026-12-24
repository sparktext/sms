"""Changing a live continuous campaign's first text and follow-up texts: leads texted from then on and the ones still
waiting in the queue get the new text; texts already sent (or being sent) never change."""
from datetime import timedelta

from django.urls import reverse

from campaigns import followups as fu
from campaigns.lead_sources.sync import add_lead
from campaigns.models import Campaign, CampaignRecipient
from contacts.models import Contact
from core.models import Organization, User

from .tests_continuous_workdays import FRI, WorkdayBase


class EditTextBase(WorkdayBase):
    def setUp(self):
        super().setUp()
        self.n = 0

    def contact(self, name="Ann"):
        self.n += 1
        return Contact.objects.create(organization=self.org, phone=f"+1415555{1000 + self.n}", first_name=name,
                                      sms_status=Contact.SMSStatus.OPTED_IN)

    def edit(self, root, action, text, position=None, client=None):
        data = {"action": action, "text": text, **({"position": str(position)} if position else {})}
        return (client or self.web).post(reverse("campaigns:continuous_action", args=[root.id]), data,
                                         HTTP_X_REQUESTED_WITH="XMLHttpRequest")


class FirstTextTests(EditTextBase):
    def test_new_and_waiting_leads_get_the_new_text_sent_ones_keep_theirs(self):
        root = self.launch()
        sent = self.contact("Sam")
        CampaignRecipient.objects.create(campaign=root, contact=sent, status=CampaignRecipient.Status.SENT,
                                         personalized_body="Hi! (old)")
        waiting = add_lead(root, self.contact("Wendy"), broadcast=False)
        picked = add_lead(root, self.contact("Pat"), broadcast=False)          # a batch already picked it up
        CampaignRecipient.objects.filter(pk=picked.pk).update(status=CampaignRecipient.Status.QUEUED)
        picked_body = CampaignRecipient.objects.get(pk=picked.pk).personalized_body

        resp = self.edit(root, "edit_first_text", "Hi {{ first_name }}, it's Pacific Haven about your quote!")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn("1 lead waiting in the queue", resp.json()["message"])
        self.assertIn("Texts already sent don't change", resp.json()["message"])

        root.refresh_from_db()
        self.assertEqual(root.message_template, "Hi {{ first_name }}, it's Pacific Haven about your quote!")
        self.assertTrue(CampaignRecipient.objects.get(pk=waiting.pk).personalized_body.startswith(
            "Hi Wendy, it's Pacific Haven about your quote!"))
        self.assertEqual(CampaignRecipient.objects.get(campaign=root, contact=sent).personalized_body, "Hi! (old)")
        self.assertEqual(CampaignRecipient.objects.get(pk=picked.pk).personalized_body, picked_body)
        later = add_lead(root, self.contact("Nina"), broadcast=False)            # a lead arriving afterwards
        self.assertTrue(later.personalized_body.startswith("Hi Nina, it's Pacific Haven about your quote!"))

    def test_the_page_shows_the_texts_with_edit(self):
        root = self.launch()
        page = self.web.get(reverse("campaigns:detail", args=[root.id])).content.decode()
        self.assertIn('data-action="edit_first_text"', page)
        self.assertEqual(page.count('data-action="edit_followup_text"'), len(fu.DEFAULT_STEPS))
        self.assertIn("Texts already sent don't change", page)

    def test_an_empty_or_too_long_text_is_refused(self):
        root = self.launch()
        for text, says in [("   ", "Write the text first"), ("x" * 1601, "too long")]:
            resp = self.edit(root, "edit_first_text", text)
            self.assertEqual(resp.status_code, 400)
            self.assertIn(says, resp.json()["message"])
        root.refresh_from_db()
        self.assertEqual(root.message_template, "Hi!")

    def test_only_managers_of_this_workspace(self):
        root = self.launch()
        from django.test import Client
        agent = Client()
        agent.force_login(self.agent)
        self.assertEqual(self.edit(root, "edit_first_text", "New", client=agent).status_code, 403)
        other_org = Organization.objects.create(name="Other", slug="other-edit-text")
        stranger = User.objects.create_user(email="o@other.test", password="pw-123456", organization=other_org,
                                            role=User.Role.OWNER)
        outsider = Client()
        outsider.force_login(stranger)
        self.assertEqual(self.edit(root, "edit_first_text", "New", client=outsider).status_code, 404)
        root.refresh_from_db()
        self.assertEqual(root.message_template, "Hi!")

    def test_a_cancelled_campaign_cannot_be_changed(self):
        root = self.launch()
        Campaign.objects.filter(pk=root.pk).update(status=Campaign.Status.CANCELLED)
        self.assertEqual(self.edit(root, "edit_first_text", "New").status_code, 400)


class FollowUpTextTests(EditTextBase):
    def test_a_follow_up_day_text_changes_for_waiting_and_later_leads(self):
        root = self.launch()
        first = self.texted(root, FRI - timedelta(days=1, hours=2), phone="+14155552001")   # Day 1 is Friday
        fu.run_continuous_followups(FRI - timedelta(hours=1), force=True)
        waiting = CampaignRecipient.objects.get(campaign__followup_of__position=1, contact=first)
        self.assertEqual(waiting.status, CampaignRecipient.Status.PENDING)

        resp = self.edit(root, "edit_followup_text", "Hi {{ first_name }}, quick check-in from {{ business_name }}!",
                         position=1)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn("Day 1 text saved", resp.json()["message"])
        waiting.refresh_from_db()
        self.assertTrue(waiting.personalized_body.startswith("Hi Ann, quick check-in from Pacific Haven!"),
                        waiting.personalized_body)
        step = root.followups.get(position=1)
        self.assertEqual(step.message_template, "Hi {{ first_name }}, quick check-in from {{ business_name }}!")
        self.assertEqual(step.run.message_template, step.message_template)
        # other days keep their text
        self.assertEqual(root.followups.get(position=2).message_template, fu.DEFAULT_STEPS[1][2])

        later = self.texted(root, FRI - timedelta(hours=2), phone="+14155552002")     # their Day 1 comes later
        fu.run_continuous_followups(FRI + timedelta(days=3), force=True)              # Monday
        r = CampaignRecipient.objects.get(campaign__followup_of__position=1, contact=later)
        self.assertTrue(r.personalized_body.startswith("Hi Ann, quick check-in from Pacific Haven!"))

    def test_a_day_not_built_yet_just_saves_the_text(self):
        root = self.launch()
        resp = self.edit(root, "edit_followup_text", "Day 4 new text", position=2)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(root.followups.get(position=2).message_template, "Day 4 new text")

    def test_stopped_follow_ups_and_unknown_days_are_refused(self):
        root = self.launch()
        self.assertEqual(self.edit(root, "edit_followup_text", "x", position=9).status_code, 400)
        fu.stop_followups(root)
        self.assertEqual(self.edit(root, "edit_followup_text", "x", position=1).status_code, 400)
        page = self.web.get(reverse("campaigns:detail", args=[root.id])).content.decode()
        self.assertNotIn('data-action="edit_followup_text"', page)

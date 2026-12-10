"""Inbox: filter by the campaign that texted the lead; a STOP text closes the chat."""
import importlib
from datetime import UTC, datetime
from unittest.mock import patch

from django.apps import apps
from django.test import TestCase, override_settings

from campaigns.models import Campaign, CampaignRecipient
from contacts.models import Contact
from core.models import Organization, User
from messaging.models import Conversation, PhoneNumber

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


class InboxCampaignFilterTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific Haven", slug="ph-inbox-camp")
        self.owner = User.objects.create_user(email="o@inbox-camp.test", password="pw-123456789",
                                              organization=self.org, role=User.Role.OWNER)
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14153796950", is_active=True)
        self.c3 = self.campaign("Auto Campaign 3")
        self.c5 = self.campaign("Auto Campaign 5")
        self.c3_day1 = self.campaign("Auto Campaign 3 · Day 1", parent=self.c3, followup_day=1)
        self.n = 0
        self.ann = self.lead("Ann", self.c3)
        self.bo = self.lead("Bo", self.c5)
        self.cy = self.lead("Cy", self.c3_day1)                      # only a follow-up day of Campaign 3 texted Cy
        self.both = self.lead("Di", self.c3, self.c5)                # in both campaigns
        self.none = self.lead("Ed")                                  # texted the agency on their own
        self.skipped = self.lead("Flo")
        CampaignRecipient.objects.create(campaign=self.c3, contact=self.skipped,
                                         status=CampaignRecipient.Status.SKIPPED)       # never texted
        self.client.force_login(self.owner)

    def campaign(self, name, **kw):
        return Campaign.objects.create(organization=self.org, created_by=self.owner, name=name, phone_number=self.phone,
                                       message_template="Hi", status=Campaign.Status.COMPLETED, started_at=T0, **kw)

    def lead(self, name, *campaigns):
        self.n += 1
        c = Contact.objects.create(organization=self.org, phone=f"+1415555{self.n:04d}", first_name=name,
                                   sms_status=Contact.SMSStatus.OPTED_IN)
        Conversation.objects.create(organization=self.org, contact=c, phone_number=self.phone)
        for camp in campaigns:
            CampaignRecipient.objects.create(campaign=camp, contact=c, sent_at=T0,
                                             status=CampaignRecipient.Status.DELIVERED)
        return c

    def names(self, html):
        """The leads in the conversation list (the New chat box on the page lists every lead, so not by name)."""
        return {c.first_name for c in (self.ann, self.bo, self.cy, self.both, self.none, self.skipped)
                if f'id="conv-item-{Conversation.objects.get(contact=c).id}"' in html}

    def test_the_dropdown_lists_the_campaigns_that_texted_someone(self):
        Campaign.objects.create(organization=self.org, name="Draft one", phone_number=self.phone, message_template="x")
        html = self.client.get("/inbox/").content.decode()
        self.assertIn('id="inbox-campaign-select"', html)
        self.assertIn(">Auto Campaign 3</option>", html)
        self.assertIn(">Auto Campaign 5</option>", html)
        self.assertNotIn("Day 1</option>", html)                    # part of Campaign 3, not listed on its own
        self.assertNotIn("Draft one", html)

    def test_filtering_shows_only_the_leads_a_campaign_texted(self):
        html = self.client.get(f"/inbox/?campaign={self.c3.id}").content.decode()
        self.assertEqual(self.names(html), {"Ann", "Cy", "Di"})       # its follow-up day too; not the skipped lead
        self.assertIn(f'<option value="{self.c3.id}" selected>', html)
        html = self.client.get(f"/inbox/search/?status=open&campaign={self.c5.id}").content.decode()
        self.assertEqual(self.names(html), {"Bo", "Di"})
        self.assertIn(f"&campaign={self.c5.id}", html)               # opening a chat keeps the filter
        html = self.client.get("/inbox/").content.decode()
        self.assertEqual(self.names(html), {"Ann", "Bo", "Cy", "Di", "Ed", "Flo"})

    def test_it_works_with_the_other_filters(self):
        Conversation.objects.filter(contact=self.ann).update(last_inbound_at=T0)
        html = self.client.get(f"/inbox/search/?status=open&assigned=replied&campaign={self.c3.id}").content.decode()
        self.assertEqual(self.names(html), {"Ann"})

    def counts(self, html):
        import re
        m = re.search(r'id="inbox-list-counts" hidden data-open="(\d+)" data-needs_human="(\d+)"\s+data-closed="(\d+)"', html)
        return tuple(int(x) for x in m.groups())

    def test_the_tab_counts_follow_the_filters(self):
        Conversation.objects.filter(contact=self.cy).update(status=Conversation.Status.NEEDS_HUMAN)
        Conversation.objects.filter(contact=self.ann).update(status=Conversation.Status.CLOSED)
        Conversation.objects.filter(contact=self.bo).update(status=Conversation.Status.CLOSED)
        html = self.client.get(f"/inbox/?campaign={self.c3.id}").content.decode()
        self.assertEqual(self.counts(html), (1, 1, 1))                # Di open, Cy needs agent, Ann closed
        self.assertIn('Open (<span id="tab-count-open">1</span>)', html)
        html = self.client.get(f"/inbox/search/?status=closed&campaign={self.c5.id}").content.decode()
        self.assertEqual(self.counts(html), (1, 0, 1))                # Di open, Bo closed
        Conversation.objects.filter(contact=self.both).update(assigned_to=self.owner)
        html = self.client.get(f"/inbox/search/?status=open&assigned=mine&campaign={self.c3.id}").content.decode()
        self.assertEqual(self.counts(html), (1, 0, 0))                # with Mine too
        html = self.client.get("/inbox/").content.decode()
        self.assertEqual(self.counts(html), (3, 1, 2))                # no filter: the whole inbox

    def test_the_analytics_tab_links_to_the_filtered_inbox(self):
        html = self.client.get(f"/campaigns/{self.c3.id}/").content.decode()
        self.assertIn(f'/inbox/?campaign={self.c3.id}"', html)
        self.assertIn(f"/inbox/?campaign={self.c3.id}&assigned=replied", html)
        day1 = self.client.get(f"/campaigns/{self.c3_day1.id}/").content.decode()
        self.assertIn(f'/inbox/?campaign={self.c3.id}"', day1)       # a follow-up day opens its campaign

    def test_a_campaign_that_hasnt_texted_anyone_yet(self):
        pending = self.campaign("Auto Leads · Continuous")
        pending.status = Campaign.Status.PAUSED
        pending.save(update_fields=["status"])
        CampaignRecipient.objects.create(campaign=pending, contact=self.ann)          # waiting, never texted
        html = self.client.get("/inbox/").content.decode()
        self.assertNotIn("Auto Leads · Continuous", html)                           # not in the list...
        html = self.client.get(f"/inbox/?campaign={pending.id}").content.decode()
        self.assertIn(f'<option value="{pending.id}" selected>Auto Leads · Continuous (nothing sent yet)</option>',
                      html)                                                       # ...unless it's the filter
        self.assertEqual(self.names(html), set())
        self.assertEqual(self.counts(html), (0, 0, 0))
        page = self.client.get(f"/campaigns/{pending.id}/").content.decode()
        self.assertNotIn("Open this campaign's leads in the Inbox", page)          # nothing to open yet
        other_org = Organization.objects.create(name="Other", slug="other-inbox-camp")
        their_phone = PhoneNumber.objects.create(organization=other_org, e164="+14153796959", is_active=True)
        theirs = Campaign.objects.create(organization=other_org, name="Theirs", message_template="x",
                                         phone_number=their_phone)
        self.assertNotIn("Theirs", self.client.get(f"/inbox/?campaign={theirs.id}").content.decode())


@override_settings(MESSAGING_PROVIDER="fake", TWILIO_VALIDATE_WEBHOOKS=True)
class StopClosesTheChatTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Stop Org", slug="stop-org-inbox")
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+16502530500", is_active=True)
        self.contact = Contact.objects.create(organization=self.org, phone="+16502530501",
                                              sms_status=Contact.SMSStatus.OPTED_IN)
        self.conv = Conversation.objects.create(organization=self.org, contact=self.contact, phone_number=self.phone,
                                                status=Conversation.Status.NEEDS_HUMAN)

    def inbound(self, body, sid):
        with patch("messaging.ws_broadcast.broadcast_chat_event"), \
                patch("messaging.ws_broadcast.broadcast_inbox_event") as inbox_evt:
            res = self.client.post("/webhooks/twilio/sms/", {"From": self.contact.phone, "To": self.phone.e164,
                                                             "Body": body, "MessageSid": sid},
                                   HTTP_X_TWILIO_SIGNATURE="valid_test_signature")
        self.assertEqual(res.status_code, 200)
        self.conv.refresh_from_db()
        return [c.args[1] for c in inbox_evt.call_args_list if c.args[1].get("event") == "inbox_update"]

    def test_stop_closes_it_and_start_opens_it_again(self):
        events = self.inbound("Stop", "SMstop1")
        self.assertEqual(self.conv.status, Conversation.Status.CLOSED)
        self.assertEqual(events[0]["conversation"]["status"], "closed")      # the inbox moves it straight away
        self.inbound("START", "SMstop2")
        self.assertEqual(self.conv.status, Conversation.Status.OPEN)

    def test_stop_in_plain_words_closes_it_too(self):
        self.inbound("please stop texting me", "SMstop3")
        self.assertEqual(self.conv.status, Conversation.Status.CLOSED)

    def test_other_texts_leave_it_as_it_is(self):
        self.inbound("can you call me tomorrow?", "SMstop4")
        self.assertNotEqual(self.conv.status, Conversation.Status.CLOSED)

    def test_the_migration_closes_chats_with_leads_already_opted_out(self):
        out = Contact.objects.create(organization=self.org, phone="+16502530502",
                                     sms_status=Contact.SMSStatus.OPTED_OUT)
        out_conv = Conversation.objects.create(organization=self.org, contact=out, phone_number=self.phone)
        migration = importlib.import_module("messaging.migrations.0016_close_opted_out_chats")
        migration.close_opted_out(apps, None)
        out_conv.refresh_from_db()
        self.conv.refresh_from_db()
        self.assertEqual(out_conv.status, Conversation.Status.CLOSED)
        self.assertEqual(self.conv.status, Conversation.Status.NEEDS_HUMAN)   # opted in: left alone

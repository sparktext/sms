"""Follow-up reminders: a quote with no reply (2 days, then 3 and 5 days later), a policy renewing in 30 days."""
import importlib
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.apps import apps
from django.core.cache import cache
from django.test import TestCase, override_settings

from contacts import reminders
from contacts.models import Contact, LeadReminder
from contacts.stages import set_stage
from core import slack
from core.models import Organization, User
from messaging.models import Conversation, Message, PhoneNumber

LA = ZoneInfo("America/Los_Angeles")
T0 = datetime(2026, 12, 7, 10, 0, tzinfo=LA)          # a Monday morning


@override_settings(MESSAGING_PROVIDER="fake")
class LeadRemindersBase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Follow Org", slug="follow-org", timezone="America/Los_Angeles",
                                               slack_webhook_url="https://hooks.slack.com/services/T0/B0/x")
        self.owner = User.objects.create_user(email="o@follow.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER, first_name="Olive")
        self.agent = User.objects.create_user(email="x@follow.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.AGENT, first_name="Xander", last_name="Smith")
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550800", is_active=True)
        self.lead = self.new_lead("Anna", "Gil", "+14155550801")
        self.pushed, self.slacked, self.links = [], [], []
        hours = patch("messaging.reply_watch.in_working_hours", return_value=True)
        self.hours = hours.start()
        self.addCleanup(hours.stop)
        for p in (patch("messaging.ws_broadcast.broadcast_user_event",
                        side_effect=lambda uid, payload: self.pushed.append((uid, payload["reminder"]))),
                  patch.object(slack, "notify", side_effect=lambda org, key, title, lines=(), link="", label="", **k:
                               self.slacked.append((key, title, list(lines))) or self.links.append((link, label)))):
            p.start()
            self.addCleanup(p.stop)

    def new_lead(self, first, last, phone, **fields):
        contact = Contact.objects.create(organization=self.org, phone=phone, first_name=first, last_name=last,
                                         sms_status=Contact.SMSStatus.OPTED_IN, custom_fields=fields)
        Conversation.objects.create(organization=self.org, contact=contact, phone_number=self.phone)
        return contact

    def quote(self, contact, at=T0, by=None):
        set_stage(contact, "Quote Sent", by=by or self.agent)
        Contact.objects.filter(pk=contact.pk).update(stage_changed_at=at)
        contact.refresh_from_db()

    def tick(self, at):
        self.pushed.clear()
        self.slacked.clear()
        self.links.clear()
        return reminders.send_due_lead_reminders(at)

    def titles(self, user=None):
        return [item["title"] for uid, item in self.pushed if user is None or uid == user.id]


class QuoteFollowUpTests(LeadRemindersBase):
    def test_reminded_after_2_days_then_3_and_5_days_later_then_it_stops(self):
        self.quote(self.lead)
        self.tick(T0 + timedelta(days=1, hours=23))
        self.assertEqual(self.pushed, [])
        self.tick(T0 + timedelta(days=2))
        self.assertEqual(self.titles(self.agent), ["📄 Anna Gil hasn't replied since the quote (2 days)"])
        [(key, title, lines)] = self.slacked
        self.assertEqual((key, title, lines), ("quote_followup", "📄 1 quote waiting on a reply",
                                               ["Xander Smith: Anna Gil (2 days)"]))
        for days in (2.5, 4.9):
            self.tick(T0 + timedelta(days=days))
            self.assertEqual(self.pushed, [], days)
        self.tick(T0 + timedelta(days=5))
        self.assertEqual(self.titles(), ["📄 Anna Gil hasn't replied since the quote (5 days)"])
        self.tick(T0 + timedelta(days=10))
        self.assertEqual(self.titles(), ["📄 Anna Gil hasn't replied since the quote (10 days)"])
        self.tick(T0 + timedelta(days=20))
        self.assertEqual(self.pushed, [])                                      # 3 times: it's gone cold

    def test_anything_happening_starts_the_count_again(self):
        self.quote(self.lead)
        self.tick(T0 + timedelta(days=2))
        Conversation.objects.filter(contact=self.lead).update(last_inbound_at=T0 + timedelta(days=3))   # they texted
        self.tick(T0 + timedelta(days=4, hours=23))
        self.assertEqual(self.pushed, [])
        self.tick(T0 + timedelta(days=5))
        self.assertEqual(self.titles(), ["📄 Anna Gil hasn't replied since the quote (2 days)"])

    def test_a_new_stage_stops_it(self):
        self.quote(self.lead)
        self.tick(T0 + timedelta(days=2))
        self.assertEqual(len(reminders.bell_items_for(self.agent, T0 + timedelta(days=2, hours=1))), 1)
        set_stage(self.lead, "Sold", by=self.agent)
        self.assertEqual(reminders.bell_items_for(self.agent, T0 + timedelta(days=2, hours=1)), [])
        self.tick(T0 + timedelta(days=5))
        self.assertEqual(self.pushed, [])

    def test_the_agent_who_sent_the_quote_hears_and_owners_when_they_have_left(self):
        bea = User.objects.create_user(email="b@follow.test", password="pw-123456789", organization=self.org,
                                       role=User.Role.AGENT, first_name="Bea")
        Conversation.objects.filter(contact=self.lead).update(assigned_to=self.agent)
        self.quote(self.lead, by=bea)
        self.tick(T0 + timedelta(days=2))
        self.assertEqual([uid for uid, _ in self.pushed], [bea.id])            # she sent the quote
        other = self.new_lead("Bo", "Lee", "+14155550802")
        self.quote(other, by=self.agent)
        User.objects.filter(pk=self.agent.pk).update(is_active=False)            # Xander left
        Conversation.objects.filter(contact=self.lead).update(assigned_to=None)
        self.tick(T0 + timedelta(days=2, hours=1))
        self.assertEqual([uid for uid, _ in self.pushed], [self.owner.id])
        self.assertEqual(self.slacked[0][2], ["Owners & admins (nobody else has these): Bo Lee (2 days)"])
        self.assertEqual([i["title"] for i in reminders.bell_items_for(self.owner, T0 + timedelta(days=2, hours=2))],
                         ["📄 Bo Lee hasn't replied since the quote (2 days)"])

    def test_one_pop_up_for_several_and_the_bell_has_each(self):
        self.quote(self.lead)
        self.quote(self.new_lead("Bo", "Lee", "+14155550802"), at=T0 - timedelta(days=1))
        self.tick(T0 + timedelta(days=2))
        [(uid, item)] = self.pushed
        self.assertEqual(item["title"], "📄 2 quotes are waiting on a reply")
        self.assertEqual(item["body"], "Bo Lee (3 days), Anna Gil (2 days)")      # longest-waiting first
        self.assertEqual(self.links, [("/inbox/", "Open the inbox")])                # several: the inbox
        self.assertTrue(item["url"].startswith("/inbox/"))
        bell = reminders.bell_items_for(self.agent, T0 + timedelta(days=2, hours=1))
        self.assertEqual(sorted(i["title"] for i in bell), ["📄 Anna Gil hasn't replied since the quote (2 days)",
                                                           "📄 Bo Lee hasn't replied since the quote (3 days)"])

    def test_not_outside_working_hours_not_old_quotes_not_opted_out(self):
        hours = self.hours
        self.quote(self.lead)
        hours.return_value = False
        self.tick(T0 + timedelta(days=2))
        self.assertEqual(self.pushed, [])
        hours.return_value = True
        Contact.objects.filter(pk=self.lead.pk).update(stage_changed_at=T0 - timedelta(days=31))
        self.tick(T0 + timedelta(days=2))
        self.assertEqual(self.pushed, [])                                      # quiet for a month: cold
        Contact.objects.filter(pk=self.lead.pk).update(stage_changed_at=T0, sms_status=Contact.SMSStatus.OPTED_OUT)
        self.tick(T0 + timedelta(days=2))
        self.assertEqual(self.pushed, [])


class StageClockTests(LeadRemindersBase):
    def test_who_set_the_stage_and_when(self):
        self.client.force_login(self.agent)
        self.client.post(f"/contacts/{self.lead.id}/stage/", {"stage": "Quote Sent"})
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.stage, self.lead.stage_changed_by), ("Quote Sent", self.agent))
        self.assertIsNotNone(self.lead.stage_changed_at)
        fields = dict(self.lead.custom_fields, stage="Qualified")                # the AI / an import: nobody
        self.lead.custom_fields = fields
        self.lead.save(update_fields=["custom_fields"])
        self.lead.refresh_from_db()
        self.assertIsNone(self.lead.stage_changed_by)

    def test_editing_the_lead_doesnt_restart_the_quote_clock(self):
        self.quote(self.lead)
        self.client.force_login(self.owner)
        self.client.post(f"/contacts/{self.lead.id}/edit/", {"phone": self.lead.phone, "first_name": "Annie",
                                                             "last_name": "Gil", "source": "Direct"})
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.first_name, self.lead.stage), ("Annie", "Quote Sent"))
        self.assertEqual((self.lead.stage_changed_at, self.lead.stage_changed_by), (T0, self.agent))


class RenewalTests(LeadRemindersBase):
    def renews(self, days, key="current_insurance_expiration_date", fmt="%m/%d/%Y", **extra):
        when = (T0 + timedelta(days=days)).date()
        lead = self.new_lead("Shen", "Zhang", "+14155550803", **{key: when.strftime(fmt)}, **extra)
        Conversation.objects.filter(contact=lead).update(assigned_to=self.agent)
        return lead

    def test_30_days_before_the_agent_hears_once(self):
        self.renews(30)
        self.tick(T0)
        self.assertEqual(self.titles(self.agent), ["📅 Shen Zhang's policy renews Jan 6 (in 30 days)"])
        self.assertEqual(self.slacked, [("renewal_soon", "📅 1 policy renews in the next 30 days: a good time to "
                                                          "reach out", ["Xander Smith: Shen Zhang (Jan 6, in 30 days)"])])
        chat = Conversation.objects.get(contact__first_name="Shen").id
        self.assertEqual(self.links, [(f"/inbox/{chat}/", "Open the chat")])         # one lead: its chat
        self.tick(T0 + timedelta(hours=1))
        self.tick(T0 + timedelta(days=5))
        self.assertEqual(self.pushed, [])

    def test_any_vendors_expiration_field(self):
        self.renews(10, key="current_home_insurance_expiration_date", fmt="%Y/%m/%d")
        self.tick(T0)
        self.assertEqual(self.titles(), ["📅 Shen Zhang's policy renews Dec 17 (in 10 days)"])

    def test_not_too_early_not_past_not_sold_not_other_dates(self):
        self.renews(31)
        self.tick(T0)
        self.assertEqual(self.pushed, [])
        Contact.objects.all().delete()
        self.renews(-3)
        self.tick(T0)
        self.assertEqual(self.pushed, [])
        Contact.objects.all().delete()
        self.renews(10, stage="Sold")
        self.tick(T0)
        self.assertEqual(self.pushed, [])
        Contact.objects.all().delete()
        self.renews(10, key="consent_expiration_date")
        self.tick(T0)
        self.assertEqual(self.pushed, [])

    def test_only_leads_someone_on_the_team_has_worked(self):
        lead = self.renews(10)
        Conversation.objects.filter(contact=lead).update(assigned_to=None)
        self.tick(T0)
        self.assertEqual(self.pushed, [])                                      # the yearly automation texts them
        conv = Conversation.objects.get(contact=lead)
        Message.objects.create(organization=self.org, conversation=conv, direction=Message.Direction.OUTBOUND,
                               sender_type=Message.SenderType.HUMAN, body="Hi Shen", sent_by=self.agent)
        self.tick(T0)
        self.assertEqual(self.titles(self.agent), ["📅 Shen Zhang's policy renews Dec 17 (in 10 days)"])


class WorkerTests(LeadRemindersBase):
    def test_the_worker_looks_every_5_minutes(self):
        cache.delete("lead-followup-reminders-scan")
        self.addCleanup(cache.delete, "lead-followup-reminders-scan")
        with patch.object(reminders, "send_due_lead_reminders", return_value=0) as scan:
            reminders.check_lead_reminders()
            reminders.check_lead_reminders()
        self.assertEqual(scan.call_count, 1)

    def test_existing_accounts_get_the_new_slack_alerts(self):
        old = Organization.objects.create(name="Old", slug="old-fu", slack_events=["hot_lead"])
        off = Organization.objects.create(name="Off", slug="off-fu", slack_events=[])
        importlib.import_module("core.migrations.0022_slack_lead_followups").add_followups(apps, None)
        old.refresh_from_db()
        off.refresh_from_db()
        self.assertEqual(old.slack_events, ["hot_lead", "quote_followup", "renewal_soon"])
        self.assertEqual(off.slack_events, [])
        self.assertIn("renewal_soon", Organization.objects.create(name="New", slug="new-fu").slack_events)

    def test_lead_reminders_list_is_kept(self):
        self.quote(self.lead)
        self.tick(T0 + timedelta(days=2))
        self.assertEqual(LeadReminder.objects.get().user, self.agent)

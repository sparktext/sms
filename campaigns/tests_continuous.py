"""Continuous campaigns: connected CRM (Ricochet360, mocked), lead sync, routing, the live page and its controls."""
import json
from datetime import timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from campaigns.consumers import CampaignConsumer
from campaigns.lead_sources import LeadSourceAuthError, LeadSourceError
from campaigns.lead_sources.ricochet import (
    do_not_text_reason,
    lead_category,
    normalize_base_url,
    to_ingest_dict,
)
from campaigns.lead_sources.sync import match_template, sync_due_sources, sync_source
from campaigns.models import Campaign, CampaignRecipient, LeadSource, RemoteLead
from campaigns.services import ensure_default_campaign_templates, process_campaign_batch
from core.models import AccountEvent, Organization, User
from messaging.models import PhoneNumber

LA = ZoneInfo("America/Los_Angeles")
KEY = "k" * 24                       # dummy key for tests (not a real credential)


def ricochet_time(dt) -> str:
    return dt.astimezone(LA).strftime("%m/%d/%Y %I:%M:%S %p")


class FakeRicochet:
    """In-memory stand-in for RicochetClient: rows newest first, details by id."""

    def __init__(self):
        self.rows, self.details, self.detail_calls = [], {}, []
        self.list_calls = 0
        self.fail_with = None

    def add(self, rid, *, when=None, status_id=8, lead_type="Auto", phone=None, **extra):
        when = when or timezone.now()
        self.rows.insert(0, {"id": rid, "created_at": ricochet_time(when), "current_status_id": status_id,
                             "vendor": "Everquote - Internet"})
        self.rows.sort(key=lambda r: -r["id"])
        detail = {"id": rid, "firstName": f"Lead{rid}", "lastName": "Test",
                  "phone": phone or f"415555{rid % 10000:04d}", "LeadType": lead_type,
                  "created_at": when.astimezone(LA).strftime("%Y-%m-%d %H:%M:%S"), **extra}
        self.details[rid] = detail

    def list_page(self, page):
        self.list_calls += 1
        if self.fail_with:
            raise self.fail_with
        start = (page - 1) * 50
        total = max(1, -(-len(self.rows) // 50))
        return self.rows[start:start + 50], total

    def lead_detail(self, rid):
        self.detail_calls.append(rid)
        return self.details[rid]


@override_settings(MESSAGING_PROVIDER="fake")
class ContinuousBase(TestCase):
    def setUp(self):
        quiet = patch("campaigns.services.can_text_now", return_value=True)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.org = Organization.objects.create(name="Pacific Haven", slug="pacific-haven-cc")
        self.owner = User.objects.create_user(email="owner@cc.test", password="pw-123456", organization=self.org,
                                              role=User.Role.OWNER, first_name="Olive")
        self.agent = User.objects.create_user(email="agent@cc.test", password="pw-123456", organization=self.org,
                                              role=User.Role.AGENT)
        self.phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550000", is_active=True,
                                                label="Main")
        self.today = timezone.now().astimezone(LA).replace(hour=0, minute=0, second=0, microsecond=0)
        self.source = LeadSource(organization=self.org, provider=LeadSource.Provider.RICOCHET,
                                 base_url="https://acme.ricochet.me", collect_since=self.today,
                                 new_status_ids=[8], created_by=self.owner)
        self.source.set_api_key(KEY)
        self.source.save()
        self.fake = FakeRicochet()
        client_patch = patch("campaigns.lead_sources.sync.get_client", return_value=self.fake)
        client_patch.start()
        self.addCleanup(client_patch.stop)
        self.web = Client()
        self.web.force_login(self.owner)

    def sync(self):
        result = sync_source(self.source, budget_seconds=30)
        self.source.refresh_from_db()
        return result

    def continuous(self, category="Auto", status=Campaign.Status.SENDING, **kw):
        return Campaign.objects.create(organization=self.org, name=f"{category} cc", phone_number=self.phone,
                                       message_template="Hi {{ first_name }}", kind=Campaign.Kind.CONTINUOUS,
                                       status=status, lead_source=self.source, lead_category=category,
                                       created_by=self.owner, **kw)


class RicochetHelpersTests(TestCase):
    def test_only_ricochet_https_addresses_are_accepted(self):
        self.assertEqual(normalize_base_url("rizwan.ricochet.me"), "https://rizwan.ricochet.me")
        self.assertEqual(normalize_base_url("https://Rizwan.ricochet.me/api/v4/leads"), "https://rizwan.ricochet.me")
        for bad in ("http://rizwan.ricochet.me", "https://ricochet.me.evil.com", "https://evil.com",
                    "https://rizwan.ricochet.me:8443", "https://169.254.169.254", "", "https://a.b.ricochet.me"):
            with self.assertRaises(LeadSourceError, msg=bad):
                normalize_base_url(bad)

    def test_category_comes_from_lead_type(self):
        self.assertEqual(lead_category({"LeadType": "auto"}), "Auto")
        self.assertEqual(lead_category({"LeadType": "HOME"}), "Home")
        self.assertEqual(lead_category({"LeadType": "CRM"}), "CRM")
        self.assertEqual(lead_category({}), "Other")

    def test_do_not_text_flags(self):
        self.assertTrue(do_not_text_reason({"do_not_text": "1"}))
        self.assertTrue(do_not_text_reason({"dnc_list_member": True}))
        self.assertEqual(do_not_text_reason({"do_not_text": "0", "dnc_list_member": 0}), "")

    def test_ingest_dict_keeps_useful_fields_only(self):
        data = to_ingest_dict({"firstName": "Ann", "phone": "4155550101", "ssn": "x", "VehicleMake": "Honda",
                               "office_id": 3}, None, lead_id=7, vendor="Everquote", category="Auto")
        self.assertEqual(data["phone"], "4155550101")
        self.assertEqual(data["custom_fields"]["vehicle_make"], "Honda")
        self.assertEqual(data["custom_fields"]["lead_type"], "Auto")
        self.assertNotIn("ssn", data["custom_fields"])
        self.assertNotIn("office_id", data["custom_fields"])


class LeadSourceSecretTests(ContinuousBase):
    def test_api_key_is_encrypted_at_rest(self):
        raw = LeadSource.objects.filter(pk=self.source.pk).values_list("api_key_encrypted", flat=True).get()
        self.assertNotIn(KEY, raw)
        self.assertEqual(self.source.api_key_hint, KEY[-4:])
        self.assertEqual(LeadSource.objects.get(pk=self.source.pk).get_api_key(), KEY)

    def test_unreadable_key_stops_syncing(self):
        LeadSource.objects.filter(pk=self.source.pk).update(api_key_encrypted="garbage")
        self.source.refresh_from_db()
        with patch("campaigns.lead_sources.sync.get_client", side_effect=lambda s: s.get_api_key()):
            sync_source(self.source)
        self.source.refresh_from_db()
        self.assertTrue(self.source.auth_failed)


class SyncTests(ContinuousBase):
    def test_new_leads_since_cutoff_are_imported_and_routed(self):
        self.continuous("Life")                                    # continuous campaigns already running here
        yesterday = self.today - timedelta(hours=2)
        self.fake.add(101, when=yesterday)                         # before the window: left alone
        self.fake.add(102, status_id=9)                            # not in a "new" status
        self.fake.add(103, do_not_text="1")                        # do-not-text
        self.fake.add(104, lead_type="Home")
        self.fake.add(105, lead_type="Auto")
        result = self.sync()

        self.assertEqual(result["error"], "")
        self.assertEqual(result["discovered"], 3)
        states = dict(RemoteLead.objects.values_list("remote_id", "state"))
        self.assertEqual(states, {103: "ignored", 104: "ready", 105: "ready"})
        self.assertEqual(self.source.high_water_id, 105)
        self.assertIsNotNone(self.source.last_ok_at)
        # A category with no campaign gets one, PAUSED, so nothing is texted until someone presses Start
        auto = Campaign.objects.get(lead_source=self.source, lead_category="Auto")
        home = Campaign.objects.get(lead_source=self.source, lead_category="Home")
        for camp in (auto, home):
            self.assertEqual(camp.status, Campaign.Status.PAUSED)
            self.assertTrue(camp.is_continuous)
            self.assertEqual(camp.recipients.filter(status=CampaignRecipient.Status.PENDING).count(), 1)
        self.assertTrue(AccountEvent.objects.filter(event_type="campaign_auto_created").exists())

    def test_next_pass_only_reads_leads_it_has_not_seen(self):
        self.fake.add(201)
        self.sync()
        self.fake.detail_calls.clear()
        self.fake.add(202)
        result = self.sync()
        self.assertEqual(result["discovered"], 1)
        self.assertEqual(self.fake.detail_calls, [202])
        self.assertEqual(self.source.high_water_id, 202)

    def test_list_is_not_reread_while_fresh_leads_wait_for_details(self):
        self.fake.add(251)
        self.fake.add(252)
        RemoteLead.objects.create(source=self.source, remote_id=252, state=RemoteLead.State.PENDING)
        self.source.last_discovered_at = timezone.now() - timedelta(seconds=20)
        self.source.save()
        self.sync()
        self.assertEqual(self.fake.list_calls, 0)               # spent the pass on details instead
        self.assertEqual(RemoteLead.objects.get(remote_id=252).state, RemoteLead.State.READY)
        self.sync()                                              # backlog done: the list is read again
        self.assertEqual(self.fake.list_calls, 1)
        self.assertTrue(RemoteLead.objects.filter(remote_id=251, state=RemoteLead.State.READY).exists())

    def test_old_backlog_still_rereads_the_list_once_a_minute(self):
        RemoteLead.objects.create(source=self.source, remote_id=260, state=RemoteLead.State.PENDING)
        self.fake.add(260)
        self.source.last_discovered_at = timezone.now() - timedelta(minutes=5)
        self.source.save()
        self.sync()
        self.assertEqual(self.fake.list_calls, 1)
        self.assertIsNotNone(self.source.last_discovered_at)

    def test_one_dashboard_refresh_per_pass_not_per_lead(self):
        for rid in (271, 272, 273):
            self.fake.add(rid)
        with patch("messaging.ws_broadcast.broadcast_inbox_event") as sent:
            self.sync()
        refreshes = [c for c in sent.call_args_list if c.args[1].get("event") == "dashboard_refresh"]
        self.assertEqual(RemoteLead.objects.filter(state=RemoteLead.State.READY).count(), 3)
        self.assertEqual(len(refreshes), 1)

    def test_reading_details_in_parallel_is_bounded_by_the_budget(self):
        from campaigns.lead_sources import sync as sync_mod
        self.assertGreaterEqual(sync_mod.DETAIL_THREADS, 8)
        for rid in range(1101, 1131):
            self.fake.add(rid)
        result = self.sync()
        self.assertEqual(result["ready"], 30)

    def test_ricochet_field_names_are_imported_not_refused(self):
        # Real Ricochet leads carry columns like RefID / VehicleMake: they used to make every import fail
        self.fake.add(1201, RefID="A-77", VehicleMake="Honda", Vehicle1Year="2019", **{"First Name": "dup"})
        result = self.sync()
        self.assertEqual(result["failed"], 0)
        rl = RemoteLead.objects.get(remote_id=1201)
        self.assertEqual(rl.state, RemoteLead.State.READY, rl.note)
        fields = rl.contact.custom_fields
        self.assertEqual(fields["ref_id"], "A-77")
        self.assertEqual(fields["vehicle_make"], "Honda")
        self.assertEqual(fields["vehicle1_year"], "2019")
        self.assertEqual(fields["lead_type"], "Auto")

    def test_refused_extra_fields_do_not_lose_the_lead(self):
        from django.core.exceptions import ValidationError

        from contacts import services as contact_services
        real = contact_services.ingest_lead_data

        def picky(**kw):
            if set(kw["raw_dict"]["custom_fields"]) - {"lead_type", "lead_source", "ricochet_lead_id", "lead_created_at"}:
                raise ValidationError("Unknown custom field 'x'. This field is not approved for this business.")
            return real(**kw)
        self.fake.add(1301, SomethingOdd="1")
        with patch("contacts.services.ingest_lead_data", side_effect=picky):
            self.sync()
        rl = RemoteLead.objects.get(remote_id=1301)
        self.assertEqual(rl.state, RemoteLead.State.READY, rl.note)
        self.assertNotIn("something_odd", rl.contact.custom_fields)

    def test_invalid_phone_is_skipped_not_failed(self):
        self.fake.add(1401, phone="19999999999")
        result = self.sync()
        self.assertEqual(result["failed"], 0)
        self.assertEqual(RemoteLead.objects.get(remote_id=1401).state, RemoteLead.State.IGNORED)

    def test_categories_offered_before_any_lead_arrives(self):
        from campaigns.lead_sources.sync import category_summary
        ensure_default_campaign_templates(self.org)
        summary = category_summary(self.source)
        names = {c["name"]: c["count"] for c in summary["categories"]}
        self.assertEqual(names.get("Auto"), 0)
        self.assertEqual(summary["found"], 0)

    def test_lead_joins_the_live_campaign_for_its_category(self):
        live = self.continuous("Auto")
        self.fake.add(301)
        self.sync()
        self.assertEqual(Campaign.objects.filter(lead_category="Auto").count(), 1)
        self.assertEqual(live.recipients.count(), 1)
        self.assertEqual(live.recipients.get().status, CampaignRecipient.Status.PENDING)

    def test_auto_created_campaign_uses_matching_template(self):
        ensure_default_campaign_templates(self.org)
        template = match_template(self.org, "Auto")
        self.assertIsNotNone(template)
        self.continuous("Life")
        self.fake.add(401)
        self.sync()
        self.assertEqual(Campaign.objects.get(lead_category="Auto").message_template, template.body)

    def test_first_scan_creates_no_campaigns_so_the_wizard_can(self):
        self.fake.add(451)
        self.sync()
        self.assertFalse(Campaign.objects.exists())
        self.assertEqual(RemoteLead.objects.get(remote_id=451).state, RemoteLead.State.READY)

    def test_lead_without_type_is_other(self):
        self.fake.add(501, lead_type="")
        self.sync()
        self.assertEqual(RemoteLead.objects.get(remote_id=501).category, "Other")

    def test_rejected_key_stops_syncing_until_reconnected(self):
        self.fake.fail_with = LeadSourceAuthError()
        result = self.sync()
        self.assertTrue(result["error"])
        self.assertTrue(self.source.auth_failed)
        self.fake.fail_with = None
        self.fake.add(601)
        sync_due_sources(timezone.now() + timedelta(hours=1))
        self.assertFalse(RemoteLead.objects.exists())

    def test_errors_back_off(self):
        self.fake.fail_with = LeadSourceError("Ricochet is busy")
        before = timezone.now()
        self.sync()
        self.assertEqual(self.source.consecutive_failures, 1)
        self.assertGreaterEqual(self.source.next_sync_at, before + timedelta(seconds=59))
        self.sync()
        self.assertEqual(self.source.consecutive_failures, 2)
        self.assertGreaterEqual(self.source.next_sync_at, before + timedelta(seconds=119))
        self.assertIn("busy", self.source.last_error)
        self.fake.fail_with = None
        self.sync()
        self.assertEqual(self.source.consecutive_failures, 0)
        self.assertEqual(self.source.last_error, "")

    def test_continuous_campaign_never_completes(self):
        live = self.continuous("Auto")
        self.fake.add(701)
        self.sync()
        process_campaign_batch(live, limit=10)
        live.refresh_from_db()
        self.assertEqual(live.sent_count, 1)
        self.assertEqual(live.status, Campaign.Status.SENDING)      # waits for the next lead


class ContinuousViewTests(ContinuousBase):
    def test_agents_cannot_use_continuous_campaigns(self):
        agent = Client()
        agent.force_login(self.agent)
        camp = self.continuous()
        xhr = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
        self.assertEqual(agent.get(reverse("campaigns:continuous_create")).status_code, 302)
        self.assertEqual(agent.post(reverse("campaigns:source_connect"), {}, **xhr).status_code, 403)
        self.assertEqual(agent.post(reverse("campaigns:continuous_action", args=[camp.id]),
                                    {"action": "pause"}, **xhr).status_code, 403)
        camp.refresh_from_db()
        self.assertEqual(camp.status, Campaign.Status.SENDING)

    def test_wizard_and_list_render(self):
        resp = self.web.get(reverse("campaigns:continuous_create"))
        self.assertContains(resp, "Ricochet360")
        self.assertContains(resp, "Connect Ricochet360")
        self.assertNotContains(resp, KEY)
        self.assertContains(self.web.get(reverse("campaigns:list")), "campaignTypeModal")

    @patch("campaigns.lead_sources.ricochet.RicochetClient.new_status_ids", return_value=[8])
    def test_connect_saves_key_encrypted_and_finds_categories(self, _status):
        LeadSource.objects.all().delete()
        self.fake.add(801, lead_type="Auto")
        self.fake.add(802, lead_type="Home")
        resp = self.web.post(reverse("campaigns:source_connect"), {
            "provider": "ricochet", "base_url": "newco.ricochet.me", "api_key": KEY, "collect_days": "0"})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["source"]["key_hint"], KEY[-4:])
        self.assertEqual({c["name"] for c in data["categories"]}, {"Auto", "Home"})
        self.assertNotIn(KEY, json.dumps(data))
        source = LeadSource.objects.get()
        self.assertEqual(source.base_url, "https://newco.ricochet.me")
        self.assertNotIn(KEY, source.api_key_encrypted)
        self.assertTrue(AccountEvent.objects.filter(event_type="lead_source_connected").exists())

    @patch("campaigns.lead_sources.ricochet.RicochetClient.new_status_ids", return_value=[8])
    def test_reconnect_retries_failed_leads(self, _status):
        self.fake.add(1501)
        RemoteLead.objects.create(source=self.source, remote_id=1501, state=RemoteLead.State.FAILED, attempts=1,
                                  note="Couldn't import: Unknown custom field 'RefID'.")
        self.source.high_water_id = 1501
        self.source.save()
        resp = self.web.post(reverse("campaigns:source_connect"), {
            "provider": "ricochet", "base_url": "acme.ricochet.me", "api_key": "", "collect_days": "0"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(RemoteLead.objects.get(remote_id=1501).state, RemoteLead.State.READY)
        self.assertEqual(resp.json()["failed"], 0)

    def test_connect_rejects_other_hosts_and_bad_keys(self):
        resp = self.web.post(reverse("campaigns:source_connect"), {
            "provider": "ricochet", "base_url": "https://evil.example.com", "api_key": KEY})
        self.assertEqual(resp.status_code, 400)
        with patch("campaigns.lead_sources.ricochet.RicochetClient.new_status_ids",
                   side_effect=LeadSourceAuthError()):
            resp = self.web.post(reverse("campaigns:source_connect"), {
                "provider": "ricochet", "base_url": "acme.ricochet.me", "api_key": "w" * 12})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(LeadSource.objects.get().get_api_key(), KEY)     # the good saved key is untouched

    def test_save_launches_with_leads_already_found(self):
        self.source.auto_create_campaigns = False
        self.source.save()
        self.fake.add(901)
        self.fake.add(902)
        self.sync()
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi {{ first_name }}!",
            "phone_number_id": self.phone.id, "launch": "1"})
        self.assertEqual(resp.status_code, 200, resp.content)
        camp = Campaign.objects.get(id=resp.json()["campaign_id"])
        self.assertEqual(camp.status, Campaign.Status.SENDING)
        self.assertEqual(camp.recipients.count(), 2)
        self.assertTrue(AccountEvent.objects.filter(event_type="campaign_started").exists())
        # A second campaign for the same category is refused and points at the first
        dup = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "x"})
        self.assertEqual(dup.status_code, 409)
        self.assertIn(str(camp.id), dup.json()["campaign_url"])

    def test_pause_start_delete(self):
        camp = self.continuous()
        url = reverse("campaigns:continuous_action", args=[camp.id])
        xhr = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
        self.assertEqual(self.web.post(url, {"action": "pause"}, **xhr).json()["campaign_status"], "paused")
        self.assertEqual(self.web.post(url, {"action": "start"}, **xhr).json()["campaign_status"], "sending")
        self.assertEqual(self.web.post(url, {"action": "start"}, **xhr).status_code, 400)   # already live
        self.assertEqual(self.web.post(url, {"action": "delete"}, **xhr).status_code, 200)
        self.assertFalse(Campaign.objects.filter(id=camp.id).exists())
        events = set(AccountEvent.objects.values_list("event_type", flat=True))
        self.assertTrue({"campaign_paused", "campaign_started", "campaign_deleted"} <= events)

    def test_start_refused_when_key_rejected(self):
        camp = self.continuous(status=Campaign.Status.PAUSED)
        LeadSource.objects.filter(pk=self.source.pk).update(auth_failed=True)
        resp = self.web.post(reverse("campaigns:continuous_action", args=[camp.id]), {"action": "start"},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp.status_code, 400)

    def test_live_page_and_snapshot(self):
        camp = self.continuous()
        self.fake.add(1001)
        self.sync()
        page = self.web.get(reverse("campaigns:detail", args=[camp.id]))
        self.assertContains(page, "lane-queue")
        self.assertContains(page, "lane-done")
        snap = self.web.get(reverse("campaigns:continuous_live", args=[camp.id])).json()
        self.assertEqual(snap["queue_count"], 1)
        self.assertEqual(snap["queue"][0]["contact_name"], "Lead1001 Test")
        process_campaign_batch(camp, limit=10)
        snap = self.web.get(reverse("campaigns:continuous_live", args=[camp.id])).json()
        self.assertEqual(snap["queue_count"], 0)
        self.assertEqual(snap["done"][0]["status"], "sent")

    def test_other_workspace_cannot_see_or_control(self):
        camp = self.continuous()
        other_org = Organization.objects.create(name="Other", slug="other-cc")
        outsider = User.objects.create_user(email="o@other.test", password="pw-123456", organization=other_org,
                                            role=User.Role.OWNER)
        c = Client()
        c.force_login(outsider)
        self.assertEqual(c.get(reverse("campaigns:continuous_live", args=[camp.id])).status_code, 404)
        self.assertEqual(c.post(reverse("campaigns:continuous_action", args=[camp.id]),
                                {"action": "delete"}).status_code, 404)
        self.assertTrue(Campaign.objects.filter(id=camp.id).exists())

    def test_live_socket_only_for_managers_of_the_workspace(self):
        camp = self.continuous()
        outsider_org = Organization.objects.create(name="Other", slug="other-ws")
        outsider = User.objects.create_user(email="ws@other.test", password="pw-123456", organization=outsider_org,
                                            role=User.Role.OWNER)
        may_watch = CampaignConsumer._may_watch.func      # the check itself, without the async wrapper
        self.assertTrue(may_watch(self.owner, str(camp.id)))
        self.assertFalse(may_watch(self.agent, str(camp.id)))
        self.assertFalse(may_watch(outsider, str(camp.id)))
        self.assertFalse(may_watch(self.owner, "abc"))


class LiveUpdateResilienceTests(ContinuousBase):
    def test_backfill_sends_one_live_update_not_one_per_lead(self):
        self.source.auto_create_campaigns = False
        self.source.save()
        for rid in (1601, 1602, 1603):
            self.fake.add(rid)
        self.sync()
        camp = self.continuous("Auto", status=Campaign.Status.PAUSED)
        from campaigns.lead_sources.sync import backfill
        with patch("campaigns.ws_broadcast.broadcast_campaign_progress") as progress:
            self.assertEqual(backfill(camp), 3)
        self.assertEqual(progress.call_count, 1)

    def test_unreachable_channel_layer_is_skipped_for_a_while(self):
        from messaging import ws_broadcast

        class DeadLayer:
            calls = 0

            async def group_send(self, group, message):
                DeadLayer.calls += 1
                raise ConnectionError("redis down")
        self.addCleanup(setattr, ws_broadcast, "_layer_down_until", 0.0)
        layer = DeadLayer()
        with self.assertRaises(ConnectionError):
            ws_broadcast.send_to_group(layer, "g", {})
        ws_broadcast.send_to_group(layer, "g", {})         # skipped: no second wait on a dead connection
        ws_broadcast.send_to_group(layer, "g", {})
        self.assertEqual(DeadLayer.calls, 1)


class ScheduleAndStatsTests(ContinuousBase):
    def _local(self, dt):
        return dt.astimezone(ZoneInfo(self.org.timezone)).strftime("%Y-%m-%dT%H:%M")

    def test_schedule_creates_a_scheduled_campaign_that_still_collects_leads(self):
        self.source.auto_create_campaigns = False
        self.source.save()
        when = timezone.now() + timedelta(days=1)
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi!", "mode": "schedule",
            "scheduled_at": self._local(when)})
        self.assertEqual(resp.status_code, 200, resp.content)
        camp = Campaign.objects.get(id=resp.json()["campaign_id"])
        self.assertEqual(camp.status, Campaign.Status.SCHEDULED)
        self.assertLess(abs((camp.scheduled_at - when).total_seconds()), 61)
        self.fake.add(1701)
        self.sync()
        self.assertEqual(camp.recipients.count(), 1)              # queued, waiting for the start time
        self.assertEqual(camp.recipients.get().status, CampaignRecipient.Status.PENDING)

    def test_schedule_needs_a_future_time(self):
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi!", "mode": "schedule",
            "scheduled_at": self._local(timezone.now() - timedelta(hours=1))})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(Campaign.objects.exists())

    def test_save_keeps_it_paused(self):
        resp = self.web.post(reverse("campaigns:continuous_save"), {
            "source_id": self.source.id, "recontact_leads": "yes", "category": "Auto", "message": "Hi!", "mode": "save"})
        self.assertEqual(Campaign.objects.get(id=resp.json()["campaign_id"]).status, Campaign.Status.PAUSED)

    def test_scheduled_campaign_can_start_now_or_be_paused(self):
        camp = self.continuous(status=Campaign.Status.SCHEDULED, scheduled_at=timezone.now() + timedelta(days=1))
        url = reverse("campaigns:continuous_action", args=[camp.id])
        xhr = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
        self.assertEqual(self.web.post(url, {"action": "pause"}, **xhr).json()["campaign_status"], "paused")
        camp.refresh_from_db()
        self.assertIsNone(camp.scheduled_at)
        Campaign.objects.filter(pk=camp.pk).update(status=Campaign.Status.SCHEDULED,
                                                   scheduled_at=timezone.now() + timedelta(days=1))
        self.assertEqual(self.web.post(url, {"action": "start"}, **xhr).json()["campaign_status"], "sending")

    def test_stats_are_per_date_but_queue_is_now(self):
        camp = self.continuous()
        for rid in (1801, 1802, 1803):
            self.fake.add(rid)
        self.sync()
        process_campaign_batch(camp, limit=2)                     # 2 sent today, 1 still queued
        old = camp.recipients.filter(status=CampaignRecipient.Status.SENT).first()
        CampaignRecipient.objects.filter(pk=old.pk).update(sent_at=timezone.now() - timedelta(days=3))
        live = reverse("campaigns:continuous_live", args=[camp.id])
        today = self.web.get(live, {"period": "today"}).json()
        week = self.web.get(live, {"period": "7d"}).json()
        yesterday = self.web.get(live, {"period": "yesterday"}).json()
        self.assertEqual((today["sent_count"], week["sent_count"], yesterday["sent_count"]), (1, 2, 0))
        self.assertEqual(today["queue_count"], 1)
        self.assertEqual(week["queue_count"], 1)
        self.assertEqual(self.web.get(live, {"period": "nonsense"}).json()["period"], "today")

    def test_wizard_hides_phone_with_one_number_and_has_editable_name(self):
        page = self.web.get(reverse("campaigns:continuous_create")).content.decode()
        self.assertIn('id="name"', page)
        self.assertIn('type="hidden" id="phone"', page)
        self.assertNotIn("Send from", page)
        PhoneNumber.objects.create(organization=self.org, e164="+14155550001", is_active=True, label="Second")
        page = self.web.get(reverse("campaigns:continuous_create")).content.decode()
        self.assertIn("Send from", page)

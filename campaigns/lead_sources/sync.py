"""Pulling new leads from a connected CRM into continuous campaigns.

One sync pass (sync_source), bounded in time so the campaign worker keeps sending meanwhile:
  1. discover : read the CRM's lead list (newest first) down to what we've already seen or to `collect_since`;
                every lead in a "new" status becomes a RemoteLead (PENDING). Recorded once (unique per source).
  2. enrich   : fetch each pending lead's details (its category lives there), import it as a Contact
                (contacts.services.ingest_lead_data: consent, phone normalisation, custom fields) -> READY.
                Do-not-text / no phone -> IGNORED. Repeated failures -> FAILED.
  3. route    : a READY lead joins the continuous campaign for its category (status Live or Paused). No such
                campaign -> one is created, PAUSED, with a matching SMS template (source.auto_create_campaigns).

Errors: the CRM rejecting the key stops syncing (auth_failed) until someone reconnects; other errors back off
(1, 2, 4 ... 30 min). Everything is logged ("lead_sync ..."), and the source keeps last_error for the UI.
"""
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from campaigns.models import Campaign, CampaignRecipient, LeadSource, RemoteLead

from . import get_client
from .errors import LeadSourceAuthError, LeadSourceError

logger = logging.getLogger("campaigns.lead_sync")

DISCOVER_MAX_PAGES = 20            # 4,000 leads a pass: far more than a day's leads
# The category (LeadType) is only in each lead's own record (the list has no such field and Ricochet ignores
# field selection), so that call can't be skipped: ~1s each, so they run in parallel (~12 a second measured)
DETAIL_BATCH = 120
DETAIL_THREADS = 12
REDISCOVER_AFTER = timedelta(seconds=60)
MAX_DETAIL_ATTEMPTS = 5
POLL_EVERY = timedelta(seconds=60)
BACKLOG_POLL = timedelta(seconds=5)
MAX_BACKOFF = timedelta(minutes=30)
LOCK_FOR = timedelta(seconds=120)


# ------------------------------------------------------------------------------------------------------------------
# Locking: one sync per source at a time, across processes
# ------------------------------------------------------------------------------------------------------------------

def _claim(source) -> bool:
    now = timezone.now()
    claimed = LeadSource.objects.filter(pk=source.pk).filter(
        Q(sync_lock_until__isnull=True) | Q(sync_lock_until__lt=now)
    ).update(sync_lock_until=now + LOCK_FOR)
    return bool(claimed)


def _release(source) -> None:
    LeadSource.objects.filter(pk=source.pk).update(sync_lock_until=None)


# ------------------------------------------------------------------------------------------------------------------
# The pass
# ------------------------------------------------------------------------------------------------------------------

def sync_source(source: LeadSource, budget_seconds: float = 10.0, force_discover: bool = False) -> dict:
    """One bounded sync pass. Never raises: problems are recorded on the source and returned in "error"."""
    result = {"discovered": 0, "ready": 0, "ignored": 0, "failed": 0, "routed": 0, "error": "", "skipped": False}
    if not source.is_active or source.auth_failed:
        result["skipped"] = True
        return result
    if not _claim(source):
        result["skipped"] = True              # someone else is syncing it right now
        return result

    deadline = time.monotonic() + budget_seconds
    now = timezone.now()
    try:
        client = get_client(source)
        # While a first scan is still reading lead details, don't spend the pass re-reading the list
        if force_discover or _needs_discovery(source, now):
            result["discovered"] = _discover(client, source, deadline)
            source.last_discovered_at = now
        from messaging.ws_broadcast import batched_dashboard_refresh
        with batched_dashboard_refresh():           # one dashboard refresh per pass, not one per imported lead
            stats = _enrich(client, source, deadline)
        result.update(stats)
        backlog = RemoteLead.objects.filter(source=source, state=RemoteLead.State.PENDING).exists()
        source.last_ok_at = now
        source.consecutive_failures = 0
        source.last_error = ""
        source.next_sync_at = now + (BACKLOG_POLL if backlog else POLL_EVERY)
        if any(result[k] for k in ("discovered", "ready", "ignored", "failed")):
            logger.info("lead_sync source=%s org=%s discovered=%d ready=%d ignored=%d failed=%d routed=%d backlog=%s",
                        source.id, source.organization_id, result["discovered"], result["ready"], result["ignored"],
                        result["failed"], result["routed"], backlog)
    except LeadSourceAuthError as exc:
        result["error"] = exc.message
        source.auth_failed = True
        source.last_error, source.last_error_at = exc.message, now
        logger.error("lead_sync source=%s org=%s STOPPED: the CRM rejected the API key", source.id,
                     source.organization_id)
    except Exception as exc:
        from core.secrets import SecretUnreadable
        if isinstance(exc, SecretUnreadable):
            message = "The saved API key can't be read any more. Connect the CRM again."
            source.auth_failed = True
        else:
            message = exc.message if isinstance(exc, LeadSourceError) else "Unexpected error while syncing leads."
        result["error"] = message
        source.consecutive_failures += 1
        source.last_error, source.last_error_at = message[:300], now
        wait = min(MAX_BACKOFF, timedelta(minutes=2 ** min(source.consecutive_failures - 1, 5)))
        source.next_sync_at = now + wait
        log = logger.warning if isinstance(exc, LeadSourceError) else logger.exception
        log("lead_sync source=%s org=%s failed (%d in a row, retry in %s): %s", source.id, source.organization_id,
            source.consecutive_failures, wait, message)
    finally:
        source.last_sync_at = now
        source.sync_lock_until = None
        source.save(update_fields=["last_sync_at", "last_ok_at", "last_discovered_at", "next_sync_at", "consecutive_failures",
                                   "last_error", "last_error_at", "auth_failed", "high_water_id", "sync_lock_until"])
    return result


def _needs_discovery(source, now) -> bool:
    """While leads are waiting for their details, read the list at most once a minute (the pass goes on details)."""
    if not RemoteLead.objects.filter(source=source, state=RemoteLead.State.PENDING).exists():
        return True
    return source.last_discovered_at is None or now - source.last_discovered_at >= REDISCOVER_AFTER


def _org_tz(source) -> str:
    return getattr(source.organization, "timezone", "") or "America/Los_Angeles"


def _discover(client, source, deadline) -> int:
    """Walk the newest-first list until a lead we've seen, one older than collect_since, or the end."""
    from .ricochet import parse_ricochet_time
    tz = _org_tz(source)
    new_ids = set(int(i) for i in (source.new_status_ids or [8]))
    found, highest, reached_known, end_of_list = [], source.high_water_id, False, False
    for page in range(1, DISCOVER_MAX_PAGES + 1):
        rows, total_pages = client.list_page(page)
        for row in rows:
            try:
                rid = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            created = parse_ricochet_time(row.get("created_at"), tz)
            if rid <= source.high_water_id or (created and created < source.collect_since):
                reached_known = True
                break
            highest = max(highest, rid)
            try:
                status_id = int(row.get("current_status_id") or row.get("status_id") or 0)
            except (TypeError, ValueError):
                status_id = 0
            if status_id in new_ids:
                found.append(RemoteLead(source=source, remote_id=rid, remote_created_at=created,
                                        remote_status_id=status_id, vendor=str(row.get("vendor") or "")[:120]))
        end_of_list = not rows or page >= (total_pages or page)
        if reached_known or end_of_list:
            break
        if time.monotonic() > deadline:
            break
    if found:
        RemoteLead.objects.bulk_create(found, ignore_conflicts=True)
    # Only move the bookmark once the list was read down to known ground (or its end): if a pass stopped early
    # (time / page limit), the next pass reads from the top again and nothing in between is skipped
    if reached_known or end_of_list:
        source.high_water_id = highest
    else:
        logger.warning("lead_sync source=%s stopped listing before reaching known leads; continues next pass",
                       source.id)
    return len(found)


def _enrich(client, source, deadline) -> dict:
    from .ricochet import do_not_text_reason, lead_category, to_ingest_dict
    stats = {"ready": 0, "ignored": 0, "failed": 0, "routed": 0}
    pending = list(RemoteLead.objects.filter(source=source, state=RemoteLead.State.PENDING)
                   .order_by("remote_id")[:DETAIL_BATCH])
    if not pending or time.monotonic() > deadline:
        return stats

    def fetch(rl):
        if time.monotonic() > deadline:
            return rl, None, None
        try:
            return rl, client.lead_detail(rl.remote_id), None
        except LeadSourceAuthError:
            raise
        except LeadSourceError as exc:
            return rl, None, exc

    with ThreadPoolExecutor(max_workers=DETAIL_THREADS) as pool:
        fetched = list(pool.map(fetch, pending))

    import_deadline = deadline + 5                     # details already fetched: allow a little longer to save them
    for rl, detail, error in fetched:
        if detail is None and error is None:
            continue                                   # out of time: next pass
        if time.monotonic() > import_deadline:
            break                                      # the rest stay pending for the next pass
        if error is not None:
            rl.attempts += 1
            rl.note = error.message[:255]
            if rl.attempts >= MAX_DETAIL_ATTEMPTS or not error.retryable:
                rl.state = RemoteLead.State.FAILED
                stats["failed"] += 1
                logger.warning("lead_sync source=%s lead=%s FAILED after %d tries: %s", source.id, rl.remote_id,
                               rl.attempts, rl.note)
            rl.save(update_fields=["attempts", "note", "state", "updated_at"])
            continue
        rl.category = lead_category(detail)
        reason = do_not_text_reason(detail)
        if reason:
            rl.state, rl.note = RemoteLead.State.IGNORED, reason
            rl.save(update_fields=["category", "state", "note", "updated_at"])
            stats["ignored"] += 1
            continue
        data = to_ingest_dict(detail, None, lead_id=rl.remote_id, vendor=rl.vendor, category=rl.category)
        if not data["phone"]:
            rl.state, rl.note = RemoteLead.State.IGNORED, "No phone number in Ricochet"
            rl.save(update_fields=["category", "state", "note", "updated_at"])
            stats["ignored"] += 1
            continue
        try:
            contact = _import_contact(source, data)
        except Exception as exc:
            rl.attempts += 1
            msg = "; ".join(getattr(exc, "messages", []) or [str(exc)])[:220]
            if "valid phone number" in msg:
                # A fake / foreign number: nothing to text, so it's skipped like a do-not-text lead
                rl.state, rl.note = RemoteLead.State.IGNORED, "Phone number isn't a valid US mobile number"
                stats["ignored"] += 1
            else:
                rl.note = f"Couldn't import: {msg}"
                if rl.attempts >= MAX_DETAIL_ATTEMPTS or exc.__class__.__name__ == "ValidationError":
                    rl.state = RemoteLead.State.FAILED
                    stats["failed"] += 1
            rl.save(update_fields=["category", "attempts", "note", "state", "updated_at"])
            logger.warning("lead_sync source=%s lead=%s import failed: %s", source.id, rl.remote_id, msg)
            continue
        rl.contact, rl.state, rl.note = contact, RemoteLead.State.READY, ""
        rl.save(update_fields=["category", "contact", "state", "note", "updated_at"])
        stats["ready"] += 1
        if route_lead(rl):
            stats["routed"] += 1
    return stats


def _import_contact(source, data):
    """Save the lead as a contact (consent, phone check, custom fields). If one of the CRM's extra fields is refused,
    the lead still comes in with its core fields rather than being lost."""
    from django.core.exceptions import ValidationError

    from contacts.services import ingest_lead_data

    from .ricochet import CORE_FIELDS
    try:
        with transaction.atomic():
            return ingest_lead_data(organization=source.organization, raw_dict=data, source="api",
                                    default_consent=True)[0]
    except ValidationError as exc:
        if "custom field" not in " ".join(getattr(exc, "messages", []) or [str(exc)]).lower():
            raise
        logger.warning("lead_sync source=%s extra fields refused (%s); importing with core fields only",
                       source.id, "; ".join(exc.messages)[:200])
        core = {k: v for k, v in data["custom_fields"].items() if k in CORE_FIELDS}
        with transaction.atomic():
            return ingest_lead_data(organization=source.organization, raw_dict={**data, "custom_fields": core},
                                    source="api", default_consent=True)[0]


# ------------------------------------------------------------------------------------------------------------------
# Routing leads into campaigns
# ------------------------------------------------------------------------------------------------------------------

# Live, paused and scheduled campaigns all take new leads (they queue until the campaign is live)
ROUTABLE = (Campaign.Status.SENDING, Campaign.Status.PAUSED, Campaign.Status.SCHEDULED)


def campaign_for_category(source, category):
    """The continuous campaign texting this category of this source's leads (Live ones first, then oldest)."""
    return (Campaign.objects.filter(kind=Campaign.Kind.CONTINUOUS, lead_source=source,
                                    lead_category__iexact=category, status__in=ROUTABLE)
            .order_by("-status", "created_at").first())       # sending > scheduled > paused: Live first


def route_lead(rl: RemoteLead) -> Campaign | None:
    if not rl.contact_id or rl.state != RemoteLead.State.READY:
        return None
    campaign = campaign_for_category(rl.source, rl.category)
    # A new category gets its own (paused) campaign only once continuous campaigns are running from this CRM:
    # during setup the leads just wait, and the campaign the user creates in the wizard takes them (backfill)
    if campaign is None and rl.source.auto_create_campaigns and Campaign.objects.filter(
            lead_source=rl.source, kind=Campaign.Kind.CONTINUOUS).exists():
        campaign = auto_create_campaign(rl.source, rl.category)
    if campaign is None:
        return None
    add_lead(campaign, rl.contact)
    return campaign


def default_message_for(category: str) -> str:
    what = f"{category.lower()} insurance" if category and category != "Other" else "insurance"
    return ("Hi {{ first_name }}, this is {{ business_name }}. Thanks for requesting a " + what +
            " quote! When's a good time for a quick call to go over your options?")


def match_template(organization, category: str):
    """The SMS template for this category of new leads (Auto -> "Auto Quote 1 ..."), or None."""
    from campaigns.services import _template_for_kind
    kind = (category or "").strip().lower()
    if not kind or kind == "other":
        return None
    return _template_for_kind(organization, kind, 1)


def auto_create_campaign(source, category) -> Campaign | None:
    """A PAUSED continuous campaign for a category nobody set up yet: leads queue, nothing is sent until Start."""
    from campaigns.services import _next_campaign_name
    from messaging.models import PhoneNumber
    phone = PhoneNumber.get_default_for_org(source.organization)
    if phone is None:
        logger.warning("lead_sync source=%s can't create a campaign for '%s': no sending number", source.id, category)
        return None
    template = match_template(source.organization, category)
    try:
        with transaction.atomic():
            campaign = Campaign.objects.create(
                organization=source.organization,
                name=_next_campaign_name(source.organization, f"{category} Leads · Continuous"),
                phone_number=phone,
                message_template=template.body if template else default_message_for(category),
                kind=Campaign.Kind.CONTINUOUS,
                status=Campaign.Status.PAUSED,
                lead_source=source,
                lead_category=category,
                created_by=source.created_by,
            )
    except IntegrityError:
        return campaign_for_category(source, category)
    logger.info("lead_sync source=%s created PAUSED campaign #%s for new category '%s' (template: %s)",
                source.id, campaign.id, category, template.name if template else "default text")
    from core.audit import team_event
    team_event(None, "campaign_auto_created", org=source.organization, campaign_id=campaign.id,
               category=category, template=template.name if template else "")
    try:
        from campaigns.ws_broadcast import broadcast_campaign_list_update
        broadcast_campaign_list_update(campaign, action="created")
    except Exception:
        pass
    return campaign


def add_lead(campaign: Campaign, contact, broadcast: bool = True) -> CampaignRecipient | None:
    """Queue this lead in the campaign (once). Not opted in -> recorded as skipped, never texted."""
    from campaigns.services import render_campaign_message
    from compliance.services import can_send_marketing
    from contacts.models import Contact
    body = render_campaign_message(template=campaign.message_template, contact=contact,
                                   organization=campaign.organization)
    allowed = can_send_marketing(contact)
    reason = "" if allowed else ("Contact opted out (STOP received)" if contact.sms_status == Contact.SMSStatus.OPTED_OUT
                                 else "No active opt-in consent on file")
    recipient, created = CampaignRecipient.objects.get_or_create(
        campaign=campaign, contact=contact,
        defaults={"personalized_body": body,
                  "status": CampaignRecipient.Status.PENDING if allowed else CampaignRecipient.Status.SKIPPED,
                  "skip_reason": reason},
    )
    if not created:
        return None
    Campaign.objects.filter(pk=campaign.pk).update(total_recipients=campaign.recipients.count())
    campaign.refresh_from_db(fields=["total_recipients"])
    from campaigns.services import refresh_campaign_counts
    refresh_campaign_counts(campaign)
    if broadcast:
        try:
            from campaigns.ws_broadcast import broadcast_campaign_progress
            broadcast_campaign_progress(campaign, [recipient_payload(recipient)])
        except Exception:
            pass
    return recipient


def recipient_payload(r: CampaignRecipient) -> dict:
    c = r.contact
    name = f"{c.first_name} {c.last_name}".strip() or c.phone
    return {
        "id": r.id, "contact_id": c.id, "status": r.status, "status_display": r.get_status_display(), "contact_name": name,
        "contact_phone": c.phone, "skip_reason": r.skip_reason, "error_message": r.error_message,
        "sent_at": "", "conversation_id": r.message.conversation_id if r.message_id else None,
    }


def backfill(campaign: Campaign) -> int:
    """A new continuous campaign takes the leads of its category that already arrived (since collect_since)."""
    added = 0
    leads = (RemoteLead.objects.filter(source=campaign.lead_source, category__iexact=campaign.lead_category,
                                       state=RemoteLead.State.READY, contact__isnull=False)
             .select_related("contact").order_by("remote_id"))
    for rl in leads:
        owner = campaign_for_category(campaign.lead_source, campaign.lead_category)
        if owner and owner.id != campaign.id and CampaignRecipient.objects.filter(campaign=owner, contact=rl.contact).exists():
            continue                                    # another campaign already has this lead
        if add_lead(campaign, rl.contact, broadcast=False):
            added += 1
    if added:
        try:                                            # one live update for the whole batch
            from campaigns.ws_broadcast import broadcast_campaign_progress
            campaign.refresh_from_db()
            broadcast_campaign_progress(campaign)
        except Exception:
            pass
    return added


# ------------------------------------------------------------------------------------------------------------------
# For the wizard and the worker
# ------------------------------------------------------------------------------------------------------------------

def template_categories(organization) -> list[str]:
    """Lines of business the workspace has SMS templates for ("Auto Quote 1 ..." -> "Auto")."""
    import re

    from campaigns.models import CampaignTemplate
    names = CampaignTemplate.objects.filter(organization=organization).values_list("name", flat=True)
    found = {m.group(1).title() for n in names if (m := re.match(r"\s*([A-Za-z]+)\s+quote\s+\d", n or "", re.I))}
    return sorted(found)


def category_summary(source: LeadSource) -> dict:
    """Categories to offer (with how many new leads of each are ready to text) and how the scan is going.

    Offered: categories of leads found in the window, plus ones seen on skipped / failed leads and the ones the
    workspace has templates for, so a campaign can be set up before the first lead of the day arrives."""
    leads = RemoteLead.objects.filter(source=source)
    ready = dict(leads.filter(state=RemoteLead.State.READY).values_list("category").annotate(n=Count("id")))
    seen = set(leads.exclude(category="").values_list("category", flat=True).distinct())
    names = {n or "Other" for n in ready} | seen | set(template_categories(source.organization))
    existing = {c.lead_category.lower(): c for c in Campaign.objects.filter(
        lead_source=source, kind=Campaign.Kind.CONTINUOUS, status__in=ROUTABLE)}
    categories = []
    for name in names:
        camp = existing.get(name.lower())
        categories.append({"name": name, "count": ready.get(name, 0) + (ready.get("", 0) if name == "Other" else 0),
                           "campaign_id": camp.id if camp else None, "campaign_name": camp.name if camp else ""})
    categories.sort(key=lambda c: (-c["count"], c["name"]))
    failed = leads.filter(state=RemoteLead.State.FAILED)
    top_failure = failed.exclude(note="").values_list("note").annotate(n=Count("id")).order_by("-n").first()
    return {
        "categories": categories,
        "found": sum(ready.values()),
        "pending": leads.filter(state=RemoteLead.State.PENDING).count(),
        "ignored": leads.filter(state=RemoteLead.State.IGNORED).count(),
        "failed": failed.count(),
        "failed_reason": top_failure[0] if top_failure else "",
        "collect_since": source.collect_since.isoformat(),
        "last_error": source.last_error,
        "auth_failed": source.auth_failed,
        "last_ok_at": source.last_ok_at.isoformat() if source.last_ok_at else "",
    }


def sync_due_sources(now=None, budget_seconds: float = 8.0) -> int:
    """Called by the campaign worker every pass: sync the sources whose turn it is. Returns leads made ready."""
    now = now or timezone.now()
    due = LeadSource.objects.filter(is_active=True, auth_failed=False).filter(
        Q(next_sync_at__isnull=True) | Q(next_sync_at__lte=now)).select_related("organization", "created_by")
    ready = 0
    for source in due:
        result = sync_source(source, budget_seconds=budget_seconds)
        ready += result["ready"]
    return ready

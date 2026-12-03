"""Continuous campaigns: connect a CRM, pick a category of new leads, pick the SMS, launch; then every new lead of
that category is texted as it arrives, until the campaign is paused or deleted.

Owner / admin only (core.permissions.manager_required). Every step is logged and recorded in the audit trail.
"""
import json
import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from core.audit import team_event
from core.models import AccountEvent
from core.permissions import manager_required
from messaging.models import PhoneNumber

from .lead_sources import PROVIDERS, LeadSourceError
from .lead_sources.sync import (
    backfill,
    campaign_for_category,
    category_summary,
    default_message_for,
    match_template,
    recipient_payload,
    sync_source,
)
from .models import Campaign, CampaignRecipient, CampaignTemplate, LeadSource, RemoteLead

logger = logging.getLogger("campaigns.continuous")

COLLECT_CHOICES = [(0, "Today"), (1, "Since yesterday"), (3, "Last 3 days"), (7, "Last 7 days")]
LIVE_LIMIT = 150


def _org(request):
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")
    return org


def _error(message: str, status: int = 400):
    return JsonResponse({"status": "error", "message": message}, status=status)


def _start_of_day(org, days_back: int):
    tz = ZoneInfo(getattr(org, "timezone", "") or "America/Los_Angeles")
    today = timezone.now().astimezone(tz).date() - timedelta(days=days_back)
    return timezone.datetime(today.year, today.month, today.day, tzinfo=tz)


def _source_json(source: LeadSource) -> dict:
    provider = next((p for p in PROVIDERS if p["id"] == source.provider), {})
    return {
        "id": source.id, "provider": source.provider, "provider_name": provider.get("name", source.provider),
        "base_url": source.base_url, "key_hint": source.api_key_hint, "auth_failed": source.auth_failed,
        "last_error": source.last_error, "collect_since": source.collect_since.isoformat(),
    }


def _summary_with_templates(source: LeadSource) -> dict:
    summary = category_summary(source)
    for cat in summary["categories"]:
        template = match_template(source.organization, cat["name"])
        cat["template_id"] = template.id if template else None
        cat["template_name"] = template.name if template else ""
    return summary


# ------------------------------------------------------------------------------------------------------------------
# Wizard
# ------------------------------------------------------------------------------------------------------------------

@login_required
@never_cache
@manager_required
def continuous_create(request):
    org = _org(request)
    from .services import ensure_default_campaign_templates
    ensure_default_campaign_templates(org)
    sources = list(LeadSource.objects.filter(organization=org, is_active=True).order_by("-updated_at"))
    templates = [{"id": t.id, "name": t.name, "category": t.category_display, "body": t.body}
                 for t in CampaignTemplate.objects.filter(organization=org).exclude(category="quick_reply")
                 .order_by("name")]
    phones = list(PhoneNumber.objects.filter(organization=org, is_active=True))
    default_phone = PhoneNumber.get_default_for_org(org)
    return render(request, "campaigns/continuous_create.html", {
        "providers": PROVIDERS,
        "sources_json": json.dumps([_source_json(s) for s in sources]),
        "templates_json": json.dumps(templates),
        "phones": phones,
        "default_phone_id": default_phone.id if default_phone else None,
        "collect_choices": COLLECT_CHOICES,
    })


@login_required
@require_POST
@manager_required
def source_connect(request):
    """Check the API key with the CRM, save it (encrypted) and do a first scan for new leads."""
    org = _org(request)
    provider = request.POST.get("provider", "").strip()
    if provider != LeadSource.Provider.RICOCHET:
        return _error("That CRM isn't available yet.")
    api_key = request.POST.get("api_key", "").strip()
    try:
        days = int(request.POST.get("collect_days", "0"))
    except ValueError:
        days = 0
    days = days if days in dict(COLLECT_CHOICES) else 0

    from .lead_sources.ricochet import RicochetClient, normalize_base_url
    try:
        base_url = normalize_base_url(request.POST.get("base_url", ""))
    except LeadSourceError as exc:
        return _error(exc.message)
    existing = LeadSource.objects.filter(organization=org, provider=provider, base_url=base_url).first()
    if not api_key and existing and not existing.auth_failed:
        api_key = existing.get_api_key()             # reconnecting to change the window keeps the saved key
    if len(api_key) < 8:
        return _error("Paste the API key from Ricochet (Settings → API).")

    try:
        status_ids = RicochetClient(base_url, api_key).new_status_ids()
    except LeadSourceError as exc:
        logger.warning("CRM connect failed org=%s provider=%s host=%s: %s", org.id, provider, base_url, exc.message)
        team_event(request, AccountEvent.EventType.LEAD_SOURCE_CONNECTED, provider=provider, base_url=base_url,
                   ok=False, error=exc.message)
        return _error(exc.message)

    collect_since = _start_of_day(org, days)
    with transaction.atomic():
        source = existing or LeadSource(organization=org, provider=provider, base_url=base_url,
                                        created_by=request.user, collect_since=collect_since)
        if existing and collect_since < existing.collect_since:
            source.high_water_id = 0              # a wider window: read the list again (known leads are skipped)
        source.collect_since = min(collect_since, existing.collect_since) if existing else collect_since
        source.set_api_key(api_key)
        source.new_status_ids = status_ids
        source.is_active, source.auth_failed = True, False
        source.consecutive_failures, source.last_error, source.next_sync_at = 0, "", None
        source.save()
        # Reconnecting retries leads that failed to import (e.g. after a fix); they were never texted
        retried = RemoteLead.objects.filter(source=source, state=RemoteLead.State.FAILED).update(
            state=RemoteLead.State.PENDING, attempts=0, note="")
    if retried:
        logger.info("CRM reconnect source=%s: retrying %d lead(s) that failed before", source.id, retried)
    team_event(request, AccountEvent.EventType.LEAD_SOURCE_CONNECTED, provider=provider, base_url=base_url,
               ok=True, source_id=source.id, key_hint=source.api_key_hint, collect_days=days,
               reconnected=bool(existing))
    logger.info("CRM connected org=%s source=%s provider=%s host=%s window_days=%d", org.id, source.id, provider,
                base_url, days)

    result = sync_source(source, budget_seconds=12, force_discover=True)
    source.refresh_from_db()
    return JsonResponse({"status": "success", "source": _source_json(source), "sync": result,
                         **_summary_with_templates(source)})


@login_required
@require_GET
@manager_required
def source_status(request, source_id):
    """The wizard polls this while the first scan runs; it also nudges the scan along (bounded) itself."""
    org = _org(request)
    source = get_object_or_404(LeadSource, id=source_id, organization=org)
    if source.is_active and not source.auth_failed and source.leads.filter(state="pending").exists():
        sync_source(source, budget_seconds=5)
        source.refresh_from_db()
    return JsonResponse({"status": "success", "source": _source_json(source), **_summary_with_templates(source)})


@login_required
@require_POST
@manager_required
def continuous_save(request):
    """Create the continuous campaign (Live or Paused) and queue the leads of its category already found."""
    org = _org(request)
    source = get_object_or_404(LeadSource, id=request.POST.get("source_id") or 0, organization=org)
    if source.auth_failed:
        return _error("The CRM rejected the saved API key. Connect it again first.")
    category = request.POST.get("category", "").strip()[:80]
    if not category:
        return _error("Choose which leads this campaign texts.")
    existing = campaign_for_category(source, category)
    if existing:
        return JsonResponse({"status": "error", "message": f"“{existing.name}” already texts new {category} leads.",
                             "campaign_url": reverse("campaigns:detail", args=[existing.id])}, status=409)
    phone = PhoneNumber.objects.filter(organization=org, is_active=True, id=request.POST.get("phone_number_id") or 0).first() \
        or PhoneNumber.get_default_for_org(org)
    if phone is None:
        return _error("Add a sending phone number first (Settings → Phone Numbers).")
    body = request.POST.get("message", "").strip()
    template = CampaignTemplate.objects.filter(organization=org, id=request.POST.get("template_id") or 0).first()
    if not body:
        body = template.body if template else default_message_for(category)
    if len(body) > 1600:
        return _error("The message is too long (1,600 characters max).")
    launch = request.POST.get("launch") == "1"
    name = request.POST.get("name", "").strip()[:200]
    if not name:
        from .services import _next_campaign_name
        name = _next_campaign_name(org, f"{category} Leads · Continuous")

    campaign = Campaign.objects.create(
        organization=org, name=name, phone_number=phone, message_template=body, kind=Campaign.Kind.CONTINUOUS,
        status=Campaign.Status.SENDING if launch else Campaign.Status.PAUSED,
        started_at=timezone.now() if launch else None, lead_source=source, lead_category=category,
        created_by=request.user,
    )
    queued = backfill(campaign)
    team_event(request, AccountEvent.EventType.CAMPAIGN_CREATED, campaign_id=campaign.id, kind="continuous",
               category=category, source_id=source.id, template=template.name if template else "",
               launched=launch, leads_queued=queued)
    if launch:
        team_event(request, AccountEvent.EventType.CAMPAIGN_STARTED, campaign_id=campaign.id)
    logger.info("Continuous campaign #%s created org=%s category=%s launched=%s queued=%d", campaign.id, org.id,
                category, launch, queued)
    try:
        from .ws_broadcast import broadcast_campaign_list_update
        broadcast_campaign_list_update(campaign, action="created")
    except Exception:
        pass
    return JsonResponse({"status": "success", "campaign_id": campaign.id,
                         "url": reverse("campaigns:detail", args=[campaign.id])})


# ------------------------------------------------------------------------------------------------------------------
# Live page & controls
# ------------------------------------------------------------------------------------------------------------------

def render_continuous_detail(request, campaign):
    return render(request, "campaigns/continuous_detail.html", {
        "campaign": campaign,
        "source": campaign.lead_source,
        "provider": next((p for p in PROVIDERS if campaign.lead_source and p["id"] == campaign.lead_source.provider), {}),
        "snapshot_json": json.dumps(live_snapshot(campaign)),
    })


def live_snapshot(campaign) -> dict:
    from .services import refresh_campaign_counts, waiting_summary
    refresh_campaign_counts(campaign)
    S = CampaignRecipient.Status
    recips = CampaignRecipient.objects.filter(campaign=campaign).select_related("contact", "message")
    queue = [recipient_payload(r) for r in recips.filter(status__in=[S.PENDING, S.QUEUED]).order_by("id")[:LIVE_LIMIT]]
    done = []
    for r in recips.exclude(status__in=[S.PENDING, S.QUEUED]).order_by("-sent_at", "-id")[:LIVE_LIMIT]:
        item = recipient_payload(r)
        item["sent_at"] = timezone.localtime(r.sent_at).strftime("%b %d, %I:%M %p") if r.sent_at else ""
        done.append(item)
    source = campaign.lead_source
    waiting_label, worker_running = "", True
    if campaign.status == Campaign.Status.SENDING:
        try:
            w = waiting_summary(campaign)
            worker_running = bool(w.get("worker_running", True))
            if w.get("held") and not w.get("sendable_now"):
                waiting_label = w.get("next_label", "") or "texting hours"
        except Exception:
            logger.exception("waiting_summary failed for campaign %s", campaign.id)
    return {
        "status": campaign.status, "status_display": campaign.get_status_display(),
        "queue": queue, "done": done,
        "queue_count": recips.filter(status__in=[S.PENDING, S.QUEUED]).count(),
        "sent_count": campaign.sent_count, "delivered_count": campaign.delivered_count,
        "failed_count": campaign.failed_count, "skipped_count": campaign.skipped_count,
        "total": campaign.total_recipients,
        "waiting": waiting_label,
        "worker_running": worker_running,
        "source": {
            "last_ok_at": timezone.localtime(source.last_ok_at).strftime("%I:%M %p") if source and source.last_ok_at else "",
            "last_error": source.last_error if source else "",
            "auth_failed": bool(source and source.auth_failed),
        },
    }


@login_required
@require_GET
@manager_required
def continuous_live(request, campaign_id):
    campaign = get_object_or_404(Campaign, id=campaign_id, organization=_org(request), kind=Campaign.Kind.CONTINUOUS)
    return JsonResponse({"status": "success", **live_snapshot(campaign)})


@login_required
@require_POST
@manager_required
def continuous_action(request, campaign_id):
    org = _org(request)
    campaign = get_object_or_404(Campaign, id=campaign_id, organization=org, kind=Campaign.Kind.CONTINUOUS)
    action = request.POST.get("action", "")
    wants_json = request.headers.get("x-requested-with") == "XMLHttpRequest"

    def done(ok, message, status=200, **extra):
        if wants_json:
            return JsonResponse({"status": "success" if ok else "error", "message": message, **extra}, status=status)
        (messages.success if ok else messages.error)(request, message)
        return redirect(extra.get("url") or reverse("campaigns:detail", args=[campaign.id]))

    if action == "start":
        if campaign.lead_source and campaign.lead_source.auth_failed:
            return done(False, "The CRM rejected the saved API key. Reconnect it before starting.", 400)
        if campaign.status not in (Campaign.Status.PAUSED, Campaign.Status.DRAFT):
            return done(False, "This campaign is already live.", 400)
        other = campaign_for_category(campaign.lead_source, campaign.lead_category)
        if other and other.id != campaign.id and other.status == Campaign.Status.SENDING:
            return done(False, f"“{other.name}” is already live for {campaign.lead_category} leads.", 409)
        campaign.status = Campaign.Status.SENDING
        campaign.started_at = campaign.started_at or timezone.now()
        campaign.save(update_fields=["status", "started_at"])
        team_event(request, AccountEvent.EventType.CAMPAIGN_STARTED, campaign_id=campaign.id)
        logger.info("Continuous campaign #%s started by user=%s", campaign.id, request.user.id)
        message = "Campaign is live. Queued leads are being texted, and new leads will be texted as they arrive."
    elif action == "pause":
        if campaign.status != Campaign.Status.SENDING:
            return done(False, "This campaign isn't live.", 400)
        campaign.status = Campaign.Status.PAUSED
        campaign.save(update_fields=["status"])
        # Claims taken for a batch that hasn't sent yet go back to the queue
        CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipient.Status.QUEUED,
                                         message__isnull=True).update(status=CampaignRecipient.Status.PENDING,
                                                                      queued_at=None)
        team_event(request, AccountEvent.EventType.CAMPAIGN_PAUSED, campaign_id=campaign.id)
        logger.info("Continuous campaign #%s paused by user=%s", campaign.id, request.user.id)
        message = "Campaign paused. New leads keep queueing; nothing is sent until you start it again."
    elif action == "delete":
        name, cid = campaign.name, campaign.id
        stats = {"sent": campaign.sent_count, "queued": campaign.recipients.filter(
            status__in=[CampaignRecipient.Status.PENDING, CampaignRecipient.Status.QUEUED]).count()}
        try:
            from .ws_broadcast import broadcast_campaign_list_update
            broadcast_campaign_list_update(campaign, action="deleted")
        except Exception:
            pass
        campaign.delete()
        team_event(request, AccountEvent.EventType.CAMPAIGN_DELETED, campaign_id=cid, name=name, kind="continuous",
                   **stats)
        logger.info("Continuous campaign #%s deleted by user=%s (%s)", cid, request.user.id, stats)
        return done(True, f"Campaign “{name}” deleted. Texts already sent stay in each lead's conversation.",
                    url=reverse("campaigns:list"))
    else:
        return done(False, "Unknown action.", 400)

    try:
        from .ws_broadcast import broadcast_campaign_progress
        broadcast_campaign_progress(campaign)
    except Exception:
        pass
    return done(True, message, campaign_status=campaign.status)

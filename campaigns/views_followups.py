"""Relaunch: the follow-up plan of a normal campaign (Day 1 / 4 / 9 / 45 texts to leads that stay silent)."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from core.permissions import manager_required

from . import followups as fu
from .models import Campaign
from .services import render_campaign_message
from .ws_broadcast import broadcast_campaign_list_update

MERGE_TAGS = [
    ("first_name", "Name"), ("insurance_type", "Insurance"), ("vehicle", "Car make & model"),
    ("asked_ago", "When they asked"), ("city", "City"), ("state", "State"), ("zip", "ZIP"),
    ("business_name", "Business"),
]


_GSM_EXTRA = set("£¥èéùìòÇØøÅåÆæßÉÄÖÑÜ§¿äöñüà€")


def sms_segments_of(text: str) -> int:
    """How many texts this is billed as: 160 / 153 characters (plain), 70 / 67 with emoji or curly quotes."""
    if not text:
        return 0
    plain = all(ord(ch) < 128 or ch in _GSM_EXTRA for ch in text)
    single, multi = (160, 153) if plain else (70, 67)
    return 1 if len(text) <= single else -(-len(text) // multi)


def _root(request, campaign_id) -> Campaign:
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")
    return get_object_or_404(Campaign.objects.select_related("organization"), id=campaign_id, organization=org,
                             parent__isnull=True)


def _rows_from_post(request, plan) -> list[dict]:
    rows = []
    for r in plan:
        p = r.position
        if r.run_id:                         # already went out: it counts as it was (locked)
            rows.append({"position": p, "obj": r, "enabled": r.enabled, "day": r.day,
                         "message_template": r.message_template})
            continue
        raw_day = (request.POST.get(f"day_{p}") or "").strip()
        rows.append({
            "position": p, "obj": r,
            "enabled": request.POST.get(f"enabled_{p}") in ("1", "on", "true"),
            "day": int(raw_day) if raw_day.isdigit() else (raw_day or None),
            "message_template": (request.POST.get(f"text_{p}") or "")[:1600],
        })
    return rows


def _save(root, rows, errors) -> None:
    """Saves every row that isn't sent yet: its tick and text always, its day only when that day is valid."""
    for row in rows:
        r = row["obj"]
        if r.run_id:
            continue                                       # already went out: locked
        r.enabled = row["enabled"]
        r.message_template = row["message_template"]
        if isinstance(row["day"], int) and row["position"] not in errors:
            r.day = row["day"]
        r.save(update_fields=["enabled", "message_template", "day", "updated_at"])


@login_required
@never_cache
@manager_required
def relaunch_settings(request, campaign_id):
    root = _root(request, campaign_id)
    if not (fu.can_relaunch(root) or root.followups_launched_at):
        messages.info(request, "Relaunch opens once the campaign's first send is completed.")
        return redirect("campaigns:detail", campaign_id=root.id)
    plan = fu.schedule_summary(root)
    limit = fu.max_day(root)
    age, asked = fu.oldest_lead(root)
    sample = fu.first_texted(root).select_related("contact").order_by("-id").first()
    return render(request, "campaigns/relaunch.html", {
        "campaign": root,
        "plan": plan,
        "max_day": limit,
        "oldest_age": age,
        "oldest_asked": asked,
        "consent_days": fu.CONSENT_DAYS,
        "day_zero": fu.day_zero(root),
        "silent": fu.silent_count(root),
        "first_sent": fu.first_texted(root).count(),
        "hours": [{"hour": h, "label": _hour_label(h), "best": fu.BEST_HOURS.get(h, "")} for h in fu.HOURS],
        "zones": fu.ZONES,
        "picked_hour": root.followup_hour or fu.DEFAULT_HOUR,
        "picked_zone": root.followup_zone,
        "running": bool(root.followups_launched_at and not root.followups_stopped_at),
        "sample_id": sample.contact_id if sample else "",
        "sample_name": (f"{sample.contact.first_name} {sample.contact.last_name}".strip() or sample.contact.phone)
                       if sample else "",
        "merge_tags": MERGE_TAGS,
    })


def _hour_label(h: int) -> str:
    def fmt(x):
        return f"{x % 12 or 12} {'AM' if x < 12 else 'PM'}"
    return f"{fmt(h)} - {fmt(h + 1)}"


@login_required
@require_POST
@manager_required
def relaunch_save(request, campaign_id):
    """Saves the plan (the Save button, and autosave while typing / leaving the page)."""
    root = _root(request, campaign_id)
    plan = fu.ensure_plan(root)
    rows = _rows_from_post(request, plan)
    errors = fu.validate_days(root, rows)
    _save(root, rows, errors)
    return JsonResponse({"status": "ok", "errors": {str(k): v for k, v in errors.items()},
                         "saved_at": timezone.localtime().strftime("%I:%M %p").lstrip("0")})


@login_required
@require_POST
@manager_required
def relaunch_launch(request, campaign_id):
    """Starts (or updates) the follow-ups: the plan, plus the send hour and time zone."""
    root = _root(request, campaign_id)
    if not (fu.can_relaunch(root) or root.followups_launched_at):
        return JsonResponse({"status": "error", "message": "The first send isn't completed yet."}, status=400)
    plan = fu.ensure_plan(root)
    rows = _rows_from_post(request, plan)
    errors = fu.validate_days(root, rows)
    _save(root, rows, errors)
    if errors:
        return JsonResponse({"status": "error", "errors": {str(k): v for k, v in errors.items()},
                             "message": "Fix the highlighted days first."}, status=400)
    if not any(r["enabled"] for r in rows if not r["obj"].run_id):
        return JsonResponse({"status": "error", "message": "Tick at least one follow-up day."}, status=400)
    try:
        hour = int(request.POST.get("hour") or 0)
    except ValueError:
        hour = 0
    zone = (request.POST.get("zone") or "").strip()
    if hour not in fu.HOURS:
        return JsonResponse({"status": "error", "message": "Pick a send hour between 8 AM and 6 PM."}, status=400)
    if zone not in fu.ZONE_VALUES:
        return JsonResponse({"status": "error", "message": "Pick a time zone."}, status=400)
    root.followup_hour, root.followup_zone = hour, zone
    root.followups_launched_at = root.followups_launched_at or timezone.now()
    root.followups_stopped_at = None
    root.save(update_fields=["followup_hour", "followup_zone", "followups_launched_at", "followups_stopped_at"])
    broadcast_campaign_list_update(root, action="updated")
    nxt = next((p for p in fu.schedule_summary(root) if p["row"].enabled and not p["locked"]), None)
    note = f" The next one goes out on Day {nxt['row'].day} ({nxt['date_label']})." if nxt else ""
    messages.success(request, f"Follow-ups are on for '{root.name}'.{note}")
    return JsonResponse({"status": "ok", "redirect": reverse("campaigns:detail", args=[root.id])})


@login_required
@require_POST
@manager_required
def relaunch_stop(request, campaign_id):
    root = _root(request, campaign_id)
    fu.stop_followups(root)
    broadcast_campaign_list_update(root, action="updated")
    messages.info(request, "Follow-ups stopped. No more follow-up texts will go out for this campaign.")
    return redirect("campaigns:detail", campaign_id=root.id)


@login_required
@require_POST
@manager_required
def relaunch_preview(request, campaign_id):
    """A row's text as the sample lead gets it on that day ({{ asked_ago }} counts to that day)."""
    root = _root(request, campaign_id)
    from contacts.models import Contact
    lead = Contact.objects.filter(organization=root.organization, id=str(request.POST.get("lead") or "0")).first() \
        if str(request.POST.get("lead") or "").isdigit() else None
    text = (request.POST.get("text") or "")[:1600]
    day = request.POST.get("day") or ""
    on = fu.day_zero(root) + timedelta(days=int(day)) if day.isdigit() and int(day) < 400 else timezone.localdate()
    if lead is None or not text.strip():
        return JsonResponse({"status": "ok", "text": "", "segments": 0, "chars": 0})
    out = render_campaign_message(text, lead, root.organization, today=on)
    return JsonResponse({"status": "ok", "text": out, "segments": sms_segments_of(out), "chars": len(out)})

"""Campaigns > Automations: yearly texts on a date column of each contact's (birthday, policy expiration...), one or
several per date (e.g. 30 days before, 7 days before, on the day), see campaigns/automations.py. Everyone can see
them; owners and admins can change them."""
import json
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from contacts.models import Contact, ContactList
from core.permissions import manager_required
from messaging.models import PhoneNumber

from . import automations as auto
from .models import Automation, AutomationSend, AutomationStep, CampaignTemplate
from .services import business_name_of

MAX_MESSAGE = 1600
MAX_REPLY_INSTRUCTIONS = 1000


def _org(request):
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")
    return org


def _require_manager(request):
    if not request.user.is_admin_or_owner:
        raise PermissionDenied("Only owners and admins can change automations.")


def _time_text(t) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


class _FakeContact:
    first_name, last_name, phone, custom_fields = "Alex", "", "", {}


def _previews(a, steps):
    """Each text as one real contact would get it (the soonest one coming up, else a sample contact)."""
    rows, _ = auto.upcoming(a, days=366, limit=1)
    contact, occasion = (rows[0]["contact"], rows[0]["occasion"]) if rows else (_FakeContact(), timezone.localdate())
    return [{"step": s, "text": auto.render_automation_message(a, contact, occasion, s.message_template)} for s in steps]


@login_required
@never_cache
@manager_required
def automation_list(request):
    org = _org(request)
    auto.ensure_default_automations(org, request.user)
    items = []
    for a in (Automation.objects.filter(organization=org).select_related("phone_number")
              .prefetch_related("lists", "steps")):
        steps = list(a.steps.all())
        upcoming_rows, upcoming_total = auto.upcoming(a, days=30, limit=5)
        items.append({
            "a": a,
            "steps": steps,
            "send_time": _time_text(a.send_time),
            "column": auto.column_label(org, a.date_field),
            "kind": auto.column_kind(a.date_field),
            "list_names": [lst.name for lst in a.lists.all()],
            "upcoming": upcoming_rows,
            "upcoming_total": upcoming_total,
            "coverage": auto.coverage(a),
            "sent_count": a.sends.filter(status=AutomationSend.Status.SENT).count(),
            "previews": _previews(a, steps),
        })
    from .services import campaign_worker_running
    return render(request, "campaigns/automations.html", {
        "items": items,
        "recent": (AutomationSend.objects.filter(automation__organization=org)
                   .select_related("automation", "step", "contact", "message")[:25]),
        "can_edit": request.user.is_admin_or_owner,
        "worker_running": campaign_worker_running(),
        "templates_count": CampaignTemplate.objects.filter(organization=org).count(),
        "opted_in": Contact.objects.filter(organization=org, sms_status=Contact.SMSStatus.OPTED_IN).count(),
    })


def _posted_steps(request) -> list[dict]:
    days = request.POST.getlist("step_days")
    texts = request.POST.getlist("step_message")
    return [{"days": str(d).strip(), "message": str(t).strip()} for d, t in zip(days, texts, strict=False)]


def _check_steps(steps: list[dict]) -> tuple[list[tuple[int, str]], str]:
    """The steps as (days_before, message), or an error to show."""
    if not steps:
        return [], "Add at least one text."
    if len(steps) > auto.MAX_STEPS:
        return [], f"Up to {auto.MAX_STEPS} texts per automation."
    clean, seen = [], set()
    for i, step in enumerate(steps, 1):
        try:
            days = int(step["days"] or 0)
        except ValueError:
            days = -1
        if not 0 <= days <= auto.MAX_DAYS_BEFORE:
            return [], f"Text {i}: use 0 (on the date) to {auto.MAX_DAYS_BEFORE} days before."
        if days in seen:
            when = "on the date" if days == 0 else f"{days} day{'s' if days != 1 else ''} before"
            return [], f"Two texts go out {when}. Give each text its own day."
        if not step["message"]:
            return [], f"Text {i}: write the message."
        if len(step["message"]) > MAX_MESSAGE:
            return [], f"Text {i}: keep the message under {MAX_MESSAGE} characters."
        seen.add(days)
        clean.append((days, step["message"]))
    return sorted(clean, key=lambda s: -s[0]), ""


@login_required
@never_cache
@manager_required
def automation_edit(request, automation_id=None):
    org = _org(request)
    a = get_object_or_404(Automation, pk=automation_id, organization=org) if automation_id else None
    can_edit = request.user.is_admin_or_owner
    if a is None and not can_edit:
        raise PermissionDenied("Only owners and admins can create automations.")
    numbers = PhoneNumber.objects.filter(organization=org, is_active=True).order_by("-is_default", "id")
    all_lists = ContactList.objects.filter(organization=org).order_by("name")
    columns = auto.date_columns(org, keep=a.date_field if a else "")
    errors = {}
    data = {
        "list_ids": [lst.id for lst in a.lists.all()] if a else [],
        "name": a.name if a else "",
        "date_field": a.date_field if a else (columns[0]["key"] if columns else ""),
        "send_time": (a.send_time if a else auto.DEFAULT_SEND_TIME).strftime("%H:%M"),
        "phone_number_id": a.phone_number_id if a else "",
        "stop_on_reply": a.stop_on_reply if a else True,
        "reply_instructions": a.reply_instructions if a else "",
        "is_active": a.is_active if a else False,
        "steps": ([{"days": s.days_before, "message": s.message_template} for s in a.steps.all()] if a
                  else [{"days": 0, "message": ""}]),
    }
    if request.method == "POST":
        _require_manager(request)
        data = {
            "list_ids": [int(i) for i in request.POST.getlist("lists") if str(i).isdigit()],
            "name": request.POST.get("name", "").strip(),
            "date_field": request.POST.get("date_field", "").strip(),
            "send_time": request.POST.get("send_time", "").strip(),
            "phone_number_id": request.POST.get("phone_number_id", "").strip(),
            "stop_on_reply": request.POST.get("stop_on_reply") == "on",
            "reply_instructions": request.POST.get("reply_instructions", "").strip(),
            "is_active": request.POST.get("is_active") == "on",
            "steps": _posted_steps(request),
        }
        if not data["name"]:
            errors["name"] = "Give it a name."
        elif len(data["name"]) > 150:
            errors["name"] = "Keep the name under 150 characters."
        if data["date_field"] not in {c["key"] for c in columns}:
            errors["date_field"] = "Choose the column with the date."
        try:
            send_time = datetime.strptime(data["send_time"], "%H:%M").time()
            if not auto.EARLIEST_SEND_TIME <= send_time <= auto.LATEST_SEND_TIME:
                raise ValueError
        except ValueError:
            errors["send_time"] = "Pick a time between 8:00 AM and 8:00 PM (texting hours)."
            send_time = auto.DEFAULT_SEND_TIME
        if len(data["reply_instructions"]) > MAX_REPLY_INSTRUCTIONS:
            errors["reply_instructions"] = f"Keep it under {MAX_REPLY_INSTRUCTIONS} characters."
        steps, steps_error = _check_steps(data["steps"])
        if steps_error:
            errors["steps"] = steps_error
        number = None
        if data["phone_number_id"]:
            number = numbers.filter(id=data["phone_number_id"]).first()
            if number is None:
                errors["phone_number_id"] = "Choose one of your active numbers."
        if not errors:
            with transaction.atomic():
                a = a or Automation(organization=org, created_by=request.user)
                a.name, a.date_field, a.send_time, a.phone_number = data["name"], data["date_field"], send_time, number
                a.stop_on_reply, a.is_active = data["stop_on_reply"], data["is_active"]
                a.reply_instructions = data["reply_instructions"]
                a.last_scan_at = None                  # check who's due with the new settings right away
                a.save()
                a.lists.set(all_lists.filter(id__in=data["list_ids"]))
                # Texts are kept by their day, so a text that's already gone out this year never goes out twice
                existing = {s.days_before: s for s in a.steps.all()}
                for days, text in steps:
                    step = existing.get(days) or AutomationStep(automation=a, days_before=days)
                    step.message_template = text
                    step.save()
                a.steps.exclude(days_before__in=[days for days, _ in steps]).delete()
            messages.success(request, f"“{a.name}” saved{' and on' if a.is_active else ' (off)'}.")
            return redirect("campaigns:automations")
    upcoming_rows, upcoming_total = auto.upcoming(a, days=30) if a else ([], 0)
    templates = [{"name": t.name, "body": t.body, "category": t.category_display}
                 for t in CampaignTemplate.objects.filter(organization=org).order_by("category", "name")]
    return render(request, "campaigns/automation_form.html", {
        "a": a, "data": data, "errors": errors, "numbers": numbers, "can_edit": can_edit, "all_lists": all_lists,
        "columns": columns, "upcoming": upcoming_rows, "upcoming_total": upcoming_total, "templates": templates,
        "earliest": auto.EARLIEST_SEND_TIME.strftime("%H:%M"), "latest": auto.LATEST_SEND_TIME.strftime("%H:%M"),
        "max_days_before": auto.MAX_DAYS_BEFORE, "max_message": MAX_MESSAGE, "max_steps": auto.MAX_STEPS,
        "max_reply_instructions": MAX_REPLY_INSTRUCTIONS,
        "business_name_json": json.dumps(business_name_of(org)).replace("<", "\\u003c"),
    })


@login_required
@require_POST
@manager_required
def automation_action(request, automation_id):
    org = _org(request)
    _require_manager(request)
    a = get_object_or_404(Automation, pk=automation_id, organization=org)
    action = request.POST.get("action")
    if action == "toggle":
        a.is_active = not a.is_active
        a.last_scan_at = None
        a.save(update_fields=["is_active", "last_scan_at", "updated_at"])
        messages.success(request, f"“{a.name}” is {'on' if a.is_active else 'off'}.")
    elif action == "delete":
        name = a.name
        a.delete()
        messages.success(request, f"“{name}” deleted.")
    return redirect("campaigns:automations")


ACTIVITY_DAYS = (30, 90, 365)
ACTIVITY_PAGE = 50


@login_required
@never_cache
@manager_required
def automation_activity(request, automation_id):
    """Who got this automation's texts, who's still to get them (and which text), and who was skipped and why."""
    from django.core.paginator import Paginator
    org = _org(request)
    a = get_object_or_404(Automation.objects.prefetch_related("steps", "lists"), pk=automation_id, organization=org)
    show = request.GET.get("show", "sent")
    if show not in ("sent", "upcoming", "skipped"):
        show = "sent"
    try:
        days = int(request.GET.get("days", 90))
    except ValueError:
        days = 90
    days = days if days in ACTIVITY_DAYS else 90
    sends = a.sends.select_related("contact", "step", "message")
    skipped_q = sends.filter(status__in=[AutomationSend.Status.SKIPPED, AutomationSend.Status.FAILED])
    upcoming_rows, upcoming_total = auto.upcoming(a, days=days, limit=500)
    rows = None
    if show == "sent":
        rows = Paginator(sends.filter(status=AutomationSend.Status.SENT).order_by("-sent_at"), ACTIVITY_PAGE) \
            .get_page(request.GET.get("page"))
    elif show == "skipped":
        rows = Paginator(skipped_q.order_by("-send_on", "-created_at"), ACTIVITY_PAGE).get_page(request.GET.get("page"))
    return render(request, "campaigns/automation_activity.html", {
        "a": a, "show": show, "days": days, "day_choices": ACTIVITY_DAYS, "rows": rows,
        "upcoming": upcoming_rows, "upcoming_total": upcoming_total, "upcoming_capped": upcoming_total > len(upcoming_rows),
        "sent_count": sends.filter(status=AutomationSend.Status.SENT).count(),
        "waiting_count": sends.filter(status=AutomationSend.Status.PENDING).count(),
        "skipped_count": skipped_q.count(),
        "column": auto.column_label(org, a.date_field), "kind": auto.column_kind(a.date_field),
        "steps": list(a.steps.all()), "list_names": [lst.name for lst in a.lists.all()],
        "can_edit": request.user.is_admin_or_owner,
    })

import csv
import json
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from contacts.models import Contact, ContactField, ContactList
from core.permissions import manager_required
from messaging.models import PhoneNumber

from .models import Campaign, CampaignRecipient, CampaignTemplate, MessageTemplate, TemplateCategory
from .services import (
    DEFAULT_CAMPAIGN_TEMPLATES,
    build_campaign_recipients,
    contacted_before,
    cancel_campaign,
    check_and_dispatch_due_campaigns,
    ensure_default_campaign_templates,
    ensure_default_templates,
    render_campaign_message,
    resolve_campaign_contacts,
    saw_opt_out,
    suggest_campaign,
)
from .ws_broadcast import broadcast_campaign_list_update


@login_required
@never_cache
@manager_required
def campaign_list(request):
    """
    Main campaigns dashboard:
    - High-level delivery metrics (sent, delivered, opt-outs)
    - List of campaigns with progress bars and status filters
    """
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")

    # Automatically dispatch any due scheduled campaigns for this organization
    check_and_dispatch_due_campaigns(org)

    status_filter = request.GET.get("status", "").strip().lower()
    q = request.GET.get("q", "").strip()

    # Follow-up days (Relaunch) are listed on their first campaign's page, not here
    campaigns_qs = Campaign.objects.filter(organization=org, parent__isnull=True).select_related(
        "phone_number", "created_by"
    ).prefetch_related("lists")

    if status_filter in Campaign.Status.values:
        campaigns_qs = campaigns_qs.filter(status=status_filter)

    if q:
        campaigns_qs = campaigns_qs.filter(name__icontains=q)

    # Summary metrics
    all_campaigns = Campaign.objects.filter(organization=org)
    total_campaigns = all_campaigns.count()
    aggregates = all_campaigns.aggregate(
        total_sent=Sum("sent_count"),
        total_delivered=Sum("delivered_count"),
    )
    total_sent = aggregates["total_sent"] or 0
    total_delivered = aggregates["total_delivered"] or 0
    overall_delivery_rate = int(total_delivered / total_sent * 100) if total_sent > 0 else 100

    paginator = Paginator(campaigns_qs, 15)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)
    # A "sending" campaign that can't send right now says why: waiting for texting hours, or paused (worker off)
    for c in page_obj:
        c.list_state, c.list_next = "", ""
        c.can_pause_to_edit = _can_pause_to_edit(c)
        if c.status == Campaign.Status.SENDING:
            ctx = _waiting_context(c)
            if ctx["waiting_all"]:
                c.list_state, c.list_next = "waiting", ctx["waiting"]["next_label"]
            elif ctx["sending_paused"]:
                c.list_state = "paused"

    ensure_default_campaign_templates(org)
    templates_count = CampaignTemplate.objects.filter(organization=org).count()

    context = {
        "page_obj": page_obj,
        "status_filter": status_filter,
        "q": q,
        "total_campaigns": total_campaigns,
        "total_sent": total_sent,
        "total_delivered": total_delivered,
        "overall_delivery_rate": overall_delivery_rate,
        "templates_count": templates_count,
        "statuses": Campaign.Status.choices,
        "workspace_tz": str(_workspace_zone(org)),
    }
    return render(request, "campaigns/campaign_list.html", context)


# Contact fields the campaign composer offers as extra merge tags (besides name / business / phone)
_NON_TAG_FIELDS = {"stage", "not_qualified_reason", "detail", "assigned_to", "best_call_time"}


def _lead_merge_tags(org, sample_size=400):
    """
    Lead fields usable as {{ tags }}: approved ContactFields plus the flat fields your leads actually
    carry (e.g. current_insurer, city, zip_code), most common first, each with a sample value for the preview.
    """
    from collections import Counter

    from contacts.lead_dossier import label_for
    counts, samples, labels = Counter(), {}, {}
    for f in ContactField.objects.filter(organization=org):
        key = f.key.lower()
        if key in _NON_TAG_FIELDS:
            continue
        labels[key] = f.label
        counts[key] += 0
    for cf in Contact.objects.filter(organization=org).order_by("-id").values_list("custom_fields", flat=True)[:sample_size]:
        if not isinstance(cf, dict):
            continue
        for key, val in cf.items():
            key = str(key).lower()
            if key in _NON_TAG_FIELDS or not isinstance(val, (str, int, float)):
                continue
            text = str(val).strip()
            if not text or len(text) > 60 or text.startswith(("{", "[")):
                continue
            counts[key] += 1
            samples.setdefault(key, text)
    from .vehicles import vehicle_tags
    cars = next((t for t in (vehicle_tags(cf) for cf in Contact.objects.filter(organization=org).order_by("-id")
                             .values_list("custom_fields", flat=True)[:sample_size]) if t["vehicle_make"]), None)
    cars = cars or {"vehicle": "Honda Civic", "vehicles": "Honda, Toyota and Ford"}
    from messaging.persona import _config
    config = _config(org)
    built_in = [{"key": "assistant_name", "label": "Assistant name", "count": 0,
                 "sample": (config.assistant_name if config else "") or "Emma"},
                {"key": "vehicle", "label": "Vehicle", "count": 0, "sample": cars["vehicle"]},
                {"key": "vehicles", "label": "All vehicles", "count": 0, "sample": cars["vehicles"]}]
    return built_in + [{"key": k, "label": labels.get(k) or label_for(k), "count": n, "sample": samples.get(k, "")}
                       for k, n in counts.most_common() if k not in ("vehicle", "vehicles", "assistant_name")]


def _workspace_zone(org):
    from zoneinfo import ZoneInfo

    from core.timezones import org_timezone
    return ZoneInfo(org_timezone(org))


def _when_text(org, moment) -> str:
    """A campaign time in the workspace time zone (the server runs in UTC): "Nov 26, 2026 at 09:00 AM PST"."""
    local = timezone.localtime(moment, _workspace_zone(org))
    return local.strftime("%b %d, %Y at %I:%M %p %Z").strip()


def _quiet_note(campaign) -> str:
    """ " 12 recipients are outside texting hours..." when some must wait (federal + state rules, their own time)."""
    from .services import quiet_hours_count
    waiting = quiet_hours_count(campaign)
    if not waiting:
        return ""
    return (f" {waiting} recipient{'s are' if waiting != 1 else ' is'} outside the allowed texting hours where they "
            "are (federal and state rules, in their own time) and will get it as soon as texting is allowed there.")


def _recipients(n) -> str:
    return f"{n} eligible recipient{'' if n == 1 else 's'}"


RECONTACT_QUESTION_MISSING = "Choose whether to text leads that were already contacted (Yes or No)."


def _recontact_answer(request):
    """The composer's "Text leads already contacted?" answer: True, False, or None when not answered."""
    return {"yes": True, "no": False}.get(request.POST.get("recontact_leads", "").strip().lower())


def _render_campaign_form(request, org, *, campaign=None, is_edit=False, list_ids=None, questions=None,
                          selected_template=None):
    """The campaign composer (create & edit). After a failed save it shows what the user typed, unsaved."""
    ensure_default_templates(org)
    ai_config = getattr(org, "ai_config", None)
    default_questions = (ai_config.qualification_questions
                         if ai_config and isinstance(ai_config.qualification_questions, list) else [])
    if questions is None:
        questions = (campaign.ai_qualification_questions
                     if campaign is not None and campaign.ai_qualification_questions else default_questions)
    if list_ids is None:
        list_ids = list(campaign.lists.values_list("id", flat=True)) if campaign is not None and campaign.pk else []
    # The date picker works in the agency's time zone (like every other time in the app). Only a scheduled
    # campaign pre-fills it.
    from core.timezones import org_timezone, timezone_label
    zone = _workspace_zone(org)
    scheduled_local = (timezone.localtime(campaign.scheduled_at, zone).strftime("%Y-%m-%dT%H:%M")
                       if campaign is not None and campaign.status == Campaign.Status.SCHEDULED and campaign.scheduled_at
                       else "")
    context = {
        "is_edit": is_edit,
        "campaign": campaign,
        "campaign_list_ids": list_ids,
        "phone_numbers": PhoneNumber.objects.filter(organization=org, is_active=True),
        # ticked lists first, then newest: the page shows the first few and the rest behind search / "Show all"
        "contact_lists": sorted(
            ContactList.objects.filter(organization=org).annotate(total_contacts=Count("contacts")).order_by("-created_at"),
            key=lambda lst: lst.id not in (list_ids or []),
        ),
        "custom_fields": ContactField.objects.filter(organization=org),
        "lead_merge_tags": _lead_merge_tags(org),
        "saved_templates": MessageTemplate.objects.filter(organization=org),
        "selected_template": selected_template,
        "campaign_scheduled_local": scheduled_local,
        "schedule_min_local": timezone.localtime(timezone.now(), zone).strftime("%Y-%m-%dT%H:%M"),
        "workspace_tz_label": timezone_label(org_timezone(org)),
        "ai_config": ai_config,
        "campaign_questions_json": json.dumps(questions),
        "default_questions_json": json.dumps(default_questions),
    }
    return render(request, "campaigns/campaign_create.html", context)


def _autosaved(campaign):
    """The answer to an autosave: where the draft now lives (the page switches to editing it) and when it was saved."""
    from django.urls import reverse
    saved = timezone.localtime(timezone.now(), _workspace_zone(campaign.organization))
    return JsonResponse({"status": "saved", "id": campaign.id,
                         "edit_url": reverse("campaigns:edit", kwargs={"campaign_id": campaign.id}),
                         "saved_at": saved.strftime("%I:%M %p").lstrip("0")})


@login_required
@never_cache
@manager_required
def campaign_create(request):
    """
    Campaign composer wizard:
    - Multi-list audience targeting
    - Template text with live preview and segment estimation
    - Immediate dispatch or future scheduling
    """
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")

    phone_numbers = PhoneNumber.objects.filter(organization=org, is_active=True)
    if not phone_numbers.exists():
        messages.error(request, "You must have at least one active phone number to create a campaign.")
        return redirect("messaging:dashboard")

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        phone_number_id = request.POST.get("phone_number_id")
        message_template = request.POST.get("message_template", "").strip()
        timing = request.POST.get("timing", "immediate").strip().lower()
        scheduled_at_str = request.POST.get("scheduled_at", "").strip()

        # Multi-selected list IDs
        selected_list_ids = request.POST.getlist("lists")
        selected_list_ids = [int(lid) for lid in selected_list_ids if str(lid).isdigit()]

        # No audience filters beyond list selection (lead-stage filter removed)
        filter_criteria = {}

        # Campaign-specific AI Playbook settings
        ai_mode = request.POST.get("ai_mode", Campaign.AIMode.DEFAULT).strip()
        if ai_mode not in Campaign.AIMode.values:
            ai_mode = Campaign.AIMode.DEFAULT

        ai_campaign_goal = request.POST.get("ai_campaign_goal", "").strip()
        ai_special_instructions = request.POST.get("ai_special_instructions", "").strip()

        # Parse qualification questions JSON if custom playbook
        ai_qualification_questions = []
        raw_questions = request.POST.get("ai_qualification_questions_json", "").strip()
        if raw_questions:
            try:
                parsed_q = json.loads(raw_questions)
                if isinstance(parsed_q, list):
                    for item in parsed_q:
                        if isinstance(item, dict) and item.get("key") and item.get("question"):
                            ai_qualification_questions.append({
                                "key": str(item["key"]).strip().lower().replace(" ", "_"),
                                "question": str(item["question"]).strip(),
                                "required": bool(item.get("required", False)),
                            })
            except Exception:
                pass

        save_draft_only = request.POST.get("save_draft") == "1"
        # Autosave (the page saves a draft by itself while you work, and when you leave it): always a draft, never
        # stopped by a missing name or number, answered with JSON
        autosave = request.POST.get("autosave") == "1"
        if autosave:
            save_draft_only = True
        recontact_leads = _recontact_answer(request)

        def fail(text):
            if autosave:
                return JsonResponse({"status": "error", "message": text}, status=400)
            # Show the form again with everything they typed (a redirect used to wipe it)
            messages.error(request, text)
            typed = Campaign(organization=org, name=name, message_template=message_template, ai_mode=ai_mode,
                             ai_campaign_goal=ai_campaign_goal, ai_special_instructions=ai_special_instructions,
                             phone_number_id=int(phone_number_id) if str(phone_number_id).isdigit() else None,
                             recontact_leads=recontact_leads)
            return _render_campaign_form(request, org, campaign=typed, list_ids=selected_list_ids,
                                         questions=ai_qualification_questions)

        # Validation (a draft only needs a name)
        if autosave and not name:
            name = "Untitled draft"
        if not name:
            return fail("Please enter a campaign name.")

        if not save_draft_only and not message_template:
            return fail("Please enter message text for the campaign.")
        if not save_draft_only and recontact_leads is None:
            return fail(RECONTACT_QUESTION_MISSING)

        phone_num = phone_numbers.filter(id=phone_number_id).first() if str(phone_number_id).isdigit() else None
        if autosave and not phone_num:
            phone_num = phone_numbers.first()
        if not phone_num:
            return fail("Please choose the phone number to send from.")

        scheduled_at = None
        scheduled_at_iso = request.POST.get("scheduled_at_iso", "").strip()
        if timing == "scheduled":
            if scheduled_at_iso:
                try:
                    # ISO-8601 string from browser client (e.g. 2026-11-03T19:35:00.000Z)
                    scheduled_at = datetime.fromisoformat(scheduled_at_iso.replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    scheduled_at = None

            if not scheduled_at and scheduled_at_str:
                try:
                    # Fallback HTML5 datetime-local format: YYYY-MM-DDTHH:MM
                    scheduled_at = timezone.make_aware(datetime.strptime(scheduled_at_str, "%Y-%m-%dT%H:%M"),
                                                       _workspace_zone(org))       # the agency's time
                except ValueError:
                    return fail("Invalid scheduled date/time format.")
            if not save_draft_only and (not scheduled_at or scheduled_at <= timezone.now()):
                return fail("Please pick a future date and time to schedule the campaign.")
        else:
            scheduled_at = None if save_draft_only else timezone.now()

        # Determine status
        if save_draft_only:
            status = Campaign.Status.DRAFT
        elif timing == "immediate":
            status = Campaign.Status.SENDING
        else:
            status = Campaign.Status.SCHEDULED

        # Create Campaign
        campaign = Campaign.objects.create(
            organization=org,
            created_by=request.user,
            name=name,
            phone_number=phone_num,
            message_template=message_template,
            filter_criteria=filter_criteria,
            status=status,
            scheduled_at=scheduled_at,
            started_at=timezone.now() if timing == "immediate" and not save_draft_only else None,
            ai_mode=ai_mode,
            ai_campaign_goal=ai_campaign_goal,
            ai_qualification_questions=ai_qualification_questions,
            ai_special_instructions=ai_special_instructions,
            recontact_leads=recontact_leads,
        )

        if selected_list_ids:
            lists_qs = ContactList.objects.filter(id__in=selected_list_ids, organization=org)
            campaign.lists.set(lists_qs)

        # Build recipient records & evaluate marketing consent
        total, eligible = build_campaign_recipients(campaign)

        # Broadcast live event to connected users / tabs on /campaigns/
        broadcast_campaign_list_update(campaign, action="created")

        if autosave:
            return _autosaved(campaign)
        if save_draft_only:
            messages.success(
                request,
                f"Campaign draft '{campaign.name}' saved successfully ({_recipients(eligible)})."
            )
        elif timing == "immediate":
            # Due now: the campaign worker sends it on its next pass (within a couple of seconds). Sending from here
            # made the page hang and could overlap the worker on the same campaign.
            messages.success(
                request,
                f"Campaign '{campaign.name}' launched to {_recipients(eligible)}.{_quiet_note(campaign)}"
            )
        else:
            messages.success(
                request,
                f"Campaign '{campaign.name}' scheduled for {_when_text(org, scheduled_at)}. "
                f"({_recipients(eligible)} queued)."
            )

        return redirect("campaigns:detail", campaign_id=campaign.id)

    selected_template = None
    tmpl_id = request.GET.get("template_id")
    if tmpl_id and tmpl_id.isdigit():
        ensure_default_templates(org)
        selected_template = MessageTemplate.objects.filter(organization=org, id=int(tmpl_id)).first()
    # "Send Campaign" from a contact list opens the composer with that list already ticked
    preselected = [int(x) for x in request.GET.getlist("list") if x.isdigit()]
    preselected = list(ContactList.objects.filter(organization=org, id__in=preselected).values_list("id", flat=True))
    return _render_campaign_form(request, org, selected_template=selected_template, list_ids=preselected)


def nothing_sent(campaign) -> bool:
    """True when not a single text of this campaign has gone out or is being sent right now."""
    if campaign.sent_count or campaign.failed_count:
        return False
    return not campaign.recipients.exclude(
        status__in=[CampaignRecipient.Status.PENDING, CampaignRecipient.Status.SKIPPED]).exists()


def _can_pause_to_edit(campaign) -> bool:
    """A launched campaign that's still waiting (e.g. for texting hours) with nothing sent can be edited."""
    return campaign.status == Campaign.Status.SENDING and nothing_sent(campaign)


def _waiting_context(campaign) -> dict:
    """For a sending campaign: why texts aren't going out right now (allowed hours, or the worker is stopped)."""
    if campaign.status != Campaign.Status.SENDING:
        return {"waiting": None, "waiting_all": False, "sending_paused": False}
    from .services import waiting_summary
    w = waiting_summary(campaign)
    waiting_all = bool(w["held"]) and not w["sendable_now"]
    paused = bool(w["pending"]) and not w["worker_running"]
    return {"waiting": w, "waiting_all": waiting_all, "sending_paused": paused,
            "held_total": sum(h["count"] for h in w["held"])}


def _get_filtered_campaign_recipients(campaign, status_filter="", q=""):
    """Return campaign recipients queryset filtered by optional delivery status and contact search."""
    recipients_qs = campaign.recipients.select_related("contact", "message").order_by("id")
    if status_filter in CampaignRecipient.Status.values:
        recipients_qs = recipients_qs.filter(status=status_filter)
    if q:
        recipients_qs = recipients_qs.filter(
            Q(contact__phone__icontains=q)
            | Q(contact__first_name__icontains=q)
            | Q(contact__last_name__icontains=q)
        )
    return recipients_qs


@login_required
@never_cache
@manager_required
def campaign_detail(request, campaign_id):
    """
    Detailed analytics and recipient ledger for a specific campaign.
    """
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")

    campaign = get_object_or_404(
        Campaign.objects.select_related("phone_number", "created_by").prefetch_related("lists"),
        id=campaign_id,
        organization=org,
    )
    if campaign.is_continuous:
        from .views_continuous import render_continuous_detail
        return render_continuous_detail(request, campaign)
    if campaign.status != Campaign.Status.DRAFT:
        from .services import refresh_campaign_counts
        refresh_campaign_counts(campaign)          # the numbers on this page, counted from the recipients

    status_filter = request.GET.get("status", "").strip().lower()
    q = request.GET.get("q", "").strip()
    recipients_qs = _get_filtered_campaign_recipients(campaign, status_filter=status_filter, q=q)

    paginator = Paginator(recipients_qs, 25)
    page_number = request.GET.get("page", 1)
    recipients_page = paginator.get_page(page_number)

    context = {
        "campaign": campaign,
        "workspace_tz": str(_workspace_zone(org)),
        "eligible_count": campaign.recipients.filter(status=CampaignRecipient.Status.PENDING).count(),
        "can_pause_to_edit": _can_pause_to_edit(campaign),
        **_waiting_context(campaign),
        "recipients_page": recipients_page,
        "status_filter": status_filter,
        "q": q,
        **_status_tabs(campaign),
        "failure_breakdown": _failure_breakdown(campaign) if status_filter == CampaignRecipient.Status.FAILED else [],
        **_followup_context(campaign),
        **_results_context(request, campaign),
    }
    return render(request, "campaigns/campaign_detail.html", context)


def _status_tabs(campaign) -> dict:
    """The recipients list's tabs, each with how many recipients it has."""
    counts = campaign.recipient_status_counts()
    return {"status_counts": counts,
            "status_tabs": [(value, label, counts[value]) for value, label in CampaignRecipient.Status.choices]}


def _results_context(request, campaign) -> dict:
    """Owner only, once it has been launched: the Analytics tab (audience, replies, calls, opt-outs, the chart)."""
    if not request.user.is_owner or campaign.status == Campaign.Status.DRAFT:
        return {}
    from . import analytics as an
    return {"show_analytics": True, "results": an.campaign_report(campaign), "min_texts": an.MIN_TEXTS,
            "window_days": an.REPLY_WINDOW.days,
            # the leads it can actually text: the skipped ones (not opted in, opted out...) never get it
            "audience": max(0, campaign.total_recipients - campaign.skipped_count),
            "delivered": campaign.delivered_count, "delivery_rate": campaign.delivery_rate}


def _followup_context(campaign) -> dict:
    """Relaunch: the button on a completed first send, its follow-up days, or (on a follow-up day) its first one."""
    from . import followups as fu
    if campaign.parent_id:
        return {"followup_parent": campaign.parent}
    launched = bool(campaign.followups_launched_at)
    if not (fu.can_relaunch(campaign) or launched):
        return {}
    plan = fu.schedule_summary(campaign) if launched else []
    return {"can_relaunch": True, "followups_running": launched and not campaign.followups_stopped_at,
            "followups_stopped": bool(campaign.followups_stopped_at), "followup_plan": plan,
            "followup_when": _followup_when(campaign)}


def _followup_when(campaign) -> str:
    from . import followups as fu
    from .views_followups import _hour_label
    if not campaign.followup_hour:
        return ""
    zone = dict(fu.ZONES).get(campaign.followup_zone, campaign.followup_zone)
    return f"{_hour_label(campaign.followup_hour)}, {zone.replace(' (recommended)', '')}"


@login_required
@never_cache
@manager_required
def campaign_lead_panel(request, campaign_id, contact_id):
    """The side panel on a campaign page: everything known about one of its leads (imported details, stage, what
    this campaign sent them and how it went)."""
    from contacts.lead_dossier import PAYLOAD_FIELD_KEYS, extract_contact_lead_details, label_for
    from contacts.utils import proper_name
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")
    campaign = get_object_or_404(Campaign, id=campaign_id, organization=org)
    recip = get_object_or_404(CampaignRecipient.objects.select_related("contact", "message"),
                              campaign=campaign, contact_id=contact_id)
    contact = recip.contact
    fields = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
    dossier = extract_contact_lead_details(contact)
    # The lead's own columns (CSV / CRM fields), besides the imported lead form shown as cards
    own = []
    for key, value in fields.items():
        if key in PAYLOAD_FIELD_KEYS or key == "stage" or isinstance(value, (dict, list)):
            continue
        text = str(value if value is not None else "").strip()
        if text and not text.startswith(("{", "[")):
            own.append((label_for(key), text))
    # This lead across the campaign and its follow-up days
    root = campaign.parent or campaign
    history = list(CampaignRecipient.objects.filter(
        contact=contact, campaign__in=[root.id, *root.followup_runs.values_list("id", flat=True)])
        .select_related("campaign").order_by("campaign__created_at"))
    return render(request, "campaigns/partials/lead_panel.html", {
        "contact": contact,
        "name": " ".join(p for p in (proper_name(contact.first_name), proper_name(contact.last_name)) if p),
        "stage": str(fields.get("stage") or ""),
        "recip": recip,
        "dossier": dossier,
        "own_fields": own,
        "history": history,
        "conversation_id": recip.message.conversation_id if recip.message_id else None,
        "workspace_tz": str(_workspace_zone(org)),
    })


def _failure_breakdown(campaign):
    """Why this campaign's texts failed, most common first: [(reason, detail, count)]."""
    from collections import Counter
    counts, details = Counter(), {}
    for r in campaign.recipients.filter(status=CampaignRecipient.Status.FAILED).select_related("message"):
        short, detail = r.failure_reason
        counts[short] += 1
        details.setdefault(short, detail)
    return [(short, details[short], n) for short, n in counts.most_common()]


def _safe_csv_cell(value):
    """Neutralize leading spreadsheet formula characters before writing to CSV."""
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


@login_required
@require_GET
@manager_required
def campaign_recipient_export(request, campaign_id):
    """Export filtered campaign recipients (e.g. Failed / Skipped) to CSV."""
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")

    campaign = get_object_or_404(Campaign, id=campaign_id, organization=org)
    status_filter = request.GET.get("status", "").strip().lower()
    q = request.GET.get("q", "").strip()
    recipients = _get_filtered_campaign_recipients(campaign, status_filter=status_filter, q=q)

    suffix = f"_{status_filter}" if status_filter in CampaignRecipient.Status.values else "_all"
    filename = f"campaign_{campaign.id}{suffix}_recipients_{timezone.now().strftime('%Y%m%d_%H%M%S')}.csv"
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    writer = csv.writer(response)
    writer.writerow([
        "Phone",
        "First Name",
        "Last Name",
        "Contact SMS Status",
        "Delivery Status",
        "Reason / Error",
        "Dispatched At",
        "Message Body",
    ])
    for r in recipients.iterator(chunk_size=500):
        if r.status == CampaignRecipient.Status.FAILED:
            short, detail = r.failure_reason
            reason = f"{short}: {detail}" if detail else short
        else:
            reason = r.skip_reason or ""
        sent_at = timezone.localtime(r.sent_at).strftime("%Y-%m-%d %H:%M:%S") if r.sent_at else ""
        writer.writerow([
            _safe_csv_cell(r.contact.phone),
            _safe_csv_cell(r.contact.first_name),
            _safe_csv_cell(r.contact.last_name),
            r.contact.get_sms_status_display(),
            r.get_status_display(),
            _safe_csv_cell(reason),
            sent_at,
            _safe_csv_cell(r.personalized_body),
        ])
    return response


@login_required
@require_POST
@manager_required
def campaign_action(request, campaign_id):
    """
    Performs management actions: 'cancel', 'send_now', 'delete'.
    """
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")

    campaign = get_object_or_404(Campaign, id=campaign_id, organization=org)
    action = request.POST.get("action", "").strip().lower()

    if action == "cancel":
        if cancel_campaign(campaign):
            broadcast_campaign_list_update(campaign, action="updated")
            messages.info(request, f"Campaign '{campaign.name}' was cancelled. Remaining messages stopped.")
        else:
            messages.warning(request, "Campaign cannot be cancelled in its current state.")

    elif action == "send_now":
        if campaign.status in [Campaign.Status.SCHEDULED, Campaign.Status.DRAFT]:
            if not (campaign.message_template or "").strip():
                # A draft saved without text would otherwise text everyone just "Reply STOP to opt out"
                messages.error(request, "This campaign has no message text yet. Open Edit Campaign to add it first.")
                return redirect("campaigns:detail", campaign_id=campaign.id)
            if campaign.status == Campaign.Status.DRAFT and campaign.recontact_leads is None:
                messages.error(request, f"{RECONTACT_QUESTION_MISSING} Open Edit Campaign to answer it first.")
                return redirect("campaigns:detail", campaign_id=campaign.id)
            if campaign.sent_count == 0:
                build_campaign_recipients(campaign)      # today's list members and consent, not the draft's
            campaign.status = Campaign.Status.SENDING
            campaign.scheduled_at = timezone.now()
            campaign.started_at = timezone.now()
            campaign.save(update_fields=["status", "scheduled_at", "started_at"])
            # the campaign worker sends it (within a couple of seconds); never from the page as well
            broadcast_campaign_list_update(campaign, action="updated")
            messages.success(request, f"Campaign '{campaign.name}' started sending.{_quiet_note(campaign)}")

    elif action == "edit":
        # Editing a launched campaign that hasn't sent anything: move it back to draft first, so the worker can't
        # start sending (e.g. at 9 AM) while the form is open. Once something went out it can't be edited.
        with transaction.atomic():
            locked = Campaign.objects.select_for_update().get(id=campaign.id)
            if locked.status in (Campaign.Status.DRAFT, Campaign.Status.SCHEDULED):
                return redirect("campaigns:edit", campaign_id=campaign.id)
            if locked.status == Campaign.Status.SENDING and nothing_sent(locked):
                locked.status = Campaign.Status.DRAFT
                locked.started_at = None
                locked.scheduled_at = None
                locked.save(update_fields=["status", "started_at", "scheduled_at"])
                paused = True
            else:
                paused = False
        if paused:
            broadcast_campaign_list_update(locked, action="updated")
            messages.info(request, "This campaign was moved back to draft so you can edit it safely. Nothing has been "
                                   "sent. Click Save & Launch when you're done.")
            return redirect("campaigns:edit", campaign_id=campaign.id)
        messages.error(request, "Some texts have already gone out, so this campaign can't be edited. Cancel it to "
                                "stop the rest, or Duplicate it to send a new version.")

    elif action == "delete":
        can_delete = (
            campaign.status in [Campaign.Status.DRAFT, Campaign.Status.CANCELLED]
            or (campaign.status == Campaign.Status.SCHEDULED and campaign.sent_count == 0)
        )
        if can_delete:
            name = campaign.name
            broadcast_campaign_list_update(campaign, action="deleted")
            campaign.delete()
            messages.success(request, f"Campaign '{name}' deleted.")
            return redirect("campaigns:list")
        else:
            messages.error(request, "Only draft, cancelled, or unsent scheduled campaigns can be deleted.")

    return redirect("campaigns:detail", campaign_id=campaign.id)


@login_required
@require_http_methods(["GET", "POST"])
@manager_required
def campaign_clone(request, campaign_id):
    """
    1-Click clone/duplicate an existing campaign into a new DRAFT campaign.
    Duplicates target lists, filter criteria, message template, and AI playbook settings.
    """
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")

    original = get_object_or_404(Campaign, id=campaign_id, organization=org)
    if original.is_continuous:
        messages.info(request, "Continuous campaigns can't be cloned: create a new one for another category.")
        return redirect("campaigns:continuous_create")
    new_name = f"[Copy] {original.name}"[:200]

    clone = Campaign.objects.create(
        organization=org,
        created_by=request.user,
        name=new_name,
        phone_number=original.phone_number,
        message_template=original.message_template,
        filter_criteria=original.filter_criteria,
        status=Campaign.Status.DRAFT,
        ai_mode=original.ai_mode,
        ai_campaign_goal=original.ai_campaign_goal,
        ai_qualification_questions=original.ai_qualification_questions,
        ai_special_instructions=original.ai_special_instructions,
        recontact_leads=original.recontact_leads,
    )
    clone.lists.set(original.lists.all())
    broadcast_campaign_list_update(clone, action="created")
    messages.success(request, f"Campaign duplicated as '{clone.name}'! You can now edit its details, preview audience, and launch.")
    return redirect("campaigns:edit", campaign_id=clone.id)


@login_required
@never_cache
@manager_required
def campaign_edit(request, campaign_id):
    """
    Edit an existing DRAFT or SCHEDULED campaign:
    - Update name, phone_number, message_template, lists, filter_criteria, AI playbook
    - Re-evaluates recipient records and audience counts
    - Either save as draft, schedule for later, or launch immediately
    """
    org = request.user.organization
    if not org:
        raise PermissionDenied("User is not associated with an organization.")

    campaign = get_object_or_404(
        Campaign.objects.select_related("phone_number").prefetch_related("lists"),
        id=campaign_id,
        organization=org,
    )
    if campaign.is_continuous:
        return redirect("campaigns:detail", campaign_id=campaign.id)

    if campaign.status not in [Campaign.Status.DRAFT, Campaign.Status.SCHEDULED]:
        # Re-launching a sent / cancelled / failed campaign rebuilt every recipient as "pending" and texted people
        # who already got it. Duplicate it instead.
        messages.error(request, "Only draft or scheduled campaigns can be edited. Use Duplicate to reuse this one.")
        return redirect("campaigns:detail", campaign_id=campaign.id)

    phone_numbers = PhoneNumber.objects.filter(organization=org, is_active=True)
    if request.method == "POST" and request.POST.get("autosave") == "1" and campaign.status != Campaign.Status.DRAFT:
        # A scheduled campaign is only changed by its Save / Schedule buttons, never turned back into a draft
        return JsonResponse({"status": "skipped"})
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        phone_number_id = request.POST.get("phone_number_id")
        message_template = request.POST.get("message_template", "").strip()
        timing = request.POST.get("timing", "immediate").strip().lower()
        scheduled_at_str = request.POST.get("scheduled_at", "").strip()
        save_draft_only = request.POST.get("save_draft") == "1"
        # Autosave (the page saves a draft by itself while you work, and when you leave it): always a draft, never
        # stopped by a missing name or number, answered with JSON
        autosave = request.POST.get("autosave") == "1"
        if autosave:
            save_draft_only = True
        recontact_leads = _recontact_answer(request)

        # Multi-selected list IDs
        selected_list_ids = request.POST.getlist("lists")
        selected_list_ids = [int(lid) for lid in selected_list_ids if str(lid).isdigit()]

        # No audience filters beyond list selection (lead-stage filter removed)
        filter_criteria = {}

        # Campaign-specific AI Playbook settings
        ai_mode = request.POST.get("ai_mode", Campaign.AIMode.DEFAULT).strip()
        if ai_mode not in Campaign.AIMode.values:
            ai_mode = Campaign.AIMode.DEFAULT

        ai_campaign_goal = request.POST.get("ai_campaign_goal", "").strip()
        ai_special_instructions = request.POST.get("ai_special_instructions", "").strip()

        # Parse qualification questions JSON if custom playbook
        ai_qualification_questions = []
        raw_questions = request.POST.get("ai_qualification_questions_json", "").strip()
        if raw_questions:
            try:
                parsed_q = json.loads(raw_questions)
                if isinstance(parsed_q, list):
                    for item in parsed_q:
                        if isinstance(item, dict) and item.get("key") and item.get("question"):
                            ai_qualification_questions.append({
                                "key": str(item["key"]).strip().lower().replace(" ", "_"),
                                "question": str(item["question"]).strip(),
                                "required": bool(item.get("required", False)),
                            })
            except Exception:
                pass

        def fail(text):
            if autosave:
                return JsonResponse({"status": "error", "message": text}, status=400)
            # Show the form again with everything they typed (unsaved); a redirect used to wipe their changes
            messages.error(request, text)
            campaign.name, campaign.message_template, campaign.ai_mode = name, message_template, ai_mode
            campaign.ai_campaign_goal, campaign.ai_special_instructions = ai_campaign_goal, ai_special_instructions
            campaign.recontact_leads = recontact_leads
            if str(phone_number_id).isdigit():
                campaign.phone_number_id = int(phone_number_id)
            return _render_campaign_form(request, org, campaign=campaign, is_edit=True, list_ids=selected_list_ids,
                                         questions=ai_qualification_questions)

        # Validation (a draft only needs a name, like on the create page)
        if autosave and not name:
            name = "Untitled draft"
        if not name:
            return fail("Please enter a campaign name.")

        if not save_draft_only and not message_template:
            return fail("Please enter message text for the campaign.")
        if not save_draft_only and recontact_leads is None:
            return fail(RECONTACT_QUESTION_MISSING)

        phone_num = phone_numbers.filter(id=phone_number_id).first() if str(phone_number_id).isdigit() else None
        if autosave and not phone_num:
            phone_num = phone_numbers.first()
        if not phone_num:
            return fail("Please choose the phone number to send from.")

        scheduled_at = None
        scheduled_at_iso = request.POST.get("scheduled_at_iso", "").strip()
        if timing == "scheduled":
            if scheduled_at_iso:
                try:
                    scheduled_at = datetime.fromisoformat(scheduled_at_iso.replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    scheduled_at = None

            if not scheduled_at and scheduled_at_str:
                try:
                    scheduled_at = timezone.make_aware(datetime.strptime(scheduled_at_str, "%Y-%m-%dT%H:%M"),
                                                       _workspace_zone(org))       # the agency's time
                except ValueError:
                    return fail("Invalid scheduled date/time format.")
            if not save_draft_only and (not scheduled_at or scheduled_at <= timezone.now()):
                return fail("Please pick a future date and time to schedule the campaign.")
        else:
            scheduled_at = None if save_draft_only else timezone.now()

        # Update Campaign fields
        campaign.name = name
        campaign.phone_number = phone_num
        campaign.message_template = message_template
        campaign.filter_criteria = filter_criteria
        campaign.ai_mode = ai_mode
        campaign.ai_campaign_goal = ai_campaign_goal
        campaign.ai_qualification_questions = ai_qualification_questions
        campaign.ai_special_instructions = ai_special_instructions
        campaign.scheduled_at = scheduled_at
        campaign.recontact_leads = recontact_leads

        if save_draft_only:
            campaign.status = Campaign.Status.DRAFT
        elif timing == "immediate":
            campaign.status = Campaign.Status.SENDING
            campaign.started_at = timezone.now()
        else:
            campaign.status = Campaign.Status.SCHEDULED

        campaign.save()

        # Update lists ManyToMany
        if selected_list_ids:
            lists_qs = ContactList.objects.filter(id__in=selected_list_ids, organization=org)
            campaign.lists.set(lists_qs)
        else:
            campaign.lists.clear()

        # Clear existing un-sent recipients and rebuild
        campaign.recipients.filter(status__in=[CampaignRecipient.Status.PENDING, CampaignRecipient.Status.SKIPPED, CampaignRecipient.Status.QUEUED]).delete()
        total, eligible = build_campaign_recipients(campaign)

        # Broadcast update to active browser tabs viewing /campaigns/
        broadcast_campaign_list_update(campaign, action="updated")

        if autosave:
            return _autosaved(campaign)
        if save_draft_only:
            messages.success(request, f"Campaign draft '{campaign.name}' saved successfully ({_recipients(eligible)}).")
        elif timing == "immediate":
            # the campaign worker sends it on its next pass (within a couple of seconds)
            messages.success(request, f"Campaign '{campaign.name}' updated and launched to "
                                      f"{_recipients(eligible)}.{_quiet_note(campaign)}")
        else:
            messages.success(
                request,
                f"Campaign '{campaign.name}' updated and scheduled for {_when_text(org, scheduled_at)}. "
                f"({_recipients(eligible)} queued)."
            )

        return redirect("campaigns:detail", campaign_id=campaign.id)

    # GET request
    return _render_campaign_form(request, org, campaign=campaign, is_edit=True)


TEST_SENDS_PER_HOUR = 10


@login_required
@require_POST
@manager_required
def campaign_test_send(request):
    """
    "Send test": text the message being written to ONE phone the user confirms is their own (or a teammate's who
    agreed), right now. It skips only the texting-hours wait; the number must be an opted-in contact (a test never
    goes to someone who said STOP), and the text shows in the Inbox like a campaign text, so replies can be tested.
    """
    from datetime import timedelta

    from contacts.utils import normalize_phone
    from messaging.models import Conversation, Message
    from messaging.services import send_message
    from scheduling.calls import post_chat_note

    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    body = request.POST.get("message_template", "").strip()
    raw_phone = request.POST.get("to_phone", "").strip()
    if not body:
        return JsonResponse({"status": "error", "message": "Write the message first."}, status=400)
    if request.POST.get("confirm_own") != "1":
        return JsonResponse({"status": "error", "message": "Please confirm this is your own phone (or a teammate's "
                                                           "who agreed to get tests)."}, status=400)
    try:
        to_phone = normalize_phone(raw_phone)
    except Exception:
        to_phone = ""
    if not to_phone:
        return JsonResponse({"status": "error", "message": "That phone number doesn't look right."}, status=400)

    sender = PhoneNumber.objects.filter(organization=org, is_active=True, id=request.POST.get("phone_number_id") or 0).first() \
        or PhoneNumber.objects.filter(organization=org, is_active=True).first()
    if not sender:
        return JsonResponse({"status": "error", "message": "You need an active phone number to send from."}, status=400)

    contact = Contact.objects.filter(organization=org, phone=to_phone).first()
    if not contact:
        return JsonResponse({"status": "error", "message": f"{to_phone} isn't in your leads yet. Add it under "
                             "Leads (tick the SMS consent box), then send the test again."}, status=400)
    if contact.sms_status == Contact.SMSStatus.OPTED_OUT:
        return JsonResponse({"status": "error", "message": f"{to_phone} has opted out (replied STOP), so we can't "
                             "text it, not even a test. Text START from that phone to opt back in."}, status=400)
    if contact.sms_status != Contact.SMSStatus.OPTED_IN:
        return JsonResponse({"status": "error", "message": f"{to_phone} doesn't have SMS consent yet. Open the lead "
                             "and use Update Consent, then send the test again."}, status=400)

    since = timezone.now() - timedelta(hours=1)
    recent = Message.objects.filter(organization=org, sender_type=Message.SenderType.SYSTEM,
                                    body__startswith="🧪 Test text sent by", created_at__gte=since,
                                    body__contains=request.user.email).count()
    if recent >= TEST_SENDS_PER_HOUR:
        return JsonResponse({"status": "error", "message": f"That's {TEST_SENDS_PER_HOUR} tests this hour. Please try "
                             "again a bit later."}, status=429)

    date_field = request.POST.get("automation_date_field", "").strip()
    occasion = days_before = None
    if date_field:
        # A test from the Automations form: filled in like the real one ({{ month }} / {{ date }} from their date)
        from .automations import next_occasion, render_automation_message
        from .models import Automation
        try:
            days_before = max(0, int(request.POST.get("days_before") or 0))
        except ValueError:
            days_before = 0
        draft = Automation(organization=org, date_field=date_field)
        today = timezone.localdate()
        occasion = next_occasion(draft, contact, today, days_before) or today + timedelta(days=days_before)
        text = render_automation_message(draft, contact, occasion, body)
    else:
        text = render_campaign_message(template=body, contact=contact, organization=org)
    conversation, _ = Conversation.objects.get_or_create(organization=org, contact=contact, phone_number=sender,
                                                         defaults={"status": Conversation.Status.OPEN})
    if date_field and conversation.last_campaign_id:
        # Like the real automation text: replies to it no longer follow an older campaign's playbook
        Conversation.objects.filter(pk=conversation.pk).update(last_campaign=None)
        conversation.last_campaign = None
    try:
        msg = send_message(conversation=conversation, body=text, user=request.user,
                           sender_type=Message.SenderType.CAMPAIGN)
    except Exception as exc:
        return JsonResponse({"status": "error", "message": f"Couldn't send: {exc}"}, status=400)
    note = "from the campaign composer (not part of a campaign)."
    if date_field:
        note = _record_automation_test(request, org, contact, msg, text, occasion, days_before) or note
    post_chat_note(conversation, f"🧪 Test text sent by {request.user.email} {note}")
    return JsonResponse({"status": "success", "message": f"Test sent to {to_phone}. Check that phone, and reply to "
                         "it to test Gemma's answers.", "chat_url": f"/inbox/{conversation.id}/"})


def _record_automation_test(request, org, contact, msg, text, occasion, days_before) -> str:
    """A 🧪 test of a saved automation's text: kept as a test send, so Gemma answers the reply knowing which text
    it was (and follows that automation's reply instructions), like it would for the real one. Test sends never
    count as sent, show in Activity or stop the real text. Returns the chat note's ending ("" if not recorded)."""
    from django.utils import timezone as _tz

    from .models import Automation, AutomationSend
    automation = Automation.objects.filter(organization=org, pk=request.POST.get("automation_id") or 0).first()
    step = automation and automation.steps.filter(days_before=days_before).first()
    if not step:
        return ""                                      # not saved yet (or a step that isn't saved yet)
    AutomationSend.all_objects.create(automation=automation, step=step, contact=contact, occasion=occasion,
                                      send_on=_tz.localdate(), status=AutomationSend.Status.SENT, body=text,
                                      message=msg, sent_at=_tz.now(), is_test=True)
    return f"for the “{automation.name}” automation ({step.label.lower()}). It doesn't count as sent."


@login_required
@manager_required
def audience_preview_ajax(request):
    """
    Live AJAX audience calculator used in the campaign composer.
    Returns counts of total matching contacts, opted-in (eligible), and skipped.
    """
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "Unauthorized"}, status=401)

    list_ids = request.GET.getlist("lists[]") or request.GET.getlist("lists")
    list_ids = [int(lid) for lid in list_ids if str(lid).isdigit()]

    contacts = resolve_campaign_contacts(
        organization=org,
        list_ids=list_ids,
        filter_criteria={},
    )

    total = contacts.count()
    opted_in = contacts.filter(sms_status=Contact.SMSStatus.OPTED_IN).count()
    this_campaign = None
    if str(request.GET.get("campaign") or "").isdigit():
        this_campaign = Campaign.objects.filter(organization=org, id=int(request.GET["campaign"])).first()
    already_contacted = len(contacted_before(
        org, contacts.filter(sms_status=Contact.SMSStatus.OPTED_IN).values("id"), this_campaign))
    opted_out = contacts.filter(sms_status=Contact.SMSStatus.OPTED_OUT).count()
    no_consent = total - (opted_in + opted_out)

    return JsonResponse({
        "status": "success",
        "total": total,
        "opted_in": opted_in,
        "opted_out": opted_out,
        "no_consent": no_consent,
        "will_send": opted_in,
        "will_skip": total - opted_in,
        # of those who'd get it, how many were already texted (another campaign, one-on-one, AI, automation): the
        # "Text leads already contacted?" question skips them on No
        "already_contacted": already_contacted,
        # of those, how many get "Reply STOP to opt out." (never had it from us): the preview says so
        "opt_out_new": opted_in - len(saw_opt_out(
            list(contacts.filter(sms_status=Contact.SMSStatus.OPTED_IN).values_list("id", flat=True)), org)),
        # a real lead from this audience (one who'll get it, if any) for the message preview
        "sample_lead": _sample_lead(contacts),
        # New campaigns: a name and template from what these leads asked a quote for ("Auto Campaign 2")
        "suggestion": (suggest_campaign(org, contacts, exclude_id=int(request.GET.get("campaign") or 0) or None)
                       if request.GET.get("suggest") == "1" and str(request.GET.get("campaign") or "0").isdigit()
                       else None),
    })


def _sample_lead(contacts):
    lead = (contacts.filter(sms_status=Contact.SMSStatus.OPTED_IN).order_by("-id").first()
            or contacts.order_by("-id").first())
    if lead is None:
        return None
    name = f"{lead.first_name} {lead.last_name}".strip() or lead.phone
    return {"id": lead.id, "name": name, "eligible": lead.sms_status == Contact.SMSStatus.OPTED_IN}


@login_required
@require_POST
def preview_message(request):
    """The message exactly as one lead of the audience will get it (same code as sending), for the live preview."""
    org = request.user.organization
    lead = Contact.objects.filter(organization=org, id=str(request.POST.get("lead") or "0")).first()         if str(request.POST.get("lead") or "").isdigit() else None
    if org is None or lead is None:
        return JsonResponse({"status": "error", "message": "No such lead."}, status=404)
    text = (request.POST.get("text") or "")[:1600]
    opt_out = request.POST.get("opt_out") != "0"            # inbox quick replies: no campaign STOP line
    if not text.strip():
        return JsonResponse({"status": "success", "text": "", "body": "", "opt_out": False})
    full = render_campaign_message(text, lead, org, auto_append_opt_out=opt_out)
    body = render_campaign_message(text, lead, org, auto_append_opt_out=False)
    # "body" + whether this lead gets the opt-out line added (the campaign preview shows that line apart, greyed)
    return JsonResponse({"status": "success", "text": full, "body": body, "opt_out": full != body})


# =========================================================================
# CAMPAIGN TEMPLATES MANAGEMENT
# =========================================================================

def _is_ajax(request) -> bool:
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    accept = request.headers.get("Accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


def _resolve_category(raw_category: str, custom_category: str = "") -> str:
    """
    Resolves template category slug from standard or user-defined inputs.
    Converts custom inputs into clean snake_case identifiers (max 50 chars).
    """
    import re
    cat = (custom_category or "").strip()
    if not cat and raw_category and raw_category != "__new__":
        cat = raw_category.strip()

    if not cat:
        return CampaignTemplate.Category.MARKETING

    valid_standard = dict(CampaignTemplate.Category.choices)
    if cat in valid_standard:
        return cat

    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", cat).strip("_").lower()
    return cleaned[:50] or CampaignTemplate.Category.MARKETING


def _ensure_template_category(org, slug: str, display_name: str = "") -> TemplateCategory:
    """Ensures a TemplateCategory row exists for the given organization and slug."""
    existing = TemplateCategory.objects.filter(organization=org, slug=slug).first()
    if existing:
        return existing
    standard_labels = dict(CampaignTemplate.Category.choices)
    label = display_name.strip() if display_name and display_name.strip() else str(
        standard_labels.get(slug, slug.replace("_", " ").title())
    )
    next_order = TemplateCategory.objects.filter(organization=org).count() + 1
    return TemplateCategory.objects.create(
        organization=org,
        slug=slug,
        name=label[:80],
        order=next_order,
    )


@login_required
@never_cache
@manager_required
def templates_index(request):
    """
    Templates dashboard inside Campaigns.
    Dynamically surfaces organization categories (editable & deletable).
    """
    org = request.user.organization
    if not org:
        messages.error(request, "No organization associated with this account.")
        return redirect("messaging:dashboard")

    ensure_default_campaign_templates(org)

    all_org_templates = CampaignTemplate.objects.filter(organization=org)

    # Dynamic counts per category
    cat_counts_qs = all_org_templates.values("category").annotate(count=Count("id"))
    counts_map = {item["category"]: item["count"] for item in cat_counts_qs}
    total_count = sum(counts_map.values())

    # Sync any orphan template categories into TemplateCategory table (e.g. legacy/direct ORM records)
    db_categories = list(TemplateCategory.objects.filter(organization=org))
    known_slugs = {c.slug for c in db_categories}
    for slug in sorted(counts_map.keys()):
        if slug and slug not in known_slugs:
            new_cat = _ensure_template_category(org, slug)
            db_categories.append(new_cat)
            known_slugs.add(slug)

    cat_label_map = {c.slug: c.name for c in db_categories}

    all_categories = [
        {
            "code": c.slug,
            "label": c.name,
            "count": counts_map.get(c.slug, 0),
        }
        for c in db_categories
    ]

    templates_qs = all_org_templates
    selected_category = request.GET.get("category", "").strip()
    if selected_category and selected_category != "all":
        templates_qs = templates_qs.filter(category=selected_category)

    q = request.GET.get("q", "").strip()
    if q:
        templates_qs = templates_qs.filter(
            Q(name__icontains=q) | Q(body__icontains=q)
        )

    templates_list = list(templates_qs)
    for t in templates_list:
        t.display_category = cat_label_map.get(t.category, t.category.replace("_", " ").title())

    context = {
        "org": org,
        "templates": templates_list,
        "selected_category": selected_category or "all",
        "q": q,
        "total_count": total_count,
        "all_categories": all_categories,
        "counts": counts_map,
        "category_choices": [(c["code"], c["label"]) for c in all_categories],
    }
    return render(request, "campaigns/templates_index.html", context)


@login_required
@require_POST
@manager_required
def template_create(request):
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    name = request.POST.get("name", "").strip()
    raw_category = request.POST.get("category", CampaignTemplate.Category.MARKETING).strip()
    custom_category = request.POST.get("custom_category", "").strip()
    body = request.POST.get("body", "").strip()

    if not name:
        return JsonResponse({"status": "error", "message": "Template name is required."}, status=400)
    if not body:
        return JsonResponse({"status": "error", "message": "Template message body is required."}, status=400)

    category = _resolve_category(raw_category, custom_category)
    _ensure_template_category(org, category, custom_category)

    template = CampaignTemplate.objects.create(
        organization=org,
        name=name,
        category=category,
        body=body,
        created_by=request.user,
    )

    if _is_ajax(request):
        return JsonResponse({
            "status": "success",
            "message": f"Template '{template.name}' created.",
            "template": {
                "id": template.id,
                "name": template.name,
                "category": template.category,
                "category_display": template.category_display,
                "body": template.body,
                "char_count": template.character_count,
                "segment_count": template.segment_count,
            }
        }, status=201)

    messages.success(request, f"Template '{template.name}' created.")
    return redirect("campaigns:templates")


@login_required
@require_http_methods(["GET", "POST"])
@manager_required
def template_edit(request, template_id):
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    template = get_object_or_404(CampaignTemplate, id=template_id, organization=org)

    if request.method == "GET":
        return JsonResponse({
            "status": "success",
            "template": {
                "id": template.id,
                "name": template.name,
                "category": template.category,
                "category_display": template.category_display,
                "body": template.body,
                "char_count": template.character_count,
                "segment_count": template.segment_count,
            }
        })

    name = request.POST.get("name", "").strip()
    raw_category = request.POST.get("category", template.category).strip()
    custom_category = request.POST.get("custom_category", "").strip()
    body = request.POST.get("body", "").strip()

    if not name:
        return JsonResponse({"status": "error", "message": "Template name is required."}, status=400)
    if not body:
        return JsonResponse({"status": "error", "message": "Template message body is required."}, status=400)

    category = _resolve_category(raw_category, custom_category)
    _ensure_template_category(org, category, custom_category)

    template.name = name
    template.category = category
    template.body = body
    template.save()

    if _is_ajax(request):
        return JsonResponse({
            "status": "success",
            "message": f"Template '{template.name}' updated.",
            "template": {
                "id": template.id,
                "name": template.name,
                "category": template.category,
                "category_display": template.category_display,
                "body": template.body,
                "char_count": template.character_count,
                "segment_count": template.segment_count,
            }
        })

    messages.success(request, f"Template '{template.name}' updated.")
    return redirect("campaigns:templates")


@login_required
@require_POST
@manager_required
def template_delete(request, template_id):
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    template = get_object_or_404(CampaignTemplate, id=template_id, organization=org)
    name = template.name
    template.delete()

    if _is_ajax(request):
        return JsonResponse({"status": "success", "message": f"Template '{name}' deleted."})

    messages.success(request, f"Template '{name}' deleted.")
    return redirect("campaigns:templates")


@login_required
@require_POST
@manager_required
def category_create(request):
    """Creates a new category directly from the Manage Categories modal."""
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    name = request.POST.get("name", "").strip()
    if not name:
        return JsonResponse({"status": "error", "message": "Category name is required."}, status=400)

    slug = _resolve_category("", name)
    cat = _ensure_template_category(org, slug, name)
    return JsonResponse({
        "status": "success",
        "message": f"Category '{cat.name}' created.",
        "category": {"code": cat.slug, "label": cat.name},
    }, status=201)


@login_required
@require_POST
@manager_required
def category_delete(request):
    """
    Deletes ANY template category (starter or custom).
    If delete_templates='1', removes templates inside it; otherwise moves templates to
    `reassign_to` (or another remaining category / 'uncategorized').
    """
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    category_code = request.POST.get("category", "").strip().lower()
    if not category_code:
        return JsonResponse({"status": "error", "message": "Category code is required."}, status=400)

    delete_templates = request.POST.get("delete_templates") == "1"
    reassign_to = request.POST.get("reassign_to", "").strip().lower()

    cat_obj = TemplateCategory.objects.filter(organization=org, slug=category_code).first()
    display_name = cat_obj.name if cat_obj else category_code.replace("_", " ").title()

    # Delete the category definition
    TemplateCategory.objects.filter(organization=org, slug=category_code).delete()

    affected_templates = CampaignTemplate.objects.filter(organization=org, category=category_code)
    affected_count = affected_templates.count()

    if delete_templates:
        affected_templates.delete()
        msg = f"Category '{display_name}' and its {affected_count} template{'s' if affected_count != 1 else ''} deleted."
    else:
        target_slug = None
        if affected_count > 0:
            if reassign_to and reassign_to != category_code:
                target_cat = TemplateCategory.objects.filter(organization=org, slug=reassign_to).first()
                if target_cat:
                    target_slug = target_cat.slug
            if not target_slug:
                # Pick first remaining category, preferring marketing if it exists
                remaining = TemplateCategory.objects.filter(organization=org).order_by("order", "name")
                pref = remaining.filter(slug="marketing").first() or remaining.first()
                if pref:
                    target_slug = pref.slug
                else:
                    # User deleted every single category while keeping templates -> create 'general'
                    general_cat = _ensure_template_category(org, "general", "General")
                    target_slug = general_cat.slug

            affected_templates.update(category=target_slug)
            target_obj = TemplateCategory.objects.filter(organization=org, slug=target_slug).first()
            target_name = target_obj.name if target_obj else target_slug.replace("_", " ").title()
            msg = f"Category '{display_name}' deleted. {affected_count} template{'s' if affected_count != 1 else ''} moved to '{target_name}'."
        else:
            msg = f"Category '{display_name}' deleted."

    if _is_ajax(request):
        return JsonResponse({"status": "success", "message": msg, "category": category_code})

    messages.success(request, msg)
    return redirect("campaigns:templates")


@login_required
@require_POST
@manager_required
def category_rename(request):
    """
    Renames ANY category (starter or custom), fixing typos or customizing labels.
    Updates both the TemplateCategory record and all CampaignTemplate rows using the old slug.
    """
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    old_category = request.POST.get("old_category", "").strip().lower()
    new_name = request.POST.get("new_name", "").strip()

    if not old_category:
        return JsonResponse({"status": "error", "message": "Original category code is required."}, status=400)
    if not new_name:
        return JsonResponse({"status": "error", "message": "New category name is required."}, status=400)

    new_category_code = _resolve_category("", new_name)
    new_display = new_name[:80]

    # Check if old category object exists
    old_cat_obj = TemplateCategory.objects.filter(organization=org, slug=old_category).first()
    existing_target = TemplateCategory.objects.filter(organization=org, slug=new_category_code).exclude(slug=old_category).first()

    if existing_target:
        # Target slug already exists on a different category -> merge templates & delete old category
        affected_templates = CampaignTemplate.objects.filter(organization=org, category=old_category)
        affected_count = affected_templates.count()
        affected_templates.update(category=new_category_code)
        if old_cat_obj:
            old_cat_obj.delete()
        new_display = existing_target.name
    else:
        if old_cat_obj:
            old_cat_obj.slug = new_category_code
            old_cat_obj.name = new_display
            old_cat_obj.save(update_fields=["slug", "name"])
        else:
            _ensure_template_category(org, new_category_code, new_display)
        affected_templates = CampaignTemplate.objects.filter(organization=org, category=old_category)
        affected_count = affected_templates.count()
        if old_category != new_category_code:
            affected_templates.update(category=new_category_code)

    msg = f"Category renamed to '{new_display}'. {affected_count} template{'s' if affected_count != 1 else ''} updated."

    if _is_ajax(request):
        return JsonResponse({
            "status": "success",
            "message": msg,
            "old_category": old_category,
            "new_category": new_category_code,
            "new_label": new_display,
        })

    messages.success(request, msg)
    return redirect("campaigns:templates")


@login_required
@require_GET
def templates_api_list(request):
    """
    JSON API for loading templates in Campaign Creator or Inbox Quick Replies.
    """
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    ensure_default_campaign_templates(org)

    category = request.GET.get("category", "").strip()
    qs = CampaignTemplate.objects.filter(organization=org)
    if category:
        qs = qs.filter(category=category)

    cat_label_map = {c.slug: c.name for c in TemplateCategory.objects.filter(organization=org)}

    data = [
        {
            "id": t.id,
            "name": t.name,
            "category": t.category,
            "category_label": cat_label_map.get(t.category, t.category_display),
            "body": t.body,
            "character_count": t.character_count,
            "segment_count": t.segment_count,
            "merge_tags": t.merge_tags,
        }
        for t in qs
    ]
    return JsonResponse({"status": "success", "templates": data})


@login_required
@require_POST
@manager_required
def templates_reset_defaults(request):
    """
    Restore default starter templates for the organization.
    If 'category' is specified in POST, only templates in that category are reset.
    """
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    category = request.POST.get("category", "").strip()
    if category:
        _ensure_template_category(org, category)
        CampaignTemplate.objects.filter(organization=org, category=category).delete()
        to_create = [
            CampaignTemplate(
                organization=org,
                name=item["name"],
                category=item["category"],
                body=item["body"],
                is_default=True,
            )
            for item in DEFAULT_CAMPAIGN_TEMPLATES
            if item["category"] == category
        ]
        CampaignTemplate.objects.bulk_create(to_create)
    else:
        CampaignTemplate.objects.filter(organization=org).delete()
        org.templates_seeded = False
        org.save(update_fields=["templates_seeded"])
        ensure_default_campaign_templates(org)

    return JsonResponse({
        "status": "success",
        "message": f"Default templates restored{' for ' + category if category else ''}."
    })

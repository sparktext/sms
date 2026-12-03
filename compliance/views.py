import csv

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from contacts.models import Contact
from contacts.utils import normalize_phone
from core.permissions import is_manager, manager_required

from .models import ConsentEvent, OptOut
from .services import classify_keyword, record_consent


@login_required
@manager_required
def compliance_dashboard(request):
    """
    Main compliance dashboard:
    - Lists append-only consent events
    - Metrics for TCPA compliance (opt-ins, opt-outs, audit events)
    - Filter by event type, source, contact phone/name
    - Keyword testing sandbox & modal for recording consent
    """
    org = request.user.organization
    if not org:
        return render(request, "contacts/no_organization.html")

    events_qs = (
        ConsentEvent.objects.filter(organization=org)
        .select_related("contact")
        .order_by("-created_at")
    )

    # Search query
    q = request.GET.get("q", "").strip()
    if q:
        events_qs = events_qs.filter(
            Q(phone__icontains=q)
            | Q(contact__phone__icontains=q)
            | Q(contact__first_name__icontains=q)
            | Q(contact__last_name__icontains=q)
            | Q(proof_text__icontains=q)
        )

    # Event type filter
    event_type = request.GET.get("event_type", "").strip()
    if event_type in ConsentEvent.EventType.values:
        events_qs = events_qs.filter(event_type=event_type)

    # Source filter
    source = request.GET.get("source", "").strip()
    if source in ConsentEvent.Source.values:
        events_qs = events_qs.filter(source=source)

    # Metrics
    total_events = ConsentEvent.objects.filter(organization=org).count()
    opt_in_events = ConsentEvent.objects.filter(
        organization=org, event_type=ConsentEvent.EventType.OPT_IN
    ).count()
    opt_out_events = ConsentEvent.objects.filter(
        organization=org, event_type=ConsentEvent.EventType.OPT_OUT
    ).count()

    active_opted_in = Contact.objects.filter(
        organization=org, sms_status=Contact.SMSStatus.OPTED_IN
    ).count()
    active_opted_out = OptOut.objects.filter(organization=org).count()   # the opt-out list (outlives deleted leads)

    paginator = Paginator(events_qs, 25)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    # Pre-fetch recent contacts for the manual record consent dropdown
    recent_contacts = Contact.objects.filter(organization=org).order_by("-created_at")[:50]

    context = {
        "org": org,
        "page_obj": page_obj,
        "q": q,
        "event_type": event_type,
        "source": source,
        "total_events": total_events,
        "opt_in_events": opt_in_events,
        "opt_out_events": opt_out_events,
        "active_opted_in": active_opted_in,
        "active_opted_out": active_opted_out,
        "recent_contacts": recent_contacts,
        "event_types": ConsentEvent.EventType.choices,
        "sources": ConsentEvent.Source.choices,
    }
    return render(request, "compliance/dashboard.html", context)


@login_required
@require_POST
def record_consent_view(request):
    """
    Manually record consent for a contact (verbal, written form, or manual request).
    """
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    contact_id = request.POST.get("contact_id", "").strip()
    phone = request.POST.get("phone", "").strip()
    event_type = request.POST.get("event_type", "").strip()
    source = request.POST.get("source", ConsentEvent.Source.MANUAL).strip()
    proof_text = request.POST.get("proof_text", "").strip()

    if not contact_id and not phone:
        return JsonResponse(
            {"status": "error", "message": "Please select a lead or enter a valid phone number."},
            status=400,
        )

    contact = None
    if contact_id:
        try:
            contact = Contact.objects.get(id=contact_id, organization=org)
        except (Contact.DoesNotExist, ValueError):
            return JsonResponse({"status": "error", "message": "Selected lead not found."}, status=400)
    elif phone:
        try:
            normalized = normalize_phone(phone)
            contact = Contact.objects.filter(organization=org, phone=normalized).first()
            if not contact:
                return JsonResponse(
                    {"status": "error", "message": f"No lead found for phone number {normalized}."},
                    status=400,
                )
        except ValidationError as ve:
            return JsonResponse({"status": "error", "message": str(ve)}, status=400)

    try:
        event = record_consent(
            contact=contact,
            event_type=event_type,
            source=source,
            proof_text=proof_text,
        )
        is_ajax = (
            request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or (request.headers.get("Accept") and "application/json" in request.headers.get("Accept") and "text/html" not in request.headers.get("Accept"))
        )
        if is_ajax:
            return JsonResponse({
                "status": "success",
                "event_id": event.id,
                "phone": contact.phone,
                "event_type": event.event_type,
                "created_at": timezone.localtime(event.created_at).strftime("%b %d, %Y %H:%M"),
            })
        return redirect("compliance:dashboard")
    except ValidationError as ve:
        err_msg = "; ".join(ve.messages) if hasattr(ve, "messages") else str(ve)
        return JsonResponse({"status": "error", "message": err_msg}, status=400)
    except Exception as exc:
        return JsonResponse({"status": "error", "message": f"Failed to record consent: {str(exc)}"}, status=400)


@login_required
@manager_required
def test_keyword_view(request):
    """
    Live test tool for classifying SMS keywords.
    """
    text = request.GET.get("text", "") or request.POST.get("text", "")
    classification = classify_keyword(text)

    explanation = "No standard compliance keyword detected."
    if classification == "STOP":
        explanation = "CTIA/TCPA Mandatory STOP keyword. Subscriber will be immediately marked as Opted Out and blocked from further marketing."
    elif classification == "START":
        explanation = "CTIA/TCPA START / UNSTOP keyword. Subscriber will be opted in and permission granted to resume messaging."
    elif classification == "HELP":
        explanation = "CTIA Mandatory HELP keyword. Standard help/information auto-response required."
    elif text and text.strip().upper() == "YES":
        explanation = "'YES' is intentionally NOT treated as START because conversational AI and qualification flows ask yes/no questions."

    return JsonResponse({
        "status": "success",
        "input": text,
        "classification": classification,
        "explanation": explanation,
    })


@login_required
@require_GET
@manager_required
def export_ledger_csv(request):
    """
    Download complete append-only audit trail as CSV for legal / carrier compliance audits.
    """
    org = request.user.organization
    if not org:
        return HttpResponse("No organization", status=400)

    events = (
        ConsentEvent.objects.filter(organization=org)
        .select_related("contact")
        .order_by("-created_at")
    )

    response = HttpResponse(content_type="text/csv")
    filename = f"sparktext_compliance_audit_{timezone.now().strftime('%Y%m%d_%H%M%S')}.csv"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    writer = csv.writer(response)
    writer.writerow([
        "Event ID",
        "Timestamp (UTC)",
        "Phone",
        "Contact Name",
        "Event Type",
        "Source",
        "Proof Evidence",
    ])

    for ev in events:
        writer.writerow([
            ev.id,
            ev.created_at.isoformat(),
            ev.phone or (ev.contact.phone if ev.contact else ""),
            f"{ev.contact.first_name} {ev.contact.last_name}".strip() if ev.contact else "(lead deleted)",
            ev.get_event_type_display(),
            ev.get_source_display(),
            ev.proof_text,
        ])

    return response


@login_required
@manager_required
def opt_out_list(request):
    """The workspace's opt-out list: every number that must never be texted (it outlives deleted leads)."""
    org = request.user.organization
    if not org:
        return render(request, "contacts/no_organization.html")
    entries = OptOut.objects.filter(organization=org).select_related("added_by")
    q = request.GET.get("q", "").strip()
    if q:
        digits = "".join(ch for ch in q if ch.isdigit())
        entries = entries.filter(Q(phone__icontains=digits or q) | Q(proof_text__icontains=q))
    page_obj = Paginator(entries, 50).get_page(request.GET.get("page", 1))
    names = dict(Contact.objects.filter(organization=org, phone__in=[e.phone for e in page_obj])
                 .values_list("phone", "first_name"))
    for e in page_obj:
        e.lead_name = names.get(e.phone, "")
    return render(request, "compliance/opt_out_list.html", {
        "page_obj": page_obj, "q": q, "total": OptOut.objects.filter(organization=org).count(),
        "can_add": is_manager(request.user),
    })


@login_required
@require_POST
@manager_required
def opt_out_add(request):
    """Owners/admins block a number by hand. There's no remove: only that person's START takes a number off."""
    from .services import add_number_to_opt_out_list
    org = request.user.organization
    try:
        entry = add_number_to_opt_out_list(org, request.POST.get("phone", ""), request.user,
                                           request.POST.get("reason", ""))
    except ValidationError as ve:
        return JsonResponse({"status": "error", "message": " ".join(str(m) for m in ve.messages)}, status=400)
    return JsonResponse({"status": "success", "phone": entry.phone})


@login_required
@require_GET
@manager_required
def opt_out_export(request):
    org = request.user.organization
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="opt-out-list-{timezone.localdate():%Y-%m-%d}.csv"'
    writer = csv.writer(response)
    writer.writerow(["Phone", "Opted out (UTC)", "How", "Proof", "Added by"])
    for e in OptOut.objects.filter(organization=org).select_related("added_by"):
        writer.writerow([e.phone, e.opted_out_at.isoformat(), e.get_source_display(), e.proof_text,
                         e.added_by.email if e.added_by else ""])
    return response

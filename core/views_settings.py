from datetime import time as dt_time
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .languages import LANGUAGE_CHOICES, clean_languages
from .models import Organization, OrganizationInvite, User
from .permissions import is_manager, is_owner, manager_required, owner_required
from .timezones import is_valid_timezone, org_timezone, timezone_choices, timezone_label


def _call_days(org):
    from scheduling.calls import call_days
    return call_days(org)


CALL_WINDOW = (dt_time(6, 0), dt_time(23, 0))      # the hours a team can pick (workspace time zone)


def _state_choices():
    from compliance.quiet_hours import us_states
    return us_states()


def _agency_state(org):
    from compliance.quiet_hours import agency_state
    return agency_state(org)


def _call_hours(org):
    from scheduling.calls import call_hours
    return call_hours(org)


def _call_time_choices():
    """Half-hour steps from 6:00 AM to 11:00 PM, as ("HH:MM", "9:30 AM")."""
    from scheduling.calls import fmt_clock
    out, minutes = [], 6 * 60
    while minutes <= 23 * 60:
        t = dt_time(minutes // 60, minutes % 60)
        out.append((t.strftime("%H:%M"), fmt_clock(t)))
        minutes += 30
    return out


def _parse_call_time(value):
    try:
        hh, mm = str(value or "").strip().split(":")[:2]
        return dt_time(int(hh), int(mm))
    except (ValueError, TypeError):
        return None


def _is_ajax(request) -> bool:
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    accept = request.headers.get("Accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


def _clock_text(dt) -> str:
    """e.g. "Sat, Nov 21 · 3:42 AM" (formatted here: templates would convert it back to the server's UTC)."""
    return f"{dt:%a, %b} {dt.day} · {dt.hour % 12 or 12}:{dt:%M %p}"


@login_required
def settings_redirect(request):
    """Redirect top-level /settings/ to company profile."""
    return redirect("company_profile")


# =========================================================================
# COMPANY PROFILE
# =========================================================================

@login_required
@require_http_methods(["GET", "POST"])
def company_profile(request):
    org = request.user.organization
    if not org:
        messages.error(request, "No organization associated with this account.")
        return redirect("messaging:dashboard")

    is_admin = is_manager(request.user)        # template flag: owner or admin can edit

    if request.method == "POST":
        if not is_admin:
            messages.error(request, "Only the workspace owner or admin can update the company profile.")
            return redirect("company_profile")

        name = request.POST.get("name", "").strip()
        ein = request.POST.get("ein", "").strip()
        website = request.POST.get("website", "").strip()
        support_phone = request.POST.get("support_phone", "").strip()
        notification_email = request.POST.get("notification_email", "").strip()
        address_street = request.POST.get("address_street", "").strip()
        address_city = request.POST.get("address_city", "").strip()
        address_state = request.POST.get("address_state", "").strip().upper()
        address_postal_code = request.POST.get("address_postal_code", "").strip()
        address_country = request.POST.get("address_country", "USA").strip()

        if not name:
            messages.error(request, "Company name cannot be empty.")
            return redirect("company_profile")

        # The agency's state is required: carriers only let agencies sell in their own state, so leads whose
        # location is unknown are texted by this state's rules (compliance/quiet_hours.py)
        from compliance.quiet_hours import us_states
        if address_state not in dict(us_states()):
            messages.error(request, "Please choose your agency's state.")
            return redirect("company_profile")

        # Workspace time zone (the default for everyone's calendar)
        tz = request.POST.get("timezone")
        if tz is not None:
            tz = tz.strip()
            if not is_valid_timezone(tz):
                messages.error(request, "Please pick a valid time zone.")
                return redirect("company_profile")
            org.timezone = tz

        # Days the team takes calls (Gemma only books calls on these)
        if request.POST.get("call_days_present"):
            days = sorted({int(d) for d in request.POST.getlist("call_days") if d.isdigit() and 0 <= int(d) <= 6})
            if not days:
                messages.error(request, "Pick at least one day your team takes calls.")
                return redirect("company_profile")
            org.call_days = days
            start, end = _parse_call_time(request.POST.get("call_start")), _parse_call_time(request.POST.get("call_end"))
            if start and end:
                if not (CALL_WINDOW[0] <= start < end <= CALL_WINDOW[1]):
                    messages.error(request, "Team call hours must run from an earlier to a later time.")
                    return redirect("company_profile")
                org.call_start, org.call_end = start, end

        # Team call calendar: who gets calls, when unclaimed calls are assigned, calls at once, holidays
        if request.POST.get("team_calendar_present"):
            from scheduling.calls import CLAIM_MINUTE_CHOICES
            from scheduling.holidays import HOLIDAY_NAMES, forget_closed_days
            org.call_pool_enabled = request.POST.get("call_pool_enabled") == "on"
            try:
                minutes = int(request.POST.get("call_claim_minutes") or 30)
            except ValueError:
                minutes = 0
            if minutes not in CLAIM_MINUTE_CHOICES:
                messages.error(request, "Pick when unclaimed calls are assigned.")
                return redirect("company_profile")
            org.call_claim_minutes = minutes
            if request.POST.get("slot_limit_mode") == "custom":
                try:
                    limit = int(request.POST.get("max_calls_per_slot") or 0)
                except ValueError:
                    limit = 0
                if not 1 <= limit <= 100:
                    messages.error(request, "Calls at the same time must be a number from 1 to 100.")
                    return redirect("company_profile")
                org.max_calls_per_slot = limit
            else:
                org.max_calls_per_slot = None
            org.closed_holidays = [k for k in request.POST.getlist("closed_holidays") if k in HOLIDAY_NAMES]
            forget_closed_days(org)

        org.name = name
        org.ein = ein
        org.website = website
        org.support_phone = support_phone
        org.notification_email = notification_email
        org.address_street = address_street
        org.address_city = address_city
        org.address_state = address_state
        org.address_postal_code = address_postal_code
        org.address_country = address_country or "USA"
        org.save()

        messages.success(request, "Company Profile updated successfully.")
        return redirect("company_profile")

    workspace_tz = org_timezone(org)
    context = {
        "org": org,
        "is_admin": is_admin,
        "current_tab": "profile",
        "workspace_tz": workspace_tz,
        "workspace_tz_label": timezone_label(workspace_tz),
        "workspace_now": _clock_text(timezone.now().astimezone(ZoneInfo(workspace_tz))),
        "tz_choices": timezone_choices(),
        "call_day_choices": list(enumerate(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])),
        "state_choices": _state_choices(),
        "agency_state": _agency_state(org),
        "call_days": sorted(_call_days(org)),
        "call_time_choices": _call_time_choices(),
        "call_start": _call_hours(org)[0].strftime("%H:%M"),
        "call_end": _call_hours(org)[1].strftime("%H:%M"),
        **_team_calendar_context(org, workspace_tz),
    }
    return render(request, "core/company_profile.html", context)


def _team_calendar_context(org, workspace_tz):
    from scheduling.calls import CLAIM_MINUTE_CHOICES, call_team, claim_minutes
    from scheduling.holidays import upcoming_holidays
    team = call_team(org)
    available = team.filter(is_available_for_leads=True).count()
    today = timezone.now().astimezone(ZoneInfo(workspace_tz)).date()
    return {
        "claim_minute_choices": CLAIM_MINUTE_CHOICES,
        "call_claim_minutes": claim_minutes(org),
        "slot_limit_custom": bool(org.max_calls_per_slot),
        "max_calls_per_slot": org.max_calls_per_slot or max(1, available or team.count()),
        "available_agents": available,
        "holiday_rows": [dict(h, next_text=f"{h['next']:%a, %b} {h['next'].day}, {h['next'].year}")
                         for h in upcoming_holidays(org, today)],
    }


# =========================================================================
# TEAM MEMBERS & PERMISSIONS
# =========================================================================

def _json_or_redirect(request, ok: bool, message: str, status: int = 200, **extra):
    """AJAX callers get JSON; normal form posts get a flash message and go back to the team page."""
    if _is_ajax(request):
        payload = {"status": "success" if ok else "error", "message": message}
        payload.update(extra)
        return JsonResponse(payload, status=status)
    (messages.success if ok else messages.error)(request, message)
    return redirect("team_members")


def _admin_seat(org):
    """The workspace's admin user, or None when the owner holds the admin seat."""
    return User.objects.filter(organization=org, role=User.Role.ADMIN, is_active=True).first()


@login_required
def team_members(request):
    org = request.user.organization
    if not org:
        messages.error(request, "No organization associated with this account.")
        return redirect("messaging:dashboard")

    is_admin = is_manager(request.user)          # owner or admin: can manage agents

    from messaging.models import Conversation
    active_statuses = [Conversation.Status.OPEN, Conversation.Status.NEEDS_HUMAN]

    members = list(User.objects.filter(organization=org, is_active=True).order_by("first_name", "email"))
    workload_map = dict(
        Conversation.objects.filter(
            organization=org,
            assigned_to__in=members,
            status__in=active_statuses,
        )
        .values("assigned_to_id")
        .annotate(total=Count("id"))
        .values_list("assigned_to_id", "total")
    )

    for m in members:
        m.active_leads_count = workload_map.get(m.id, 0)
        m.is_capped = (org.max_leads_per_agent > 0 and m.active_leads_count >= org.max_leads_per_agent)

    pending_invites = OrganizationInvite.objects.filter(
        organization=org,
        status=OrganizationInvite.Status.PENDING,
        expires_at__gt=timezone.now(),
    ).order_by("-created_at")

    admin_user = next((m for m in members if m.role == User.Role.ADMIN), None)
    pending_admin_invite = any(inv.role == User.Role.ADMIN for inv in pending_invites)

    context = {
        "org": org,
        "is_admin": is_admin,
        "is_owner": is_owner(request.user),
        "members": members,
        "pending_invites": pending_invites,
        "admin_user": admin_user,
        # No admin user: the owner holds the admin seat (owner + admin at the same time)
        "owner_holds_admin_seat": admin_user is None,
        "can_invite_admin": is_owner(request.user) and admin_user is None and not pending_admin_invite,
        "language_choices": LANGUAGE_CHOICES,
        "strategies": Organization.LeadRoutingStrategy.choices,
        "current_tab": "team",
    }
    return render(request, "core/team_members.html", context)


@login_required
@require_POST
@manager_required
def team_invite_create(request):
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    email = request.POST.get("email", "").strip().lower()
    role = request.POST.get("role", User.Role.AGENT).strip().lower()
    languages = clean_languages(request.POST.getlist("languages"))

    if not email or "@" not in email:
        return _json_or_redirect(request, False, "Please enter a valid email address.", 400)
    if role not in (User.Role.ADMIN, User.Role.AGENT):
        return _json_or_redirect(request, False, "Invite people as Admin or Agent.", 400)
    if role == User.Role.ADMIN and not is_owner(request.user):
        return _json_or_redirect(request, False, "Only the workspace owner can invite an admin.", 403)
    if User.objects.filter(organization=org, email=email, is_active=True).exists():
        return _json_or_redirect(request, False, f"{email} is already a team member.", 400)
    # Languages are optional here: the invited person picks their own (plus name and password)
    # when they accept. Anything sent now is only a pre-selection on the accept page.

    with transaction.atomic():
        # Invalidate any previous pending invites for this email in this org
        OrganizationInvite.objects.filter(
            organization=org, email=email, status=OrganizationInvite.Status.PENDING,
        ).update(status=OrganizationInvite.Status.REVOKED)

        if role == User.Role.ADMIN:
            if _admin_seat(org):
                return _json_or_redirect(
                    request, False,
                    'This workspace already has an admin. Invite this person as an agent and use '
                    '"Make admin", or remove the current admin first.', 400)
            if OrganizationInvite.objects.filter(
                organization=org, role=User.Role.ADMIN, status=OrganizationInvite.Status.PENDING,
                expires_at__gt=timezone.now(),
            ).exists():
                return _json_or_redirect(
                    request, False, "An admin invitation is already pending. Revoke it first.", 400)

        invite = OrganizationInvite.objects.create(
            organization=org, email=email, role=role, languages=languages, invited_by=request.user,
        )

    invite_url = request.build_absolute_uri(reverse("accept_invite", kwargs={"token": invite.token}))
    from accounts.email_service import send_team_invite_email
    send_team_invite_email(invite, invite_url)

    if _is_ajax(request):
        return JsonResponse({
            "status": "success",
            "message": f"Invitation emailed to {email}.",
            "invite": {
                "id": invite.id,
                "email": invite.email,
                "role": invite.role,
                "role_display": invite.get_role_display(),
                "languages": invite.language_labels,
                "created_at": timezone.localtime(invite.created_at).strftime("%b %d, %Y"),
                "invite_url": invite_url,
            }
        }, status=201)

    messages.success(request, f"Invitation emailed to {email}. You can also share this link: {invite_url}")
    return redirect("team_members")


@login_required
@require_POST
@manager_required
def team_invite_revoke(request, invite_id):
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    invite = get_object_or_404(OrganizationInvite, id=invite_id, organization=org)
    if invite.role != User.Role.AGENT and not is_owner(request.user):
        return _json_or_redirect(request, False, "Only the workspace owner can revoke this invitation.", 403)
    invite.status = OrganizationInvite.Status.REVOKED
    invite.save(update_fields=["status"])
    return _json_or_redirect(request, True, f"Invitation for {invite.email} revoked.")


@login_required
@require_POST
@owner_required
def team_member_update_role(request, user_id):
    """Owner only. Roles move between Admin and Agent; there is never more than one admin.

    - agent -> admin : the current admin (if any) becomes an agent; target takes the seat.
    - admin -> agent : "remove the admin": the owner now holds the admin seat (owner + admin).
    """
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    new_role = request.POST.get("role", "").strip().lower()
    if new_role not in (User.Role.ADMIN, User.Role.AGENT):
        return _json_or_redirect(request, False, "Choose Admin or Agent.", 400)

    with transaction.atomic():
        # Lock the workspace's members so two role changes can't both create an admin
        team = {u.id: u for u in User.objects.select_for_update().filter(organization=org, is_active=True)}
        target = team.get(int(user_id))
        if target is None:
            return _json_or_redirect(request, False, "Team member not found.", 404)
        if target.role == User.Role.OWNER:
            return _json_or_redirect(request, False, "The owner's role can't be changed.", 400)
        if target.role == new_role:
            return _json_or_redirect(request, True, f"{target.email} is already {target.get_role_display()}.",
                                     role=target.role, role_display=target.get_role_display())

        demoted = None
        if new_role == User.Role.ADMIN:
            demoted = next((u for u in team.values() if u.role == User.Role.ADMIN), None)
            if demoted:
                demoted.role = User.Role.AGENT
                demoted.save(update_fields=["role"])          # free the seat first (unique constraint)
        target.role = new_role
        target.save(update_fields=["role"])

    if new_role == User.Role.ADMIN:
        msg = f"{target.email} is now the admin."
        if demoted:
            msg += f" {demoted.email} is now an agent."
    else:
        msg = f"{target.email} is now an agent. You are now owner and admin."
    return _json_or_redirect(request, True, msg, role=target.role, role_display=target.get_role_display())


@login_required
@require_POST
@manager_required
def team_member_update_languages(request, user_id):
    """Owner: anyone. Admin: agents and themselves."""
    org = request.user.organization
    target = get_object_or_404(User, id=user_id, organization=org, is_active=True)
    if not is_owner(request.user) and target.role != User.Role.AGENT and target.id != request.user.id:
        return _json_or_redirect(request, False, "Admins can only edit agents' languages.", 403)
    languages = clean_languages(request.POST.getlist("languages"))
    if not languages:
        return _json_or_redirect(request, False, "Choose at least one language.", 400)
    target.languages = languages
    target.save(update_fields=["languages"])
    return _json_or_redirect(request, True, f"Updated languages for {target.email}.", languages=target.language_labels)


@login_required
@require_POST
@manager_required
def team_member_remove(request, user_id):
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    target_user = get_object_or_404(User, id=user_id, organization=org)

    if target_user.role == User.Role.OWNER:
        return _json_or_redirect(request, False, "The workspace owner can't be removed.", 400)
    if target_user.id == request.user.id:
        return _json_or_redirect(request, False, "You can't remove yourself.", 400)
    if target_user.role != User.Role.AGENT and not is_owner(request.user):
        return _json_or_redirect(request, False, "Admins can only remove agents.", 403)

    # Dissociate user (role back to agent so they never keep an admin seat outside a workspace)
    target_email = target_user.email
    target_user.organization = None
    target_user.is_active = False
    target_user.role = User.Role.AGENT
    target_user.save(update_fields=["organization", "is_active", "role"])
    return _json_or_redirect(request, True, f"{target_email} removed from organization.")


# =========================================================================
# PUBLIC INVITE ACCEPTANCE FLOW
# =========================================================================

def _render_accept(request, invite, **extra):
    context = {
        "invite": invite,
        "language_choices": LANGUAGE_CHOICES,
        "selected_languages": extra.pop("selected_languages", invite.languages),
    }
    context.update(extra)
    return render(request, "core/accept_invite.html", context)


@require_http_methods(["GET", "POST"])
def accept_invite(request, token):
    invite = get_object_or_404(OrganizationInvite, token=token)

    if not invite.is_valid:
        return render(request, "core/accept_invite_expired.html", {"invite": invite})

    # Clear any stale session messages accumulated from other views
    storage = messages.get_messages(request)
    for _ in storage:
        pass

    # SECURITY: an invite link must never let someone set a NEW password on an EXISTING account
    # (the inviter can see and copy the link). Existing users accept by logging in as themselves.
    existing = User.objects.filter(email__iexact=invite.email).first()
    signed_in_as_invitee = request.user.is_authenticated and request.user.email.lower() == invite.email.lower()
    if existing and not signed_in_as_invitee:
        login_url = f"{reverse('account_login')}?next={request.path}"
        return _render_accept(request, invite, needs_login=True, login_url=login_url)
    if existing and existing.organization_id and existing.organization_id != invite.organization_id \
            and existing.is_active:
        return _render_accept(request, invite, blocked=True, error=(
            "This email already belongs to another SparkText workspace. Ask your new team to invite a "
            "different email address."))

    if request.method == "POST":
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        password = request.POST.get("password", "").strip()
        confirm_password = request.POST.get("confirm_password", "").strip()
        languages = clean_languages(request.POST.getlist("languages"))
        form = {"first_name": first_name, "last_name": last_name, "selected_languages": languages}

        if not first_name:
            return _render_accept(request, invite, error="Please enter your first name.", **form)
        if not languages:
            return _render_accept(request, invite, error="Choose at least one language you speak.", **form)
        if not existing:
            if not password or len(password) < 8:
                return _render_accept(request, invite, error="Password must be at least 8 characters.", **form)
            if password != confirm_password:
                return _render_accept(request, invite, error="Passwords do not match.", **form)

        joined_as = invite.role
        with transaction.atomic():
            # The admin seat may have been filled since the invite was sent: then join as agent.
            if invite.role == User.Role.ADMIN and User.objects.select_for_update().filter(
                    organization=invite.organization, role=User.Role.ADMIN, is_active=True).exists():
                joined_as = User.Role.AGENT

            if existing:
                user = existing
                user.first_name = first_name
                user.last_name = last_name
                user.organization = invite.organization
                user.role = joined_as
                user.languages = languages
                user.is_active = True
                user.terms_accepted_at = timezone.now()
                user.save()
            else:
                user = User.objects.create_user(
                    email=invite.email,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                    organization=invite.organization,
                    role=joined_as,
                    languages=languages,
                    terms_accepted_at=timezone.now(),
                )

            invite.status = OrganizationInvite.Status.ACCEPTED
            invite.save(update_fields=["status"])

        if not signed_in_as_invitee:
            # Several auth backends are configured (axes, Django, allauth): say which one logged them in
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        role_display = dict(User.Role.choices)[joined_as]
        note = "" if joined_as == invite.role else " (the admin role was taken in the meantime)"
        messages.success(request, f"Welcome to {invite.organization.name}! You joined as {role_display}{note}.")
        return redirect("messaging:inbox")

    return _render_accept(request, invite, existing_account=bool(existing))


# =========================================================================
# LEAD DISTRIBUTION & ROUTING SETTINGS
# =========================================================================

@login_required
@require_http_methods(["GET", "POST"])
def lead_routing_settings(request):
    org = request.user.organization
    if not org:
        messages.error(request, "No organization associated with this account.")
        return redirect("messaging:dashboard")

    is_admin = request.user.role in [User.Role.OWNER, User.Role.ADMIN]

    if request.method == "POST":
        if not is_admin:
            messages.error(request, "Only Owners and Admins can update Lead Routing settings.")
            return redirect("team_members")

        strategy = request.POST.get("lead_routing_strategy", "").strip()
        valid_strategies = [s[0] for s in Organization.LeadRoutingStrategy.choices]
        if strategy in valid_strategies:
            org.lead_routing_strategy = strategy

        try:
            max_leads = int(request.POST.get("max_leads_per_agent", "5"))
            org.max_leads_per_agent = max(0, min(max_leads, 100))
        except ValueError:
            pass

        org.route_only_available = True
        org.save(update_fields=["lead_routing_strategy", "max_leads_per_agent", "route_only_available"])

        if _is_ajax(request):
            return JsonResponse({
                "status": "success",
                "message": "Lead routing settings saved successfully.",
            })

        messages.success(request, "Lead routing settings saved successfully.")
        return redirect("team_members")

    return team_members(request)


@login_required
@require_POST
def toggle_agent_availability(request, user_id=None):
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    target_user = request.user
    if user_id:
        if request.user.role not in [User.Role.OWNER, User.Role.ADMIN]:
            return JsonResponse({"status": "error", "message": "Permission denied."}, status=403)
        target_user = get_object_or_404(User, id=user_id, organization=org)

    was_available = target_user.is_available_for_leads
    if "is_available" in request.POST:
        raw_val = request.POST.get("is_available")
        target_user.is_available_for_leads = str(raw_val).lower() in ("true", "1", "yes")
    else:
        target_user.is_available_for_leads = not target_user.is_available_for_leads
    fields = ["is_available_for_leads"]
    if target_user.is_available_for_leads and not was_available:
        # Smart routing measures idle time from here: time spent Away doesn't count.
        target_user.available_since = timezone.now()
        fields.append("available_since")
    target_user.save(update_fields=fields)

    new_state = target_user.is_available_for_leads
    label = "Available for Leads" if new_state else "Away / Paused"

    if _is_ajax(request):
        return JsonResponse({
            "status": "success",
            "user_id": target_user.id,
            "is_available": new_state,
            "label": label,
        })

    messages.success(request, f"Status updated: {target_user.first_name or target_user.email} is now {label}.")
    return redirect(request.META.get("HTTP_REFERER") or "lead_routing_settings")


# =========================================================================
# NOTIFICATION SOUNDS & CHIME SETTINGS
# =========================================================================

PRESET_SOUND_METADATA = [
    {
        "id": Organization.NotificationSound.SALES_FLOURISH,
        "name": "Sales Flourish (Ascending Major Chime)",
        "badge": "Recommended for Sales",
        "badge_color": "emerald",
        "description": "Bright 4-note ascending G-major arpeggio (G5 -> B5 -> D6 -> G6) with crystal bell harmonics and vibrant ring-out. High dopamine, ideal for sales reps.",
        "category": "High Energy",
    },
    {
        "id": Organization.NotificationSound.CASH_REGISTER,
        "name": "Cash Register (Cha-Ching)",
        "badge": "Classic Closer",
        "badge_color": "amber",
        "description": "Crisp mechanical roller click followed by a dual high-bell metallic ring. The timeless sound of revenue and closed deals.",
        "category": "Celebratory",
    },
    {
        "id": Organization.NotificationSound.CRYSTAL_BELL,
        "name": "Crystal Bell Ding",
        "badge": "Minimalist",
        "badge_color": "blue",
        "description": "Single pristine luxury glass bell ding (1318 Hz) with long overtone sustain. Clean, elegant, and non-intrusive.",
        "category": "Subtle & Elegant",
    },
    {
        "id": Organization.NotificationSound.BRIGHT_POP,
        "name": "Crisp Pop & Marimba",
        "badge": "Playful",
        "badge_color": "purple",
        "description": "Energetic wooden marimba pop with a bright high-G harmonic bounce. Playful, friendly, and cuts through any background noise.",
        "category": "Distinctive",
    },
    {
        "id": Organization.NotificationSound.CHIME_TRIO,
        "name": "Elevate (Harmonic Trio)",
        "badge": "Modern SaaS",
        "badge_color": "indigo",
        "description": "Upbeat 3-note ascending chord (E5 -> A5 -> C#6) with warm chorus detune. Modern Slack/Linear-style workflow chime.",
        "category": "Corporate",
    },
    {
        "id": Organization.NotificationSound.CLASSIC_RING,
        "name": "Classic Digital Ring",
        "badge": "High Urgency",
        "badge_color": "rose",
        "description": "Double digital pulse (A5 -> D6) with sharp attack. Designed for high urgency when instant lead response is critical.",
        "category": "Urgent",
    },
]


def _broadcast_sound_update(org):
    try:
        from messaging.ws_broadcast import broadcast_inbox_event
        broadcast_inbox_event(
            org.id,
            {
                "event": "notification_sound_update",
                "notification_sound": org.notification_sound,
                "notification_sound_display": org.get_notification_sound_display(),
                "custom_sound_url": org.custom_notification_sound.url if org.custom_notification_sound else None,
            },
        )
    except Exception:
        pass


@login_required
@require_http_methods(["GET", "POST"])
def notification_sound_settings(request):
    org = request.user.organization
    if not org:
        messages.error(request, "No organization associated with this account.")
        return redirect("messaging:dashboard")

    is_admin = request.user.role in [User.Role.OWNER, User.Role.ADMIN]

    if request.method == "POST":
        if not is_admin:
            if _is_ajax(request):
                return JsonResponse({"status": "error", "message": "Only agency Owners and Admins can update notification sounds."}, status=403)
            messages.error(request, "Only agency Owners and Admins can update notification sounds.")
            return redirect("notification_sound_settings")

        action = request.POST.get("action", "save")
        sound = request.POST.get("notification_sound", "").strip()

        # Handle removing custom sound file
        if action == "remove_custom" or request.POST.get("remove_custom_sound") == "true":
            if org.custom_notification_sound:
                org.custom_notification_sound.delete(save=False)
                org.custom_notification_sound = None
            if org.notification_sound == Organization.NotificationSound.CUSTOM:
                org.notification_sound = Organization.NotificationSound.SALES_FLOURISH
            org.save(update_fields=["custom_notification_sound", "notification_sound"])
            _broadcast_sound_update(org)
            if _is_ajax(request):
                return JsonResponse({"status": "success", "message": "Custom sound removed."})
            messages.success(request, "Custom sound removed. Defaulted to Sales Flourish.")
            return redirect("notification_sound_settings")

        # Handle uploading custom sound
        custom_file = request.FILES.get("custom_notification_sound")
        if custom_file:
            ext = custom_file.name.split(".")[-1].lower() if "." in custom_file.name else ""
            allowed_exts = ["mp3", "wav", "ogg", "m4a", "aac", "weba", "flac"]
            if ext not in allowed_exts:
                err_msg = f"Invalid audio format '.{ext}'. Supported formats: MP3, WAV, OGG, M4A, AAC."
                if _is_ajax(request):
                    return JsonResponse({"status": "error", "message": err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect("notification_sound_settings")

            if custom_file.size > 5 * 1024 * 1024:
                err_msg = "Audio file exceeds maximum size of 5MB."
                if _is_ajax(request):
                    return JsonResponse({"status": "error", "message": err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect("notification_sound_settings")

            if org.custom_notification_sound:
                org.custom_notification_sound.delete(save=False)

            org.custom_notification_sound = custom_file
            org.notification_sound = Organization.NotificationSound.CUSTOM
            org.save(update_fields=["custom_notification_sound", "notification_sound"])
            _broadcast_sound_update(org)

            if _is_ajax(request):
                return JsonResponse({
                    "status": "success",
                    "message": "Custom sound uploaded and set as active.",
                    "custom_sound_url": org.custom_notification_sound.url,
                    "notification_sound": org.notification_sound,
                })
            messages.success(request, "Custom audio file uploaded and activated successfully.")
            return redirect("notification_sound_settings")

        # Handle preset sound selection
        valid_choices = [c[0] for c in Organization.NotificationSound.choices]
        if sound in valid_choices:
            if sound == Organization.NotificationSound.CUSTOM and not org.custom_notification_sound:
                org.notification_sound = Organization.NotificationSound.SALES_FLOURISH
            else:
                org.notification_sound = sound
            org.save(update_fields=["notification_sound"])
            _broadcast_sound_update(org)

        if _is_ajax(request):
            return JsonResponse({
                "status": "success",
                "message": "Notification sound updated successfully.",
                "notification_sound": org.notification_sound,
            })

        messages.success(request, "Notification sound updated successfully.")
        return redirect("notification_sound_settings")

    context = {
        "org": org,
        "is_admin": is_admin,
        "current_sound": org.notification_sound,
        "custom_sound_url": org.custom_notification_sound.url if org.custom_notification_sound else None,
        "preset_sounds": PRESET_SOUND_METADATA,
        "current_tab": "sounds",
    }
    return render(request, "core/notification_sounds.html", context)


# =========================================================================
# SLACK (owners/admins): where alerts go, and which ones
# =========================================================================

@login_required
@require_http_methods(["GET", "POST"])
def slack_settings(request):
    from . import slack

    org = request.user.organization
    if not org:
        messages.error(request, "No organization associated with this account.")
        return redirect("messaging:dashboard")
    is_admin = is_manager(request.user)        # template flag: owner or admin can edit

    if request.method == "POST":
        if not is_admin:
            messages.error(request, "Only the workspace owner or admin can change the Slack settings.")
            return redirect("slack_settings")
        action = request.POST.get("action", "save")
        if action == "disconnect":
            org.slack_webhook_url, org.slack_last_error, org.slack_last_ok_at = "", "", None
            org.save(update_fields=["slack_webhook_url", "slack_last_error", "slack_last_ok_at"])
            messages.success(request, "Slack is disconnected. No more alerts will be posted.")
            return redirect("slack_settings")
        if action == "test":
            ok, error = slack.send_test(org)
            if ok:
                messages.success(request, "Test message sent. Check your Slack channel.")
            else:
                messages.error(request, f"The test message didn't go through. {error}")
            return redirect("slack_settings")
        url = request.POST.get("slack_webhook_url", "").strip()
        if url:                                            # empty = keep the saved one (it's never shown in full)
            if not slack.valid_webhook(url):
                messages.error(request, "That isn't a Slack webhook URL. It should start with "
                                        "https://hooks.slack.com/services/")
                return redirect("slack_settings")
            org.slack_webhook_url, org.slack_last_error, org.slack_last_ok_at = url, "", None
        org.slack_events = [k for k in request.POST.getlist("slack_events") if k in slack.EVENT_KEYS]
        org.save(update_fields=["slack_webhook_url", "slack_events", "slack_last_error", "slack_last_ok_at"])
        messages.success(request, "Slack settings saved." + (" Send a test message to check it." if url else ""))
        return redirect("slack_settings")

    chosen = slack.chosen_events(org)
    return render(request, "core/slack_settings.html", {
        "org": org,
        "is_admin": is_admin,
        "current_tab": "slack",
        "connected": bool(org.slack_webhook_url),
        "masked_url": slack.masked(org.slack_webhook_url),
        "events": [{"key": k, "label": label, "on": k in chosen} for k, label, _ in slack.EVENTS],
    })

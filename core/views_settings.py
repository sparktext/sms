from datetime import time as dt_time
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .audit import team_event
from .languages import LANGUAGE_CHOICES, clean_languages
from .models import AccountEvent, Organization, OrganizationInvite, User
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
@manager_required
def settings_redirect(request):
    """Redirect top-level /settings/ to company profile."""
    return redirect("company_profile")


# =========================================================================
# COMPANY PROFILE
# =========================================================================

@login_required
@require_http_methods(["GET", "POST"])
@manager_required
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
    if status == 403:
        team_event(request, AccountEvent.EventType.TEAM_ACCESS_DENIED, path=request.path, reason=message)
    if _is_ajax(request):
        payload = {"status": "success" if ok else "error", "message": message}
        payload.update(extra)
        return JsonResponse(payload, status=status)
    (messages.success if ok else messages.error)(request, message)
    return redirect("team_members")


@login_required
@manager_required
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

    context = {
        "org": org,
        "is_admin": is_admin,
        "is_owner": is_owner(request.user),
        "members": members,
        "pending_invites": pending_invites,
        "can_invite_admin": is_owner(request.user),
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
        replaced = OrganizationInvite.objects.filter(
            organization=org, email=email, status=OrganizationInvite.Status.PENDING,
        ).update(status=OrganizationInvite.Status.REVOKED)

        invite = OrganizationInvite.objects.create(
            organization=org, email=email, role=role, languages=languages, invited_by=request.user,
        )

    invite_url = request.build_absolute_uri(reverse("accept_invite", kwargs={"token": invite.token}))
    from accounts.email_service import send_team_invite_email
    send_team_invite_email(invite, invite_url)
    team_event(request, AccountEvent.EventType.TEAM_INVITE_SENT, invite_id=invite.id, email=email, role=role,
               replaced_pending_invites=replaced)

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
    team_event(request, AccountEvent.EventType.TEAM_INVITE_REVOKED, invite_id=invite.id, email=invite.email,
               role=invite.role)
    return _json_or_redirect(request, True, f"Invitation for {invite.email} revoked.")


@login_required
@require_POST
@owner_required
def team_member_update_role(request, user_id):
    """Owner only: make an agent an admin, or take the admin role away (they become an agent).
    A workspace can have any number of admins."""
    org = request.user.organization
    if not org:
        return JsonResponse({"status": "error", "message": "No organization."}, status=400)

    new_role = request.POST.get("role", "").strip().lower()
    if new_role not in (User.Role.ADMIN, User.Role.AGENT):
        return _json_or_redirect(request, False, "Choose Admin or Agent.", 400)

    target = get_object_or_404(User, id=user_id, organization=org, is_active=True)
    if target.role == User.Role.OWNER:
        return _json_or_redirect(request, False, "The owner's role can't be changed.", 400)
    if target.role == new_role:
        return _json_or_redirect(request, True, f"{target.email} is already {target.get_role_display()}.",
                                 role=target.role, role_display=target.get_role_display())

    old_role = target.role
    target.role = new_role
    target.save(update_fields=["role"])
    team_event(request, AccountEvent.EventType.TEAM_ROLE_CHANGED, subject=target, old_role=old_role,
               new_role=new_role)

    msg = f"{target.email} is now an admin." if new_role == User.Role.ADMIN else f"{target.email} is now an agent."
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
    old_languages = list(target.languages or [])
    target.languages = languages
    target.save(update_fields=["languages"])
    team_event(request, AccountEvent.EventType.TEAM_LANGUAGES_CHANGED, subject=target,
               old_languages=old_languages, new_languages=languages)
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

    # Dissociate user (role back to agent so they never keep admin rights outside a workspace)
    target_email, old_role = target_user.email, target_user.role
    target_user.organization = None
    target_user.is_active = False
    target_user.role = User.Role.AGENT
    target_user.save(update_fields=["organization", "is_active", "role"])
    team_event(request, AccountEvent.EventType.TEAM_MEMBER_REMOVED, subject=target_user, org=org,
               email=target_email, old_role=old_role)
    return _json_or_redirect(request, True, f"{target_email} removed from organization.")


# =========================================================================
# PUBLIC INVITE ACCEPTANCE FLOW
# =========================================================================

def _render_accept(request, invite, **extra):
    context = {
        "invite": invite,
        "language_choices": LANGUAGE_CHOICES,
        "selected_languages": extra.pop("selected_languages", invite.languages),
        "slack_connected": bool(invite.organization.slack_webhook_url),
    }
    context.update(extra)
    return render(request, "core/accept_invite.html", context)


def _mark_invitee_ready(user, full_name: str = "") -> None:
    """The invite link was emailed to this address, so opening it proves they own it: mark the email
    verified (else allauth's mandatory verification stops them at the next login) and skip the new-workspace
    onboarding (they joined an existing workspace)."""
    from allauth.account.models import EmailAddress

    from core.models import UserProfile

    now = timezone.now()
    address = EmailAddress.objects.filter(user=user, email__iexact=user.email).first()
    if address is None:
        EmailAddress.objects.create(user=user, email=user.email, verified=True,
                                    primary=not EmailAddress.objects.filter(user=user, primary=True).exists())
    elif not address.verified:
        address.verified = True
        address.save(update_fields=["verified"])
    if not user.email_verified_at:
        user.email_verified_at = now
        user.save(update_fields=["email_verified_at"])
    profile, _ = UserProfile.objects.get_or_create(user=user)
    if not profile.onboarding_completed_at:
        profile.onboarding_completed_at = now
        profile.full_name = profile.full_name or full_name
        profile.save(update_fields=["onboarding_completed_at", "full_name"])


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
    # Someone removed from a team (account switched off) can't sign in, so "sign in to accept" was a dead end.
    # They rejoin right here: with their own password, or, if the account never had one (Google), a new one.
    rejoining = bool(existing and not existing.is_active and existing.status == "active")   # not suspended
    rejoin_with_password = rejoining and existing.has_usable_password()
    if existing and not signed_in_as_invitee and not rejoining:
        login_url = f"{reverse('account_login')}?next={request.path}"
        return _render_accept(request, invite, needs_login=True, login_url=login_url)
    if existing and existing.organization_id and existing.organization_id != invite.organization_id \
            and existing.is_active:
        return _render_accept(request, invite, blocked=True, error=(
            "This email already belongs to another SparkText workspace. Ask your new team to invite a "
            "different email address."))

    if request.method == "POST" and request.POST.get("action") == "forgot" and rejoin_with_password:
        # One email a minute per invite; the link goes to the account's own address, never shown here
        if cache.add(f"invite-rejoin-mail:{invite.id}", 1, 60):
            from django.contrib.auth.tokens import default_token_generator
            from django.utils.encoding import force_bytes
            from django.utils.http import urlsafe_base64_encode

            from accounts.email_service import send_rejoin_password_email
            reset_url = request.build_absolute_uri(reverse("accept_invite_reset", kwargs={
                "token": invite.token, "uidb64": urlsafe_base64_encode(force_bytes(existing.pk)),
                "key": default_token_generator.make_token(existing)}))
            send_rejoin_password_email(existing, invite.organization.name, reset_url)
        return _render_accept(request, invite, rejoin_with_password=True, notice=(
            f"We emailed a link to {invite.email}. Open it to choose a new password, then come back here."))

    if request.method == "POST":
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        password = request.POST.get("password", "").strip()
        confirm_password = request.POST.get("confirm_password", "").strip()
        languages = clean_languages(request.POST.getlist("languages"))
        from . import slack
        slack_member_id, slack_error = slack.clean_member_id(request.POST.get("slack_member_id", ""))
        form = {"first_name": first_name, "last_name": last_name, "selected_languages": languages,
                "slack_member_id": request.POST.get("slack_member_id", "").strip(),
                "existing_account": bool(existing) and not rejoining, "rejoin_with_password": rejoin_with_password}

        if not first_name:
            return _render_accept(request, invite, error="Please enter your first name.", **form)
        if not languages:
            return _render_accept(request, invite, error="Choose at least one language you speak.", **form)
        if slack_error:
            return _render_accept(request, invite, error=slack_error, **form)
        if rejoin_with_password:
            tries_key = f"invite-rejoin-tries:{invite.id}"
            if cache.get(tries_key, 0) >= 5:
                return _render_accept(request, invite, error="Too many wrong passwords. Try again in 15 minutes.",
                                      **form)
            if not existing.check_password(request.POST.get("current_password", "")):
                cache.set(tries_key, cache.get(tries_key, 0) + 1, 15 * 60)
                return _render_accept(request, invite, error=(
                    "That's not the password of your SparkText account. Forgot it? Use \"Email me a link\" "
                    "below the password box."), **form)
            cache.delete(tries_key)
        elif not existing or rejoining:
            if not password or len(password) < 8:
                return _render_accept(request, invite, error="Password must be at least 8 characters.", **form)
            if password != confirm_password:
                return _render_accept(request, invite, error="Passwords do not match.", **form)

        joined_as = invite.role
        with transaction.atomic():
            if existing:
                user = existing
                user.first_name = first_name
                user.last_name = last_name
                user.organization = invite.organization
                user.role = joined_as
                user.languages = languages
                if slack_member_id:
                    user.slack_member_id = slack_member_id
                user.is_active = True
                user.terms_accepted_at = timezone.now()
                if rejoining and not rejoin_with_password:
                    user.set_password(password)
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
                    slack_member_id=slack_member_id,
                    terms_accepted_at=timezone.now(),
                )

            invite.status = OrganizationInvite.Status.ACCEPTED
            invite.save(update_fields=["status"])
            _mark_invitee_ready(user, f"{first_name} {last_name}".strip())

        team_event(request, AccountEvent.EventType.TEAM_INVITE_ACCEPTED, subject=user, org=invite.organization,
                   invite_id=invite.id, role=joined_as, languages=languages, existing_account=bool(existing),
                   invited_by=getattr(invite.invited_by, "email", ""))

        if not signed_in_as_invitee:
            # Several auth backends are configured (axes, Django, allauth): say which one logged them in
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        role_display = dict(User.Role.choices)[joined_as]
        messages.success(request, f"Welcome to {invite.organization.name}! You joined as {role_display}.")
        return redirect("messaging:inbox")

    notice = "Your new password is saved. Enter it below to rejoin." if request.GET.get("password_reset") else ""
    return _render_accept(request, invite, existing_account=bool(existing) and not rejoining,
                          rejoin_with_password=rejoin_with_password, notice=notice)


@require_http_methods(["GET", "POST"])
def accept_invite_reset(request, token, uidb64, key):
    """The emailed "forgot password" link for someone rejoining a team: choose a new password. Works only for the
    invited address, only while the invite is valid, and only once (the token dies when the password changes)."""
    from django.contrib.auth.password_validation import validate_password
    from django.contrib.auth.tokens import default_token_generator
    from django.core.exceptions import ValidationError
    from django.utils.http import urlsafe_base64_decode

    invite = get_object_or_404(OrganizationInvite, token=token)
    try:
        user = User.objects.get(pk=urlsafe_base64_decode(uidb64).decode())
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        user = None
    usable = (invite.is_valid and user is not None and user.email.lower() == invite.email.lower()
              and not user.is_active and user.status == "active" and default_token_generator.check_token(user, key))
    if not usable:
        return render(request, "core/accept_invite_reset.html", {"invite": invite, "expired": True})

    error = ""
    if request.method == "POST":
        password = request.POST.get("password", "")
        if password != request.POST.get("confirm_password", ""):
            error = "Passwords do not match."
        else:
            try:
                validate_password(password, user)
            except ValidationError as exc:
                error = " ".join(exc.messages)
        if not error:
            user.set_password(password)
            user.password_set_at = timezone.now()
            user.save(update_fields=["password", "password_set_at"])
            cache.delete(f"invite-rejoin-tries:{invite.id}")
            return redirect(f"{reverse('accept_invite', kwargs={'token': invite.token})}?password_reset=1")
    return render(request, "core/accept_invite_reset.html", {"invite": invite, "error": error})


# =========================================================================
# LEAD DISTRIBUTION & ROUTING SETTINGS
# =========================================================================

@login_required
@require_http_methods(["GET", "POST"])
@manager_required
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

        before = {"strategy": org.lead_routing_strategy, "max_leads_per_agent": org.max_leads_per_agent}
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
        after = {"strategy": org.lead_routing_strategy, "max_leads_per_agent": org.max_leads_per_agent}
        if after != before:
            team_event(request, AccountEvent.EventType.TEAM_ROUTING_CHANGED, before=before, after=after)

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
            team_event(request, AccountEvent.EventType.TEAM_ACCESS_DENIED, path=request.path,
                       reason="change another member's availability")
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
    if new_state != was_available:
        from messaging.ws_broadcast import broadcast_dashboard_refresh
        broadcast_dashboard_refresh(org.id)                      # "Team availability" on open dashboards
        team_event(request, AccountEvent.EventType.TEAM_AVAILABILITY_CHANGED, subject=target_user,
                   available=new_state, set_by_self=target_user.id == request.user.id)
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
@manager_required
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
@manager_required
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
        if action == "save_people":
            return _save_slack_member_ids(request, org)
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
    people = list(User.objects.filter(organization=org, is_active=True).order_by("first_name", "email"))
    for p in people:
        p.can_edit_slack_id = _can_edit_member(request.user, p)
    return render(request, "core/slack_settings.html", {
        "org": org,
        "is_admin": is_admin,
        "current_tab": "slack",
        "connected": bool(org.slack_webhook_url),
        "masked_url": slack.masked(org.slack_webhook_url),
        "events": [{"key": k, "label": label, "on": k in chosen} for k, label, _ in slack.EVENTS],
        "people": people,
        "tagged": sum(1 for p in people if p.slack_member_id),
    })


def _can_edit_member(editor, target) -> bool:
    """Owner: anyone. Admin: agents and themselves (as for languages)."""
    return is_owner(editor) or target.role == User.Role.AGENT or target.id == editor.id


def _save_slack_member_ids(request, org):
    """Settings → Slack → Tag your team: everyone's Slack member ID (optional) in one go."""
    from . import slack
    saved, problems = 0, []
    for member in User.objects.filter(organization=org, is_active=True):
        key = f"slack_member_id_{member.id}"
        if key not in request.POST or not _can_edit_member(request.user, member):
            continue
        member_id, error = slack.clean_member_id(request.POST.get(key, ""))
        if error:
            problems.append(member.get_full_name() or member.email)
            continue
        if member_id != member.slack_member_id:
            member.slack_member_id = member_id
            member.save(update_fields=["slack_member_id"])
            saved += 1
    if problems:
        messages.error(request, f"Not saved for {', '.join(problems)}: a Slack member ID looks like U024BE7LH. In "
                                "Slack, open their profile, click ⋮ (More) and choose Copy member ID.")
    if saved or not problems:
        messages.success(request, "Saved. Slack alerts will @mention the people with a member ID."
                         if saved else "Nothing changed.")
    return redirect("slack_settings")

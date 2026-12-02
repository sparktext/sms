"""Who may do what in a workspace.

    Owner  - everything (the person who created the workspace).
    Admin  - any number per workspace. Campaigns, automations, templates, AI assistant, contacts
             management, workspace settings, and the agents (invite / remove / languages / availability),
             but never the owner or another admin's role. Admins also take leads, like agents.
    Agent  - works their leads: inbox, contacts, calendar, calls. Settings are read-only, no campaigns.

Owner-only: inviting an admin, giving the admin role to an agent, removing the admin role.
Views are protected server-side with the decorators below; templates only hide what you can't use.
Every refusal is recorded in the audit trail (core.audit).
"""
from functools import wraps

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect

OWNER, ADMIN, AGENT = "owner", "admin", "agent"
MANAGERS = (OWNER, ADMIN)


def is_owner(user) -> bool:
    return getattr(user, "role", None) == OWNER


def is_manager(user) -> bool:
    """Owner or Admin."""
    return getattr(user, "role", None) in MANAGERS


def _wants_json(request) -> bool:
    return (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("accept", "")
        or "/api/" in request.path
    )


def deny(request, message: str):
    """403 for AJAX/API callers, otherwise a friendly redirect to the dashboard."""
    from .audit import team_event
    team_event(request, "team_access_denied", path=request.path, method=request.method,
               role=getattr(request.user, "role", ""))
    if _wants_json(request):
        return JsonResponse({"status": "error", "message": message}, status=403)
    messages.error(request, message)
    return redirect("messaging:dashboard")


def role_required(*roles, message: str | None = None):
    """Allow only users whose role is in `roles`. Use after @login_required."""
    text = message or "You don't have permission to do that. Ask your workspace owner or admin."

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if getattr(request.user, "role", None) not in roles:
                return deny(request, text)
            return view(request, *args, **kwargs)
        return wrapped
    return decorator


manager_required = role_required(*MANAGERS, message="Only the workspace owner or admin can do that.")
owner_required = role_required(OWNER, message="Only the workspace owner can do that.")

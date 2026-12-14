import json
import re

from django.db.models import Q, Sum


def test_mode(request):
    from core.testmode import time_limits_off
    return {"time_limits_off": time_limits_off()}


def unread_inbox_count(request):
    """
    Supplies total unread conversations count for the current user's organization
    to all templates (used for the nav sidebar badge) and initial active needs_human
    notifications targeted to this user (assigned to user or unassigned).
    """
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {"nav_unread_count": 0, "initial_notifications_json": "[]"}

    org = getattr(request.user, "organization", None)
    if not org:
        return {"nav_unread_count": 0, "initial_notifications_json": "[]"}

    from .models import Conversation

    total = (
        Conversation.objects.filter(
            organization=org,
            status__in=[Conversation.Status.OPEN, Conversation.Status.NEEDS_HUMAN],
        ).aggregate(total=Sum("unread_count"))["total"]
        or 0
    )

    # Detect if user is currently viewing a specific conversation in the inbox
    active_path_match = re.search(r"^/inbox/(\d+)/?", getattr(request, "path", "") or "")
    active_path_conv_id = int(active_path_match.group(1)) if active_path_match else None

    # Active needs_human conversations relevant to this user (unassigned or assigned to this user)
    needs_human_convs = list(
        Conversation.objects.filter(
            organization=org,
            status=Conversation.Status.NEEDS_HUMAN,
        )
        .filter(Q(assigned_to__isnull=True) | Q(assigned_to=request.user))
        .select_related("contact", "assigned_to")
        .order_by("-last_message_at")[:10]
    )

    server_notifs = []
    for c in needs_human_convs:
        contact = c.contact
        c_name = (contact.first_name + (" " + contact.last_name if contact.last_name else "")).strip() if (contact.first_name or contact.last_name) else contact.phone
        reason = (c.handoff_reason or "").strip() or "Customer requires human agent assistance"
        if len(reason) > 120:
            reason = reason[:117] + "..."
        is_currently_viewing = bool(active_path_conv_id and c.id == active_path_conv_id)
        server_notifs.append({
            "id": f"srv-needs-human-{c.id}",
            "type": "needs_human",
            "title": "Needs Agent Attention",
            "body": f"{c_name}: {reason}",
            "conversation_id": c.id,
            "url": f"/inbox/{c.id}/",
            "assigned_to_id": c.assigned_to_id,
            "assigned_to_name": (c.assigned_to.get_full_name() or c.assigned_to.email) if c.assigned_to else None,
            "is_assigned_to_me": c.assigned_to_id == request.user.id,
            "timestamp": int(c.last_message_at.timestamp() * 1000) if c.last_message_at else 0,
            "read": is_currently_viewing,
        })

    server_notifs.extend(_recent_call_reminders(request.user))
    try:
        from .reply_watch import waiting_items_for
        server_notifs.extend(dict(item, type="call_reminder") for item in waiting_items_for(request.user))
    except Exception:
        pass
    try:
        from contacts.reminders import bell_items_for
        server_notifs.extend(dict(item, type="call_reminder") for item in bell_items_for(request.user))
    except Exception:
        pass

    return {
        "nav_unread_count": total,
        "initial_notifications_json": json.dumps(server_notifs),
    }


def _recent_call_reminders(user):
    """Call reminders that went out recently (e.g. while this person was offline) so the bell still shows them."""
    try:
        from datetime import timedelta

        from django.utils import timezone

        from scheduling.calls import call_notification
        from scheduling.models import CalendarEvent

        now = timezone.now()
        since = now - timedelta(hours=12)
        events = (
            CalendarEvent.objects.filter(user=user, status=CalendarEvent.Status.SCHEDULED,
                                         start_at__gte=since, start_at__lte=now + timedelta(hours=2))
            .filter(Q(reminder_sent_at__gte=since) | Q(start_alert_sent_at__gte=since))
            .exclude(urgent=True)                      # hot leads ring instead of sending reminders
            .select_related("user", "contact", "organization")
            .order_by("-start_at")[:10]
        )
        items = []
        from core.models import User
        if getattr(user, "role", None) in (User.Role.OWNER, User.Role.ADMIN):
            # hot leads nobody called within 10 minutes ("🔥 Hot lead still waiting")
            for event in (CalendarEvent.objects.filter(organization_id=user.organization_id, urgent=True,
                                                       escalated_at__gte=since)
                          .select_related("user", "contact", "organization").order_by("-escalated_at")[:5]):
                item = call_notification(event, "escalated", now, recipient=user)
                item["timestamp"] = int(event.escalated_at.timestamp() * 1000)
                item["is_assigned_to_me"] = True
                item["read"] = event.answered_at is not None
                items.append(item)
        for event in events:
            stage = "now" if event.start_alert_sent_at else "soon"
            item = call_notification(event, stage, now)
            sent_at = event.start_alert_sent_at or event.reminder_sent_at
            item["timestamp"] = int(sent_at.timestamp() * 1000)
            item["is_assigned_to_me"] = True
            item["read"] = False
            items.append(item)
        return items
    except Exception:
        return []


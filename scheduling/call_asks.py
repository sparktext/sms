"""
A lead asked for a call we couldn't make: on a weekend, after hours, on a closed day, or "right now" when nobody can
call. Gemma suggests the next time we can, and a "yes" books it (the usual "Call booked" alert covers that).

If no call is booked within 30 minutes, nobody would know they wanted one, so Slack is told ("call_ask_unbooked"),
with the chat's agent tagged, and the agent can follow up when the office opens. Asking again restarts the 30 minutes.
"""
import logging
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

WAIT = timedelta(minutes=30)
# Gemma suggested another time because of when they asked (a full time slot or a past date isn't this)
KINDS = ("hours", "now")


def remember(conversation, plan, now=None) -> None:
    """Gemma just suggested another time for a call we couldn't make: start the 30 minutes."""
    if plan.get("kind") not in KINDS or not plan.get("note"):
        return
    # The chat note says it for the team: "The lead asked for 2 PM Sun, Dec 20 their time (“…”), which is outside
    # your team's call hours (…). Gemma suggested 2 PM on Mon, Dec 21 (their time) instead."
    conversation.call_ask_at = now or timezone.now()
    conversation.call_ask_note = plan["note"].lstrip("📅🔥 ")[:500]
    conversation.save(update_fields=["call_ask_at", "call_ask_note"])


def _booked_since(conversation, since) -> bool:
    from scheduling.models import CalendarEvent
    return CalendarEvent.objects.filter(conversation=conversation, kind=CalendarEvent.Kind.CALL,
                                        status=CalendarEvent.Status.SCHEDULED, updated_at__gte=since).exists()


def send_due_call_ask_alerts(now=None) -> int:
    """Slack for each lead who asked for a call we couldn't make 30+ minutes ago and has no call booked since.
    Returns how many were sent."""
    from contacts.models import Contact
    from core import slack
    from messaging.models import Conversation
    now = now or timezone.now()
    sent = 0
    due = (Conversation.objects.filter(call_ask_at__isnull=False, call_ask_at__lte=now - WAIT)
           .select_related("organization", "contact", "assigned_to"))
    for conv in due:
        try:
            still_wanted = (not _booked_since(conv, conv.call_ask_at)
                            and conv.status != Conversation.Status.CLOSED
                            and conv.contact.sms_status != Contact.SMSStatus.OPTED_OUT)
            if still_wanted:
                agent = conv.assigned_to
                slack.notify(conv.organization, "call_ask_unbooked",
                             f"📞 {slack.lead_name(conv.contact)} wanted a call, and none is booked yet",
                             [conv.call_ask_note, conv.contact.phone,
                              f"Assigned to {slack.person(agent, agent.first_name or agent.email)}" if agent
                              else "Not assigned yet"],
                             f"/inbox/{conv.id}/", "Open the chat")
                sent += 1
        except Exception as exc:
            logger.warning("Call-ask alert for conversation %s failed: %s", conv.id, exc)
        Conversation.objects.filter(pk=conv.pk, call_ask_at=conv.call_ask_at).update(call_ask_at=None, call_ask_note="")
    return sent

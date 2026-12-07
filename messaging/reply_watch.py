"""
A lead replied in a chat an agent took over (the agent replied, so Gemma is paused there):

- Outside working hours (Settings: call days and hours, closed days): Gemma answers that reply, and the chat stays
  the agent's. If they want to talk, Gemma says the agent will follow up when the office opens.
- During working hours: the agent has 5 minutes. Then they're reminded (website bell + Slack) at 5, 7 and 9 minutes,
  even if they've opened the chat. If nobody has replied by 11 minutes, the owner and admins are alerted too.
- Everything stops as soon as someone replies to the lead (or the chat is closed, or the AI is resumed).
"""
import logging
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

FIRST_REMINDER = timedelta(minutes=5)
REMINDER_GAP = timedelta(minutes=2)
REMINDERS = 3                                     # at 5, 7 and 9 minutes; then owner/admins at 11


def taken_over(conversation) -> bool:
    """An agent took this chat over: its AI is off and a person has replied in it."""
    from .models import Conversation, Message
    return (conversation.ai_mode == Conversation.AIMode.OFF
            and Message.objects.filter(conversation=conversation, direction=Message.Direction.OUTBOUND,
                                       sender_type=Message.SenderType.HUMAN).exists())


def takeover_agent(conversation):
    """Who took it over: the person who last replied to the lead (else the chat's assigned agent)."""
    from .models import Message
    last = (Message.objects.filter(conversation=conversation, direction=Message.Direction.OUTBOUND,
                                   sender_type=Message.SenderType.HUMAN, sent_by__isnull=False)
            .select_related("sent_by").order_by("-created_at").first())
    user = last.sent_by if last else conversation.assigned_to
    return user if user is not None and user.is_active and user.organization_id == conversation.organization_id else None


def in_working_hours(org, moment=None) -> bool:
    """The team's working hours (Settings: call days and hours, closed days), in the workspace time zone.
    Always the REAL hours: local test mode (TEST_NUMBERS / TEST_IGNORE_TIME_LIMITS) lifts the limits on texting and
    calls, but must not make 6 AM count as "the agent is at work" (Gemma would then stay quiet after hours)."""
    from zoneinfo import ZoneInfo

    from core.timezones import org_timezone
    from scheduling import holidays
    from scheduling.calls import call_days, call_hours
    if org is None:
        return True
    local = (moment or timezone.now()).astimezone(ZoneInfo(org_timezone(org)))
    start, end = call_hours(org)
    return (start <= local.time() < end and local.weekday() in call_days(org)
            and not holidays.is_closed(org, local.date()))


def opened_at(org, moment=None):
    """When today's working hours started (in the workspace time zone), as an aware datetime."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from core.timezones import org_timezone
    from scheduling.calls import call_hours
    zone = ZoneInfo(org_timezone(org))
    local = (moment or timezone.now()).astimezone(zone)
    return datetime.combine(local.date(), call_hours(org)[0], tzinfo=zone)


def gemma_covers(conversation, moment=None) -> bool:
    """A reply in a taken-over chat outside working hours: Gemma answers it (if the AI Assistant is on at all)."""
    from .models import AIAssistantConfig
    config = getattr(conversation.organization, "ai_config", None)
    if config is None or config.mode == AIAssistantConfig.Mode.OFF:
        return False
    return taken_over(conversation) and not in_working_hours(conversation.organization, moment)


def on_lead_reply(conversation, message) -> None:
    """A lead texted in. In a taken-over chat during working hours, start the agent's 5-minute clock."""
    if not taken_over(conversation) or not in_working_hours(conversation.organization, message.created_at):
        return
    if conversation.awaiting_reply_since is None:           # the first unanswered text starts the clock
        type(conversation).objects.filter(pk=conversation.pk, awaiting_reply_since__isnull=True).update(
            awaiting_reply_since=message.created_at, reply_reminders_sent=0, reply_last_reminder_at=None,
            reply_escalated_at=None)


def on_agent_reply(conversation) -> None:
    """Someone replied to the lead: no more reminders."""
    if conversation is not None and conversation.awaiting_reply_since is not None:
        _clear(conversation)


def _clear(conversation) -> None:
    type(conversation).objects.filter(pk=conversation.pk).update(
        awaiting_reply_since=None, reply_reminders_sent=0, reply_last_reminder_at=None, reply_escalated_at=None)
    conversation.awaiting_reply_since = None


def _minutes(since, now) -> int:
    return max(1, int((now - since).total_seconds() // 60))


def _lead_name(contact) -> str:
    return " ".join(p for p in (contact.first_name, contact.last_name) if p) or contact.phone


def reminder_item(conversation, stage: str, now=None) -> dict:
    """The bell / pop-up item (shown through the same path as call reminders)."""
    now = now or timezone.now()
    waited = _minutes(conversation.awaiting_reply_since, now)
    name = _lead_name(conversation.contact)
    last = conversation.messages.filter(direction="inbound").order_by("-created_at").values_list("body", flat=True).first()
    escalated = stage == "reply_escalated"
    agent = takeover_agent(conversation)
    title = (f"🚨 {name} has waited {waited} min with no reply" + (f" ({agent.first_name or agent.email})" if agent else "")
             if escalated else f"💬 {name} is waiting for your reply")
    return {
        "id": f"reply-{conversation.id}-{int(conversation.awaiting_reply_since.timestamp())}-{stage}-"
              f"{conversation.reply_reminders_sent}",
        "stage": stage, "title": title, "body": (last or "")[:140], "when_text": f"Waiting {waited} min",
        "conversation_id": conversation.id, "url": f"/inbox/{conversation.id}/",
        "timestamp": int(now.timestamp() * 1000),
    }


def _notify(conversation, users, stage: str, now) -> None:
    from core import slack
    from messaging.ws_broadcast import broadcast_user_event
    item = reminder_item(conversation, stage, now)
    for user in users:
        try:
            broadcast_user_event(user.id, {"event": "call_reminder", "reminder": dict(item, assigned_to_id=user.id)})
        except Exception as exc:
            logger.warning("Reply reminder for user %s not pushed: %s", user.id, exc)
    waited = _minutes(conversation.awaiting_reply_since, now)
    name = slack.lead_name(conversation.contact)
    agent = takeover_agent(conversation)
    who = (agent.get_full_name() or agent.email) if agent else "the team"
    if stage == "reply_escalated":
        slack.notify(conversation.organization, "reply_unanswered",
                     f"🚨 {name} has waited {waited} min and nobody has replied ({who} took the chat over)",
                     [item["body"]] if item["body"] else [], f"/inbox/{conversation.id}/", "Open the chat")
    else:
        slack.notify(conversation.organization, "reply_waiting",
                     f"💬 {who}: {name} is waiting for your reply ({waited} min)",
                     [item["body"]] if item["body"] else [], f"/inbox/{conversation.id}/", "Open the chat")


def send_due_reply_reminders(now=None) -> int:
    """Called by the worker every few seconds: send the reminders that are due. Returns how many went out."""
    from scheduling.calls import _bosses

    from .models import Conversation
    now = now or timezone.now()
    sent = 0
    waiting = (Conversation.objects.filter(awaiting_reply_since__isnull=False)
               .select_related("contact", "organization", "assigned_to"))
    for conv in waiting:
        try:
            if conv.status == Conversation.Status.CLOSED or not taken_over(conv):
                _clear(conv)                         # closed, or the AI took the chat back
                continue
            if not in_working_hours(conv.organization, now):
                continue                             # held until the office opens
            opened = opened_at(conv.organization, now)
            if conv.awaiting_reply_since < opened <= now:
                # Waiting since before the office opened (e.g. texted at 4:58 PM): the agent gets the usual 5, 7, 9,
                # 11 minutes counted from opening, not an instant pile of reminders and an escalation at 9:06 AM
                Conversation.objects.filter(pk=conv.pk).update(
                    awaiting_reply_since=opened, reply_reminders_sent=0, reply_last_reminder_at=None,
                    reply_escalated_at=None)
                conv.awaiting_reply_since, conv.reply_reminders_sent = opened, 0
                conv.reply_last_reminder_at = conv.reply_escalated_at = None
            n = conv.reply_reminders_sent
            last = conv.reply_last_reminder_at
            if n < REMINDERS:
                due = conv.awaiting_reply_since + FIRST_REMINDER if n == 0 else last + REMINDER_GAP
                if now < due:
                    continue
                agent = takeover_agent(conv)
                users = [agent] if agent else _bosses(conv.organization)
                Conversation.objects.filter(pk=conv.pk).update(reply_reminders_sent=n + 1, reply_last_reminder_at=now)
                conv.reply_reminders_sent = n + 1
                _notify(conv, users, "reply_waiting", now)
                sent += 1
            elif conv.reply_escalated_at is None and last and now >= last + REMINDER_GAP:
                Conversation.objects.filter(pk=conv.pk).update(reply_escalated_at=now)
                _notify(conv, _bosses(conv.organization), "reply_escalated", now)
                sent += 1
        except Exception as exc:
            logger.exception("Reply reminder for conversation %s failed: %s", conv.pk, exc)
    return sent


def waiting_items_for(user, now=None) -> list[dict]:
    """Reply reminders already sent that this person should still see (after a page load / coming back online)."""
    from scheduling.calls import _is_boss

    from .models import Conversation
    now = now or timezone.now()
    items = []
    for conv in (Conversation.objects.filter(organization_id=user.organization_id, awaiting_reply_since__isnull=False,
                                             reply_reminders_sent__gt=0)
                 .select_related("contact", "organization", "assigned_to")):
        agent = takeover_agent(conv)
        if conv.reply_escalated_at and _is_boss(user):
            items.append(dict(reminder_item(conv, "reply_escalated", now), assigned_to_id=user.id))
        elif (agent and agent.id == user.id) or (agent is None and _is_boss(user)):
            items.append(dict(reminder_item(conv, "reply_waiting", now), assigned_to_id=user.id))
    return items

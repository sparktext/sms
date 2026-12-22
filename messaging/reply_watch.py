"""
A lead waiting for a person. Two kinds (Conversation.awaiting_kind):

"reply": a lead replied in a chat an agent took over (the agent replied, so Gemma is paused there).
- During working hours: the agent has 5 minutes. Then they're reminded (website bell + Slack) at 5, 7 and 9 minutes,
  even if they've opened the chat. If nobody has replied by 11 minutes, the owner and admins are alerted too.
- Outside working hours Gemma answers (if the AI Assistant is on) and says the agent will follow up when the office
  opens; the clock waits for opening time.

"handoff": Gemma handed the chat to a person and nobody has answered the lead yet.
- Reminders at 5, 15 and 30 minutes to the chat's agent, or, when nobody has it (Manual Team Queue, or the team is
  full), to everyone available to pick it up. At 60 minutes the owner and admins are alerted.
- The lead texts again meanwhile: a reminder right away.

"unanswered": the lead texted and nobody answers it automatically: the AI Assistant is on Suggest (drafts only) or
Off, and nobody has taken the chat over. Same as a hand-off: 5, 15 and 30 minutes to whoever last texted them, or the
chat's agent, or everyone available; a new text reminds right away; owner and admins at 60 minutes.

All: the first reminder (and the owner/admin alert, and the morning list) also goes to each person's email, unless
they turned that off in My account.

All: a call stops them too: an agent clicking Call (or logging the call), or Gemma booking one from the lead's text
(a "call me now" rings the agents and a booked call has its own reminders, so "waiting for a person" would only
repeat them). So does a person changing the lead's stage by hand (contacts/stages.py).

All: held outside working hours; at opening each person gets one list of who is still waiting, and the clock
counts from opening. A chat that already had its whole round (owner/admins told) on an earlier day only goes on
that morning list, once a day, with no new round; a new text from the lead starts a new round. Everything stops as
soon as someone replies to the lead (or the chat is closed or resolved, or the AI is resumed).
"""
import logging
import re
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

FIRST_REMINDER = timedelta(minutes=5)
REMINDER_GAP = timedelta(minutes=2)
REMINDERS = 3                                     # at 5, 7 and 9 minutes; then owner/admins at 11
HANDOFF_REMINDERS = (timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=30))
HANDOFF_ESCALATE = timedelta(minutes=60)          # still nobody: owner/admins
REPLY, HANDOFF, UNANSWERED = "reply", "handoff", "unanswered"
GEMMA_GRACE = timedelta(minutes=2)                # a new text Gemma is still answering: wait (it may book a call)

# A text that only acknowledges ours: "ok", "thanks!", "got it", "sounds good", "ok thank you so much", "👍". At least
# one word of _ACK, the rest from _ACK_FILLER ("yes", "sure", "no" aren't here: they answer something)
_ACK = {"ok", "okay", "okey", "okk", "k", "kk", "thanks", "thank", "thx", "thnx", "ty", "tysm", "cool", "great",
        "perfect", "awesome", "nice", "good", "noted", "alright", "appreciate", "appreciated", "wonderful", "np",
        "yw", "welcome", "bye"}
_ACK_FILLER = {"you", "u", "so", "much", "a", "lot", "again", "very", "sounds", "got", "it", "all", "right", "sir",
               "maam", "ma'am", "have", "day", "night", "nite", "for", "the", "info", "update", "guys", "dear",
               "and", "that's", "thats", "is"}
_ACK_EMOJI = set("👍🙏😊🙂👌❤😀😁✅💯🤝👏😃😄🥰♥")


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


def nobody_answers(conversation) -> bool:
    """Nobody replies to this lead by themselves: the AI Assistant is on Suggest (drafts only) or Off here."""
    from .models import AIAssistantConfig
    return conversation.get_effective_ai_mode() in (AIAssistantConfig.Mode.SUGGEST, AIAssistantConfig.Mode.OFF)


def just_thanks(conversation, message) -> bool:
    """The lead only acknowledged our last text ("ok", "thanks!", "got it", "sounds good", "👍") and that text asked
    them nothing: there's nothing to answer, so no reminder for it. ("ok" to "Can I call you now?" is an answer.)"""
    body = (getattr(message, "body", "") or "").strip()
    words = re.findall(r"[a-z']+", body.lower())
    if not body or "?" in body or re.search(r"\d", body) or len(words) > 8:
        return False
    if not words:                                     # emoji only: a friendly one ("👍", "🙏", "😊")
        if set(re.sub(r"[\s.!,\ufe0f\u200d]", "", body)) - _ACK_EMOJI:
            return False
    elif words not in (["got", "it"], ["will", "do"]) and not (
            set(words) <= _ACK | _ACK_FILLER and set(words) & _ACK):
        return False
    from .language_offer import without_offer
    from .models import Message
    ours = (without_offer(conversation.messages.filter(direction=Message.Direction.OUTBOUND,
                                                       created_at__lt=message.created_at))
            .exclude(sender_type=Message.SenderType.SYSTEM).order_by("-created_at").values_list("body", flat=True)
            .first())
    return "?" not in (ours or "")


def _needs_answer(conversation, after):
    """The lead's first text after `after` that isn't a 👍 or just an "ok, thanks" (just_thanks), or None."""
    for msg in (conversation.messages.filter(direction="inbound", reaction="", created_at__gt=after)
                .order_by("created_at")):
        if not just_thanks(conversation, msg):
            return msg
    return None


def on_lead_reply(conversation, message) -> None:
    """A lead texted in. A taken-over chat starts the agent's 5-minute clock (outside working hours it waits for
    opening time: Gemma told them the agent will follow up then). A handed-off chat nobody has answered starts its
    clock if it hasn't one (the worker sees the new text and reminds right away if it has). Just an "ok, thanks" to
    a text that asked nothing starts nothing (just_thanks)."""
    from .models import Conversation
    if just_thanks(conversation, message):
        return
    if taken_over(conversation):
        kind = REPLY
    elif conversation.status == Conversation.Status.NEEDS_HUMAN:
        kind = HANDOFF
    elif nobody_answers(conversation):
        kind = UNANSWERED
    else:
        return
    _start(conversation, message.created_at, kind)


def on_handoff(conversation, at=None) -> None:
    """Gemma handed the chat to a person: start the handoff clock (a taken-over chat has the reply clock instead)."""
    if not taken_over(conversation):
        _start(conversation, at or timezone.now(), HANDOFF)


def _start(conversation, at, kind) -> None:
    """The first unanswered moment starts the clock; a clock already running keeps going."""
    type(conversation).objects.filter(pk=conversation.pk, awaiting_reply_since__isnull=True).update(
        awaiting_reply_since=at, awaiting_kind=kind, reply_reminders_sent=0, reply_last_reminder_at=None,
        reply_escalated_at=None)


def on_agent_reply(conversation) -> None:
    """Someone replied to the lead: no more reminders."""
    if conversation is not None and conversation.awaiting_reply_since is not None:
        _clear(conversation)


def on_call(conversation) -> None:
    """An agent is calling the lead, or Gemma booked a call from their text: the call's own alerts take it from here."""
    on_agent_reply(conversation)


def _clear(conversation) -> None:
    type(conversation).objects.filter(pk=conversation.pk).update(
        awaiting_reply_since=None, awaiting_kind=REPLY, reply_reminders_sent=0, reply_last_reminder_at=None,
        reply_escalated_at=None)
    conversation.awaiting_reply_since, conversation.awaiting_kind = None, REPLY


def _minutes(since, now) -> int:
    return max(1, int((now - since).total_seconds() // 60))


def _lead_name(contact) -> str:
    return " ".join(p for p in (contact.first_name, contact.last_name) if p) or contact.phone


def recipients(conversation) -> list:
    """Who a waiting lead is the job of. A taken-over chat: the agent who took it over (else owner/admins). A
    handed-off chat: its agent, or, when nobody has it (Manual Team Queue, or everyone was full), everyone available
    to pick it up (the whole team when nobody is Available)."""
    from scheduling.calls import _bosses, pool_recipients
    org = conversation.organization
    if conversation.awaiting_kind == HANDOFF:
        agent = conversation.assigned_to
        if agent is not None and agent.is_active and agent.organization_id == conversation.organization_id:
            return [agent]
        return pool_recipients(org) or _bosses(org)
    agent = takeover_agent(conversation)
    if conversation.awaiting_kind == UNANSWERED:
        return [agent] if agent else (pool_recipients(org) or _bosses(org))
    return [agent] if agent else _bosses(org)


def _last_text(conversation) -> str:
    return (conversation.messages.filter(direction="inbound").order_by("-created_at")
            .values_list("body", flat=True).first() or "")


def reminder_item(conversation, stage: str, now=None, variant: str = "") -> dict:
    """The bell / pop-up item (shown through the same path as call reminders). variant "again": the lead texted
    again while waiting."""
    now = now or timezone.now()
    waited = _minutes(conversation.awaiting_reply_since, now)
    name = _lead_name(conversation.contact)
    escalated = stage == "reply_escalated"
    body = _last_text(conversation)
    if conversation.awaiting_kind == HANDOFF:
        agent = conversation.assigned_to
        if escalated:
            title = (f"🚨 {name} has waited {waited} min for a person · "
                     + (f"assigned to {agent.first_name or agent.email}" if agent else "nobody has picked it up"))
        elif variant == "again":
            title = f"💬 {name} texted again and is still waiting for a person"
        else:
            title = (f"⚠️ {name} is waiting for you" if agent
                     else f"⚠️ {name} needs a person · nobody has picked it up")
        body = body or (conversation.handoff_reason or "")
    elif conversation.awaiting_kind == UNANSWERED:
        agent = takeover_agent(conversation)
        if escalated:
            title = (f"🚨 {name} has waited {waited} min with no reply · "
                     + (f"{agent.first_name or agent.email}'s chat" if agent else "nobody has picked it up"))
        elif variant == "again":
            title = f"💬 {name} texted again and is still waiting for a reply"
        else:
            title = f"💬 {name} texted and is waiting for a reply" + ("" if agent else " · nobody has picked it up")
    else:
        agent = takeover_agent(conversation)
        title = (f"🚨 {name} has waited {waited} min with no reply"
                 + (f" ({agent.first_name or agent.email})" if agent else "")
                 if escalated else f"💬 {name} is waiting for your reply")
    return {
        "id": f"reply-{conversation.id}-{int(conversation.awaiting_reply_since.timestamp())}-{stage}-"
              f"{conversation.reply_reminders_sent}{'-' + variant + str(int(now.timestamp())) if variant else ''}",
        "stage": stage, "title": title, "body": body[:140], "when_text": f"Waiting {waited} min",
        "conversation_id": conversation.id, "url": f"/inbox/{conversation.id}/",
        "timestamp": int(now.timestamp() * 1000),
    }


def _push(users, item) -> None:
    from messaging.ws_broadcast import broadcast_user_event
    for user in users:
        try:
            broadcast_user_event(user.id, {"event": "call_reminder", "reminder": dict(item, assigned_to_id=user.id)})
        except Exception as exc:
            logger.warning("Reminder for user %s not pushed: %s", user.id, exc)


def _email(users, item, conversation) -> None:
    """The same reminder by email, so it isn't missed away from the screen."""
    from accounts.email_service import send_lead_waiting_email
    phone = conversation.contact.phone
    lines = [f"They texted: “{item['body']}”" if item["body"] else "", f"{item['when_text']} · {phone}",
             conversation.organization.name]
    for user in users:
        try:
            send_lead_waiting_email(user, item["title"], item["title"], lines, item["url"])
        except Exception as exc:
            logger.warning("Waiting-lead email for user %s failed: %s", user.id, exc)


def _notify(conversation, users, stage: str, now, variant: str = "") -> None:
    from core import slack
    item = reminder_item(conversation, stage, now, variant)
    _push(users, item)
    # Email: the first reminder of each wait, and the owner/admin alert (not every repeat)
    if stage == "reply_escalated" or (not variant and conversation.reply_reminders_sent == 1):
        _email(users, item, conversation)
    waited = _minutes(conversation.awaiting_reply_since, now)
    name = slack.lead_name(conversation.contact)
    lines = [item["body"]] if item["body"] else []
    url = f"/inbox/{conversation.id}/"
    if conversation.awaiting_kind == HANDOFF:
        agent = conversation.assigned_to
        who = slack.person(agent) if agent else "Nobody has picked it up"
        if stage == "reply_escalated":
            slack.notify(conversation.organization, "reply_unanswered",
                         f"🚨 {name} has waited {waited} min for a person since Gemma handed the chat over ({who})",
                         lines, url, "Open the chat")
        else:
            again = "texted again and " if variant == "again" else ""
            slack.notify(conversation.organization, "reply_waiting",
                         f"⚠️ {who}: {name} {again}is waiting for a person ({waited} min)", lines, url, "Open the chat")
        return
    if conversation.awaiting_kind == UNANSWERED:
        agent = takeover_agent(conversation)
        who = slack.person(agent) if agent else "Nobody has picked it up"
        if stage == "reply_escalated":
            slack.notify(conversation.organization, "reply_unanswered",
                         f"🚨 {name} has waited {waited} min and nobody has replied ({who})", lines, url,
                         "Open the chat")
        else:
            again = "texted again and " if variant == "again" else ""
            slack.notify(conversation.organization, "reply_waiting",
                         f"💬 {who}: {name} {again}is waiting for a reply ({waited} min)", lines, url, "Open the chat")
        return
    agent = takeover_agent(conversation)
    who = slack.person(agent) if agent else "the team"
    if stage == "reply_escalated":
        slack.notify(conversation.organization, "reply_unanswered",
                     f"🚨 {name} has waited {waited} min and nobody has replied ({who} took the chat over)",
                     lines, url, "Open the chat")
    else:
        slack.notify(conversation.organization, "reply_waiting",
                     f"💬 {who}: {name} is waiting for your reply ({waited} min)", lines, url, "Open the chat")


def _still_waiting(conv) -> bool:
    from .models import Conversation
    if conv.status == Conversation.Status.CLOSED:
        return False
    if conv.awaiting_kind == HANDOFF:
        # resolved (set back to Open, or the AI resumed), or someone took it over (the reply clock takes over then)
        return conv.status == Conversation.Status.NEEDS_HUMAN and not taken_over(conv)
    if conv.awaiting_kind == UNANSWERED:
        # until someone (or Gemma, switched back on) texts them
        return not conv.messages.filter(direction="outbound", sender_type__in=["human", "ai"],
                                        created_at__gt=conv.awaiting_reply_since).exists()
    return taken_over(conv)                           # the AI took the chat back


def _overnight_item(user, convs, now) -> dict:
    names = [_lead_name(c.contact) for c in convs]
    shown = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    one = len(convs) == 1
    return {
        "id": f"overnight-{user.id}-{int(now.timestamp())}", "stage": "overnight",
        "title": f"🌅 {len(convs)} lead{'' if one else 's'} still waiting for you",
        "body": shown, "when_text": "Still waiting",
        "conversation_id": convs[0].id if one else None,
        "url": f"/inbox/{convs[0].id}/" if one else "/inbox/?status=needs_human",
        "timestamp": int(now.timestamp() * 1000),
    }


def _send_overnight(overnight: dict, now) -> int:
    """At opening: one list per person of the leads that waited overnight (instead of a pile of separate alerts)."""
    from core import slack
    sent, by_org = 0, {}
    from accounts.email_service import send_lead_waiting_email
    for user, convs in overnight.values():
        item = _overnight_item(user, convs, now)
        _push([user], item)
        try:
            send_lead_waiting_email(user, item["title"], item["title"],
                                    [f"{_lead_name(c.contact)}: “{_last_text(c)[:140]}”" if _last_text(c)
                                     else _lead_name(c.contact) for c in convs[:15]]
                                    + ([f"…and {len(convs) - 15} more"] if len(convs) > 15 else []),
                                    item["url"], "Open the chat" if len(convs) == 1 else "Open the inbox")
        except Exception as exc:
            logger.warning("Overnight email for user %s failed: %s", user.id, exc)
        sent += 1
        for c in convs:
            by_org.setdefault(c.organization_id, (c.organization, {}))[1][c.id] = c
    for org, convs in by_org.values():
        # One line per agent ("Xander Smith: Anna Gil, Bo Lee"), and the chats nobody has picked up yet
        by_agent: dict[str, list] = {}
        for c in convs.values():
            agent = c.assigned_to if c.awaiting_kind == HANDOFF else takeover_agent(c)
            who = slack.person(agent) if agent else "Nobody has picked up yet"
            by_agent.setdefault(who, []).append(slack.lead_name(c.contact))
        lines = [f"{who}: {', '.join(names[:10])}" + (f" and {len(names) - 10} more" if len(names) > 10 else "")
                 for who, names in sorted(by_agent.items(), key=lambda kv: kv[0].startswith("Nobody"))]
        slack.notify(org, "reply_waiting", f"🌅 {len(convs)} lead{'' if len(convs) == 1 else 's'} still waiting "
                                           "for a person", lines, "/inbox/", "Open the inbox")
    return sent


def send_due_reply_reminders(now=None) -> int:
    """Called by the worker every few seconds: send the reminders that are due. Returns how many went out."""
    from scheduling.calls import _bosses

    from .models import Conversation
    now = now or timezone.now()
    sent = 0
    overnight: dict[int, tuple] = {}                  # user id -> (user, [chats]) that waited since before opening
    waiting = (Conversation.objects.filter(awaiting_reply_since__isnull=False)
               .select_related("contact", "organization", "assigned_to")
               .order_by("awaiting_reply_since", "id"))          # longest wait first (the morning list too)
    for conv in waiting:
        try:
            if not _still_waiting(conv):
                _clear(conv)
                continue
            if not in_working_hours(conv.organization, now):
                continue                             # held until the office opens
            opened = opened_at(conv.organization, now)
            if conv.awaiting_reply_since < opened <= now and conv.reply_escalated_at is not None:
                # It already had its whole round (and owner/admins were told) on an earlier day. Live: one chat
                # left in Needs Agent got the morning list plus 5, 15, 30 and 60 min alerts every day.
                last = conv.reply_last_reminder_at or conv.awaiting_reply_since
                new = _needs_answer(conv, max(conv.awaiting_reply_since, last))
                if new is None:                      # nothing new from the lead: once a day on the morning list
                    if last < opened:
                        Conversation.objects.filter(pk=conv.pk).update(reply_last_reminder_at=now)
                        conv.reply_last_reminder_at = now
                        for user in recipients(conv):
                            overnight.setdefault(user.id, (user, []))[1].append(conv)
                    continue
                if new.created_at >= opened:         # they texted again today: a new round from that text
                    Conversation.objects.filter(pk=conv.pk).update(
                        awaiting_reply_since=new.created_at, reply_reminders_sent=0, reply_last_reminder_at=None,
                        reply_escalated_at=None)
                    conv.awaiting_reply_since, conv.reply_reminders_sent = new.created_at, 0
                    conv.reply_last_reminder_at = conv.reply_escalated_at = None
                    continue                         # (the round's first reminder is 5 min after the text)
                # they texted overnight: this morning's list, and a new round from opening (below)
            if conv.awaiting_reply_since < opened <= now:
                # Waiting since before the office opened (e.g. texted at 4:58 PM): it goes on this morning's list,
                # and the usual reminders count from opening, not an instant pile and an escalation at 9:06 AM
                Conversation.objects.filter(pk=conv.pk).update(
                    awaiting_reply_since=opened, reply_reminders_sent=0, reply_last_reminder_at=None,
                    reply_escalated_at=None)
                conv.awaiting_reply_since, conv.reply_reminders_sent = opened, 0
                conv.reply_last_reminder_at = conv.reply_escalated_at = None
                for user in recipients(conv):
                    overnight.setdefault(user.id, (user, []))[1].append(conv)
                continue
            sent += (_handoff_step(conv, now) if conv.awaiting_kind in (HANDOFF, UNANSWERED)
                     else _reply_step(conv, now, _bosses))
        except Exception as exc:
            logger.exception("Reply reminder for conversation %s failed: %s", conv.pk, exc)
    if overnight:
        sent += _send_overnight(overnight, now)
    return sent


def _reply_step(conv, now, bosses) -> int:
    """A taken-over chat: 5, 7 and 9 minutes to the agent, then owner/admins at 11."""
    from .models import Conversation
    n = conv.reply_reminders_sent
    last = conv.reply_last_reminder_at
    if n < REMINDERS:
        due = conv.awaiting_reply_since + FIRST_REMINDER if n == 0 else last + REMINDER_GAP
        if now < due:
            return 0
        Conversation.objects.filter(pk=conv.pk).update(reply_reminders_sent=n + 1, reply_last_reminder_at=now)
        conv.reply_reminders_sent = n + 1
        _notify(conv, recipients(conv), "reply_waiting", now)
        return 1
    if conv.reply_escalated_at is None and last and now >= last + REMINDER_GAP:
        Conversation.objects.filter(pk=conv.pk).update(reply_escalated_at=now)
        _notify(conv, bosses(conv.organization), "reply_escalated", now)
        return 1
    return 0


def _handoff_step(conv, now) -> int:
    """A handed-off chat nobody has answered: a new text from the lead reminds right away; otherwise 5, 15 and
    30 minutes, then owner/admins at 60."""
    from scheduling.calls import _bosses

    from .models import AIJob, Conversation
    since, last, n = conv.awaiting_reply_since, conv.reply_last_reminder_at, conv.reply_reminders_sent
    if (conv.last_inbound_at and conv.last_inbound_at > max(since, last or since)
            and _needs_answer(conv, max(since, last or since))):          # a real text, not a 👍 or an "ok thanks"
        if (now < conv.last_inbound_at + GEMMA_GRACE
                and AIJob.objects.filter(conversation=conv, status__in=["pending", "running"]).exists()):
            return 0                     # Gemma is still answering it: if it books a call, the call alerts cover it
        Conversation.objects.filter(pk=conv.pk).update(reply_last_reminder_at=now)
        conv.reply_last_reminder_at = now
        _notify(conv, recipients(conv), "reply_waiting", now, variant="again")
        return 1
    if n < len(HANDOFF_REMINDERS):
        if now < since + HANDOFF_REMINDERS[n]:
            return 0
        Conversation.objects.filter(pk=conv.pk).update(reply_reminders_sent=n + 1, reply_last_reminder_at=now)
        conv.reply_reminders_sent = n + 1
        _notify(conv, recipients(conv), "reply_waiting", now)
        return 1
    if conv.reply_escalated_at is None and now >= since + HANDOFF_ESCALATE:
        Conversation.objects.filter(pk=conv.pk).update(reply_escalated_at=now)
        _notify(conv, _bosses(conv.organization), "reply_escalated", now)
        return 1
    return 0


def waiting_items_for(user, now=None) -> list[dict]:
    """Reminders already sent that this person should still see (after a page load / coming back online). A handed-off
    chat is already in the bell as "Needs Agent Attention", so only its escalation is added."""
    from scheduling.calls import _is_boss

    from .models import Conversation
    now = now or timezone.now()
    items = []
    for conv in (Conversation.objects.filter(organization_id=user.organization_id, awaiting_reply_since__isnull=False,
                                             reply_reminders_sent__gt=0)
                 .select_related("contact", "organization", "assigned_to")):
        if conv.reply_escalated_at and _is_boss(user):
            items.append(dict(reminder_item(conv, "reply_escalated", now), assigned_to_id=user.id))
        elif conv.awaiting_kind != HANDOFF and user.id in {u.id for u in recipients(conv)}:
            items.append(dict(reminder_item(conv, "reply_waiting", now), assigned_to_id=user.id))
    return items

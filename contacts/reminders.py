"""
Follow-up reminders for the lead's agent: leads that go cold if nobody reaches out. Counted in days, not minutes.

"quote": the lead is at "Quote Sent" and nothing has happened for 2 days (no text from them, no text or logged call
  from the team). The agent is reminded, again 3 days later and once more 5 days after that, then it stops: the lead
  has gone cold. Anything happening (they text, the agent texts or calls) starts the count again; a new stage stops it.
  Quotes quiet for over 30 days (e.g. when this was switched on) are left alone.

"renewal": the lead's current policy renews in 30 days or less: their expiration date from the lead vendor (a
  contact field like current_insurance_expiration_date, or the quote request's own). Once per renewal date, only for
  leads someone on the team has worked (texted, called, set a stage, had the chat assigned): the yearly "Policy renewal
  reminder" automation texts all the others. Not for Sold, Not Qualified or opted-out leads.

Who: the lead's agent (whoever set the stage, had the chat, texted or called them last); when they've left, the owner
and admins. Only in working hours. Each person gets one pop-up (and the channel one Slack message) per check with
all their leads in it; the bell keeps each lead for the day.
"""
import logging
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db.models import Exists, Max, OuterRef, Q
from django.utils import timezone

logger = logging.getLogger(__name__)

QUOTE_STAGE = "Quote Sent"
QUOTE_QUIET = timedelta(days=2)                               # 1st reminder after this long with nothing happening
QUOTE_AGAIN = (timedelta(days=3), timedelta(days=5))          # 2nd and 3rd: this long after the one before
QUOTE_GIVE_UP = timedelta(days=30)                            # quiet for longer: cold, no reminders
RENEWAL_AHEAD = 30                                            # days before the renewal date
NO_RENEWAL_STAGES = {"Sold", "Won", "Not Qualified"}
SCAN_EVERY_SECONDS = 300
SHOW_IN_BELL = timedelta(hours=20)

# Contact fields that hold the current policy's end date (the name varies by lead vendor)
_RENEWAL_KEY = re.compile(r"expir|renew", re.I)
_NOT_RENEWAL_KEY = re.compile(r"consent|trusted|token|card|cert|licen|session|password|optin|opt_in", re.I)


# ---------------------------------------------------------------------------
# About one lead
# ---------------------------------------------------------------------------

def renewal_date(contact, today):
    """The soonest renewal date still ahead (today counts) on this lead, or None."""
    from campaigns.automations import QUOTE_POLICY_EXPIRATION, _parse, date_of
    found = []
    fields = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
    for key, value in fields.items():
        if isinstance(value, str) and _RENEWAL_KEY.search(key) and not _NOT_RENEWAL_KEY.search(key):
            parsed = _parse(value)
            if parsed:
                found.append(parsed[0])
    quote = date_of(contact, QUOTE_POLICY_EXPIRATION)
    if quote:
        found.append(quote[0])
    ahead = [d for d in found if d >= today]
    return min(ahead) if ahead else None


def lead_agent(contact, stage_setter_first=False):
    """(the agent whose lead this is, whether anyone on the team has worked it). The agent: whoever has the chat,
    texted or called them last, or set their stage (that one first for a quote: they sent it). None when those
    people have left (then the owner and admins)."""
    from messaging.models import Conversation, Message
    from scheduling.models import CalendarEvent
    people = []
    if stage_setter_first and contact.stage_changed_by_id:
        people.append(contact.stage_changed_by)
    chat = (Conversation.objects.filter(contact=contact, assigned_to__isnull=False).select_related("assigned_to")
            .order_by("-last_message_at").first())
    if chat:
        people.append(chat.assigned_to)
    text = (Message.objects.filter(conversation__contact=contact, direction=Message.Direction.OUTBOUND,
                                   sender_type=Message.SenderType.HUMAN, sent_by__isnull=False)
            .select_related("sent_by").order_by("-created_at").first())
    if text:
        people.append(text.sent_by)
    call = (CalendarEvent.objects.filter(contact=contact, kind=CalendarEvent.Kind.CALL, answered_at__isnull=False,
                                         user__isnull=False).select_related("user").order_by("-answered_at").first())
    if call:
        people.append(call.user)
    if not stage_setter_first and contact.stage_changed_by_id:
        people.append(contact.stage_changed_by)
    for user in people:
        if user.is_active and user.organization_id == contact.organization_id:
            return user, True
    return None, bool(people)


def last_activity(contact):
    """The last time anything happened with the lead: their text, a person's text, a logged call, a stage change."""
    from messaging.models import Conversation, Message
    from scheduling.models import CalendarEvent
    moments = [
        contact.stage_changed_at,
        Conversation.objects.filter(contact=contact).aggregate(t=Max("last_inbound_at"))["t"],
        Message.objects.filter(conversation__contact=contact, direction=Message.Direction.OUTBOUND,
                               sender_type=Message.SenderType.HUMAN).aggregate(t=Max("created_at"))["t"],
        CalendarEvent.objects.filter(contact=contact, answered_at__isnull=False).aggregate(t=Max("answered_at"))["t"],
    ]
    moments = [m for m in moments if m]
    return max(moments) if moments else None


def _quote_due(contact, now):
    """("3 days", True, last activity) when this quote's next reminder is due, else (None, False, ...)."""
    from .models import LeadReminder
    last = last_activity(contact)
    if last is None or now - last > QUOTE_GIVE_UP:
        return None, False, last
    sent = list(LeadReminder.objects.filter(contact=contact, kind=LeadReminder.Kind.QUOTE, sent_at__gt=last)
                .order_by("sent_at").values_list("sent_at", flat=True).distinct())
    if len(sent) > len(QUOTE_AGAIN):
        return None, False, last                              # reminded 3 times: it's gone cold
    due = last + QUOTE_QUIET if not sent else sent[-1] + QUOTE_AGAIN[len(sent) - 1]
    days = max(1, (now - last).days)
    return f"{days} day{'' if days == 1 else 's'}", now >= due, last


def _lead_url(contact) -> str:
    from messaging.models import Conversation
    chat = Conversation.objects.filter(contact=contact).order_by("-last_message_at").values_list("id", flat=True).first()
    return f"/inbox/{chat}/" if chat else f"/contacts/{contact.id}/"


def _name(contact) -> str:
    return " ".join(p for p in (contact.first_name, contact.last_name) if p) or contact.phone


# ---------------------------------------------------------------------------
# Finding what's due
# ---------------------------------------------------------------------------

def _due_quotes(org, now) -> list:
    """[(contact, agent, note, None)], the longest-waiting first."""
    from .models import Contact
    leads = (Contact.objects.filter(organization=org, custom_fields__stage=QUOTE_STAGE)
             .exclude(sms_status=Contact.SMSStatus.OPTED_OUT).select_related("stage_changed_by"))
    due = []
    for contact in leads:
        note, is_due, last = _quote_due(contact, now)
        if is_due:
            agent, _ = lead_agent(contact, stage_setter_first=True)
            due.append((last, contact.id, (contact, agent, note, None)))
    return [entry for *_, entry in sorted(due)]


def _due_renewals(org, now) -> list:
    """[(contact, agent, note, renewal date)], the soonest first."""
    return sorted(_find_renewals(org, now), key=lambda entry: (entry[3], entry[0].id))


def _find_renewals(org, now):
    from core.timezones import org_timezone
    from messaging.models import Conversation, Message
    from scheduling.models import CalendarEvent

    from .models import Contact, LeadReminder
    today = now.astimezone(ZoneInfo(org_timezone(org))).date()
    lead = OuterRef("pk")
    worked = (Q(stage_changed_by__isnull=False)
              | Exists(Conversation.objects.filter(contact=lead, assigned_to__isnull=False))
              | Exists(CalendarEvent.objects.filter(contact=lead, answered_at__isnull=False))
              | Exists(Message.objects.filter(conversation__contact=lead, direction=Message.Direction.OUTBOUND,
                                              sender_type=Message.SenderType.HUMAN)))
    leads = (Contact.objects.filter(organization=org).filter(worked)
             .exclude(sms_status=Contact.SMSStatus.OPTED_OUT).select_related("stage_changed_by"))
    for contact in leads:
        if contact.stage in NO_RENEWAL_STAGES:
            continue
        renews = renewal_date(contact, today)
        if renews is None or (renews - today).days > RENEWAL_AHEAD:
            continue
        if LeadReminder.objects.filter(contact=contact, kind=LeadReminder.Kind.RENEWAL, due_for=renews).exists():
            continue
        agent, has_worked = lead_agent(contact)
        if has_worked:
            days = (renews - today).days
            when = "today" if days == 0 else ("tomorrow" if days == 1 else f"in {days} days")
            yield contact, agent, f"{renews:%b} {renews.day} ({when})", renews


# ---------------------------------------------------------------------------
# Telling people
# ---------------------------------------------------------------------------

def _item(kind, user_id, leads, now) -> dict:
    """One pop-up / bell entry for a person: leads = [(contact, note, url)]."""
    one = len(leads) == 1
    contact, note, url = leads[0]
    if kind == "quote":
        title = (f"📄 {_name(contact)} hasn't replied since the quote ({note})" if one
                 else f"📄 {len(leads)} quotes are waiting on a reply")
        body = ("A quick check-in text or call can win it back." if one
                else ", ".join(f"{_name(c)} ({n})" for c, n, _ in leads[:6]) + ("…" if len(leads) > 6 else ""))
        stage, when_text = "quote_followup", "Quote follow-up"
    else:
        title = (f"📅 {_name(contact)}'s policy renews {note}" if one
                 else f"📅 {len(leads)} policies renew in the next {RENEWAL_AHEAD} days")
        body = ("A good time to reach out and compare rates." if one
                else ", ".join(f"{_name(c)} ({n.split(' (')[0]})" for c, n, _ in leads[:6])
                + ("…" if len(leads) > 6 else ""))
        stage, when_text = "renewal", "Renewal"
    return {"id": f"{stage}-{user_id}-{contact.id}-{int(now.timestamp())}", "stage": stage, "title": title,
            "body": body, "when_text": when_text, "url": url, "conversation_id": None,
            "timestamp": int(now.timestamp() * 1000)}


def _push(user, item) -> None:
    try:
        from messaging.ws_broadcast import broadcast_user_event
        broadcast_user_event(user.id, {"event": "call_reminder", "reminder": dict(item, assigned_to_id=user.id)})
    except Exception as exc:
        logger.warning("Follow-up reminder for user %s not pushed: %s", user.id, exc)


def _slack(org, kind, due) -> None:
    """One message for the channel: each agent (an @mention when tagged) and their leads. One lead: a button to its
    chat; several: to the inbox."""
    from core import slack
    by_agent: dict[str, list] = {}
    for contact, agent, note, _ in due:
        who = slack.person(agent) if agent else "Owners & admins (nobody else has these)"
        when = note.replace(" (", ", ").removesuffix(")")               # "Jan 16 (in 30 days)" -> "Jan 16, in 30 days"
        by_agent.setdefault(who, []).append(f"{_name(contact)} ({when})")
    lines = [f"{who}: {', '.join(names[:10])}" + (f" and {len(names) - 10} more" if len(names) > 10 else "")
             for who, names in sorted(by_agent.items(), key=lambda kv: kv[0].startswith("Owners"))]
    n = len(due)
    link, label = (_lead_url(due[0][0]), "Open the chat") if n == 1 else ("/inbox/", "Open the inbox")
    if link.startswith("/contacts/"):
        label = "Open the lead"
    if kind == "quote":
        slack.notify(org, "quote_followup", f"📄 {n} quote{'' if n == 1 else 's'} waiting on a reply", lines,
                     link, label)
    else:
        slack.notify(org, "renewal_soon", f"📅 {n} {'policy renews' if n == 1 else 'policies renew'} in the next "
                                          f"{RENEWAL_AHEAD} days: a good time to reach out", lines, link, label)


def _send(org, kind, due, now) -> int:
    from scheduling.calls import _bosses

    from .models import LeadReminder
    if not due:
        return 0
    LeadReminder.objects.bulk_create([
        LeadReminder(organization=org, contact=contact, kind=kind, user=agent, due_for=due_for, note=note[:60],
                     sent_at=now)
        for contact, agent, note, due_for in due])
    per_user: dict[int, tuple] = {}
    bosses = None
    for contact, agent, note, _ in due:
        if agent is not None:
            targets = [agent]
        else:
            bosses = bosses if bosses is not None else _bosses(org)
            targets = bosses
        for user in targets:
            per_user.setdefault(user.id, (user, []))[1].append((contact, note, _lead_url(contact)))
    for user, leads in per_user.values():
        _push(user, _item(kind, user.id, leads, now))
    _slack(org, kind, due)
    return len(per_user)


def send_due_lead_reminders(now=None) -> int:
    """Quote follow-ups and renewals that are due, for every workspace in its working hours. Returns how many
    pop-ups went out."""
    from core.models import Organization
    from messaging.reply_watch import in_working_hours
    now = now or timezone.now()
    sent = 0
    for org in Organization.objects.all():
        try:
            if not in_working_hours(org, now):
                continue
            sent += _send(org, "quote", _due_quotes(org, now), now)
            sent += _send(org, "renewal", _due_renewals(org, now), now)
        except Exception as exc:
            logger.exception("Follow-up reminders for org %s failed: %s", org.pk, exc)
    return sent


def check_lead_reminders(now=None) -> int:
    """For the worker loop (every few seconds): really looks only every 5 minutes, across all workers."""
    if not cache.add("lead-followup-reminders-scan", 1, SCAN_EVERY_SECONDS):
        return 0
    return send_due_lead_reminders(now)


def bell_items_for(user, now=None) -> list[dict]:
    """Today's follow-up reminders for this person, one bell entry per lead (after a page reload)."""
    from scheduling.calls import _is_boss

    from .models import LeadReminder
    now = now or timezone.now()
    mine = (Q(user=user) | Q(user__isnull=True)) if _is_boss(user) else Q(user=user)
    rows = (LeadReminder.objects.filter(organization_id=user.organization_id, sent_at__gte=now - SHOW_IN_BELL)
            .filter(mine).select_related("contact").order_by("-sent_at"))
    items, seen = [], set()
    for row in rows:
        key = (row.kind, row.contact_id)
        if key in seen:
            continue
        seen.add(key)
        if row.kind == LeadReminder.Kind.QUOTE and row.contact.stage != QUOTE_STAGE:
            continue                                          # dealt with: no longer at Quote Sent
        item = _item(row.kind, user.id, [(row.contact, row.note, _lead_url(row.contact))], row.sent_at)
        items.append(dict(item, id=f"lead-reminder-{row.id}", assigned_to_id=user.id))
    return items[:20]

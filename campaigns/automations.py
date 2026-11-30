"""
Automations: texts that go out by themselves, every year, on a date in each contact's record.

You pick the column that holds the date: a contact field (birthdate, policy_expiration, any date column), or a date
on the lead's quote request (Date of Birth, Policy Expiration: month and year only, so the 1st of that month). Each
year the text goes out on that day and month (or N days before), at its send time in the contact's own time zone.
A date that's still ahead (a policy expiring next March) counts from then; past dates repeat yearly.

Same rules as campaigns: opted-in contacts only, quiet hours and state rules (texts wait until allowed that day), and
a STOP line. A contact gets each automation's text once per occasion (so once a year). If the day passes before it can
go out (quiet hours all day, the worker was off), it's skipped: no late birthday wishes.

The campaign worker runs it (run_automations) on every pass; matching contacts is done at most once a minute.
"""
import calendar
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.utils import timezone

from contacts.models import Contact

from .models import Automation, AutomationSend, AutomationStep

logger = logging.getLogger(__name__)

SCAN_EVERY = timedelta(minutes=1)
SEND_BATCH = 25
DEFAULT_SEND_TIME = time(10, 0)
EARLIEST_SEND_TIME, LATEST_SEND_TIME = time(8, 0), time(20, 0)     # inside every state's texting hours
MAX_DAYS_BEFORE = 90

# Dates on the lead's quote request (the vendor data kept in the contact's "detail" field)
QUOTE_PREFIX = "quote:"
QUOTE_BIRTH_DATE = "quote:birth_date"
QUOTE_POLICY_EXPIRATION = "quote:policy_expiration"
QUOTE_COLUMNS = {
    QUOTE_BIRTH_DATE: "Date of Birth · quote request",
    QUOTE_POLICY_EXPIRATION: "Policy Expiration · quote request",
}
NOT_DATE_COLUMNS = {"detail"}                     # raw vendor JSON: read through the quote-request columns above

MAX_STEPS = 5

DEFAULT_AUTOMATIONS = [
    {"name": "Birthday wishes", "kind": "birthday",
     "reply_instructions": "This was a birthday wish. If they reply, thank them warmly and keep it short and friendly. "
                           "Don't offer a call, a quote or anything for sale unless they ask for it.",
     "steps": [
        (0, "Happy birthday, {{ first_name }}! Wishing you a wonderful year ahead from all of us at "
            "{{ business_name }}."),
    ]},
    {"name": "Policy renewal reminder", "kind": "renewal",
     "reply_instructions": "This was a reminder that their policy renews soon. If they're interested or ask about "
                           "rates, offer a quick call with a licensed agent to compare options. If they're happy with "
                           "their current policy, accept that politely and don't push.",
     "steps": [
        (30, "Hi {{ first_name }}, it's {{ business_name }}. Your policy renews in {{ month }}. Want an agent to "
             "check for a better rate first? Reply YES"),
        (7, "Hi {{ first_name }}, quick reminder from {{ business_name }}: your policy renews soon. Want a licensed "
            "agent to compare rates with you? Reply YES"),
        (0, "Hi {{ first_name }}, your policy renewal is due. It's not too late to compare rates. Want a quick call "
            "from an agent? Reply YES"),
    ]},
]


# ---------------------------------------------------------------------------
# Reading the dates
# ---------------------------------------------------------------------------

_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%Y/%m/%d")


def _parse(value) -> tuple[date, bool] | None:
    """A date and whether its day is known: "12/11/1965", "2027-03-15", "03/2027" (month only), or the quote
    request's {"year": 2027, "month": 3} / {"day": 11, "month": 12, "year": 1965}."""
    try:
        if isinstance(value, dict):
            year, month = int(value.get("year")), int(value.get("month"))
            day = value.get("day")
            return date(year, month, int(day) if day else 1), bool(day)
        text = str(value or "").strip()
        if not text or len(text) > 40:
            return None
        for fmt in _FORMATS:
            try:
                return datetime.strptime(text, fmt).date(), True
            except ValueError:
                continue
        m = re.fullmatch(r"(\d{1,2})[/-](\d{4})", text) or re.fullmatch(r"(\d{4})[/-](\d{1,2})", text)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            year, month = (b, a) if a <= 12 else (a, b)
            return date(year, month, 1), False
    except (TypeError, ValueError):
        return None
    return None


def _quote_request(contact) -> dict:
    """The lead's original quote request (the vendor data kept on the contact), if any."""
    raw = (contact.custom_fields or {}).get("detail")
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _quote_date(contact, column: str) -> tuple[date, bool] | None:
    request = _quote_request(contact)
    if column == QUOTE_BIRTH_DATE:
        return _parse((request.get("person") or {}).get("birthDate"))
    if column == QUOTE_POLICY_EXPIRATION:
        dates = [found for key, value in request.items()            # autoPolicy, homePolicy...: the soonest
                 if isinstance(value, dict) and key.lower().endswith("policy")
                 and (found := _parse(value.get("insuranceExpiration")))]
        return min(dates) if dates else None
    return None


def date_of(contact, column: str) -> tuple[date, bool] | None:
    """The date in this contact's column (and whether its day is known), or None."""
    if not column:
        return None
    if column.startswith(QUOTE_PREFIX):
        return _quote_date(contact, column)
    return _parse((contact.custom_fields or {}).get(column))


def _in_year(d: date, year: int) -> date:
    return date(year, d.month, min(d.day, calendar.monthrange(year, d.month)[1]))     # Feb 29 -> Feb 28


def _base_date(automation, contact) -> date | None:
    found = date_of(contact, automation.date_field)
    return found[0] if found else None


def next_occasion(automation, contact, today: date, days_before: int = 0) -> date | None:
    """This year's (or next year's) date whose text (sent `days_before` days ahead) can still go out on time, in the
    contact's own dates. Never before the date itself: a policy expiring next March isn't texted this March."""
    base = _base_date(automation, contact)
    if base is None:
        return None
    earliest = today + timedelta(days=days_before)
    for year in (earliest.year, earliest.year + 1):
        occasion = _in_year(base, year)
        if occasion >= earliest and occasion >= base:
            return occasion
    return None


def occasion_due(automation, contact, today: date, days_before: int = 0) -> date | None:
    """The occasion whose text (sent `days_before` days ahead) goes out today (contact's own date), or None."""
    occasion = next_occasion(automation, contact, today, days_before)
    if occasion and occasion - timedelta(days=days_before) == today:
        return occasion
    return None


# ---------------------------------------------------------------------------
# Which columns hold dates
# ---------------------------------------------------------------------------

def _label(key: str, labels: dict) -> str:
    if key in QUOTE_COLUMNS:
        return QUOTE_COLUMNS[key]
    label = (labels.get(key) or "").strip()
    return label if label and label != key else key.replace("_", " ").capitalize()


def column_kind(key: str) -> str:
    """"birthday" for a birth date column (the cake icon), "renewal" for an expiration/renewal one, else "date"."""
    if re.search(r"birth|dob", key or "", re.I):
        return "birthday"
    if re.search(r"expir|renew|policy", key or "", re.I):
        return "renewal"
    return "date"


def date_columns(org, keep: str = "") -> list[dict]:
    """The contact columns holding dates (most of their filled-in values read as dates), with how many opted-in
    contacts have one, most first: [{"key", "label", "count", "kind"}]. `keep` is always listed (the current one)."""
    from contacts.models import ContactField
    labels = dict(ContactField.objects.filter(organization=org).values_list("key", "label"))
    filled, dated = {}, {}
    for contact in (Contact.objects.filter(organization=org, sms_status=Contact.SMSStatus.OPTED_IN)
                    .only("id", "custom_fields").iterator()):
        for key, value in (contact.custom_fields or {}).items():
            if key in NOT_DATE_COLUMNS or value in (None, ""):
                continue
            filled[key] = filled.get(key, 0) + 1
            if _parse(value):
                dated[key] = dated.get(key, 0) + 1
        for key in QUOTE_COLUMNS:
            if _quote_date(contact, key):
                dated[key] = dated.get(key, 0) + 1
    keys = [k for k, n in dated.items() if k in QUOTE_COLUMNS or n * 2 >= filled.get(k, n)]
    if keep and keep not in keys:
        keys.append(keep)
    columns = [{"key": k, "label": _label(k, labels), "count": dated.get(k, 0), "kind": column_kind(k)} for k in keys]
    return sorted(columns, key=lambda c: (-c["count"], c["label"].lower()))


def column_label(org, key: str) -> str:
    from contacts.models import ContactField
    return _label(key, dict(ContactField.objects.filter(organization=org, key=key).values_list("key", "label")))


# ---------------------------------------------------------------------------
# The text
# ---------------------------------------------------------------------------

def render_automation_message(automation, contact, occasion: date | None, template: str | None = None) -> str:
    """The text for this contact: the date tags first ({{ month }} "March", {{ date }} "March 15", or just "March"
    when only the month is known), then every campaign tag ({{ first_name }}...) and the STOP line."""
    from .services import render_campaign_message
    text = template or ""
    found = date_of(contact, automation.date_field)
    month = calendar.month_name[occasion.month] if occasion else ""
    exact_day = bool(found and found[1])
    tags = {"month": month, "renewal_month": month,
            "date": f"{month} {occasion.day}" if occasion and exact_day else month}
    for tag, value in tags.items():
        text = re.sub(r"\{\{\s*" + tag + r"\s*\}\}", value, text, flags=re.IGNORECASE)
    return render_campaign_message(template=text, contact=contact, organization=automation.organization)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def _local_now(contact, org, now):
    from scheduling.calls import lead_timezone
    return now.astimezone(ZoneInfo(lead_timezone(contact, org)))


def _audience(automation):
    """Who it can go to: opted-in contacts (only those in its lists, if it has any)."""
    qs = Contact.objects.filter(organization=automation.organization, sms_status=Contact.SMSStatus.OPTED_IN)
    if automation.pk and automation.lists.exists():
        qs = qs.filter(lists__in=automation.lists.all()).distinct()
    return qs.only("id", "organization_id", "phone", "first_name", "last_name", "custom_fields", "sms_status")


def _steps(automation) -> list:
    return list(automation.steps.all())


def scan(automation, now=None) -> int:
    """Line up the texts whose day it is (each contact's own date), for each of its steps. Returns how many."""
    now = now or timezone.now()
    org = automation.organization
    steps = _steps(automation)
    added = 0
    for contact in _audience(automation).iterator():
        today = _local_now(contact, org, now).date()
        for step in steps:
            occasion = occasion_due(automation, contact, today, step.days_before)
            if occasion is None:
                continue
            try:
                with transaction.atomic():
                    AutomationSend.objects.create(automation=automation, step=step, contact=contact,
                                                  occasion=occasion, send_on=today)
                added += 1
            except IntegrityError:
                pass                                   # already lined up (or sent) for this occasion
    Automation.objects.filter(pk=automation.pk).update(last_scan_at=now)
    automation.last_scan_at = now
    return added


def _sender(automation):
    from messaging.models import PhoneNumber
    number = automation.phone_number
    if number is not None and number.is_active:
        return number
    return (PhoneNumber.objects.filter(organization=automation.organization, is_active=True)
            .order_by("-is_default", "id").first())


def _skip(row, reason):
    AutomationSend.objects.filter(pk=row.pk, status=AutomationSend.Status.PENDING).update(
        status=AutomationSend.Status.SKIPPED, skip_reason=reason[:255])


def send_due(automation, now=None, limit=SEND_BATCH) -> int:
    """Send the lined-up texts whose time has come (send time reached, quiet hours over). Returns how many went."""
    from compliance.services import can_send_marketing
    from core.testmode import for_lead, time_limits_off
    from messaging.models import Conversation, Message
    from messaging.services import send_message

    from .services import can_text_now
    now = now or timezone.now()
    org = automation.organization
    sent = 0
    pending = (AutomationSend.objects.filter(automation=automation, status=AutomationSend.Status.PENDING)
               .select_related("contact", "step").order_by("id")[:limit * 4])
    for row in pending:
        if sent >= limit:
            break
        contact = row.contact
        with for_lead(contact):                        # a local TEST_NUMBERS phone: no time limits
            local = _local_now(contact, org, now)
            if local.date() > row.send_on:
                _skip(row, "Its day passed before it could go out (texting hours, or the campaign worker was off)")
                continue
            if not time_limits_off() and local.time() < automation.send_time:
                continue                               # later today
            if not can_send_marketing(contact):
                _skip(row, "Opted out" if contact.sms_status == Contact.SMSStatus.OPTED_OUT
                      else "No SMS consent on file")
                continue
            if automation.stop_on_reply and _replied_since_earlier_text(row):
                _skip(row, "They replied to an earlier text for this date")
                continue
            if not can_text_now(contact, org, now):
                continue                               # quiet hours where they are: later today
            sender = _sender(automation)
            if sender is None:
                _skip(row, "No active phone number to send from")
                continue
            body = render_automation_message(automation, contact, row.occasion, row.step.message_template)
            # Claim it first, so two workers never send the same text
            if not AutomationSend.objects.filter(pk=row.pk, status=AutomationSend.Status.PENDING).update(
                    status=AutomationSend.Status.SENT, sent_at=now, body=body):
                continue
            try:
                conversation, _ = Conversation.objects.get_or_create(
                    organization=org, contact=contact, phone_number=sender,
                    defaults={"status": Conversation.Status.OPEN})
                if conversation.last_campaign_id:
                    # This text is now our latest outreach: replies follow the normal AI settings (and this
                    # automation's reply instructions), not an older campaign's (AI off, a custom playbook...)
                    Conversation.objects.filter(pk=conversation.pk).update(last_campaign=None)
                    conversation.last_campaign = None
                msg = send_message(conversation=conversation, body=body, user=automation.created_by,
                                   sender_type=Message.SenderType.CAMPAIGN)
                AutomationSend.objects.filter(pk=row.pk).update(message=msg)
                sent += 1
            except Exception as exc:
                logger.warning("Automation %s text to contact %s failed: %s", automation.id, contact.id, exc)
                AutomationSend.objects.filter(pk=row.pk).update(status=AutomationSend.Status.FAILED,
                                                                skip_reason=str(exc)[:255])
    return sent


def _replied_since_earlier_text(row) -> bool:
    """Did the contact text back after an earlier text of this automation for the same date? (Then the later
    reminders aren't needed: an agent or Gemma is talking with them.)"""
    from messaging.models import Message
    first = (AutomationSend.objects.filter(automation_id=row.automation_id, contact_id=row.contact_id,
                                           occasion=row.occasion, status=AutomationSend.Status.SENT)
             .exclude(pk=row.pk).order_by("sent_at").values_list("sent_at", flat=True).first())
    return bool(first) and Message.objects.filter(
        conversation__contact_id=row.contact_id, direction=Message.Direction.INBOUND, created_at__gt=first).exists()


def run_automations(now=None) -> int:
    """One pass for every active automation (the campaign worker calls this). Returns how many texts went out."""
    now = now or timezone.now()
    sent = 0
    for automation in (Automation.objects.filter(is_active=True)
                       .select_related("organization", "phone_number", "created_by")):
        try:
            if automation.last_scan_at is None or now - automation.last_scan_at >= SCAN_EVERY:
                scan(automation, now)
            sent += send_due(automation, now)
        except Exception as exc:
            logger.exception("Automation %s failed: %s", automation.id, exc)
    return sent


# ---------------------------------------------------------------------------
# For the pages
# ---------------------------------------------------------------------------

def upcoming(automation, days: int = 30, now=None, limit: int = 50) -> tuple[list[dict], int]:
    """The texts this automation sends in the next `days` days, soonest first: [{contact, step, send_on, occasion,
    in_days, done}], and how many in all."""
    now = now or timezone.now()
    org = automation.organization
    steps = _steps(automation)
    rows = []
    for contact in _audience(automation).iterator():
        today = _local_now(contact, org, now).date()
        for step in steps:
            occasion = next_occasion(automation, contact, today, step.days_before)
            if occasion is None:
                continue
            send_on = occasion - timedelta(days=step.days_before)
            if (send_on - today).days < days:
                rows.append({"contact": contact, "step": step, "send_on": send_on, "occasion": occasion,
                             "in_days": (send_on - today).days})
    rows.sort(key=lambda r: (r["send_on"], r["contact"].first_name or "", -r["step"].days_before))
    shown = rows[:limit]
    statuses = {(step_id, contact_id, occasion): status for step_id, contact_id, occasion, status in
                AutomationSend.objects.filter(automation=automation, occasion__in={r["occasion"] for r in shown},
                                              contact_id__in=[r["contact"].id for r in shown])
                .values_list("step_id", "contact_id", "occasion", "status")}
    for r in shown:
        r["status"] = statuses.get((r["step"].id, r["contact"].id, r["occasion"]))   # None: not lined up yet
        r["done"] = r["status"] == AutomationSend.Status.SENT
    return shown, len(rows)


def coverage(automation) -> int:
    """How many opted-in contacts have the date this automation needs."""
    return sum(1 for c in _audience(automation).iterator() if _base_date(automation, c))


def ensure_default_automations(org, user=None) -> None:
    """A workspace starts with the two automations, switched off, ready to edit and turn on."""
    if Automation.objects.filter(organization=org).exists():
        return
    # Your own columns first (e.g. "birthdate"), then the quote request's
    columns = sorted(date_columns(org), key=lambda c: (c["key"].startswith(QUOTE_PREFIX), -c["count"]))
    for spec in DEFAULT_AUTOMATIONS:
        spec = dict(spec)
        kind, steps = spec.pop("kind"), spec.pop("steps")
        found = next((c["key"] for c in columns if c["kind"] == kind and c["count"]), None)
        spec["date_field"] = found or ("birthdate" if kind == "birthday" else "policy_expiration")
        automation = Automation.objects.create(organization=org, created_by=user, send_time=DEFAULT_SEND_TIME, **spec)
        AutomationStep.objects.bulk_create([AutomationStep(automation=automation, days_before=days, message_template=text)
                                            for days, text in steps])

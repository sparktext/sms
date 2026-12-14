"""A lead who says they'll call us ("Don't call us, we'll call you", "can I call you?", "what's your number?").

- Gemma's reply gives them the number to call and when someone answers (ai/pipeline.py: _will_call_plan).
- The chat gets a note and the lead's agent a Slack alert with the lead's number, so they know who's calling when the
  phone rings (on_lead_text, called by the SMS webhooks).

The number we give (our_number): Settings -> Company Profile -> Support / Contact Phone; if that's empty, the number
our own texts in this chat told them to call; if there's none either, the one in the AI knowledge. Never the number we
text from (nobody answers calls there) and never a made-up one: with no number at all, Gemma doesn't tell them to call.
"""
import logging
import re
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

WILL_CALL, ASKS_NUMBER = "will_call", "asks_number"
ALERT_EVERY = timedelta(hours=12)                 # one note and alert, however many times they say it
NOTE_START = "📞 Watch for a call from"

_WHEN = (r"(back|later|soon|today|tonight|tomorrow|tmrw|when|once|if|after|at|around|in|on|this|next|first|monday|tuesday|"
         r"wednesday|thursday|friday|saturday|sunday)")
_WILL_CALL_RE = re.compile(
    r"\b(i|we)\s*('?ll|\s+will|\s*('?m|\s+am|'?re|\s+are)\s+(going\s+to|gonna)|\s+can|\s+would\s+rather|'d\s+rather)\s+"
    r"(just\s+)?((call|phone|ring)\s+(you|u|y'?all)\b|(call|phone|ring)(\s+" + _WHEN + r"\b|\W*$)|"
    r"give\s+(you|u|y'?all)\s+(guys\s+)?a\s+(call|ring)\b)|"
    r"\blet\s+(me|us)\s+(call|phone|ring)\s+(you|u)\b", re.I)
_ASKS_NUMBER_RE = re.compile(
    r"\b(can|could|may|should|do|how\s+(do|can))\s+i\s+(just\s+)?(call|phone|ring)\s*(you|u|y'?all|the\s+office|your\s+office|"
    r"someone|an\s+agent|in|now|today|tomorrow|\W*$)\b|"
    r"\b(can|could|may|should)\s+i\s+(just\s+)?(call|phone|ring)\W*$|"
    r"\bwhat(\s+is|'?s)?\s+(your|the|ur|a\s+good)\s+((best|phone|callback|call\s+back|office|direct|contact|telephone)\s+)*number\b|"
    r"\b(what|which|a|the|your|ur|phone)\s+number\s+(to\s+call|(do|can|should)\s+i\s+call|i\s+(can|should)\s+call)\b|"
    r"\b(do\s+(you|u)\s+have|is\s+there|send\s+me|give\s+me|i\s+need)\s+(a|your|ur|the)\s+(phone\s+|office\s+|contact\s+)?number\b(?!\s+for)", re.I)
# Not when they're turning us down or annoyed: a number would feel pushy
_TURNED_DOWN_RE = re.compile(
    r"\b(not\s+interested|no\s+interest|no\s+thanks?|no\s+thank\s+you|unsubscribe|remove\s+me|leave\s+me|harass\w*|"
    r"police|lawyer|attorney|wrong\s+number|f+u+c+k\w*)\b", re.I)

_NUMBER = r"\+?1?[-.\s]?(?:\(\d{3}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}(?!\d)"
# "Call 4153796901", "call us at (415) 379-6901" in our own texts (not "call Progressive at 800-...")
_CALL_US_AT_RE = re.compile(
    r"\b(?:call|phone|ring|reach)\s+(?:(?:us|me|our\s+office|the\s+office)\s+)?(?:(?:at|on)\s+)?(" + _NUMBER + ")", re.I)
_OTHER_LINE_RE = re.compile(r"\b(fax|claims?|roadside|emergency|progressive|geico|allstate|state\s+farm|carrier)\b[^\n\d]{0,25}$",
                            re.I)


def plain_quotes(text: str) -> str:
    """iPhones type don’t and I’m with a curly apostrophe."""
    return (text or "").replace("’", "'").replace("‘", "'")


def intent(text: str) -> str:
    """WILL_CALL ("we'll call you"), ASKS_NUMBER ("can I call you?", "what's your number?") or "" (neither)."""
    text = plain_quotes(text)
    if _TURNED_DOWN_RE.search(text):
        return ""
    if _ASKS_NUMBER_RE.search(text):
        return ASKS_NUMBER
    return WILL_CALL if _WILL_CALL_RE.search(text) else ""


def ten_digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")[-10:]


def pretty(phone: str) -> str:
    """"+14153796901" -> "415-379-6901" (as it's typed when it isn't a 10-digit number)."""
    digits = re.sub(r"\D", "", phone or "")
    d = digits[-10:]
    if len(digits) == 10 or (len(digits) == 11 and digits[0] == "1"):
        return f"{d[:3]}-{d[3:6]}-{d[6:]}"
    return (phone or "").strip()


def our_number(conversation) -> str:
    """The number to give a lead who wants to call us ("415-379-6901"), or "" when we don't have one."""
    org = conversation.organization
    typed = (getattr(org, "support_phone", "") or "").strip()
    if len(re.sub(r"\D", "", typed)) >= 10:
        return pretty(typed)
    from .models import AIAssistantConfig, Message, PhoneNumber
    not_ours = {ten_digits(n) for n in PhoneNumber.objects.filter(organization=org).values_list("e164", flat=True)}
    not_ours.add(ten_digits(getattr(conversation.contact, "phone", "")))
    if conversation.pk:
        texts = (Message.objects.filter(conversation=conversation, direction=Message.Direction.OUTBOUND)
                 .exclude(sender_type=Message.SenderType.SYSTEM).order_by("-created_at").values_list("body", flat=True)[:30])
        for body in texts:
            for found in _CALL_US_AT_RE.findall(body):
                if ten_digits(found) not in not_ours:
                    return pretty(found)
    config = AIAssistantConfig.objects.filter(organization=org).only("knowledge", "business_description").first()
    for text in ((config.knowledge, config.business_description) if config else ()):
        for m in re.finditer(r"(?<!\d)" + _NUMBER, text or ""):
            if ten_digits(m.group()) not in not_ours and not _OTHER_LINE_RE.search(text[:m.start()]):
                return pretty(m.group())
    return ""


# "Monday-Friday 9:00 AM - 6:00 PM", "Mon to Fri: 9am-6pm" in the AI knowledge
_DAY = r"(mon|tue|wed|thu|fri|sat|sun)[a-z]*"
_CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b\.?"
_OFFICE_HOURS_RE = re.compile(_DAY + r"\s*(?:-|–|to|through)\s*" + _DAY + r"[\s:,]*(?:from\s+)?" + _CLOCK
                              + r"\s*(?:-|–|to)\s*" + _CLOCK, re.I)
_DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday",
              "sat": "Saturday", "sun": "Sunday"}


def _knowledge_hours(org):
    """The office hours in the AI knowledge: ("Monday-Friday", time(9, 0), time(18, 0)), or None."""
    from datetime import time

    from .models import AIAssistantConfig
    config = AIAssistantConfig.objects.filter(organization=org).only("knowledge", "business_description").first()
    for text in ((config.knowledge, config.business_description) if config else ()):
        m = _OFFICE_HOURS_RE.search(text or "")
        if m:
            first, last, *clock = m.groups()
            try:
                start, end = (time(int(h) % 12 + (12 if ap.lower() == "p" else 0), int(mi or 0))
                              for h, mi, ap in (clock[:3], clock[3:]))
            except ValueError:
                return None
            return f"{_DAY_NAMES[first.lower()]}-{_DAY_NAMES[last.lower()]}", start, end
    return None


def answer_hours(conversation) -> str:
    """When someone answers, in the lead's own time: "Monday-Friday 9 AM-6 PM". The office hours in the AI knowledge,
    else the team call hours (Settings), unless those are still the 8 AM-9 PM every workspace starts with: that's when
    calling is legal, not when the office is open. "" when we don't know."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from core.timezones import org_timezone
    from scheduling import calls
    org = conversation.organization
    found = _knowledge_hours(org)
    if not found:
        start, end = calls.call_hours(org)
        if (start, end) == (calls.CALLING_START, calls.CALLING_END):
            return ""
        found = (calls._days_text(org), start, end)
    days, start, end = found
    ours, theirs = ZoneInfo(org_timezone(org)), ZoneInfo(calls.lead_timezone(conversation.contact, org))
    today = timezone.now().astimezone(ours).date()
    local = [datetime.combine(today, t, tzinfo=ours).astimezone(theirs) for t in (start, end)]
    moved = local[0].utcoffset() != datetime.combine(today, start, tzinfo=ours).utcoffset()
    return f"{days} {calls.fmt_clock(local[0])}-{calls.fmt_clock(local[1])}{' your time' if moved else ''}"


def on_lead_text(conversation, message) -> None:
    """A lead texted: if they're going to call us, a note in the chat and a Slack alert for their agent."""
    from .models import Message
    said = intent(message.body)
    if not said:
        return
    from messaging.ai.pipeline import _asks_for_call
    if _asks_for_call(plain_quotes(message.body)):
        return                                        # "can you call me?": that's a call for us to make
    if Message.objects.filter(conversation=conversation, sender_type=Message.SenderType.SYSTEM,
                              body__startswith=NOTE_START, created_at__gte=timezone.now() - ALERT_EVERY).exists():
        return
    from contacts.reminders import lead_agent
    from core import slack
    from scheduling.calls import post_chat_note
    contact, org = conversation.contact, conversation.organization
    number, name = our_number(conversation), slack.lead_name(contact)
    first = (contact.first_name or "").strip() or "The lead"
    they = f"{first} said they'll call" if said == WILL_CALL else f"{first} asked for a number to call"
    phone = f"+1 {pretty(contact.phone)}" if re.match(r"^\+1\d{10}$", contact.phone or "") else contact.phone
    missing = "" if number else ("No phone number to give them: add yours in Settings → Company Profile, and text it "
                                 "to them now.")
    post_chat_note(conversation, f"{NOTE_START} {phone}: {they}.{' ' + missing if missing else ''}")
    agent, _ = lead_agent(contact)
    quote = " ".join((message.body or "").split())[:200]
    slack.notify(org, "lead_will_call",
                 f"📞 {name} {'says they will call' if said == WILL_CALL else 'asked for a number to call'}",
                 [f"Watch for a call from {phone}", f"“{quote}”",
                  f"Agent: {slack.person(agent)}" if agent else "Nobody has this lead yet", missing],
                 f"/inbox/{conversation.id}/", "Open the chat")

"""
Follow-ups ("Relaunch") for a normal campaign, after its first send is done.

The plan (US insurance leads, from the SMS Lead Follow-Up research):
  Day 0 = the first campaign, then Day 1, Day 4, Day 9 (gaps of 1, 3, 5 days) and one reactivation on Day 45.
  Lifetime: 5 texts per silent lead. Follow-ups only go out 8 AM-9 PM in the lead's own time (federal TCPA).
  Stop triggers: any reply, an opt-out, a stage that means a person took over (talked, quoted, sold, not
  interested...), a failed text, or 90 days since the lead asked (their consent runs out).

Each follow-up day is its own campaign (parent = the first one), built on that day from the first campaign's
leads that are still silent, so every day drops whoever replied, opted out or was called since. Each lead gets the
text in the hour picked at Relaunch (in their own time zone, or one chosen zone), spread over the first 10 minutes.
Everything is checked again right before each text goes out.

Continuous campaigns (texting each lead as it comes in / turns N days old) have the same plan, but each lead's
Day 0 is the day *that lead* got the first text. Each follow-up day is one campaign that stays open (parent = the
continuous one); every few minutes the worker adds the leads whose day it is (run_continuous_followups).
Their follow-ups only go out on working days: Mon-Fri, or the campaign's own schedule days when it has a schedule.
A follow-up that lands on another day (a weekend) goes out on the next working day.
"""
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from compliance.services import can_send_marketing
from contacts.models import Contact

from .models import Campaign, CampaignFollowUp, CampaignRecipient

logger = logging.getLogger(__name__)

CONSENT_DAYS = 90                   # a lead's opt-in is good for 90 days after they ask
SEND_SPREAD = timedelta(minutes=10)  # every text of an hour goes out in its first 10 minutes
FEDERAL_HOURS = (8, 21)              # federal TCPA: 8 AM-9 PM in the lead's own time
MAX_ROLL_DAYS = 3                    # a text that missed its hour (worker down) waits at most this many days
HOURS = list(range(8, 18))           # 8-9 AM ... 5-6 PM
BEST_HOURS = {12: "Lunch: most opens & replies", 17: "Evening: after work, people reply"}
DEFAULT_HOUR = 12
ZONES = [
    ("", "Each lead's own time zone (recommended)"),
    ("America/New_York", "Eastern (ET)"),
    ("America/Chicago", "Central (CT)"),
    ("America/Denver", "Mountain (MT)"),
    ("America/Phoenix", "Arizona (no DST)"),
    ("America/Los_Angeles", "Pacific (PT)"),
    ("America/Anchorage", "Alaska (AKT)"),
    ("Pacific/Honolulu", "Hawaii (HT)"),
]
ZONE_VALUES = {z for z, _ in ZONES}

# Stages where a person has taken over or the lead said no: no more automated texts
STOP_STAGES = {"Talked", "Qualified", "Not Qualified", "Quote Sent", "Quoted - Not Interested", "Sold", "Won", "Lost"}

# Default plan: (day, job, text). The opt-out line is added when it's sent.
DEFAULT_STEPS = [
    (1, "Make replying easy",
     "Hi {{ first_name }}, {{ business_name }} here about the {{ insurance_type }} insurance quote you asked for "
     "{{ asked_ago }}. Is morning or evening better for a quick 5-min call?"),
    (4, "One useful fact",
     "{{ first_name }}, most people we quote save with bundle or safe-driver discounts. Want a licensed agent to "
     "check which ones you qualify for? Just reply YES."),
    (9, "Close the loop",
     "Hi {{ first_name }}, I haven't been able to reach you about your {{ insurance_type }} quote, so I'll close "
     "this out. If you still want help, just reply YES."),
    (45, "Reactivation",
     "Hi {{ first_name }}, {{ business_name }} here. You asked about {{ insurance_type }} insurance {{ asked_ago }}. "
     "Rates change often: want a fresh quote? Reply YES."),
]
JOBS = {i + 1: job for i, (_d, job, _t) in enumerate(DEFAULT_STEPS)}

ET = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

def can_relaunch(campaign) -> bool:
    """Only a normal campaign's first send, once it's done (not a follow-up itself, not continuous)."""
    return (campaign.kind == Campaign.Kind.STANDARD and campaign.parent_id is None
            and campaign.status == Campaign.Status.COMPLETED and bool(campaign.started_at))


def ensure_plan(campaign) -> list[CampaignFollowUp]:
    """The campaign's 4 follow-up rows, created with the defaults the first time."""
    rows = list(campaign.followups.all())
    have = {r.position for r in rows}
    missing = [CampaignFollowUp(campaign=campaign, position=i + 1, day=day, message_template=text)
               for i, (day, _job, text) in enumerate(DEFAULT_STEPS) if i + 1 not in have]
    if missing:
        CampaignFollowUp.objects.bulk_create(missing, ignore_conflicts=True)
        rows = list(campaign.followups.all())
    return rows


def first_texted(campaign):
    """The first campaign's leads who actually got the first text (sent or delivered)."""
    return campaign.recipients.filter(
        status__in=[CampaignRecipient.Status.SENT, CampaignRecipient.Status.DELIVERED])


def day_zero(campaign) -> date:
    """The day of the first text, in Eastern time (the plan's calendar)."""
    return timezone.localtime(campaign.started_at, ET).date()


def oldest_lead(campaign) -> tuple[int, date | None]:
    """(days old on day 0, the day they asked) of the oldest lead who got the first text."""
    from .services import lead_received_on
    start = day_zero(campaign)
    oldest_day, oldest_age = None, 0
    for contact in Contact.objects.filter(
            id__in=first_texted(campaign).values("contact_id")).only("custom_fields", "created_at")[:5000]:
        asked = lead_received_on(contact)
        if asked is None:
            continue
        age = (start - asked).days
        if oldest_day is None or age > oldest_age:
            oldest_day, oldest_age = asked, age
    return max(0, oldest_age), oldest_day


def max_day(campaign) -> int:
    """The last follow-up day allowed: 90 days after the oldest lead asked, counted from day 0."""
    age, _asked = oldest_lead(campaign)
    return CONSENT_DAYS - age


def validate_days(campaign, rows: list[dict], limit: int | None = None, lead_age: int | None = None) -> dict[int, str]:
    """Errors by position for the enabled rows: a whole day from 1 to the 90-day limit, each after the one before.

    lead_age: a continuous campaign being set up (no leads yet): its leads are this many days old on Day 0."""
    if lead_age is not None:
        limit, asked = CONSENT_DAYS - lead_age, None
    else:
        limit = max_day(campaign) if limit is None else limit
        _age, asked = oldest_lead(campaign)
    errors, last = {}, 0
    for row in sorted(rows, key=lambda r: r["position"]):
        if not row.get("enabled"):
            continue
        day = row.get("day")
        if not isinstance(day, int):
            errors[row["position"]] = "Enter a whole number of days."
        elif day < 1:
            errors[row["position"]] = "Follow-ups start on Day 1 (Day 0 is the first text)."
        elif day > limit and lead_age is not None:
            errors[row["position"]] = (
                f"You can't use Day {day}. You can't text a lead more than {CONSENT_DAYS} days after they opt in, "
                f"because their consent expires. These leads are {lead_age} days old when they get the first text, "
                f"so the latest day you can use is Day {max(0, limit)}.")
        elif day > limit:
            when = f" on {asked:%b} {asked.day}" if asked else ""
            errors[row["position"]] = (
                f"You can't use Day {day}. You can't text a lead more than {CONSENT_DAYS} days after they opt in, "
                f"because their consent expires. The oldest lead in this campaign asked{when}, so the latest "
                f"day you can use is Day {max(0, limit)}.")
        elif day <= last:
            errors[row["position"]] = f"Pick a day after Day {last}: leads get at most one text a day."
        elif not (row.get("message_template") or "").strip():
            errors[row["position"]] = "Write the text for this day."
        if isinstance(day, int) and row["position"] not in errors:
            last = day
    return errors


# ---------------------------------------------------------------------------
# Who still gets texts
# ---------------------------------------------------------------------------

def _sequence_ids(root) -> list[int]:
    return [root.id, *root.followup_runs.values_list("id", flat=True)]


def stop_reason(contact, root, on: date | None = None) -> str:
    """Why this lead gets no more follow-ups (a reply, opt-out, stage, failed text, 90 days), or ""."""
    from messaging.models import Message

    from .services import lead_received_on
    if not can_send_marketing(contact):
        return ("Opted out (STOP received)" if contact.sms_status == Contact.SMSStatus.OPTED_OUT
                else "No active opt-in consent on file")
    if Message.objects.filter(conversation__contact=contact, direction=Message.Direction.INBOUND,
                              created_at__gte=root.started_at).exists():
        return "Replied: a person takes it from here"
    stage = str((contact.custom_fields or {}).get("stage") or "").strip()
    if stage in STOP_STAGES:
        return f"Lead stage is {stage}"
    if CampaignRecipient.objects.filter(campaign_id__in=_sequence_ids(root), contact=contact,
                                        status=CampaignRecipient.Status.FAILED).exists():
        return "An earlier text to this number failed"
    asked = lead_received_on(contact)
    on = on or timezone.localdate()
    if asked and (on - asked).days > CONSENT_DAYS:
        return f"More than {CONSENT_DAYS} days since they asked: consent expired"
    return ""


def federal_ok(contact, root, now) -> bool:
    """Federal TCPA only (8 AM-9 PM in the lead's own time zone). State texting-hour rules don't apply to follow-ups."""
    from core.testmode import time_limits_off
    if time_limits_off():
        return True
    from scheduling.calls import lead_timezone
    try:
        zone = lead_timezone(contact, root.organization)
    except Exception:
        zone = "America/New_York"
    local = timezone.localtime(now, ZoneInfo(zone))
    return FEDERAL_HOURS[0] <= local.hour < FEDERAL_HOURS[1]


# ---------------------------------------------------------------------------
# When each lead gets it
# ---------------------------------------------------------------------------

def lead_zone(contact, root) -> str:
    if root.followup_zone:
        return root.followup_zone
    from scheduling.calls import lead_timezone
    try:
        return lead_timezone(contact, root.organization)
    except Exception:
        return "America/New_York"


def window(zone: str, day: date, hour: int) -> tuple[datetime, datetime]:
    """The send hour on that day in that zone: (start, end)."""
    start = datetime.combine(day, time(hour, 0), tzinfo=ZoneInfo(zone))
    return start, start + timedelta(hours=1)


WORKDAYS = frozenset(range(5))       # Mon-Fri


def followup_weekdays(root) -> frozenset:
    """The days a continuous campaign's follow-ups may go out: its schedule's days, else Mon-Fri."""
    from .send_window import has_window
    if has_window(root):
        return frozenset(int(d) for d in root.send_weekdays)
    return WORKDAYS


def next_workday(day: date, weekdays) -> date:
    """That day if follow-ups go out on it, else the next day they do (Sat/Sun -> Monday)."""
    for _ in range(7):
        if day.weekday() in weekdays:
            return day
        day += timedelta(days=1)
    return day


def next_slot(zone: str, day: date, hour: int, now: datetime, weekdays) -> tuple[datetime, datetime]:
    """The follow-up hour on that day, moved to the next working day, and past `now` if that hour has gone by."""
    day = next_workday(day, weekdays)
    start, end = window(zone, day, hour)
    while end <= now:
        day = next_workday(day + timedelta(days=1), weekdays)
        start, end = window(zone, day, hour)
    return start, end


def workdays_between(first: date, last: date, weekdays) -> int:
    """How many working days come after `first`, up to and including `last`."""
    return sum(1 for i in range(1, (last - first).days + 1) if (first + timedelta(days=i)).weekday() in weekdays)


def _lead_day0(first_recipient, root, zone: str) -> date:
    sent = first_recipient.sent_at or root.started_at
    return timezone.localtime(sent, ZoneInfo(zone)).date()


def due_on(root, step) -> date:
    """The (Eastern) day a follow-up day is built: day 0 + its day."""
    return day_zero(root) + timedelta(days=step.day)


def spread(items: list[CampaignRecipient]) -> None:
    """Texts that share a start time go out evenly over the first 10 minutes of the hour."""
    groups: dict[datetime, list[CampaignRecipient]] = {}
    for r in items:
        groups.setdefault(r.send_after, []).append(r)
    for start, group in groups.items():
        step = SEND_SPREAD / max(1, len(group))
        for i, r in enumerate(group):
            r.send_after = start + step * i


# ---------------------------------------------------------------------------
# Building a follow-up day (worker)
# ---------------------------------------------------------------------------

def build_followup_run(root, step, now=None) -> Campaign:
    """Today's follow-up: a campaign with the first campaign's leads that are still silent."""

    from .services import business_name_of, render_campaign_message, saw_opt_out
    now = now or timezone.now()
    hour = root.followup_hour or DEFAULT_HOUR
    with transaction.atomic():
        step = CampaignFollowUp.objects.select_for_update().get(pk=step.pk)
        if step.run_id:
            return step.run
        run = Campaign.objects.create(
            organization=root.organization, created_by=root.created_by, kind=Campaign.Kind.STANDARD,
            parent=root, followup_day=step.day, name=f"{root.name} · Day {step.day}"[:200],
            phone_number=root.phone_number, message_template=step.message_template,
            status=Campaign.Status.SENDING, scheduled_at=now, started_at=now,
            ai_mode=root.ai_mode, ai_campaign_goal=root.ai_campaign_goal,
            ai_qualification_questions=root.ai_qualification_questions,
            ai_special_instructions=root.ai_special_instructions,
        )
        step.run = run
        step.save(update_fields=["run"])

        business = business_name_of(root.organization)
        seen = saw_opt_out(list(first_texted(root).values_list("contact_id", flat=True)), root.organization)
        rows, pending = [], []
        for first in first_texted(root).select_related("contact").order_by("id"):
            contact = first.contact
            zone = lead_zone(contact, root)
            send_day = _lead_day0(first, root, zone) + timedelta(days=step.day)
            start, end = window(zone, send_day, hour)
            while end <= now:                                   # this hour already passed there: next day
                start, end = start + timedelta(days=1), end + timedelta(days=1)
            body = render_campaign_message(step.message_template, contact, root.organization,
                                           business_name=business, today=start.astimezone(ZoneInfo(zone)).date(),
                                           opt_out_seen=contact.pk in seen)
            reason = stop_reason(contact, root, on=send_day)
            r = CampaignRecipient(campaign=run, contact=contact, personalized_body=body)
            if reason:
                r.status, r.skip_reason = CampaignRecipient.Status.SKIPPED, reason
            else:
                r.status, r.send_after, r.send_before = CampaignRecipient.Status.PENDING, start, end
                pending.append(r)
            rows.append(r)
        spread(pending)
        CampaignRecipient.objects.bulk_create(rows, batch_size=500)
        run.total_recipients = len(rows)
        run.skipped_count = len(rows) - len(pending)
        if not pending:
            run.status, run.completed_at = Campaign.Status.COMPLETED, now
        run.save(update_fields=["total_recipients", "skipped_count", "status", "completed_at"])
    logger.info("Follow-up Day %s of campaign #%s: %d to text, %d stopped", step.day, root.id, len(pending),
                len(rows) - len(pending))
    try:
        from .ws_broadcast import broadcast_campaign_list_update
        broadcast_campaign_list_update(run, action="created")
    except Exception:
        pass
    return run


def run_due_followups(now=None) -> int:
    """Worker: build every follow-up day whose day has come. Returns how many were built."""
    now = now or timezone.now()
    today_et = timezone.localtime(now, ET).date()
    built = 0
    roots = Campaign.objects.filter(followups_launched_at__isnull=False, followups_stopped_at__isnull=True,
                                    parent__isnull=True, kind=Campaign.Kind.STANDARD,
                                    ).select_related("organization", "phone_number", "created_by")
    for root in roots:
        for step in root.followups.filter(enabled=True, run__isnull=True).order_by("position"):
            if due_on(root, step) > today_et:
                break
            try:
                build_followup_run(root, step, now)
                built += 1
            except Exception:
                logger.exception("Building follow-up Day %s of campaign #%s failed", step.day, root.id)
            break                                              # one day per pass, and never two days at once
    return built


# ---------------------------------------------------------------------------
# Continuous campaigns: each lead on its own calendar (worker)
# ---------------------------------------------------------------------------

CONTINUOUS_SCAN_EVERY = 60          # seconds between two looks for leads whose follow-up day has come
_continuous_scanned: dict[int, float] = {}


def _step_run(root, step) -> Campaign:
    """The follow-up day's campaign (created the first time it's needed). It stays open for new leads."""
    if step.run_id:
        return step.run
    with transaction.atomic():
        step = CampaignFollowUp.objects.select_for_update().get(pk=step.pk)
        if step.run_id:
            return step.run
        now = timezone.now()
        run = Campaign.objects.create(
            organization=root.organization, created_by=root.created_by, kind=Campaign.Kind.STANDARD,
            parent=root, followup_day=step.day, name=f"{root.name} · Day {step.day}"[:200],
            phone_number=root.phone_number, message_template=step.message_template,
            status=Campaign.Status.SENDING, scheduled_at=now, started_at=now,
            ai_mode=root.ai_mode, ai_campaign_goal=root.ai_campaign_goal,
            ai_qualification_questions=root.ai_qualification_questions,
            ai_special_instructions=root.ai_special_instructions,
        )
        step.run = run
        step.save(update_fields=["run"])
    return run


def queue_continuous_step(root, step, now=None) -> int:
    """Add to this follow-up day the leads of the continuous campaign whose first text was `step.day` days ago.
    Returns how many were lined up to be texted."""
    from .services import business_name_of, refresh_campaign_counts, render_campaign_message, saw_opt_out
    now = now or timezone.now()
    hour = root.followup_hour or DEFAULT_HOUR
    weekdays = followup_weekdays(root)
    oldest = now - timedelta(days=step.day + MAX_ROLL_DAYS + 2 + 7)     # + up to a week moved to a working day
    newest = now - timedelta(days=max(0, step.day - 1))
    firsts = (first_texted(root).filter(sent_at__gte=oldest, sent_at__lt=newest)
              .exclude(contact_id__in=CampaignRecipient.objects.filter(campaign__followup_of=step)
                       .values("contact_id"))
              .select_related("contact").order_by("id"))
    if not firsts.exists():
        return 0
    run = _step_run(root, step)
    if run.message_template != step.message_template:
        run.message_template = step.message_template
        run.save(update_fields=["message_template"])
    business = business_name_of(root.organization)
    seen = saw_opt_out(list(firsts.values_list("contact_id", flat=True)), root.organization)
    rows, pending = [], []
    for first in firsts:
        contact = first.contact
        zone = lead_zone(contact, root)
        # Their day, moved to the next working day when it lands on a weekend (or a day off the schedule)
        send_day = next_workday(_lead_day0(first, root, zone) + timedelta(days=step.day), weekdays)
        today_there = timezone.localtime(now, ZoneInfo(zone)).date()
        if send_day > today_there:
            continue                                            # not their day yet
        start, end = next_slot(zone, send_day, hour, now, weekdays)   # hour passed there: next working day
        body = render_campaign_message(step.message_template, contact, root.organization,
                                       business_name=business, today=start.astimezone(ZoneInfo(zone)).date(),
                                       opt_out_seen=contact.pk in seen)
        r = CampaignRecipient(campaign=run, contact=contact, personalized_body=body)
        reason = stop_reason(contact, root, on=send_day)
        if not reason and workdays_between(send_day, today_there, weekdays) > MAX_ROLL_DAYS:
            reason = "Its follow-up day passed while the campaign was paused"
        if reason:
            r.status, r.skip_reason = CampaignRecipient.Status.SKIPPED, reason
        else:
            r.status, r.send_after, r.send_before = CampaignRecipient.Status.PENDING, start, end
            pending.append(r)
        rows.append(r)
    if not rows:
        return 0
    spread(pending)
    CampaignRecipient.objects.bulk_create(rows, batch_size=500, ignore_conflicts=True)
    Campaign.objects.filter(pk=run.pk).update(total_recipients=run.recipients.count(), status=Campaign.Status.SENDING,
                                              completed_at=None)
    run.refresh_from_db()
    refresh_campaign_counts(run)
    logger.info("Continuous follow-up Day %s of campaign #%s: %d more to text, %d stopped", step.day, root.id,
                len(pending), len(rows) - len(pending))
    try:
        from .ws_broadcast import broadcast_campaign_progress
        broadcast_campaign_progress(run)
    except Exception:
        pass
    return len(pending)


def run_continuous_followups(now=None, force: bool = False) -> int:
    """Worker: for every live continuous campaign with follow-ups on, add the leads whose follow-up day it is
    (once a minute per campaign). Returns how many texts were lined up."""
    import time as _time
    now = now or timezone.now()
    lined_up = 0
    roots = Campaign.objects.filter(kind=Campaign.Kind.CONTINUOUS, parent__isnull=True,
                                    status=Campaign.Status.SENDING, followups_launched_at__isnull=False,
                                    followups_stopped_at__isnull=True).select_related("organization", "phone_number")
    for root in roots:
        last = _continuous_scanned.get(root.id, 0.0)
        if not force and _time.monotonic() - last < CONTINUOUS_SCAN_EVERY:
            continue
        _continuous_scanned[root.id] = _time.monotonic()
        for step in root.followups.filter(enabled=True).select_related("run").order_by("position"):
            try:
                lined_up += queue_continuous_step(root, step, now)
            except Exception:
                logger.exception("Continuous follow-up Day %s of campaign #%s failed", step.day, root.id)
    return lined_up


def save_continuous_plan(root, rows: list[dict], hour: int, zone: str) -> None:
    """The wizard's follow-up plan for a new continuous campaign: the rows, the send hour and zone; on."""
    plan = {r.position: r for r in ensure_plan(root)}
    for row in rows:
        r = plan.get(row["position"])
        if r is None:
            continue
        r.enabled = bool(row["enabled"])
        r.message_template = row["message_template"]
        if isinstance(row["day"], int):
            r.day = row["day"]
        r.save(update_fields=["enabled", "message_template", "day", "updated_at"])
    root.followup_hour, root.followup_zone = hour, zone
    root.followups_launched_at, root.followups_stopped_at = timezone.now(), None
    root.save(update_fields=["followup_hour", "followup_zone", "followups_launched_at", "followups_stopped_at"])


# ---------------------------------------------------------------------------
# Sending (called by process_campaign_batch for follow-up campaigns)
# ---------------------------------------------------------------------------

def roll_missed(run, now) -> None:
    """Texts whose hour passed without going out (closed hours there, worker down) move to that hour the next day,
    up to MAX_ROLL_DAYS late; after that they're dropped."""
    late = CampaignRecipient.objects.filter(campaign=run, status=CampaignRecipient.Status.PENDING,
                                            send_before__lte=now).select_related("contact")
    root = run.parent
    # A continuous campaign's follow-ups only go out on working days: a missed hour moves to the next one
    weekdays = followup_weekdays(root) if root is not None and root.kind == Campaign.Kind.CONTINUOUS else None
    for r in late:
        while r.send_before <= now:
            r.send_after += timedelta(days=1)
            r.send_before += timedelta(days=1)
        if weekdays is not None:
            zone = ZoneInfo(lead_zone(r.contact, root))
            while timezone.localtime(r.send_after, zone).weekday() not in weekdays:
                r.send_after += timedelta(days=1)
                r.send_before += timedelta(days=1)
        # Counted from the day the text was lined up (a continuous campaign's follow-up day keeps adding leads)
        built_on = timezone.localtime(r.created_at or run.created_at, ET).date()
        send_on = timezone.localtime(r.send_after, ET).date()
        late_by = workdays_between(built_on, send_on, weekdays) if weekdays is not None else (send_on - built_on).days
        if late_by > MAX_ROLL_DAYS + 1:
            r.status, r.skip_reason = CampaignRecipient.Status.SKIPPED, "Couldn't be sent in its hour for days"
            r.save(update_fields=["status", "skip_reason"])
        else:
            r.save(update_fields=["send_after", "send_before"])


def skip_reason_now(recip, root, now) -> str:
    """Right before a follow-up text goes out: "" to send it, else why it's skipped (a reply, opt-out, stage...)."""
    return stop_reason(recip.contact, root, on=timezone.localdate(now))


def stop_followups(root) -> int:
    """Stop the plan: no more follow-up days, and today's unsent ones are cancelled."""
    from .services import cancel_campaign
    root.followups_stopped_at = timezone.now()
    root.save(update_fields=["followups_stopped_at"])
    stopped = 0
    for run in root.followup_runs.filter(status__in=[Campaign.Status.SENDING, Campaign.Status.SCHEDULED]):
        stopped += int(cancel_campaign(run))
    return stopped


def asked_ago(asked: date | None, today: date) -> str:
    """When the lead asked, in words, from the day the text goes out: "yesterday", "last week", "last month"..."""
    if not asked:
        return "recently"
    days = (today - asked).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 7:
        return "a few days ago"
    if days < 14:
        return "last week"
    if days < 28:
        return f"{days // 7} weeks ago"
    if days < 60:
        return "last month"
    return f"{min(12, round(days / 30))} months ago" if days < 365 else "over a year ago"


def schedule_summary(root) -> list[dict]:
    """The plan for the page: each row with its date, job and (once built) its run's numbers."""
    rows = ensure_plan(root)
    start = day_zero(root)
    out = []
    for r in rows:
        when = start + timedelta(days=r.day)
        out.append({"row": r, "job": JOBS.get(r.position, ""), "date": when,
                    "date_label": f"{when:%a, %b} {when.day}", "run": r.run, "locked": bool(r.run_id)})
    return out


def silent_count(root) -> int:
    """How many leads of the first send would still get the next follow-up (for the page)."""
    today = timezone.localdate()
    n = 0
    for first in first_texted(root).select_related("contact")[:5000]:
        if not stop_reason(first.contact, root, on=today):
            n += 1
    return n

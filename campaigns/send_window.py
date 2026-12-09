"""A continuous campaign's weekly send window ("Mon-Fri at 10:00 AM, Eastern").

When a continuous campaign is scheduled, queued leads only go out on the chosen weekdays, in the hour that starts at
the chosen time (in the chosen time zone). A lead that comes due outside the window waits for the next one.
Each lead's own texting hours (quiet hours / state rules) still apply inside the window.
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

WINDOW = timedelta(hours=1)
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ZONES = [
    ("America/New_York", "Eastern (ET)"),
    ("America/Chicago", "Central (CT)"),
    ("America/Denver", "Mountain (MT)"),
    ("America/Phoenix", "Arizona (no DST)"),
    ("America/Los_Angeles", "Pacific (PT)"),
    ("America/Anchorage", "Alaska (AKT)"),
    ("Pacific/Honolulu", "Hawaii (HT)"),
]
ZONE_VALUES = {z for z, _ in ZONES}


def has_window(campaign) -> bool:
    return bool(campaign.send_weekdays) and campaign.send_time is not None and bool(campaign.send_zone)


def _zone(campaign) -> ZoneInfo:
    try:
        return ZoneInfo(campaign.send_zone)
    except Exception:
        return ZoneInfo("America/New_York")


def in_window(campaign, now=None) -> bool:
    """True when this campaign may send right now (always true without a schedule)."""
    if not has_window(campaign):
        return True
    local = timezone.localtime(now or timezone.now(), _zone(campaign))
    start = datetime.combine(local.date(), campaign.send_time, tzinfo=local.tzinfo)
    return local.weekday() in campaign.send_weekdays and start <= local < start + WINDOW


def next_window(campaign, now=None):
    """When the next window opens (now if it's open), or None without a schedule."""
    if not has_window(campaign):
        return None
    now = now or timezone.now()
    if in_window(campaign, now):
        return now
    local = timezone.localtime(now, _zone(campaign))
    for ahead in range(0, 8):
        day = local.date() + timedelta(days=ahead)
        start = datetime.combine(day, campaign.send_time, tzinfo=local.tzinfo)
        if day.weekday() in campaign.send_weekdays and start > local:
            return start
    return None


def _clock(t: time) -> str:
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def days_label(days) -> str:
    """[0,1,2,3,4] -> "Mon-Fri", [0,2,4] -> "Mon, Wed, Fri", all -> "Every day"."""
    days = sorted(set(int(d) for d in days if 0 <= int(d) <= 6))
    if len(days) == 7:
        return "Every day"
    if len(days) >= 3 and days == list(range(days[0], days[-1] + 1)):
        return f"{WEEKDAYS[days[0]]}–{WEEKDAYS[days[-1]]}"
    return ", ".join(WEEKDAYS[d] for d in days)


def window_label(campaign) -> str:
    """"Mon–Fri at 10:00 AM Eastern (ET)", or "" without a schedule."""
    if not has_window(campaign):
        return ""
    zone = dict(ZONES).get(campaign.send_zone, campaign.send_zone)
    return f"{days_label(campaign.send_weekdays)} at {_clock(campaign.send_time)} {zone}"


def next_window_label(campaign, now=None) -> str:
    """"Tue, Dec 9 at 10:00 AM Eastern (ET)" for the next window, or ""."""
    start = next_window(campaign, now)
    if start is None:
        return ""
    zone = dict(ZONES).get(campaign.send_zone, campaign.send_zone)
    return f"{start:%a, %b} {start.day} at {_clock(start.time())} {zone}"


def parse(weekdays_raw: str, time_raw: str, zone_raw: str) -> tuple[list[int], time | None, str, str]:
    """From the wizard's form: (weekdays, time, zone, error)."""
    try:
        days = sorted({int(x) for x in (weekdays_raw or "").split(",") if x.strip() != ""})
    except ValueError:
        days = []
    if not days or any(d < 0 or d > 6 for d in days):
        return [], None, "", "Pick at least one day of the week."
    try:
        at = datetime.strptime((time_raw or "").strip(), "%H:%M").time()
    except ValueError:
        return [], None, "", "Pick the time of day to send."
    zone = (zone_raw or "").strip()
    if zone not in ZONE_VALUES:
        return [], None, "", "Pick a time zone."
    return days, at, zone, ""

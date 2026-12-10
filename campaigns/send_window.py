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

# The time zone picker: name, places, then the abbreviation and UTC offset right now (shown with each option).
# US first (incl. territories), then Canada, then every other zone. Any real time zone can be picked.
US_ZONES = [
    ("America/New_York", "Eastern Time", "New York, Florida, Georgia, Ohio"),
    ("America/Chicago", "Central Time", "Chicago, Texas, Illinois, Minnesota"),
    ("America/Denver", "Mountain Time", "Denver, Colorado, Utah, New Mexico"),
    ("America/Phoenix", "Mountain Time, no daylight saving", "Arizona"),
    ("America/Los_Angeles", "Pacific Time", "Los Angeles, California, Washington, Nevada"),
    ("America/Anchorage", "Alaska Time", "Anchorage, Alaska"),
    ("Pacific/Honolulu", "Hawaii Time", "Honolulu, Hawaii"),
    ("America/Puerto_Rico", "Atlantic Time", "Puerto Rico, US Virgin Islands"),
    ("Pacific/Guam", "Chamorro Time", "Guam, Northern Mariana Islands"),
    ("Pacific/Pago_Pago", "Samoa Time", "American Samoa"),
]
CANADA_ZONES = [
    ("America/St_Johns", "Newfoundland Time", "St. John's"),
    ("America/Halifax", "Atlantic Time", "Halifax, Nova Scotia, New Brunswick"),
    ("America/Toronto", "Eastern Time", "Toronto, Ottawa, Montreal"),
    ("America/Winnipeg", "Central Time", "Winnipeg, Manitoba"),
    ("America/Regina", "Central Time, no daylight saving", "Saskatchewan"),
    ("America/Edmonton", "Mountain Time", "Calgary, Edmonton"),
    ("America/Vancouver", "Pacific Time", "Vancouver, British Columbia"),
]
_NAMED = {z: (name, places) for z, name, places in US_ZONES + CANADA_ZONES}


def is_zone(zone: str) -> bool:
    from core.timezones import is_valid_timezone
    return is_valid_timezone(zone)


def _abbr_offset(zone: str, at=None) -> tuple[str, str]:
    """("EST", "UTC−05:00") for this zone at that moment (abbr "" when the zone only has a number)."""
    local = timezone.localtime(at or timezone.now(), ZoneInfo(zone))
    minutes = int(local.utcoffset().total_seconds() // 60)
    hh, mm = divmod(abs(minutes), 60)
    abbr = local.strftime("%Z")
    return ("" if abbr.startswith(("+", "-")) else abbr), f"UTC{'+' if minutes >= 0 else '−'}{hh:02d}:{mm:02d}"


def zone_label(zone: str, at=None) -> str:
    """"Eastern Time · New York, Florida, Georgia, Ohio · EST, UTC−05:00" (other zones: "Europe/London · GMT, ...")."""
    abbr, offset = _abbr_offset(zone, at)
    name, places = _NAMED.get(zone, (zone.replace("_", " "), ""))
    return " · ".join(p for p in (name, places, f"{abbr}, {offset}" if abbr else offset) if p)


def zone_short(zone: str) -> str:
    """For sentences: "Eastern (ET)" for the main US zones, else "Toronto (EST)" / "Kolkata (UTC+05:30)"."""
    if zone in dict(ZONES):
        return dict(ZONES)[zone]
    abbr, offset = _abbr_offset(zone)
    return f"{zone.split('/')[-1].replace('_', ' ')} ({abbr or offset})"


def zone_groups(at=None) -> list[dict]:
    """The picker's option groups: [{"name": "United States", "zones": [(value, label), ...]}, ...]."""
    from core.timezones import all_timezones
    named = set(_NAMED)
    return [
        {"name": "United States", "zones": [(z, zone_label(z, at)) for z, _n, _p in US_ZONES]},
        {"name": "Canada", "zones": [(z, zone_label(z, at)) for z, _n, _p in CANADA_ZONES]},
        {"name": "All other time zones", "zones": [(z, zone_label(z, at)) for z in all_timezones() if z not in named]},
    ]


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
    return f"{days_label(campaign.send_weekdays)} at {_clock(campaign.send_time)} {zone_short(campaign.send_zone)}"


def next_window_label(campaign, now=None) -> str:
    """"Tue, Dec 9 at 10:00 AM Eastern (ET)" for the next window, or ""."""
    start = next_window(campaign, now)
    if start is None:
        return ""
    return f"{start:%a, %b} {start.day} at {_clock(start.time())} {zone_short(campaign.send_zone)}"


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
    if not is_zone(zone):
        return [], None, "", "Pick a time zone."
    return days, at, zone, ""

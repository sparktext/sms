"""
When a continuous campaign's next text goes out (the countdown on its page).

Three kinds of texts can be next:
  - the first text to queued leads: now if they can be texted, else when the weekly window opens or the
    leads' texting hours start (quiet hours / state rules);
  - follow-ups already lined up for a day: the hour they were given;
  - follow-ups not lined up yet: each lead's Day 0 + the follow-up day, moved to the next working day, at the
    follow-up hour, for leads that are still due one (no reply, no opt-out, no stage that stops them).
New leads can't be predicted: with nothing waiting, the page says the next text goes out when one arrives.
The answer is cached for a few seconds: the page asks every 5 seconds.
"""
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Min
from django.utils import timezone

from . import followups as fu
from . import send_window
from .models import Campaign, CampaignRecipient

CACHE_SECONDS = 15
LOOKAHEAD_LEADS = 25          # follow-ups not lined up yet: how many of the oldest leads to check, per day


def _item(at, what: str, count: int, now) -> dict:
    return {"at": at, "what": what, "count": count, "now": at <= now}


def _first_texts(campaign, now, waiting: dict | None) -> dict | None:
    pending = CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipient.Status.PENDING).count()
    if not pending:
        return None
    if send_window.has_window(campaign) and not send_window.in_window(campaign, now):
        return _item(send_window.next_window(campaign, now), "First text", pending, now)
    if waiting is None:
        from .services import waiting_summary
        waiting = waiting_summary(campaign, now)
    if waiting.get("sendable_now"):
        return _item(now, "First text", waiting["sendable_now"], now)
    times = [h["next_at"] for h in waiting.get("held", []) if h.get("next_at")]
    if not times:
        return None
    at = min(times)
    count = sum(h["count"] for h in waiting["held"] if h.get("next_at") == at)
    if send_window.has_window(campaign) and not send_window.in_window(campaign, at):
        at = send_window.next_window(campaign, at)
    return _item(at, "First text", count, now)


def _lined_up(campaign, now) -> list[dict]:
    """Follow-up days with texts already given an hour."""
    out = []
    for step in campaign.followups.filter(enabled=True, run__isnull=False).select_related("run"):
        pending = CampaignRecipient.objects.filter(campaign=step.run, status=CampaignRecipient.Status.PENDING)
        first = pending.aggregate(at=Min("send_after"))["at"]
        if first is None:
            continue
        at = max(first, now)
        count = pending.filter(send_after__lt=at + timedelta(hours=1)).count()
        out.append(_item(at, f"Day {step.day} follow-up", count, now))
    return out


def _coming_up(campaign, now) -> list[dict]:
    """Follow-ups not lined up yet: the earliest lead still due each follow-up day."""
    hour = campaign.followup_hour or fu.DEFAULT_HOUR
    weekdays = fu.followup_weekdays(campaign)
    out = []
    for step in campaign.followups.filter(enabled=True).order_by("position"):
        oldest = now - timedelta(days=step.day + fu.MAX_ROLL_DAYS + 2 + 7)
        firsts = (fu.first_texted(campaign).filter(sent_at__gte=oldest)
                  .exclude(contact_id__in=CampaignRecipient.objects.filter(campaign__followup_of=step)
                           .values("contact_id"))
                  .select_related("contact").order_by("sent_at")[:LOOKAHEAD_LEADS])
        best = None
        for first in firsts:
            zone = fu.lead_zone(first.contact, campaign)
            due = fu.next_workday(fu._lead_day0(first, campaign, zone) + timedelta(days=step.day), weekdays)
            start, _end = fu.next_slot(zone, due, hour, now, weekdays)
            if best is not None and start > best[0]:
                continue
            if fu.stop_reason(first.contact, campaign, on=start.date()):
                continue                                     # replied, opted out, stage, consent: no follow-up
            best = (start, 1) if best is None or start < best[0] else (start, best[1] + 1)
        if best:
            out.append(_item(best[0], f"Day {step.day} follow-up", best[1], now))
    return out


def next_send(campaign, now=None, waiting: dict | None = None) -> dict:
    """{"state": "paused" | "now" | "scheduled" | "idle", "at": ISO time, "what": "Day 4 follow-up", "count": 3,
    "idle_label": "..."}."""
    if campaign.status != Campaign.Status.SENDING:
        return {"state": "paused"}
    key = f"campaign-next-send:{campaign.id}"
    hit = cache.get(key)
    if hit is not None and now is None:
        return hit
    now = now or timezone.now()
    items = []
    first = _first_texts(campaign, now, waiting)
    if first:
        items.append(first)
    if campaign.followups_launched_at and not campaign.followups_stopped_at:
        items += _lined_up(campaign, now)
        items += _coming_up(campaign, now)
    items = [i for i in items if i["at"] is not None]
    if not items:
        idle = (f"No texts waiting. The next one goes out when a {campaign.lead_category} lead turns "
                f"{campaign.lead_age_days} days old." if campaign.lead_age_days else
                f"No texts waiting. The next one goes out when a new {campaign.lead_category} lead arrives.")
        out = {"state": "idle", "idle_label": idle}
    else:
        nxt = min(items, key=lambda i: i["at"])
        out = {"state": "now" if nxt["now"] else "scheduled", "at": nxt["at"].isoformat(), "what": nxt["what"],
               "count": nxt["count"]}
    cache.set(key, out, CACHE_SECONDS)
    return out

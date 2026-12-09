"""
Campaign results: what leads did after a campaign's texts (shown to the owner on the campaign's page).

Rules (the workspace's own):
- A reply is credited to the last campaign text the lead got before it, if it came within REPLY_WINDOW and
  before the next campaign text to that lead. So each follow-up day gets credit for its own replies.
- A lead is **positive** when they texted back anything other than STOP (or HELP, which carriers answer
  automatically). "Not now", "how much?", "call me" all count: the lead started a conversation.
- A lead **opted out** because of a text when they sent STOP (or "please stop texting me"...) within the window,
  or their number was added to the opt-out list then.

Everything is read from what's already stored (texts sent, messages received, the opt-out list), so past
campaigns are measured too; nothing new is recorded.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

REPLY_WINDOW = timedelta(days=3)
MIN_TEXTS = 100                    # fewer texts than this: the page notes early numbers can swing a lot


@dataclass
class Outcome:
    """What happened after one campaign text to one lead."""
    day: int                       # 0 = the first send, else the follow-up day
    contact_id: int
    sent_at: datetime
    delivered: bool
    replied: bool = False
    positive: bool = False
    opted_out: bool = False
    reply_after: timedelta | None = None
    positive_at: datetime | None = None
    opted_out_at: datetime | None = None
    cost: Decimal | None = None


def _is_keyword(body: str, kinds: tuple[str, ...]) -> bool:
    from compliance.services import classify_keyword
    return classify_keyword(body) in kinds


def outcomes(org, campaign_ids) -> list[Outcome]:
    """One Outcome per text these campaigns sent (not failed, not skipped)."""
    from compliance.models import OptOut
    from contacts.models import Contact
    from messaging.models import Message

    from .models import CampaignRecipient

    S = CampaignRecipient.Status
    sent = CampaignRecipient.objects.filter(campaign__organization=org, sent_at__isnull=False,
                                            status__in=[S.SENT, S.DELIVERED])
    rows = list(sent.filter(campaign_id__in=list(campaign_ids))
                .values("campaign__followup_day", "contact_id", "sent_at", "status", "message__price"))
    if not rows:
        return []
    contact_ids = {r["contact_id"] for r in rows}
    first_sent = min(r["sent_at"] for r in rows)

    # Every campaign text these leads got (from any campaign), so a reply goes to the latest one before it
    texts_to = defaultdict(list)
    for contact_id, at in (sent.filter(contact_id__in=contact_ids, sent_at__gte=first_sent)
                           .values_list("contact_id", "sent_at")):
        texts_to[contact_id].append(at)
    for times in texts_to.values():
        times.sort()

    inbound = defaultdict(list)
    for contact_id, at, body in (Message.objects.filter(conversation__organization=org,
                                                         conversation__contact_id__in=contact_ids,
                                                         direction=Message.Direction.INBOUND,
                                                         created_at__gte=first_sent)
                                 .values_list("conversation__contact_id", "created_at", "body")):
        inbound[contact_id].append((at, body or ""))
    for msgs in inbound.values():
        msgs.sort(key=lambda m: m[0])

    phones = dict(Contact.objects.filter(id__in=contact_ids).values_list("id", "phone"))
    opted_out_at = dict(OptOut.objects.filter(organization=org, opted_out_at__gte=first_sent,
                                              phone__in={p for p in phones.values() if p})
                        .values_list("phone", "opted_out_at"))

    result = []
    for r in rows:
        at = r["sent_at"]
        later = [t for t in texts_to[r["contact_id"]] if t > at]
        until_at = min([at + REPLY_WINDOW] + later[:1])
        o = Outcome(day=r["campaign__followup_day"] or 0, contact_id=r["contact_id"], sent_at=at,
                    delivered=r["status"] == S.DELIVERED,
                    cost=abs(r["message__price"]) if r["message__price"] is not None else None)
        for when, body in inbound.get(r["contact_id"], []):
            if when < at:
                continue
            if when >= until_at:
                break
            if not o.replied:
                o.replied, o.reply_after = True, when - at
            if _is_keyword(body, ("STOP",)):
                o.opted_out, o.opted_out_at = True, o.opted_out_at or when
            elif not _is_keyword(body, ("HELP",)):
                o.positive, o.positive_at = True, o.positive_at or when
        out_at = opted_out_at.get(phones.get(r["contact_id"]))
        if out_at is not None and at <= out_at < until_at:
            o.opted_out, o.opted_out_at = True, min(filter(None, [o.opted_out_at, out_at]))
        result.append(o)
    return result


def summarize(items: list[Outcome]) -> dict:
    """Totals and rates for a group of texts."""
    sent = len(items)
    delivered = sum(o.delivered for o in items)
    replied = sum(o.replied for o in items)
    positive = sum(o.positive for o in items)
    opted_out = sum(o.opted_out for o in items)
    waits = [o.reply_after.total_seconds() / 60 for o in items if o.reply_after is not None]
    costs = [o.cost for o in items if o.cost is not None]
    cost = sum(costs, Decimal("0")) if costs else None

    def rate(n):
        return round(100 * n / sent, 1) if sent else 0.0

    return {
        "sent": sent, "delivered": delivered, "replied": replied, "positive": positive, "opted_out": opted_out,
        "delivery_rate": rate(delivered), "reply_rate": rate(replied), "positive_rate": rate(positive),
        "opt_out_rate": rate(opted_out),
        "median_reply_minutes": round(statistics.median(waits)) if waits else None,
        "cost": cost, "cost_per_positive": (cost / positive) if cost is not None and positive else None,
        "few": sent < MIN_TEXTS,
    }


def wait_label(minutes) -> str:
    if minutes is None:
        return "—"
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} h".replace(".0 h", " h")
    return f"{minutes / 1440:.1f} days".replace(".0 days", " days")


def by_day(items) -> list[dict]:
    """Follow-up days in order: the first send, Day 1, Day 4..."""
    groups = defaultdict(list)
    for o in items:
        groups[o.day].append(o)
    return [{"key": d, "label": "First send" if d == 0 else f"Day {d}", **summarize(groups[d])} for d in sorted(groups)]


SERIES = (  # (key, label, colour): the chart's lines, in the palette's fixed order
    ("positive", "Positive replies", "#257de0"),
    ("called", "Leads called", "#f47230"),
    ("opted_out", "Opted out", "#00b894"),
)
CHART_DAYS = 30                    # the chart covers the first month after the first send


def _lead_events(org, first_text: dict, items: list[Outcome]) -> dict[str, dict[int, datetime]]:
    """When each lead first did each thing after this campaign first texted them (any time after, not only
    within the reply window): replied positively, was called, opted out; plus when a call was booked."""
    from compliance.models import OptOut
    from contacts.models import Contact
    from scheduling.models import CalendarEvent

    positive, opted = {}, {}
    for o in items:
        if o.positive_at and (o.contact_id not in positive or o.positive_at < positive[o.contact_id]):
            positive[o.contact_id] = o.positive_at
        if o.opted_out_at and (o.contact_id not in opted or o.opted_out_at < opted[o.contact_id]):
            opted[o.contact_id] = o.opted_out_at
    phones = dict(Contact.objects.filter(id__in=first_text).values_list("phone", "id"))
    for phone, at in OptOut.objects.filter(organization=org, phone__in=phones).values_list("phone", "opted_out_at"):
        cid = phones[phone]
        if at >= first_text[cid] and (cid not in opted or at < opted[cid]):
            opted[cid] = at
    called, booked = {}, {}
    for cid, answered, status, start, created in (
            CalendarEvent.objects.filter(organization=org, kind=CalendarEvent.Kind.CALL, contact_id__in=first_text)
            .values_list("contact_id", "answered_at", "status", "start_at", "created_at")):
        made = answered or (start if status == CalendarEvent.Status.COMPLETED else None)
        if made and made >= first_text[cid] and (cid not in called or made < called[cid]):
            called[cid] = made
        if created >= first_text[cid] and (cid not in booked or created < booked[cid]):
            booked[cid] = created
    return {"positive": positive, "called": called, "opted_out": opted, "booked": booked}


def _timeline(events: dict, start: datetime, zone, today: date) -> dict | None:
    """Running totals per day since the first send, as SVG polylines (one per series) plus the numbers for the
    hover read-out. None when there's only today so far (a line needs two days)."""
    first_day = start.astimezone(zone).date()
    last_day = min(today, first_day + timedelta(days=CHART_DAYS - 1))
    n = (last_day - first_day).days + 1
    if n < 2:
        return None
    width, height, pad_l, pad_r, pad_t, pad_b = 640, 200, 34, 118, 12, 26
    counts = {}
    for key, _, _ in SERIES:
        per_day = [0] * n
        for at in events[key].values():
            i = (at.astimezone(zone).date() - first_day).days
            if 0 <= i < n:
                per_day[i] += 1
        running, total = [], 0
        for c in per_day:
            total += c
            running.append(total)
        counts[key] = running
    top = max([1] + [v for vals in counts.values() for v in vals])
    step = max(1, -(-top // 4))                                      # 4 gridlines, whole numbers
    top = step * 4
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b

    def x(i):
        return round(pad_l + plot_w * i / (n - 1), 1)

    def y(v):
        return round(pad_t + plot_h * (1 - v / top), 1)

    series = []
    for key, label, colour in SERIES:
        vals = counts[key]
        end_x = x(n - 1)
        series.append({"key": key, "label": label, "colour": colour, "last": vals[-1],
                       "points": " ".join(f"{x(i)},{y(v)}" for i, v in enumerate(vals)),
                       "end_x": end_x, "end_y": y(vals[-1]), "label_x": end_x + 14,
                       "leader_x1": end_x + 5, "leader_x2": end_x + 12})
    # End labels in the right margin, at least 14px apart (top to bottom, kept inside the plot); a label moved
    # off its line's end gets a thin leader line back to it
    gap, bottom = 14, pad_t + plot_h
    ordered = sorted(series, key=lambda s: s["end_y"])
    placed = []
    for s in ordered:
        placed.append(max(s["end_y"], placed[-1] + gap) if placed else s["end_y"])
    overflow = placed[-1] - bottom
    if overflow > 0:
        placed = [max(pad_t, p - overflow) for p in placed]
    for s, label_y in zip(ordered, placed, strict=True):
        s["label_y"] = round(label_y, 1)
        s["leader"] = abs(label_y - s["end_y"]) > 2
    days = [first_day + timedelta(days=i) for i in range(n)]
    tick_every = max(1, -(-n // 6))
    return {
        "width": width, "height": height, "plot_left": pad_l, "plot_right": width - pad_r, "plot_top": pad_t,
        "plot_bottom": pad_t + plot_h, "plot_width": plot_w, "plot_height": plot_h, "axis_x": pad_l - 6,
        "tick_y": height - 6, "series": series,
        "grid": [{"y": y(v), "label": v} for v in range(0, top + 1, step)],
        "ticks": [{"x": x(i), "label": f"{d:%b} {d.day}"} for i, d in enumerate(days) if i % tick_every == 0],
        "points": [{"x": x(i), "label": f"{d:%a, %b} {d.day}",
                    "values": [{"key": k, "label": lbl, "colour": col, "value": counts[k][i], "y": y(counts[k][i])}
                               for k, lbl, col in SERIES]}
                   for i, d in enumerate(days)],
    }


def campaign_report(campaign) -> dict | None:
    """Results for one campaign: its first send plus its follow-up days (a follow-up day's page shows just it)."""
    ids = [campaign.id] + ([] if campaign.parent_id else list(campaign.followup_runs.values_list("id", flat=True)))
    org = campaign.organization
    items = outcomes(org, ids)
    if not items:
        return None
    first_text = {}
    for o in items:
        if o.contact_id not in first_text or o.sent_at < first_text[o.contact_id]:
            first_text[o.contact_id] = o.sent_at
    events = _lead_events(org, first_text, items)
    from django.utils import timezone

    from core.timezones import org_timezone
    zone = ZoneInfo(org_timezone(org))
    days = by_day(items)
    total = summarize(items)
    return {
        "total": total, "days": days if len(days) > 1 else [], "wait": wait_label(total["median_reply_minutes"]),
        "leads": len(first_text),
        "positive_leads": len(events["positive"]), "called_leads": len(events["called"]),
        "opted_out_leads": len(events["opted_out"]), "booked_leads": len(events["booked"]),
        "chart": _timeline(events, min(first_text.values()), zone, timezone.now().astimezone(zone).date()),
        "chart_days": CHART_DAYS,
    }

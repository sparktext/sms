"""
Campaign results: what leads did after a campaign's texts (shown to the owner on the campaign's page).

Rules (the workspace's own):
- A reply is credited to the last campaign text the lead got before it, if it came within REPLY_WINDOW and
  before the next campaign text to that lead. So each follow-up day gets credit for its own replies.
- A lead **replied** (the "Replies" tile; "positive" in the code) when they texted back anything other than
  STOP (or HELP, which carriers answer automatically) and didn't opt out. "No thank you", "how much?", "call me"
  all count. "Who is this?" followed by STOP doesn't: that lead opted out.
- A lead **opted out** because of a text when they sent STOP (or "please stop texting me"...) within the window,
  or their number was added to the opt-out list then.

- **Talked**: a call after the campaign's first text was marked Talked, or the lead's stage is now Talked or a
  later one (Qualified, Quote Sent, Sold...). **Sold**: the lead's stage is now Sold. A lead's stage is kept as it
  is now (not when it changed), so these are where the campaign's leads stand today.

Everything is read from what's already stored (texts sent, messages received, the opt-out list), so past
campaigns are measured too; nothing new is recorded.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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
    positive_at: datetime | None = None
    positive_text: str = ""            # the reply that made it positive (shown in the list of leads)
    opted_out_at: datetime | None = None


def _is_keyword(body: str, kinds: tuple[str, ...]) -> bool:
    from compliance.services import classify_keyword
    return classify_keyword(body) in kinds


def outcomes(org, campaign_ids, contact_ids=None) -> list[Outcome]:
    """One Outcome per text these campaigns sent (not failed, not skipped); only to these leads, when given."""
    from compliance.models import OptOut
    from contacts.models import Contact
    from messaging.models import Message

    from .models import CampaignRecipient

    S = CampaignRecipient.Status
    sent = CampaignRecipient.objects.filter(campaign__organization=org, sent_at__isnull=False,
                                            status__in=[S.SENT, S.DELIVERED])
    mine = sent.filter(campaign_id__in=list(campaign_ids))
    if contact_ids is not None:
        mine = mine.filter(contact_id__in=list(contact_ids))
    rows = list(mine.values("campaign__followup_day", "contact_id", "sent_at", "status"))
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
                    delivered=r["status"] == S.DELIVERED)
        for when, body in inbound.get(r["contact_id"], []):
            if when < at:
                continue
            if when >= until_at:
                break
            o.replied = True
            if _is_keyword(body, ("STOP",)):
                o.opted_out, o.opted_out_at = True, o.opted_out_at or when
            elif not _is_keyword(body, ("HELP",)) and not o.positive:
                o.positive, o.positive_at, o.positive_text = True, when, body
        out_at = opted_out_at.get(phones.get(r["contact_id"]))
        if out_at is not None and at <= out_at < until_at:
            o.opted_out, o.opted_out_at = True, min(filter(None, [o.opted_out_at, out_at]))
        # "Who is this?" then STOP (now or any time later): not a positive reply
        stopped_later = (out_at is not None and out_at >= at) or any(
            when >= at and _is_keyword(body, ("STOP",)) for when, body in inbound.get(r["contact_id"], []))
        if o.opted_out or stopped_later:
            o.positive, o.positive_at, o.positive_text = False, None, ""
        result.append(o)
    return result


def summarize(items: list[Outcome]) -> dict:
    """Totals and rates for a group of texts."""
    sent = len(items)
    delivered = sum(o.delivered for o in items)
    replied = sum(o.replied for o in items)
    positive = sum(o.positive for o in items)
    opted_out = sum(o.opted_out for o in items)

    def rate(n):
        return round(100 * n / sent, 1) if sent else 0.0

    return {
        "sent": sent, "delivered": delivered, "replied": replied, "positive": positive, "opted_out": opted_out,
        "delivery_rate": rate(delivered), "reply_rate": rate(replied), "positive_rate": rate(positive),
        "opt_out_rate": rate(opted_out),
        "few": sent < MIN_TEXTS,
    }


def by_day(items) -> list[dict]:
    """Follow-up days in order: the first send, Day 1, Day 4..."""
    groups = defaultdict(list)
    for o in items:
        groups[o.day].append(o)
    return [{"key": d, "label": "First send" if d == 0 else f"Day {d}", **summarize(groups[d])} for d in sorted(groups)]


# (key, label, colour): the chart's lines and the tiles' marks. Opted out is red (bad news, like its tile's number);
# Calls booked is amber, not orange, which red can't be told apart from (checked for colour blindness too).
SERIES = (
    ("positive", "Replies", "#257de0"),
    ("booked", "Calls booked", "#f2a600"),
    ("opted_out", "Opted out", "#ec4647"),
)
CHART_DAYS = 30                    # the chart covers the first month after the first send
SOLD_STAGES = {"Sold", "Won"}      # "Won": the older name, kept on old leads


def _lead_events(org, first_text: dict, items: list[Outcome]) -> dict[str, dict[int, datetime]]:
    """When each lead first did each thing after this campaign first texted them (any time after, not only
    within the reply window): replied positively, got a call booked (not cancelled), opted out. And sets (a stage
    has no date): whose call Gemma booked, who the team talked to, who bought."""
    from compliance.models import OptOut
    from contacts.models import Contact
    from scheduling.models import CalendarEvent

    from .followups import STOP_STAGES  # Talked and every stage after it

    positive, opted, said = {}, {}, {}
    for o in items:
        if o.positive_at and (o.contact_id not in positive or o.positive_at < positive[o.contact_id]):
            positive[o.contact_id], said[o.contact_id] = o.positive_at, o.positive_text
        if o.opted_out_at and (o.contact_id not in opted or o.opted_out_at < opted[o.contact_id]):
            opted[o.contact_id] = o.opted_out_at
    phones, talked, sold = {}, set(), set()
    for cid, phone, fields in Contact.objects.filter(id__in=first_text).values_list("id", "phone", "custom_fields"):
        phones[phone] = cid
        stage = str((fields or {}).get("stage") or "").strip()
        if stage in STOP_STAGES:
            talked.add(cid)
        if stage in SOLD_STAGES:
            sold.add(cid)
    for phone, at in OptOut.objects.filter(organization=org, phone__in=phones).values_list("phone", "opted_out_at"):
        cid = phones[phone]
        if at >= first_text[cid] and (cid not in opted or at < opted[cid]):
            opted[cid] = at
    booked, by_gemma = {}, set()
    for cid, answered, status, start, created, call_stage, source in (
            CalendarEvent.objects.filter(organization=org, kind=CalendarEvent.Kind.CALL, contact_id__in=first_text)
            .values_list("contact_id", "answered_at", "status", "start_at", "created_at", "call_stage", "source")):
        made = answered or (start if status == CalendarEvent.Status.COMPLETED else None)
        if made and made >= first_text[cid] and call_stage == "Talked":
            talked.add(cid)
        if created >= first_text[cid] and status != CalendarEvent.Status.CANCELLED:
            if cid not in booked or created < booked[cid]:
                booked[cid] = created
            if source == CalendarEvent.Source.AI:
                by_gemma.add(cid)
    # A lead who opted out (any time after the text) isn't a positive reply, whatever they said first
    positive = {cid: at for cid, at in positive.items() if cid not in opted}
    return {"positive": positive, "booked": booked, "opted_out": opted, "by_gemma": by_gemma, "talked": talked,
            "sold": sold, "said": said}


def _timeline(events: dict, start: datetime, zone, today: date) -> dict | None:
    """Running totals per day since the first send, as SVG polylines (one per series) plus the numbers for the
    hover read-out. None when there's only today so far (a line needs two days)."""
    first_day = start.astimezone(zone).date()
    last_day = min(today, first_day + timedelta(days=CHART_DAYS - 1))
    n = (last_day - first_day).days + 1
    if n < 2:
        return None
    width, height, pad_l, pad_r, pad_t, pad_b = 640, 200, 34, 118, 12, 26
    counts, new = {}, {}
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
        counts[key], new[key] = running, per_day
    top, step = _scale(max([0] + [v for vals in counts.values() for v in vals]))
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
        "daily": _daily_bars(new, days),
    }


def _scale(biggest: int) -> tuple[int, int]:
    """The axis top and gridline step: 4 gridlines on whole numbers."""
    step = max(1, -(-max(1, biggest) // 4))
    return step * 4, step


def _bar_path(x: float, w: float, base: float, top: float) -> str:
    """A bar standing on the baseline, its top corners rounded (up to 4px), its foot square."""
    r = min(4.0, w / 2, base - top)
    return (f"M{x:.1f},{base:.1f}V{top + r:.1f}Q{x:.1f},{top:.1f} {x + r:.1f},{top:.1f}"
            f"H{x + w - r:.1f}Q{x + w:.1f},{top:.1f} {x + w:.1f},{top + r:.1f}V{base:.1f}Z")


def _daily_bars(new: dict[str, list[int]], days: list[date]) -> dict:
    """New leads each day, one bar per series side by side (2px apart), as SVG paths plus the hover numbers."""
    width, height, pad_l, pad_r, pad_t, pad_b = 640, 200, 34, 12, 12, 26
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b
    n, k, gap = len(days), len(SERIES), 2
    top, step = _scale(max([0] + [v for vals in new.values() for v in vals]))
    group = plot_w / n
    bar = max(1.5, min(12.0, (group * 0.8 - gap * (k - 1)) / k))
    used = bar * k + gap * (k - 1)
    base = pad_t + plot_h

    def y(v):
        return round(pad_t + plot_h * (1 - v / top), 1)

    bars, points = [], []
    for i, d in enumerate(days):
        left = pad_l + group * i + (group - used) / 2
        for j, (key, _, colour) in enumerate(SERIES):
            v = new[key][i]
            if v:
                bars.append({"d": _bar_path(left + j * (bar + gap), bar, base, y(v)), "colour": colour})
        points.append({"x": round(pad_l + group * (i + 0.5), 1), "band_x": round(pad_l + group * i, 1),
                       "label": f"{d:%a, %b} {d.day}",
                       "values": [{"key": key, "label": lbl, "colour": col, "value": new[key][i]}
                                  for key, lbl, col in SERIES]})
    tick_every = max(1, -(-n // 6))
    return {
        "width": width, "height": height, "plot_left": pad_l, "plot_right": width - pad_r, "plot_top": pad_t,
        "plot_bottom": base, "plot_width": plot_w, "plot_height": plot_h, "axis_x": pad_l - 6,
        "tick_y": height - 6, "band_w": round(group, 1), "bars": bars,
        "grid": [{"y": y(v), "label": v} for v in range(0, top + 1, step)],
        "ticks": [{"x": p["x"], "label": f"{d:%b} {d.day}"} for i, (p, d) in enumerate(zip(points, days, strict=True))
                  if i % tick_every == 0],
        "points": points,
    }


def _breakdown(leads: int, events: dict) -> list[dict]:
    """Every lead texted, then how many of them did each thing: bars as a share of the leads texted."""
    rows = [("Leads texted", leads, "#94a3b8"), ("Replies", len(events["positive"]), SERIES[0][2]),
            ("Calls booked", len(events["booked"]), SERIES[1][2]), ("Talked", len(events["talked"]), "#94a3b8"),
            ("Sold", len(events["sold"]), "#94a3b8"), ("Opted out", len(events["opted_out"]), SERIES[2][2])]
    return [{"label": label, "value": v, "colour": colour,
             "pct": round(100 * v / leads, 1) if leads else 0.0} for label, v, colour in rows]


def _pct(n: int, of: int) -> float:
    return round(100 * n / of, 1) if of else 0.0


PEOPLE_SHOWN = 100                 # each tile's list of leads shows at most this many (newest first)


def _people(events: dict, zone, phone_id=None) -> dict[str, dict]:
    """The leads behind each tile, so the numbers can be checked: name, when, the reply that counted, and their chat
    (the one on the campaign's number if they have several; None if they have none)."""
    from contacts.models import Contact
    from messaging.models import Conversation

    groups = {"positive": events["positive"], "booked": events["booked"], "opted_out": events["opted_out"],
              "talked": dict.fromkeys(events["talked"]), "sold": dict.fromkeys(events["sold"])}
    ids = {cid for g in groups.values() for cid in g}
    names = {cid: (f"{first or ''} {last or ''}".strip() or phone or f"Lead {cid}")
             for cid, first, last, phone in Contact.objects.filter(id__in=ids)
             .values_list("id", "first_name", "last_name", "phone")}
    chats: dict[int, tuple[int, int]] = {}
    for cid, chat_id, phone in (Conversation.objects.filter(contact_id__in=ids).order_by("-last_message_at", "-id")
                                .values_list("contact_id", "id", "phone_number_id")):
        if cid not in chats or (phone == phone_id and chats[cid][1] != phone_id):
            chats[cid] = (chat_id, phone)
    out = {}
    for key, group in groups.items():
        rows = sorted(group.items(), key=lambda kv: (kv[1] is None, -(kv[1].timestamp() if kv[1] else 0),
                                                     names.get(kv[0], "")))
        out[key] = {"more": max(0, len(rows) - PEOPLE_SHOWN), "rows": [
            {"id": cid, "name": names.get(cid, f"Lead {cid}"), "chat": chats.get(cid, (None,))[0],
             "at": f"{at.astimezone(zone):%b} {at.astimezone(zone).day}" if at else "",
             "said": events["said"].get(cid, "") if key == "positive" else ""}
            for cid, at in rows[:PEOPLE_SHOWN]]}
    return out


def campaign_report(campaign, contact_ids=None) -> dict | None:
    """Results for one campaign: its first send plus its follow-up days (a follow-up day's page shows just it).
    With contact_ids: only those leads (a continuous campaign's lot)."""
    ids = [campaign.id] + ([] if campaign.parent_id else list(campaign.followup_runs.values_list("id", flat=True)))
    org = campaign.organization
    items = outcomes(org, ids, contact_ids=contact_ids)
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
    cost, day_costs = campaign_cost(campaign, ids, contact_ids)
    for d in days:
        d["cost"] = day_costs.get(d["key"])
    return {
        "total": total, "days": days if len(days) > 1 else [], "cost": cost,
        "day_stats": {d["key"]: d for d in days}, "positive_ids": set(events["positive"]),
        "leads": len(first_text),
        "positive_leads": len(events["positive"]), "booked_leads": len(events["booked"]),
        "gemma_booked_leads": len(events["by_gemma"]), "opted_out_leads": len(events["opted_out"]),
        "talked_leads": len(events["talked"]), "sold_leads": len(events["sold"]),
        "talked_pct": _pct(len(events["talked"]), len(first_text)), "sold_pct": _pct(len(events["sold"]), len(first_text)),
        "positive_pct": _pct(len(events["positive"]), len(first_text)),
        "booked_pct": _pct(len(events["booked"]), len(first_text)),
        "opted_out_pct": _pct(len(events["opted_out"]), len(first_text)),
        "people": _people(events, zone, campaign.phone_number_id),
        "chart": _timeline(events, min(first_text.values()), zone, timezone.now().astimezone(zone).date()),
        "chart_days": CHART_DAYS, "breakdown": _breakdown(len(first_text), events),
        "colors": {key: colour for key, _, colour in SERIES},
    }


# ---------------------------------------------------------------------------
# What a campaign cost, and a continuous campaign's lots
# ---------------------------------------------------------------------------

def campaign_cost(campaign, ids=None, contact_ids=None) -> tuple[dict, dict[int, dict]]:
    """(the whole campaign, each text by follow-up day): total cost, cost per lead, cost per text sent.
    Twilio's price for each text plus the estimated carrier fees (messaging.billing.recipient_costs).
    With contact_ids: only the texts to those leads."""
    from messaging import billing

    from .models import Campaign, CampaignRecipient
    ids = ids or [campaign.id]
    recips = CampaignRecipient.objects.filter(campaign_id__in=ids)
    if contact_ids is not None:
        recips = recips.filter(contact_id__in=list(contact_ids))
    total = billing.recipient_costs(recips)
    days = {}
    for cid, day in Campaign.objects.filter(id__in=ids).values_list("id", "followup_day"):
        days[day or 0] = billing.recipient_costs(recips.filter(campaign_id=cid), rate=total["rate"])
    return total, days


def _zone(org) -> ZoneInfo:
    from core.timezones import org_timezone
    return ZoneInfo(org_timezone(org))


def _first_sends(campaign):
    """A continuous campaign's first texts that reached a lead (sent or delivered): the leads of its lots."""
    from .followups import first_texted
    return first_texted(campaign).filter(sent_at__isnull=False)


def continuous_lots(campaign) -> list[dict]:
    """A continuous campaign's lots: its leads grouped by the day (workspace time) they got the first text.
    Lot 1 is the first day. Each: number, day, leads."""
    from django.db.models import Count
    from django.db.models.functions import TruncDate
    rows = (_first_sends(campaign).annotate(d=TruncDate("sent_at", tzinfo=_zone(campaign.organization)))
            .order_by().values("d").annotate(n=Count("id")).order_by("d"))
    out = []
    for i, r in enumerate(rows):
        d, n = r["d"], r["n"]
        out.append({"number": i + 1, "day": d, "key": d.isoformat(), "leads": n,
                    "label": f"Lot {i + 1} · {d:%a, %b} {d.day}, {d.year} · {n} lead{'s' if n != 1 else ''}"})
    return out


def _lot_of(campaign) -> dict[int, date]:
    """Each lead of a continuous campaign: the day (workspace time) of their first text."""
    zone = _zone(campaign.organization)
    return {cid: at.astimezone(zone).date() for cid, at in _first_sends(campaign).values_list("contact_id", "sent_at")}


def _sequence(campaign) -> tuple[list[int], list]:
    """The campaign's id and its follow-up days' ids, and its follow-up steps (enabled, or that already sent)."""
    from django.db.models import Q
    steps = list(campaign.followups.filter(Q(enabled=True) | Q(run__isnull=False)).select_related("run")
                 .order_by("day", "position"))
    return [campaign.id] + [s.run_id for s in steps if s.run_id], steps


def _lots_table(campaign, positive_ids: set) -> list[dict]:
    """Every lot side by side, newest first: leads, texts sent (first send and follow-ups), reply rate, cost."""
    from messaging import billing

    from .models import CampaignRecipient
    lots = continuous_lots(campaign)
    lot_of = _lot_of(campaign)
    ids, _steps = _sequence(campaign)
    recips = CampaignRecipient.objects.filter(campaign_id__in=ids, contact_id__in=list(lot_of))
    rate = billing.recipient_costs(recips)["rate"]
    sums: dict[date, dict] = defaultdict(lambda: {"texts": 0, "cost": billing.ZERO, "segments": 0, "pending": 0,
                                                  "replied": 0})
    for cid, price, segments in recips.filter(message__isnull=False).values_list(
            "contact_id", "message__price", "message__num_segments"):
        row = sums[lot_of[cid]]
        row["texts"] += 1
        row["segments"] += segments or 1
        if price is None:
            row["pending"] += 1
        else:
            row["cost"] += price
    for cid in positive_ids:
        if cid in lot_of:
            sums[lot_of[cid]]["replied"] += 1
    out = []
    for lot in lots:
        s = sums[lot["day"]]
        cost = s["cost"] + rate * s["segments"]
        out.append({**lot, "texts": s["texts"], "total": cost, "pending": s["pending"], "replied": s["replied"],
                    "reply_rate": _pct(s["replied"], lot["leads"]),
                    "per_lead": cost / lot["leads"] if lot["leads"] else billing.ZERO,
                    "per_text": cost / s["texts"] if s["texts"] else billing.ZERO})
    return list(reversed(out))


def _sequence_rows(campaign, steps, leads: set, first, day: date | None, report: dict) -> list[dict]:
    """Each text of the sequence (first send, Day 1, Day 4...) for these leads: sent, replies, opt-outs, stopped
    (replied, opted out, called...) and why, waiting, not due yet, and what it cost."""
    from django.db.models import Count

    from . import followups as fu
    from .models import CampaignRecipient
    S = CampaignRecipient.Status
    weekdays = fu.followup_weekdays(campaign)
    today = datetime.now(_zone(campaign.organization)).date()
    stats = report["day_stats"]
    rate = report["cost"]["rate"]

    def row(label, key, qs, due=None):
        from messaging import billing
        counts = dict(qs.order_by().values("status").annotate(n=Count("id")).values_list("status", "n"))
        reasons = (qs.filter(status=S.SKIPPED).exclude(skip_reason="").order_by().values("skip_reason")
                   .annotate(n=Count("id")).order_by("-n")[:4])
        sent = counts.get(S.SENT, 0) + counts.get(S.DELIVERED, 0)
        st = stats.get(key) or {}
        return {"label": label, "key": key, "sent": sent, "delivered": counts.get(S.DELIVERED, 0),
                "failed": counts.get(S.FAILED, 0), "pct": _pct(sent, len(leads)),
                "waiting": counts.get(S.PENDING, 0) + counts.get(S.QUEUED, 0), "stopped": counts.get(S.SKIPPED, 0),
                "stopped_why": "; ".join(f"{x['skip_reason']} ({x['n']})" for x in reasons),
                "later": 0 if key == 0 else max(0, len(leads) - sum(counts.values())),
                "due": due, "due_passed": bool(due and due <= today),
                "positive_rate": st.get("positive_rate", 0.0), "opt_out_rate": st.get("opt_out_rate", 0.0),
                "few": st.get("few", True), "cost": billing.recipient_costs(qs, rate=rate)}

    rows = [row("First send", 0, first)]
    for step in steps:
        qs = CampaignRecipient.objects.filter(campaign_id=step.run_id, contact_id__in=leads) if step.run_id \
            else CampaignRecipient.objects.none()
        due = fu.next_workday(day + timedelta(days=step.day), weekdays) if day else None
        rows.append(row(f"Day {step.day}", step.day, qs, due))
    return rows


def continuous_report(campaign, day: date | None = None) -> dict | None:
    """A continuous campaign's results, for every lot (day=None) or one lot (the leads first texted on `day`):
    the same tiles, charts and cost as any campaign, plus each text of the sequence and (all lots) each lot."""
    from .models import CampaignRecipient
    lot = None
    first = CampaignRecipient.objects.filter(campaign=campaign, sent_at__isnull=False)
    if day is not None:
        lot = next((x for x in continuous_lots(campaign) if x["day"] == day), None)
        if lot is None:
            return None
        zone = _zone(campaign.organization)
        first = first.filter(sent_at__gte=datetime.combine(day, datetime.min.time(), tzinfo=zone),
                             sent_at__lt=datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone))
    leads = set(_first_sends(campaign).filter(id__in=first.values("id")).values_list("contact_id", flat=True))
    report = campaign_report(campaign, contact_ids=leads if lot else None)
    if report is None:
        return None
    _ids, steps = _sequence(campaign)
    if lot:
        first = first.filter(contact_id__in=leads)
    report["sequence"] = _sequence_rows(campaign, steps, leads, first, day, report)
    report["lot"] = lot
    report["lots"] = [] if lot else _lots_table(campaign, report["positive_ids"])
    sent = sum(r["sent"] for r in report["sequence"])
    delivered = sum(r["delivered"] for r in report["sequence"])
    report["audience"], report["delivered"] = len(leads), delivered
    report["delivery_rate"] = min(100, int(100 * delivered / sent)) if sent else 0
    report["cost_note"] = f"Lot {lot['number']}: first send and its follow-ups" if lot else ""
    return report

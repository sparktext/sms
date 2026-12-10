"""
Campaign results: what leads did after a campaign's texts (shown to the owner on the campaign's page).

Rules (the workspace's own):
- A reply is credited to the last campaign text the lead got before it, if it came within REPLY_WINDOW and
  before the next campaign text to that lead. So each follow-up day gets credit for its own replies.
- A lead is **positive** when they texted back something real (not STOP, not HELP, which carriers answer
  automatically, and not a no) and didn't opt out: "how much?", "call me", "who is this?" all count. Once a
  lead has said something real, a later "no thanks" doesn't undo it; they had a conversation.
- A lead **said no** when every reply was a no ("no thank you", "I'm good", "not interested", "wrong number")
  or a sign-off after one ("thanks", "ok", 👍). A sign-off on its own counts as positive: they answered.
  Opting out wins over both: "who is this?" then STOP is an opt-out.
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
    said_no: bool = False
    said_no_at: datetime | None = None
    said_no_text: str = ""


# A reply that is only a no. Anywhere in the text: unmistakable. At the start of a short text (6 words or
# fewer, so "No, I need a quote for 2 cars" isn't one): the usual ways of saying no.
_NO_ANYWHERE = ("not interested", "no longer interested", "wrong number", "wrong person", "already have insurance",
                "already have coverage", "already have a policy", "already insured", "already got insurance",
                "found insurance", "found a policy", "found coverage", "dont need insurance", "do not need insurance",
                "no longer need", "not looking for insurance", "not in the market")
_NO_START = ("no", "nope", "nah", "no thanks", "no thank you", "no thank u", "im good", "im ok", "im okay",
             "im fine", "im all set", "all set", "all good", "were good", "we are good", "im covered",
             "not now", "not right now", "not at this time", "maybe later", "no need", "not looking", "pass")
# Sign-offs: on their own they don't say yes or no
_SIGN_OFFS = {"ok", "okay", "k", "kk", "thanks", "thank you", "thank u", "thanks you", "thx", "ty", "you too",
              "got it", "cool", "alright", "ok thanks", "ok thank you", "okay thanks", "okay thank you"}


def reply_kind(body: str) -> str:
    """What a lead's reply says: "stop", "help", "no", "sign_off" or "other" (something real)."""
    import re

    from compliance.services import classify_keyword
    keyword = classify_keyword(body)
    if keyword in ("STOP", "HELP"):
        return keyword.lower()
    text = re.sub(r"[^a-z0-9 ]+", " ", (body or "").lower().replace("’", "").replace("'", ""))
    text = " ".join(text.split())
    if not text:
        return "sign_off"                              # emoji only, or an empty text (a picture)
    if text in _SIGN_OFFS:
        return "sign_off"
    if any(p in text for p in _NO_ANYWHERE):
        return "no"
    if len(text.split()) <= 6 and any(text == p or text.startswith(p + " ") for p in _NO_START):
        return "no"
    return "other"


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
                .values("campaign__followup_day", "contact_id", "sent_at", "status"))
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
        sign_off = None
        for when, body in inbound.get(r["contact_id"], []):
            if when < at:
                continue
            if when >= until_at:
                break
            o.replied = True
            kind = reply_kind(body)
            if kind == "stop":
                o.opted_out, o.opted_out_at = True, o.opted_out_at or when
            elif kind == "other" and not o.positive:
                o.positive, o.positive_at, o.positive_text = True, when, body
            elif kind == "no" and not o.said_no:
                o.said_no, o.said_no_at, o.said_no_text = True, when, body
            elif kind == "sign_off" and sign_off is None:
                sign_off = (when, body)
        if o.positive:
            o.said_no, o.said_no_at, o.said_no_text = False, None, ""     # said something real: not a no
        elif sign_off and not o.said_no:
            o.positive, (o.positive_at, o.positive_text) = True, sign_off  # just "ok" / 👍: they answered
        out_at = opted_out_at.get(phones.get(r["contact_id"]))
        if out_at is not None and at <= out_at < until_at:
            o.opted_out, o.opted_out_at = True, min(filter(None, [o.opted_out_at, out_at]))
        # "Who is this?" then STOP (now or any time later): not a positive reply
        stopped_later = (out_at is not None and out_at >= at) or any(
            when >= at and _is_keyword(body, ("STOP",)) for when, body in inbound.get(r["contact_id"], []))
        if o.opted_out or stopped_later:
            o.positive, o.positive_at, o.positive_text = False, None, ""
            o.said_no, o.said_no_at, o.said_no_text = False, None, ""
        result.append(o)
    return result


def summarize(items: list[Outcome]) -> dict:
    """Totals and rates for a group of texts."""
    sent = len(items)
    delivered = sum(o.delivered for o in items)
    replied = sum(o.replied for o in items)
    positive = sum(o.positive for o in items)
    opted_out = sum(o.opted_out for o in items)
    said_no = sum(o.said_no for o in items)

    def rate(n):
        return round(100 * n / sent, 1) if sent else 0.0

    return {
        "sent": sent, "delivered": delivered, "replied": replied, "positive": positive, "opted_out": opted_out,
        "delivery_rate": rate(delivered), "reply_rate": rate(replied), "positive_rate": rate(positive),
        "opt_out_rate": rate(opted_out), "said_no": said_no, "said_no_rate": rate(said_no),
        "few": sent < MIN_TEXTS,
    }


def by_day(items) -> list[dict]:
    """Follow-up days in order: the first send, Day 1, Day 4..."""
    groups = defaultdict(list)
    for o in items:
        groups[o.day].append(o)
    return [{"key": d, "label": "First send" if d == 0 else f"Day {d}", **summarize(groups[d])} for d in sorted(groups)]


SERIES = (  # (key, label, colour): the chart's lines, in the palette's fixed order
    ("positive", "Positive replies", "#257de0"),
    ("booked", "Calls booked", "#f47230"),
    ("opted_out", "Opted out", "#00b894"),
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

    positive, opted, said, said_no, no_text = {}, {}, {}, {}, {}
    for o in items:
        if o.positive_at and (o.contact_id not in positive or o.positive_at < positive[o.contact_id]):
            positive[o.contact_id], said[o.contact_id] = o.positive_at, o.positive_text
        if o.said_no_at and (o.contact_id not in said_no or o.said_no_at < said_no[o.contact_id]):
            said_no[o.contact_id], no_text[o.contact_id] = o.said_no_at, o.said_no_text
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
    # Said no to one text but something real to another (a follow-up day): positive, not a no
    said_no = {cid: at for cid, at in said_no.items() if cid not in opted and cid not in positive}
    return {"positive": positive, "booked": booked, "opted_out": opted, "by_gemma": by_gemma, "talked": talked,
            "sold": sold, "said": said, "said_no": said_no, "no_text": no_text}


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
    rows = [("Leads texted", leads, "#94a3b8"), ("Positive replies", len(events["positive"]), SERIES[0][2]),
            ("Said no", len(events["said_no"]), "#94a3b8"),
            ("Calls booked", len(events["booked"]), SERIES[1][2]), ("Talked", len(events["talked"]), "#94a3b8"),
            ("Sold", len(events["sold"]), "#94a3b8"), ("Opted out", len(events["opted_out"]), SERIES[2][2])]
    return [{"label": label, "value": v, "colour": colour,
             "pct": round(100 * v / leads, 1) if leads else 0.0} for label, v, colour in rows]


def _pct(n: int, of: int) -> float:
    return round(100 * n / of, 1) if of else 0.0


PEOPLE_SHOWN = 100                 # each tile's list of leads shows at most this many (newest first)


def _people(events: dict, zone) -> dict[str, dict]:
    """The leads behind each tile, so the numbers can be checked: name, when, and the reply that counted."""
    from contacts.models import Contact

    groups = {"positive": events["positive"], "said_no": events["said_no"], "booked": events["booked"],
              "opted_out": events["opted_out"],
              "talked": dict.fromkeys(events["talked"]), "sold": dict.fromkeys(events["sold"])}
    ids = {cid for g in groups.values() for cid in g}
    names = {cid: (f"{first or ''} {last or ''}".strip() or phone or f"Lead {cid}")
             for cid, first, last, phone in Contact.objects.filter(id__in=ids)
             .values_list("id", "first_name", "last_name", "phone")}
    out = {}
    for key, group in groups.items():
        rows = sorted(group.items(), key=lambda kv: (kv[1] is None, -(kv[1].timestamp() if kv[1] else 0),
                                                     names.get(kv[0], "")))
        out[key] = {"more": max(0, len(rows) - PEOPLE_SHOWN), "rows": [
            {"id": cid, "name": names.get(cid, f"Lead {cid}"),
             "at": f"{at.astimezone(zone):%b} {at.astimezone(zone).day}" if at else "",
             "said": {"positive": events["said"], "said_no": events["no_text"]}.get(key, {}).get(cid, "")}
            for cid, at in rows[:PEOPLE_SHOWN]]}
    return out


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
        "total": total, "days": days if len(days) > 1 else [],
        "leads": len(first_text),
        "positive_leads": len(events["positive"]), "booked_leads": len(events["booked"]),
        "gemma_booked_leads": len(events["by_gemma"]), "opted_out_leads": len(events["opted_out"]),
        "talked_leads": len(events["talked"]), "sold_leads": len(events["sold"]),
        "talked_pct": _pct(len(events["talked"]), len(first_text)), "sold_pct": _pct(len(events["sold"]), len(first_text)),
        "positive_pct": _pct(len(events["positive"]), len(first_text)),
        "said_no_leads": len(events["said_no"]), "said_no_pct": _pct(len(events["said_no"]), len(first_text)),
        "booked_pct": _pct(len(events["booked"]), len(first_text)),
        "opted_out_pct": _pct(len(events["opted_out"]), len(first_text)),
        "people": _people(events, zone),
        "chart": _timeline(events, min(first_text.values()), zone, timezone.now().astimezone(zone).date()),
        "chart_days": CHART_DAYS, "breakdown": _breakdown(len(first_text), events),
    }

"""
Campaign results: who answered which campaign text, and how campaigns, texts and send times compare.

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

import re
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Q

REPLY_WINDOW = timedelta(days=3)
MIN_TEXTS = 100                    # fewer texts than this: the rates are shown as "few texts", not compared
HEATMAP_MIN_TEXTS = 20             # a send-time cell needs this many texts before it gets a colour
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass
class Outcome:
    """What happened after one campaign text to one lead."""
    campaign_id: int
    root_id: int                   # the first send (a follow-up day's parent), for per-campaign totals
    day: int                       # 0 = the first send, else the follow-up day
    contact_id: int
    sent_at: datetime
    delivered: bool
    replied: bool = False
    positive: bool = False
    opted_out: bool = False
    reply_after: timedelta | None = None
    cost: Decimal | None = None
    text_key: str = ""             # the campaign's message, normalised (texts are compared by what they said)
    local_weekday: int = 0
    local_hour: int = 0
    lead_type: str = ""
    lead_source: str = ""


def normalise_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _is_keyword(body: str, kinds: tuple[str, ...]) -> bool:
    from compliance.services import classify_keyword
    return classify_keyword(body) in kinds


def outcomes(org, *, campaign_ids=None, since=None, until=None) -> list[Outcome]:
    """One Outcome per campaign text sent (not failed, not skipped) in this workspace, optionally only for these
    campaigns / sent in [since, until)."""
    from compliance.models import OptOut
    from contacts.models import Contact
    from messaging.models import Message
    from scheduling.calls import lead_timezone

    from .models import CampaignRecipient

    S = CampaignRecipient.Status
    sent = CampaignRecipient.objects.filter(campaign__organization=org, sent_at__isnull=False,
                                            status__in=[S.SENT, S.DELIVERED])
    mine = sent
    if campaign_ids is not None:
        mine = mine.filter(campaign_id__in=list(campaign_ids))
    if since is not None:
        mine = mine.filter(sent_at__gte=since)
    if until is not None:
        mine = mine.filter(sent_at__lt=until)
    rows = list(mine.values("id", "campaign_id", "campaign__parent_id", "campaign__followup_day",
                            "campaign__message_template", "contact_id", "sent_at", "status", "message__price"))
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

    contacts = {c.id: c for c in Contact.objects.filter(id__in=contact_ids)
                .only("id", "phone", "source", "custom_fields", "organization_id")}
    opted_out_at = dict(OptOut.objects.filter(organization=org, opted_out_at__gte=first_sent,
                                              phone__in={c.phone for c in contacts.values() if c.phone})
                        .values_list("phone", "opted_out_at"))
    zones: dict[str, ZoneInfo] = {}
    lead_zone: dict[int, ZoneInfo] = {}

    result = []
    for r in rows:
        contact = contacts.get(r["contact_id"])
        at = r["sent_at"]
        later = [t for t in texts_to[r["contact_id"]] if t > at]
        until_at = min([at + REPLY_WINDOW] + later[:1])
        o = Outcome(campaign_id=r["campaign_id"], root_id=r["campaign__parent_id"] or r["campaign_id"],
                    day=r["campaign__followup_day"] or 0, contact_id=r["contact_id"], sent_at=at,
                    delivered=r["status"] == S.DELIVERED,
                    cost=abs(r["message__price"]) if r["message__price"] is not None else None,
                    text_key=normalise_text(r["campaign__message_template"]))
        for when, body in inbound.get(r["contact_id"], []):
            if when < at:
                continue
            if when >= until_at:
                break
            if not o.replied:
                o.replied, o.reply_after = True, when - at
            if _is_keyword(body, ("STOP",)):
                o.opted_out = True
            elif not _is_keyword(body, ("HELP",)):
                o.positive = True
        if contact is not None:
            out_at = opted_out_at.get(contact.phone)
            if out_at is not None and at <= out_at < until_at:
                o.opted_out = True
            if contact.id not in lead_zone:
                name = lead_timezone(contact, org)
                lead_zone[contact.id] = zones.setdefault(name, ZoneInfo(name))
            zone = lead_zone[contact.id]
            local = at.astimezone(zone)
            o.local_weekday, o.local_hour = local.weekday(), local.hour
            fields = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
            o.lead_type = str(fields.get("lead_type") or fields.get("lead_category") or "").strip()
            o.lead_source = (contact.source or "").strip()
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


def _grouped(items, key, label=None, order=None) -> list[dict]:
    groups = defaultdict(list)
    for o in items:
        groups[key(o)].append(o)
    rows = [{"key": k, "label": label(k) if label else k, **summarize(v)} for k, v in groups.items()]
    if order:
        rows.sort(key=order)
    else:   # best first; groups with few texts go after the ones that can be compared
        rows.sort(key=lambda r: (r["few"], -r["positive_rate"], -r["sent"]))
    return rows


def by_day(items) -> list[dict]:
    """Follow-up days in order: Day 0 (the first send), Day 1, Day 4..."""
    return _grouped(items, key=lambda o: o.day, label=lambda d: "First send" if d == 0 else f"Day {d}",
                    order=lambda r: r["key"])


def by_campaign(items, campaigns: dict) -> list[dict]:
    rows = _grouped(items, key=lambda o: o.root_id)
    for r in rows:
        c = campaigns.get(r["key"])
        r["campaign"] = c
        r["label"] = c.name if c else f"Campaign {r['key']}"
    return rows


def by_text(items, org) -> list[dict]:
    """Campaign texts compared by what they said. A text that matches a saved template shows its name."""
    from .models import CampaignTemplate
    names = {}
    for name, body in (CampaignTemplate.objects.filter(Q(organization=org) | Q(organization__isnull=True))
                       .values_list("name", "body")):
        names.setdefault(normalise_text(body), name)
    roots = defaultdict(set)
    for o in items:
        roots[o.text_key].add(o.root_id)
    rows = _grouped([o for o in items if o.text_key], key=lambda o: o.text_key)
    for r in rows:
        r["template_name"] = names.get(r["key"], "")
        r["campaign_count"] = len(roots[r["key"]])
    return rows


def by_lead(items, attr: str, empty: str = "Not known") -> list[dict]:
    return _grouped(items, key=lambda o: getattr(o, attr) or empty)


def send_time_heatmap(items) -> dict:
    """Positive-reply rate by weekday × hour, in each lead's own time. Cells with few texts stay blank."""
    cells = defaultdict(list)
    for o in items:
        cells[(o.local_weekday, o.local_hour)].append(o)
    hours = sorted({h for _, h in cells}) or list(range(9, 18))
    hours = list(range(min(hours), max(hours) + 1))
    best = max((summarize(v)["positive_rate"] for v in cells.values() if len(v) >= HEATMAP_MIN_TEXTS), default=0)
    grid = []
    for d, name in enumerate(WEEKDAYS):
        row = []
        for h in hours:
            group = cells.get((d, h), [])
            s = summarize(group) if group else None
            enough = bool(group) and len(group) >= HEATMAP_MIN_TEXTS
            row.append({"hour": h, "sent": len(group), "rate": s["positive_rate"] if s else None, "enough": enough,
                        "strength": round(s["positive_rate"] / best, 2) if enough and best else 0})
        grid.append({"day": name, "cells": row})
    return {"hours": [{"hour": h, "label": f"{h % 12 or 12}{'a' if h < 12 else 'p'}"} for h in hours],
            "rows": grid, "min_texts": HEATMAP_MIN_TEXTS}


def campaign_report(campaign) -> dict | None:
    """Results for one campaign: its first send plus its follow-up days (a follow-up day's page shows just it)."""
    ids = [campaign.id] + ([] if campaign.parent_id else list(campaign.followup_runs.values_list("id", flat=True)))
    items = outcomes(campaign.organization, campaign_ids=ids)
    if not items:
        return None
    days = by_day(items)
    return {"total": summarize(items), "days": days if len(days) > 1 else [],
            "wait": wait_label(summarize(items)["median_reply_minutes"])}

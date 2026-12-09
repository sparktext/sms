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
from datetime import timedelta
from decimal import Decimal

REPLY_WINDOW = timedelta(days=3)
MIN_TEXTS = 100                    # fewer texts than this: the page notes early numbers can swing a lot


@dataclass
class Outcome:
    """What happened after one campaign text to one lead."""
    day: int                       # 0 = the first send, else the follow-up day
    delivered: bool
    replied: bool = False
    positive: bool = False
    opted_out: bool = False
    reply_after: timedelta | None = None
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
        o = Outcome(day=r["campaign__followup_day"] or 0, delivered=r["status"] == S.DELIVERED,
                    cost=abs(r["message__price"]) if r["message__price"] is not None else None)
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
        out_at = opted_out_at.get(phones.get(r["contact_id"]))
        if out_at is not None and at <= out_at < until_at:
            o.opted_out = True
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


def campaign_report(campaign) -> dict | None:
    """Results for one campaign: its first send plus its follow-up days (a follow-up day's page shows just it)."""
    ids = [campaign.id] + ([] if campaign.parent_id else list(campaign.followup_runs.values_list("id", flat=True)))
    items = outcomes(campaign.organization, ids)
    if not items:
        return None
    days = by_day(items)
    total = summarize(items)
    return {"total": total, "days": days if len(days) > 1 else [], "wait": wait_label(total["median_reply_minutes"])}

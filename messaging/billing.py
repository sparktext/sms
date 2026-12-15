"""
What one brand's texting costs, read from Twilio.

Several brands share one Twilio account, and Twilio's bill doesn't say which brand a charge is for. So each part of a
brand's cost comes from what can be tied to that brand:

  Texts sent / received   exact: each text's own price (Twilio's Message "price"), stored on the Message.
  US carrier fees         estimated: Twilio bills them separately, per segment. The account's carrier fees per
                          segment sent (same dates) x this brand's segments.
  Phone numbers           this brand's share: the account's phone number charges x (this brand's numbers / all the
                          account's numbers).
  A2P 10DLC registration  matched by date: Twilio bills registration on the day a brand is registered or vetted, a
                          campaign is registered, or a campaign's monthly fee comes due. Each day's registration
                          charge (category "a2p-registration-fees", Twilio's documented total) goes to the brands
                          that had one of those events that day (split if several did). This brand's brand and
                          campaigns are the ones its phone numbers are registered under. A monthly charge on a day
                          with no event is split by the campaigns active then.

All dates are Twilio's billing days (UTC). The worker reads Twilio every few minutes; see run_billing_sync.
"""
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.db.models import Count, Max, Min, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from .models import Message, PhoneNumber, TwilioAccountInfo, TwilioDailyUsage

logger = logging.getLogger(__name__)

PRICE_SYNC_EVERY = timedelta(minutes=5)
USAGE_SYNC_EVERY = timedelta(minutes=30)
ACCOUNT_SYNC_EVERY = timedelta(hours=6)
PRICE_LOOKBACK = timedelta(days=35)        # texts older than this that never got a price are left alone
PRICE_SETTLE = timedelta(minutes=2)        # Twilio prices a text a little after it's sent
USAGE_BACKFILL_DAYS = 400                  # first read: this far back
USAGE_REFRESH_DAYS = 3                     # later reads: the last few days again (Twilio finalizes them late)
ZERO = Decimal("0")

REGISTRATION = "a2p-registration-fees"     # Twilio: "All Messaging A2P Registration Fees"
CARRIER_FEES = "sms-messages-carrierfees"
SMS_OUT = "sms-outbound"
NUMBERS = "phonenumbers"
TRACKED = [REGISTRATION, CARRIER_FEES, SMS_OUT, NUMBERS]

EVENT_LABELS = {
    "brand": "Brand registration",
    "vetting": "Brand vetting",
    "campaign": "Campaign registration & vetting",
    "monthly": "Campaign monthly fee",
}


# ---------------------------------------------------------------------------
# Reading Twilio
# ---------------------------------------------------------------------------

def twilio_enabled() -> bool:
    from .providers import TwilioProvider, get_sms_provider
    try:
        provider = get_sms_provider()
        return isinstance(provider, TwilioProvider) and bool(provider.account_sid and provider.auth_token)
    except Exception:
        return False


def _client():
    from .providers import TwilioProvider
    return TwilioProvider()._get_client()


def _money(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return abs(Decimal(str(value)))
    except Exception:
        return None


def _day(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def sync_message_prices(now=None, limit: int = 5000) -> int:
    """Reads Twilio's price for texts that don't have one yet. Returns how many got their price."""
    now = now or timezone.now()
    pending = Message.objects.filter(provider="twilio", provider_message_sid__isnull=False, price__isnull=True,
                                     created_at__lt=now - PRICE_SETTLE, created_at__gte=now - PRICE_LOOKBACK)
    oldest = pending.order_by("created_at").values_list("created_at", flat=True).first()
    if oldest is None:
        return 0
    prices = {}
    # One list call (1,000 a page) instead of one call per text; newest first, so stop at `limit`
    for m in _client().api.v2010.account.messages.list(date_sent_after=oldest - timedelta(hours=1),
                                                       page_size=1000, limit=limit):
        price = _money(getattr(m, "price", None))
        if price is not None:
            prices[m.sid] = (price, (getattr(m, "price_unit", "") or "USD")[:3])
    updated = []
    for msg in pending.filter(provider_message_sid__in=list(prices)).only("id", "provider_message_sid"):
        msg.price, msg.price_unit = prices[msg.provider_message_sid]
        msg.price_checked_at = now
        updated.append(msg)
    Message.objects.bulk_update(updated, ["price", "price_unit", "price_checked_at"], batch_size=500)
    pending.exclude(provider_message_sid__in=list(prices)).update(price_checked_at=now)
    return len(updated)


def sync_daily_usage(now=None) -> int:
    """Reads the account's charges per day for the categories billing needs. Returns how many days were saved."""
    now = now or timezone.now()
    today = now.astimezone(UTC).date()
    have = TwilioDailyUsage.objects.exists()
    start = today - timedelta(days=USAGE_REFRESH_DAYS if have else USAGE_BACKFILL_DAYS)
    daily = _client().api.v2010.account.usage.records.daily
    saved = 0
    for category in TRACKED:
        for r in daily.list(category=category, start_date=start, end_date=today, page_size=1000):
            day = _day(getattr(r, "start_date", None))
            if day is None:
                continue
            price = _money(getattr(r, "price", None)) or ZERO
            count = _money(getattr(r, "count", None)) or ZERO
            if not price and not count and not TwilioDailyUsage.objects.filter(day=day, category=category).exists():
                continue                                       # nothing that day: no row
            TwilioDailyUsage.objects.update_or_create(day=day, category=category,
                                                      defaults={"price": price, "count": count})
            saved += 1
    return saved


def sync_account_info(now=None) -> None:
    """Reads the account's A2P brands (with vetting dates), campaigns (with their phone numbers) and number count."""
    now = now or timezone.now()
    info = TwilioAccountInfo.current()
    try:
        client = _client()
        msg = client.messaging.v1
        brands = []
        for b in msg.brand_registrations.list():
            try:
                vettings = [str(_day(v.date_created)) for v in msg.brand_registrations(b.sid).brand_vettings.list()
                            if _day(getattr(v, "date_created", None))]
            except Exception:
                vettings = []
            brands.append({"sid": b.sid, "created": str(_day(b.date_created)), "status": getattr(b, "status", ""),
                           "vettings": vettings})
        campaigns = []
        for svc in msg.services.list():
            numbers = [p.phone_number for p in msg.services(svc.sid).phone_numbers.list()]
            for cp in msg.services(svc.sid).us_app_to_person.list():
                campaigns.append({"sid": cp.sid, "brand": cp.brand_registration_sid, "service": svc.sid,
                                  "created": str(_day(cp.date_created)), "numbers": numbers,
                                  "status": getattr(cp, "campaign_status", "")})
        info.a2p = {"brands": brands, "campaigns": campaigns}
        info.number_count = len(client.api.v2010.account.incoming_phone_numbers.list())
        info.fetched_at, info.error = now, ""
    except Exception as exc:
        logger.warning("Reading A2P registrations from Twilio failed: %s", exc)
        info.error = str(exc)[:300]
    info.save()


def _due(name: str, every: timedelta, now) -> bool:
    from scheduling.models import WorkerHeartbeat
    last = WorkerHeartbeat.objects.filter(name=name).values_list("last_seen", flat=True).first()
    if last and now - last < every:
        return False
    WorkerHeartbeat.objects.update_or_create(name=name, defaults={"last_seen": now})
    return True


def run_billing_sync(now=None, force: bool = False) -> int:
    """Worker: text prices every 5 minutes, daily charges every 30, A2P registrations every 6 hours."""
    now = now or timezone.now()
    if not twilio_enabled():
        return 0
    priced = 0
    for name, every, job in (("billing_prices", PRICE_SYNC_EVERY, sync_message_prices),
                             ("billing_usage", USAGE_SYNC_EVERY, sync_daily_usage),
                             ("billing_account", ACCOUNT_SYNC_EVERY, sync_account_info)):
        if force or _due(name, every, now):
            try:
                result = job(now)
                if job is sync_message_prices:
                    priced = result
            except Exception:
                logger.exception("Billing sync (%s) failed", name)
    return priced


def last_synced():
    from scheduling.models import WorkerHeartbeat
    return WorkerHeartbeat.objects.filter(name="billing_prices").values_list("last_seen", flat=True).first()


# ---------------------------------------------------------------------------
# Which registration charges are this brand's
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    day: date
    brand: str
    kind: str


def _add_months(d: date, n: int) -> date:
    import calendar
    month = d.month - 1 + n
    year, month = d.year + month // 12, month % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _events(a2p: dict, until: date) -> list[Event]:
    out = []
    for b in a2p.get("brands", []):
        if _day(b.get("created")):
            out.append(Event(_day(b["created"]), b["sid"], "brand"))
        out += [Event(_day(v), b["sid"], "vetting") for v in b.get("vettings", []) if _day(v)]
    for c in a2p.get("campaigns", []):
        created = _day(c.get("created"))
        if not created:
            continue
        out.append(Event(created, c.get("brand", ""), "campaign"))
        n = 1
        while (due := _add_months(created, n)) <= until:
            out.append(Event(due, c.get("brand", ""), "monthly"))
            n += 1
    return out


def brand_registrations(org, a2p: dict) -> set[str]:
    """This brand's A2P brand registrations on Twilio: the brands of the campaigns its phone numbers are under."""
    mine = set(PhoneNumber.objects.filter(organization=org).values_list("e164", flat=True))
    return {c.get("brand", "") for c in a2p.get("campaigns", []) if mine & set(c.get("numbers", []))} - {""}


def registration_costs(org, start: date, end: date) -> dict:
    """This brand's share of the account's A2P registration charges between two days."""
    a2p = TwilioAccountInfo.current().a2p or {}
    mine = brand_registrations(org, a2p)
    events = _events(a2p, end)
    by_day = defaultdict(list)
    for e in events:
        by_day[e.day].append(e)
    campaigns = [(c.get("brand", ""), _day(c.get("created"))) for c in a2p.get("campaigns", [])]
    items: dict[tuple, Decimal] = defaultdict(Decimal)
    per_day: dict[date, Decimal] = defaultdict(Decimal)
    unmatched = ZERO
    for row in TwilioDailyUsage.objects.filter(category=REGISTRATION, day__gte=start, day__lte=end, price__gt=0):
        # the events that day (or a day either side: Twilio's billing day can be off by one from the event)
        matched = by_day.get(row.day) or by_day.get(row.day - timedelta(days=1), []) + \
            by_day.get(row.day + timedelta(days=1), [])
        if matched:
            each = row.price / len(matched)
            for e in matched:
                if e.brand in mine:
                    items[(e.kind, e.day)] += each
                    per_day[row.day] += each
            continue
        active = [b for b, created in campaigns if created and created <= row.day]
        if active:                                          # a monthly charge on its own day: split by campaigns
            share = row.price * sum(1 for b in active if b in mine) / len(active)
            if share:
                items[("monthly", row.day)] += share
                per_day[row.day] += share
        else:
            unmatched += row.price
    item_list = [{"label": EVENT_LABELS[kind], "day": day, "cost": cost}
                 for (kind, day), cost in sorted(items.items(), key=lambda kv: kv[0][1], reverse=True)]
    return {"cost": sum(items.values(), ZERO), "items": item_list, "per_day": per_day, "unmatched": unmatched,
            "found": bool(mine), "brands": len(a2p.get("brands", [])), "mine": len(mine)}


# ---------------------------------------------------------------------------
# One brand's costs between two days
# ---------------------------------------------------------------------------

def _bounds(start: date, end: date):
    return (datetime.combine(start, datetime.min.time(), tzinfo=UTC),
            datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC))


def brand_texts(org, start: date | None = None, end: date | None = None):
    qs = Message.objects.filter(organization=org, provider="twilio", provider_message_sid__isnull=False)
    if start and end:
        lo, hi = _bounds(start, end)
        qs = qs.filter(created_at__gte=lo, created_at__lt=hi)
    return qs


def _sums(qs) -> dict:
    out = qs.aggregate(cost=Sum("price"), texts=Count("id"), pending=Count("id", filter=Q(price__isnull=True)),
                       priced=Count("id", filter=Q(price__isnull=False)), segments=Sum(Coalesce("num_segments", 1)))
    cost = out["cost"] or ZERO
    return {"cost": cost, "texts": out["texts"], "pending": out["pending"], "segments": out["segments"] or 0,
            "per_text": (cost / out["priced"]) if out["priced"] else ZERO}


def carrier_rate(start: date | None = None, end: date | None = None) -> Decimal:
    """The account's carrier fees per text segment sent (between the days, else all time)."""
    def rate(qs):
        fees = qs.filter(category=CARRIER_FEES).aggregate(s=Sum("price"))["s"] or ZERO
        sent = qs.filter(category=SMS_OUT).aggregate(s=Sum("count"))["s"] or ZERO
        return fees / sent if sent else ZERO
    if start and end:
        found = rate(TwilioDailyUsage.objects.filter(day__gte=start, day__lte=end))
        if found:
            return found
    return rate(TwilioDailyUsage.objects.all())


def number_share(org) -> tuple[Decimal, int, int]:
    """(share, this brand's numbers, all the account's numbers) for splitting phone number charges."""
    mine = PhoneNumber.objects.filter(organization=org, is_active=True).count()
    total = TwilioAccountInfo.current().number_count or PhoneNumber.objects.filter(is_active=True).count()
    return (Decimal(mine) / Decimal(total) if total else ZERO), mine, total


def brand_costs(org, start: date, end: date) -> dict:
    """Everything this brand spent between two days (UTC): the lines of the bill, and each day."""
    texts = brand_texts(org, start, end)
    sent = _sums(texts.filter(direction=Message.Direction.OUTBOUND))
    received = _sums(texts.filter(direction=Message.Direction.INBOUND))
    rate = carrier_rate(start, end)
    share, my_numbers, all_numbers = number_share(org)
    number_days = TwilioDailyUsage.objects.filter(category=NUMBERS, day__gte=start, day__lte=end)
    numbers = (sum((r.price for r in number_days), ZERO) * share)
    reg = registration_costs(org, start, end)
    carrier = rate * sent["segments"]

    days: dict[date, dict] = defaultdict(lambda: {"sent": ZERO, "received": ZERO, "carrier": ZERO,
                                                  "numbers": ZERO, "registration": ZERO})
    per = (texts.annotate(d=TruncDate("created_at", tzinfo=UTC)).values("d", "direction")
           .annotate(cost=Sum("price"), segments=Sum(Coalesce("num_segments", 1))))
    for r in per:
        row = days[r["d"]]
        if r["direction"] == Message.Direction.OUTBOUND:
            row["sent"] += r["cost"] or ZERO
            row["carrier"] += rate * (r["segments"] or 0)
        else:
            row["received"] += r["cost"] or ZERO
    for r in number_days:
        days[r.day]["numbers"] += r.price * share
    for day, cost in reg["per_day"].items():
        days[day]["registration"] += cost
    day_rows = []
    for day in sorted(days, reverse=True):
        row = days[day]
        row["total"] = sum(row.values(), ZERO)
        if row["total"]:
            day_rows.append({"day": day, **row})

    total = sent["cost"] + received["cost"] + carrier + numbers + reg["cost"]
    both = sent["texts"] - sent["pending"] + received["texts"] - received["pending"]
    return {
        "start": start, "end": end, "total": total,
        "sent": sent, "received": received,
        "carrier": {"cost": carrier, "rate": rate},
        "numbers": {"cost": numbers, "mine": my_numbers, "all": all_numbers},
        "registration": reg,
        "per_text": ((sent["cost"] + received["cost"]) / both) if both else ZERO,
        "kinds": sent_by_kind(org, texts),
        "days": day_rows,
    }


def sent_by_kind(org, texts) -> list[dict]:
    """Texts sent, split: campaigns, automations, conversation replies."""
    from campaigns.models import AutomationSend, CampaignRecipient
    out = texts.filter(direction=Message.Direction.OUTBOUND)
    campaign_ids = CampaignRecipient.objects.filter(campaign__organization=org, message__isnull=False) \
        .values("message_id")
    automation_ids = AutomationSend.objects.filter(automation__organization=org, message__isnull=False) \
        .values("message_id")
    return [
        {"name": "Campaigns", **_sums(out.filter(id__in=campaign_ids))},
        {"name": "Automations (birthdays, renewals)",
         **_sums(out.filter(id__in=automation_ids).exclude(id__in=campaign_ids))},
        {"name": "Conversation replies (AI and agents)",
         **_sums(out.exclude(id__in=campaign_ids).exclude(id__in=automation_ids))},
    ]


def campaign_costs(org, start: date | None = None, end: date | None = None) -> list[dict]:
    """Each campaign (its follow-up days included): texts, leads texted, cost, cost per lead."""
    from campaigns.models import Campaign, CampaignRecipient
    rate = carrier_rate(start, end)
    qs = CampaignRecipient.objects.filter(campaign__organization=org, message__isnull=False)
    if start and end:
        lo, hi = _bounds(start, end)
        qs = qs.filter(message__created_at__gte=lo, message__created_at__lt=hi)
    rows = (qs.annotate(root=Coalesce("campaign__parent_id", "campaign_id")).values("root")
            .annotate(texts=Count("id"), leads=Count("contact", distinct=True), cost=Sum("message__price"),
                      pending=Count("id", filter=Q(message__price__isnull=True)),
                      segments=Sum(Coalesce("message__num_segments", 1))))
    names = {c.id: c for c in Campaign.objects.filter(organization=org, parent__isnull=True)}
    out = []
    for r in rows:
        camp = names.get(r["root"])
        if camp is None:
            continue
        cost = r["cost"] or ZERO
        fees = rate * (r["segments"] or 0)
        total = cost + fees
        out.append({"campaign": camp, "texts": r["texts"], "leads": r["leads"], "segments": r["segments"] or 0,
                    "cost": cost, "carrier_fees": fees, "total": total, "pending": r["pending"],
                    "per_lead": (total / r["leads"]) if r["leads"] else ZERO,
                    "followups": camp.followup_runs.exists()})
    out.sort(key=lambda r: -r["total"])
    return out


def recipient_costs(qs, rate: Decimal | None = None) -> dict:
    """What some campaign texts (CampaignRecipient rows) cost: Twilio's price for each text plus the estimated
    carrier fees for its segments. Leads = the different people texted; per_text = cost per text sent.
    Without a rate, the carrier fee rate of the days these texts went out (else all time) is used."""
    texts = qs.filter(message__isnull=False)
    out = texts.aggregate(texts=Count("id"), leads=Count("contact", distinct=True), cost=Sum("message__price"),
                          pending=Count("id", filter=Q(message__price__isnull=True)),
                          segments=Sum(Coalesce("message__num_segments", 1)))
    if rate is None:
        span = texts.aggregate(first=Min("message__created_at"), last=Max("message__created_at"))
        rate = carrier_rate(_day(span["first"]), _day(span["last"])) if span["first"] else ZERO
    cost = out["cost"] or ZERO
    fees = rate * (out["segments"] or 0)
    total = cost + fees
    return {"texts": out["texts"], "leads": out["leads"], "segments": out["segments"] or 0, "cost": cost,
            "carrier_fees": fees, "total": total, "pending": out["pending"], "rate": rate,
            "per_lead": (total / out["leads"]) if out["leads"] else ZERO,
            "per_text": (total / out["texts"]) if out["texts"] else ZERO}


def campaign_totals(org, start: date | None = None, end: date | None = None) -> dict:
    """All campaigns together: what they cost and the cost per lead texted."""
    from campaigns.models import CampaignRecipient
    rows = campaign_costs(org, start, end)
    qs = CampaignRecipient.objects.filter(campaign__organization=org, message__isnull=False)
    if start and end:
        lo, hi = _bounds(start, end)
        qs = qs.filter(message__created_at__gte=lo, message__created_at__lt=hi)
    total = sum((r["total"] for r in rows), ZERO)
    leads = qs.values("contact").distinct().count()
    return {"total": total, "leads": leads, "per_lead": (total / leads) if leads else ZERO,
            "texts": sum(r["texts"] for r in rows), "pending": sum(r["pending"] for r in rows),
            "estimated_fees": any(r["carrier_fees"] for r in rows)}


def dashboard_costs(org) -> dict:
    """For the owner's dashboard: campaigns' cost and cost per lead, and the cost per text (sent and received)."""
    both = _sums(brand_texts(org))
    return {**campaign_totals(org), "per_text": both["per_text"], "all_texts": both["texts"]}

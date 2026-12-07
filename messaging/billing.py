"""
What texting costs, read from Twilio.

Two sources, both refreshed by the campaign worker (and the Refresh button on the Billing page):
  1. Each text's own price (Twilio's Message "price"), stored on the Message once Twilio has billed it. That gives
     exact per-brand, per-campaign and per-lead costs.
  2. The account's usage by category (Usage Records API): texts, US carrier fees, phone numbers, A2P 10DLC
     registration... That's everything Twilio charged, but for the whole Twilio account, not one brand. It is only
     shown to a brand when it is the only brand texting from this account (the pilot), so no brand sees another's.

Carrier fees are billed by Twilio separately from a text's price (per segment). For campaigns they are estimated
from the account's carrier fees per segment, and marked as an estimate.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Message, PhoneNumber, TwilioUsage

logger = logging.getLogger(__name__)

PRICE_SYNC_EVERY = timedelta(minutes=5)
USAGE_SYNC_EVERY = timedelta(minutes=30)
PRICE_LOOKBACK = timedelta(days=35)        # texts older than this that never got a price are left alone
PRICE_SETTLE = timedelta(minutes=2)        # Twilio prices a text a little after it's sent
ZERO = Decimal("0")

# Usage categories, grouped for the breakdown. First match wins; anything else is "Other".
GROUPS = [
    ("Registration & compliance", ("a2p", "trust", "brand", "campaign", "shortcode", "cnam", "lookup",
                                   "verify", "10dlc", "tollfree-verification")),
    ("Carrier fees", ("carrierfees",)),
    ("Texts", ("sms", "mms", "messaging", "rcs", "channels", "conversations")),
    ("Phone numbers", ("phonenumbers", "phone-numbers")),
    ("Calls", ("calls", "voice", "recordings", "transcriptions", "sip", "pv")),
]
LABELS = {
    "a2p-registration-fees": "A2P 10DLC registration (brand & campaign)",
    "sms-messages-carrierfees": "US carrier fees on texts",
    "mms-messages-carrierfees": "US carrier fees on picture texts",
    "sms-outbound": "Texts sent",
    "sms-inbound": "Texts received",
    "phonenumbers-local": "Local phone numbers",
    "phonenumbers-tollfree": "Toll-free phone numbers",
}
TOTAL_CATEGORY = "totalprice"


# ---------------------------------------------------------------------------
# Twilio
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


def refresh_usage(now=None) -> None:
    """Reads the account's charges by category for this month, last month and all time."""
    now = now or timezone.now()
    records_api = _client().api.v2010.account.usage.records
    for period in TwilioUsage.Period.values:
        row, _ = TwilioUsage.objects.get_or_create(period=period)
        try:
            records = []
            for r in getattr(records_api, period).list():
                price = _money(getattr(r, "price", None)) or ZERO
                if price or r.category == TOTAL_CATEGORY:
                    records.append({"category": r.category, "description": getattr(r, "description", "") or "",
                                    "price": str(price), "unit": (getattr(r, "price_unit", "") or "usd").upper(),
                                    "count": str(getattr(r, "count", "") or ""),
                                    "count_unit": getattr(r, "count_unit", "") or ""})
            row.records, row.fetched_at, row.error = records, now, ""
        except Exception as exc:
            logger.warning("Twilio usage (%s) failed: %s", period, exc)
            row.error = str(exc)[:300]
        row.save()


def _due(name: str, every: timedelta, now) -> bool:
    from scheduling.models import WorkerHeartbeat
    last = WorkerHeartbeat.objects.filter(name=name).values_list("last_seen", flat=True).first()
    if last and now - last < every:
        return False
    WorkerHeartbeat.objects.update_or_create(name=name, defaults={"last_seen": now})
    return True


def run_billing_sync(now=None, force: bool = False) -> int:
    """Worker: text prices every 5 minutes, account usage every 30. Returns how many texts got a price."""
    now = now or timezone.now()
    if not twilio_enabled():
        return 0
    priced = 0
    if force or _due("billing_prices", PRICE_SYNC_EVERY, now):
        try:
            priced = sync_message_prices(now)
        except Exception:
            logger.exception("Reading text prices from Twilio failed")
    if force or _due("billing_usage", USAGE_SYNC_EVERY, now):
        refresh_usage(now)
    return priced


# ---------------------------------------------------------------------------
# The account's charges (Usage Records)
# ---------------------------------------------------------------------------

def single_brand(org) -> bool:
    """Is this the only brand texting from the Twilio account? Only then are account-wide charges theirs."""
    orgs = set(PhoneNumber.objects.filter(is_active=True).values_list("organization_id", flat=True))
    return bool(org) and orgs <= {org.id}


def _group(category: str) -> str:
    for name, words in GROUPS:
        if any(w in category for w in words):
            return name
    return "Other"


def usage_breakdown(period: str = TwilioUsage.Period.ALL_TIME) -> dict:
    """{total, groups: [{name, total, items: [{label, category, price, count}]}], fetched_at, error}. Twilio's
    categories nest (sms > sms-outbound): only the most detailed ones are listed, so nothing is counted twice."""
    row = TwilioUsage.objects.filter(period=period).first()
    if row is None:
        return {"total": None, "groups": [], "fetched_at": None, "error": "", "other": ZERO}
    records = [r for r in row.records if r.get("category")]
    total = next((Decimal(r["price"]) for r in records if r["category"] == TOTAL_CATEGORY), None)
    charged = [r for r in records if r["category"] != TOTAL_CATEGORY and Decimal(r["price"]) > 0]
    cats = [r["category"] for r in charged]
    leaves = [r for r in charged if not any(o != r["category"] and o.startswith(r["category"] + "-") for o in cats)]
    groups: dict[str, dict] = {}
    for r in sorted(leaves, key=lambda r: -Decimal(r["price"])):
        g = groups.setdefault(_group(r["category"]), {"name": _group(r["category"]), "total": ZERO, "items": []})
        price = Decimal(r["price"])
        g["total"] += price
        g["items"].append({"label": LABELS.get(r["category"]) or r.get("description") or r["category"],
                           "category": r["category"], "price": price,
                           "count": r.get("count", ""), "count_unit": r.get("count_unit", "")})
    order = [name for name, _ in GROUPS] + ["Other"]
    listed = sum((g["total"] for g in groups.values()), ZERO)
    return {"total": total if total is not None else listed,
            "groups": sorted(groups.values(), key=lambda g: order.index(g["name"])),
            "other": max(ZERO, (total or listed) - listed),
            "fetched_at": row.fetched_at, "error": row.error}


def carrier_fee_per_segment() -> Decimal:
    """The account's carrier fees per text segment sent (all time), to estimate a campaign's share."""
    row = TwilioUsage.objects.filter(period=TwilioUsage.Period.ALL_TIME).first()
    fees = sum((Decimal(r["price"]) for r in (row.records if row else [])
                if r.get("category") == "sms-messages-carrierfees"), ZERO)
    if not fees:
        return ZERO
    segments = (Message.objects.filter(direction=Message.Direction.OUTBOUND, provider="twilio",
                                       provider_message_sid__isnull=False)
                .aggregate(n=Sum(Coalesce("num_segments", 1)))["n"] or 0)
    return fees / segments if segments else ZERO


# ---------------------------------------------------------------------------
# One brand's texts (exact, from each text's price)
# ---------------------------------------------------------------------------

def _sums(qs) -> dict:
    out = qs.aggregate(cost=Sum("price"), texts=Count("id"), pending=Count("id", filter=Q(price__isnull=True)),
                       segments=Sum(Coalesce("num_segments", 1)))
    return {"cost": out["cost"] or ZERO, "texts": out["texts"], "pending": out["pending"],
            "segments": out["segments"] or 0}


def brand_messaging(org) -> dict:
    """This brand's text costs by kind: campaigns, automations, conversation replies, texts received."""
    from campaigns.models import AutomationSend, CampaignRecipient
    sent = Message.objects.filter(organization=org, provider="twilio", provider_message_sid__isnull=False)
    campaign_ids = CampaignRecipient.objects.filter(campaign__organization=org, message__isnull=False) \
        .values("message_id")
    automation_ids = AutomationSend.objects.filter(automation__organization=org, message__isnull=False) \
        .values("message_id")
    out = sent.filter(direction=Message.Direction.OUTBOUND)
    rows = [
        ("Campaign texts", _sums(out.filter(id__in=campaign_ids))),
        ("Automations (birthdays, renewals)", _sums(out.filter(id__in=automation_ids).exclude(id__in=campaign_ids))),
        ("Conversation replies (AI and agents)",
         _sums(out.exclude(id__in=campaign_ids).exclude(id__in=automation_ids))),
        ("Texts received from leads", _sums(sent.filter(direction=Message.Direction.INBOUND))),
    ]
    rate = carrier_fee_per_segment() if single_brand(org) else ZERO
    out_segments = sum(r["segments"] for name, r in rows if name != "Texts received from leads")
    total = sum((r["cost"] for _, r in rows), ZERO)
    return {"rows": [{"name": n, **r} for n, r in rows], "total": total,
            "pending": sum(r["pending"] for _, r in rows),
            "carrier_fees_est": (rate * out_segments).quantize(Decimal("0.01")) if rate else ZERO}


def campaign_costs(org) -> list[dict]:
    """Each campaign (its follow-up days included): texts, leads texted, cost, cost per lead."""
    from campaigns.models import Campaign, CampaignRecipient
    rate = carrier_fee_per_segment() if single_brand(org) else ZERO
    rows = (CampaignRecipient.objects.filter(campaign__organization=org, message__isnull=False)
            .annotate(root=Coalesce("campaign__parent_id", "campaign_id"))
            .values("root")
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
        fees = (rate * (r["segments"] or 0)).quantize(Decimal("0.0001")) if rate else ZERO
        total = cost + fees
        out.append({"campaign": camp, "texts": r["texts"], "leads": r["leads"], "segments": r["segments"] or 0,
                    "cost": cost, "carrier_fees": fees, "total": total, "pending": r["pending"],
                    "per_lead": (total / r["leads"]) if r["leads"] else ZERO,
                    "followups": camp.followup_runs.exists()})
    out.sort(key=lambda r: -r["total"])
    return out


def campaign_totals(org) -> dict:
    """All campaigns together: what they cost and the cost per lead texted (for the dashboard)."""
    from campaigns.models import CampaignRecipient
    rows = campaign_costs(org)
    total = sum((r["total"] for r in rows), ZERO)
    leads = (CampaignRecipient.objects.filter(campaign__organization=org, message__isnull=False)
             .values("contact").distinct().count())
    return {"total": total, "leads": leads, "per_lead": (total / leads) if leads else ZERO,
            "texts": sum(r["texts"] for r in rows), "pending": sum(r["pending"] for r in rows),
            "estimated_fees": any(r["carrier_fees"] for r in rows)}


def last_synced():
    from scheduling.models import WorkerHeartbeat
    return WorkerHeartbeat.objects.filter(name="billing_prices").values_list("last_seen", flat=True).first()


def by_month(org, months: int = 6) -> list[dict]:
    """This brand's text costs per month (newest first)."""
    from django.db.models.functions import TruncMonth
    rows = (Message.objects.filter(organization=org, provider="twilio", price__isnull=False)
            .annotate(month=TruncMonth("created_at")).values("month")
            .annotate(cost=Sum("price"), texts=Count("id")).order_by("-month")[:months])
    return [dict(r) for r in rows]

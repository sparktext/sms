"""Billing (owner only): what this brand's texting cost, read from Twilio."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from core.permissions import owner_required

from . import billing
from .models import TwilioUsage

REFRESH_COOLDOWN = timedelta(seconds=60)


@login_required
@never_cache
@owner_required
def billing_page(request):
    org = request.user.organization
    period = request.GET.get("period", TwilioUsage.Period.ALL_TIME)
    if period not in TwilioUsage.Period.values:
        period = TwilioUsage.Period.ALL_TIME
    solo = billing.single_brand(org)
    usage = billing.usage_breakdown(period) if solo else None
    texts = billing.brand_messaging(org)
    campaigns = billing.campaign_costs(org)
    totals = billing.campaign_totals(org)
    return render(request, "messaging/billing.html", {
        "twilio": billing.twilio_enabled(),
        "single_brand": solo,
        "period": period,
        "period_label": dict(TwilioUsage.Period.choices)[period],
        "periods": TwilioUsage.Period.choices,
        "usage": usage,
        "texts": texts,
        "campaigns": campaigns,
        "totals": totals,
        "months": billing.by_month(org),
        "brand_total": usage["total"] if usage and usage["total"] is not None else texts["total"],
        "last_synced": billing.last_synced(),
    })


@login_required
@require_POST
@owner_required
def billing_refresh(request):
    """Reads the latest prices and charges from Twilio now (at most once a minute)."""
    from scheduling.models import WorkerHeartbeat
    now = timezone.now()
    last = WorkerHeartbeat.objects.filter(name="billing_refresh").values_list("last_seen", flat=True).first()
    if last and now - last < REFRESH_COOLDOWN:
        messages.info(request, "Just refreshed. Try again in a minute.")
    elif not billing.twilio_enabled():
        messages.error(request, "Twilio isn't connected, so there's nothing to read yet.")
    else:
        WorkerHeartbeat.objects.update_or_create(name="billing_refresh", defaults={"last_seen": now})
        priced = billing.run_billing_sync(now, force=True)
        messages.success(request, f"Updated from Twilio. {priced} new text price{'s' if priced != 1 else ''}.")
    period = request.POST.get("period", "")
    query = f"?period={period}" if period in TwilioUsage.Period.values else ""
    return redirect(reverse("messaging:billing") + query)

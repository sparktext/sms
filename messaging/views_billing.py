"""Billing (owner only): what this brand's texting cost, read from Twilio, for any days you pick."""
from datetime import UTC, date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from core.permissions import owner_required

from . import billing
from .models import Message, TwilioAccountInfo

REFRESH_COOLDOWN = timedelta(seconds=60)
PRESETS = [("today", "Today"), ("yesterday", "Yesterday"), ("7d", "Last 7 days"), ("30d", "Last 30 days"),
           ("this_month", "This month"), ("last_month", "Last month"), ("all", "All time")]


def _first_day(org) -> date:
    first = (Message.objects.filter(organization=org).order_by("created_at")
             .values_list("created_at", flat=True).first())
    return first.astimezone(UTC).date() if first else timezone.now().astimezone(UTC).date()


def date_range(request, org) -> tuple[date, date, str]:
    """The days asked for: ?from=YYYY-MM-DD&to=YYYY-MM-DD (the calendar), or ?range=<preset>. UTC days."""
    today = timezone.now().astimezone(UTC).date()
    try:
        start = date.fromisoformat(request.GET.get("from", ""))
        end = date.fromisoformat(request.GET.get("to", "") or today.isoformat())
        if start > end:
            start, end = end, start
        return start, min(end, today), "custom"
    except ValueError:
        pass
    preset = request.GET.get("range", "this_month")
    month_start = today.replace(day=1)
    if preset == "today":
        return today, today, preset
    if preset == "yesterday":
        return today - timedelta(days=1), today - timedelta(days=1), preset
    if preset == "7d":
        return today - timedelta(days=6), today, preset
    if preset == "30d":
        return today - timedelta(days=29), today, preset
    if preset == "last_month":
        last_end = month_start - timedelta(days=1)
        return last_end.replace(day=1), last_end, preset
    if preset == "all":
        return min(_first_day(org), today), today, preset
    return month_start, today, "this_month"


@login_required
@never_cache
@owner_required
def billing_page(request):
    org = request.user.organization
    start, end, preset = date_range(request, org)
    info = TwilioAccountInfo.current()
    return render(request, "messaging/billing.html", {
        "twilio": billing.twilio_enabled(),
        "start": start, "end": end, "preset": preset, "presets": PRESETS,
        "costs": billing.brand_costs(org, start, end),
        "campaigns": billing.campaign_costs(org, start, end),
        "totals": billing.campaign_totals(org, start, end),
        "last_synced": billing.last_synced(),
        "a2p_error": info.error,
        "today": timezone.now().astimezone(UTC).date(),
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
    query = request.POST.get("query", "")
    safe = all(ch.isalnum() or ch in "=&_-" for ch in query)          # only our own ?range= / ?from=&to=
    return redirect(reverse("messaging:billing") + (f"?{query}" if query and safe else ""))

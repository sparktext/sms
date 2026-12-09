"""Campaign analytics (owner only): how campaigns, texts, follow-up days and send times compare."""
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache

from . import analytics as an
from .models import Campaign

RANGES = (("30", "Last 30 days", 30), ("90", "Last 90 days", 90), ("365", "Last 12 months", 365), ("all", "All time", None))


@login_required
@never_cache
def campaign_analytics(request):
    org = request.user.organization
    if not org or not request.user.is_owner:
        raise PermissionDenied("Campaign analytics are for the account owner.")
    chosen = request.GET.get("range", "90")
    if chosen not in {key for key, _, _ in RANGES}:
        chosen = "90"
    days = next(d for key, _, d in RANGES if key == chosen)
    since = timezone.now() - timedelta(days=days) if days else None

    items = an.outcomes(org, since=since)
    campaigns = {c.id: c for c in Campaign.objects.filter(organization=org, id__in={o.root_id for o in items})}
    context = {
        "ranges": [(key, label) for key, label, _ in RANGES],
        "chosen": chosen,
        "has_data": bool(items),
        "total": an.summarize(items),
        "wait": an.wait_label(an.summarize(items)["median_reply_minutes"]) if items else "—",
        "campaigns": an.by_campaign(items, campaigns),
        "texts": an.by_text(items, org)[:15],
        "days": an.by_day(items),
        "heatmap": an.send_time_heatmap(items) if items else None,
        "lead_types": an.by_lead(items, "lead_type"),
        "lead_sources": an.by_lead(items, "lead_source"),
        "min_texts": an.MIN_TEXTS,
        "window_days": an.REPLY_WINDOW.days,
    }
    return render(request, "campaigns/analytics.html", context)

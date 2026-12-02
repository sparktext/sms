from django.db import migrations
from django.db.models import Count, Q


def recount(apps, schema_editor):
    """Campaign numbers were running totals that drifted (275 dispatched but 307 delivered): count every campaign's
    numbers again from its recipients (only where none of its leads were deleted). Dispatched = sent, delivered or
    failed."""
    Campaign = apps.get_model("campaigns", "Campaign")
    CampaignRecipient = apps.get_model("campaigns", "CampaignRecipient")
    for campaign_id, total in Campaign.objects.values_list("id", "total_recipients").iterator():
        rows = CampaignRecipient.objects.filter(campaign_id=campaign_id)
        if rows.count() < (total or 0):
            continue            # some of its leads were deleted (their rows with them): keep the numbers it has
        counts = rows.aggregate(
            sent_count=Count("id", filter=Q(status__in=["sent", "delivered", "failed"])),
            delivered_count=Count("id", filter=Q(status="delivered")),
            failed_count=Count("id", filter=Q(status="failed")),
            skipped_count=Count("id", filter=Q(status="skipped")),
        )
        Campaign.objects.filter(id=campaign_id).update(**counts)


class Migration(migrations.Migration):

    dependencies = [
        ("campaigns", "0010_quote_templates_by_lead_age"),
    ]

    operations = [
        migrations.RunPython(recount, migrations.RunPython.noop),
    ]

# The new Slack alerts for lead follow-ups (core/slack.py: quote_followup, renewal_soon) are on by default: added to
# each account that gets any alerts (one that turned them all off stays off). Settings -> Slack turns them off.

from django.db import migrations

NEW = ["quote_followup", "renewal_soon"]


def add_followups(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        events = org.slack_events if isinstance(org.slack_events, list) else None
        if events:
            added = [e for e in NEW if e not in events]
            if added:
                org.slack_events = [*events, *added]
                org.save(update_fields=["slack_events"])


def remove_followups(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        if isinstance(org.slack_events, list) and any(e in org.slack_events for e in NEW):
            org.slack_events = [e for e in org.slack_events if e not in NEW]
            org.save(update_fields=["slack_events"])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0021_user_slack_member_id'),
    ]

    operations = [
        migrations.RunPython(add_followups, remove_followups),
    ]

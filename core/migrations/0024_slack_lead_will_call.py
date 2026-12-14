# The new Slack alert for a lead who says they'll call (core/slack.py: lead_will_call) is on by default: added to
# each account that gets any alerts (one that turned them all off stays off). Settings -> Slack turns them off.

from django.db import migrations

NEW = ["lead_will_call"]


def add_will_call(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        events = org.slack_events if isinstance(org.slack_events, list) else None
        if events:
            added = [e for e in NEW if e not in events]
            if added:
                org.slack_events = [*events, *added]
                org.save(update_fields=["slack_events"])


def remove_will_call(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        if isinstance(org.slack_events, list) and any(e in org.slack_events for e in NEW):
            org.slack_events = [e for e in org.slack_events if e not in NEW]
            org.save(update_fields=["slack_events"])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0023_user_email_waiting_leads'),
    ]

    operations = [
        migrations.RunPython(add_will_call, remove_will_call),
    ]

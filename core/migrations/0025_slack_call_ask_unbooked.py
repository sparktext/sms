# The new Slack alert for a lead who asked for a call nobody could make and booked no other time
# (core/slack.py: call_ask_unbooked) is on by default: added to each account that gets any alerts (one that turned
# them all off stays off). Settings -> Slack turns it off.

from django.db import migrations

NEW = ["call_ask_unbooked"]


def add_call_ask(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        events = org.slack_events if isinstance(org.slack_events, list) else None
        if events:
            added = [e for e in NEW if e not in events]
            if added:
                org.slack_events = [*events, *added]
                org.save(update_fields=["slack_events"])


def remove_call_ask(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        if isinstance(org.slack_events, list) and any(e in org.slack_events for e in NEW):
            org.slack_events = [e for e in org.slack_events if e not in NEW]
            org.save(update_fields=["slack_events"])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0024_slack_lead_will_call'),
    ]

    operations = [
        migrations.RunPython(add_call_ask, remove_call_ask),
    ]

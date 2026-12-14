# The new Slack alert "Did you make this call?" (core/slack.py: call_unmarked) is on by default: every account
# already has its own saved list, so it's added to each that gets any alerts (one that turned them all off stays
# off). They can turn it off in Settings -> Slack.

from django.db import migrations


def add_call_unmarked(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        events = org.slack_events if isinstance(org.slack_events, list) else None
        if events and "call_unmarked" not in events:
            org.slack_events = [*events, "call_unmarked"]
            org.save(update_fields=["slack_events"])


def remove_call_unmarked(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    for org in Organization.objects.all():
        if isinstance(org.slack_events, list) and "call_unmarked" in org.slack_events:
            org.slack_events = [e for e in org.slack_events if e != "call_unmarked"]
            org.save(update_fields=["slack_events"])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0019_free_deleted_accounts_emails'),
    ]

    operations = [
        migrations.RunPython(add_call_unmarked, remove_call_unmarked),
    ]

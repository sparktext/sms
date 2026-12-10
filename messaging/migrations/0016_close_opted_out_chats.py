"""Chats with leads who have opted out move to Closed (from now on a STOP text closes the chat itself)."""
from django.db import migrations


def close_opted_out(apps, schema_editor):
    Conversation = apps.get_model("messaging", "Conversation")
    (Conversation.objects.filter(status__in=["open", "needs_human"], contact__sms_status="opted_out")
     .update(status="closed"))


class Migration(migrations.Migration):
    dependencies = [
        ("messaging", "0015_merge_0014_reply_reminders_0014_twilio_daily_usage"),
        ("contacts", "0008_contact_notes"),   # contacts' sms_status
    ]
    operations = [migrations.RunPython(close_opted_out, migrations.RunPython.noop)]

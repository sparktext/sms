"""Accounts deleted before this change still held their email, so it could never be used again: free it
(same as accounts.views.free_deleted_users_email does now at deletion)."""
from django.contrib.auth.hashers import make_password
from django.db import migrations


def free_emails(apps, schema_editor):
    User = apps.get_model("core", "User")
    EmailAddress = apps.get_model("account", "EmailAddress")
    SocialAccount = apps.get_model("socialaccount", "SocialAccount")
    AccountEvent = apps.get_model("core", "AccountEvent")
    for user in User.objects.filter(status="deleted").exclude(email__endswith="@deleted.invalid"):
        original = user.email
        EmailAddress.objects.filter(user=user).delete()
        SocialAccount.objects.filter(user=user).delete()
        stamp = int(user.deleted_at.timestamp()) if user.deleted_at else 0
        user.email = f"deleted-{user.pk}-{stamp}@deleted.invalid"
        user.password = make_password(None)
        user.save(update_fields=["email", "password"])
        AccountEvent.objects.create(user=user, user_public_id=user.public_id, event_type="account_deleted",
                                    metadata={"original_email": original, "email_freed_by": "migration"})


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0018_verify_invited_members"),
        ("account", "0001_initial"),
        ("socialaccount", "0006_alter_socialaccount_extra_data"),
    ]

    operations = [migrations.RunPython(free_emails, migrations.RunPython.noop)]

"""People who joined through an emailed invite own that email: mark it verified (they were being asked to
verify again at their next login) and skip the new-workspace onboarding."""
from django.db import migrations
from django.utils import timezone


def verify_invited_members(apps, schema_editor):
    User = apps.get_model("core", "User")
    UserProfile = apps.get_model("core", "UserProfile")
    Invite = apps.get_model("core", "OrganizationInvite")
    EmailAddress = apps.get_model("account", "EmailAddress")
    now = timezone.now()
    for inv in Invite.objects.filter(status="accepted"):
        user = User.objects.filter(email__iexact=inv.email, organization_id=inv.organization_id).first()
        if user is None:
            continue
        address = EmailAddress.objects.filter(user=user, email__iexact=user.email).first()
        if address is None:
            EmailAddress.objects.create(user=user, email=user.email, verified=True,
                                        primary=not EmailAddress.objects.filter(user=user, primary=True).exists())
        elif not address.verified:
            address.verified = True
            address.save(update_fields=["verified"])
        if not user.email_verified_at:
            user.email_verified_at = now
            user.save(update_fields=["email_verified_at"])
        profile, _ = UserProfile.objects.get_or_create(user=user)
        if not profile.onboarding_completed_at:
            profile.onboarding_completed_at = now
            profile.full_name = profile.full_name or f"{user.first_name} {user.last_name}".strip()
            profile.save(update_fields=["onboarding_completed_at", "full_name"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0017_continuous_campaigns"),
        ("account", "0001_initial"),
    ]

    operations = [migrations.RunPython(verify_invited_members, migrations.RunPython.noop)]

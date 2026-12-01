"""Quote templates named by how old the lead is (the New Campaign page picks one by the leads' age):
  Auto Quote 1 - New lead (1-7 days), 2 - Follow-up (8-30 days), 3 - Older lead (30+ days)
The 3 auto templates are renamed (their text stays the same) and the same 3 are added for home. A workspace that already
has a template with the new name keeps it; nothing is deleted."""
from django.db import migrations

RENAMES = [
    ("Auto Quote 1 - Intro (call offer)", "Auto Quote 1 - New lead (1-7 days)"),
    ("Auto Quote 2 - Follow-up (today or tomorrow)", "Auto Quote 2 - Follow-up (8-30 days)"),
    ("Auto Quote 3 - Re-engage older lead", "Auto Quote 3 - Older lead (30+ days)"),
]
HOME = [
    ("Home Quote 1 - New lead (1-7 days)",
     "Hi {{ first_name }}, it's Emma, virtual assistant for Pacific Haven Insurance agency in Millbrae. Thanks for "
     "requesting a home insurance quote! Can an agent call for 5 min to check which discounts you qualify for? Reply "
     "YES or a good time. STOP to opt out."),
    ("Home Quote 2 - Follow-up (8-30 days)",
     "Hi {{ first_name }}, Emma (virtual assistant) from Pacific Haven, your local Allstate agency. Following up on "
     "your home insurance inquiry. An agent can check which discounts you may qualify for in a quick call. Today or "
     "tomorrow? Reply TODAY or TOMORROW. STOP to opt out."),
    ("Home Quote 3 - Older lead (30+ days)",
     "Hi {{ first_name }}, Emma (virtual assistant) from Pacific Haven, your local Allstate agency. You asked about "
     "home insurance a while back. Many homeowners find discounts they didn't know about. Want an agent to check "
     "yours? Reply YES. STOP to opt out."),
]


def forwards(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    CampaignTemplate = apps.get_model("campaigns", "CampaignTemplate")
    TemplateCategory = apps.get_model("campaigns", "TemplateCategory")
    for org in Organization.objects.all():
        templates = CampaignTemplate.objects.filter(organization=org)
        if not (templates.exists() or TemplateCategory.objects.filter(organization=org).exists()):
            continue                                   # not set up yet: it gets them all when it is
        names = set(templates.values_list("name", flat=True))
        for old, new in RENAMES:
            if old in names and new not in names:
                templates.filter(name=old).update(name=new)
        missing = [(name, body) for name, body in HOME if name not in names]
        if missing and not TemplateCategory.objects.filter(organization=org, slug="follow_up").exists():
            TemplateCategory.objects.create(organization=org, slug="follow_up", name="Lead Follow-up",
                                            order=TemplateCategory.objects.filter(organization=org).count() + 1)
        CampaignTemplate.objects.bulk_create([
            CampaignTemplate(organization=org, name=name, category="follow_up", body=body, is_default=True)
            for name, body in missing
        ])


def backwards(apps, schema_editor):
    CampaignTemplate = apps.get_model("campaigns", "CampaignTemplate")
    for old, new in RENAMES:
        for t in CampaignTemplate.objects.filter(name=new):
            if not CampaignTemplate.objects.filter(organization_id=t.organization_id, name=old).exists():
                CampaignTemplate.objects.filter(pk=t.pk).update(name=old)


class Migration(migrations.Migration):

    dependencies = [
        ("campaigns", "0009_automation_test_sends"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]

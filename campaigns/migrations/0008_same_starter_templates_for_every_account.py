"""Every account gets the same 12 starter templates (the ones in DEFAULT_CAMPAIGN_TEMPLATES): existing accounts get
any they're missing. Templates an account already has (same name) are kept as they are, and nothing is deleted."""
from django.db import migrations

CATEGORY_NAMES = {
    "marketing": "Marketing & Broadcasts",
    "quick_reply": "Quick Replies",
    "follow_up": "Lead Follow-up",
    "transactional": "Transactional & Reminders",
    "birthday": "Birthday",
    "renewals": "Renewals",
}
TEMPLATES = [
    ('marketing', 'Auto Insurance Annual Review',
     'Hi {{ first_name }}, this is {{ business_name }}. Drivers in your area are saving an average of $450/year by reviewing their auto coverage. Reply YES to compare your rates today! Reply STOP to opt out.'),
    ('marketing', 'Home & Auto Bundle Promotion',
     'Exclusive VIP Deal: Hi {{ first_name }}, bundle your home and auto policies with {{ business_name }} this month to unlock up to 25% in multi-policy savings! Reply REVIEW to see your numbers. Reply STOP to opt out.'),
    ('quick_reply', 'Office Hours & Location',
     'Our office is located at 475 El Camino Real, Suite 301, Millbrae, CA 94030. We are open Mon - Fri, 9:00 AM - 6:00 PM PST. Feel free to call us anytime!'),
    ('quick_reply', 'Quote In Progress Update',
     'Thank you for your patience! A licensed agent from our team is reviewing your details to prepare your customized quotes and will message you shortly.'),
    ('quick_reply', 'Quick Phone Call Invitation',
     'Would you prefer a quick 5-minute phone call to go over the policy options and rates together? Let us know what time works best for you!'),
    ('follow_up', 'Auto Quote 1 - Intro (call offer)',
     "Hi {{ first_name }}, it's Emma, virtual assistant for Pacific Haven Insurance agency in Millbrae. Thanks for requesting an auto quote! Can an agent call for 5 min to check which discounts you qualify for? Reply YES or a good time. STOP to opt out."),
    ('follow_up', 'Auto Quote 2 - Follow-up (today or tomorrow)',
     'Hi {{ first_name }}, Emma (virtual assistant) from Pacific Haven, your local Allstate agency. Following up on your auto insurance inquiry. An agent can check which discounts you may qualify for in a quick call. Today or tomorrow? Reply TODAY or TOMORROW. STOP to opt out.'),
    ('follow_up', 'Auto Quote 3 - Re-engage older lead',
     "Hi {{ first_name }}, Emma (virtual assistant) from Pacific Haven, your local Allstate agency. You asked about auto insurance a while back. Many drivers find discounts they didn't know about. Want an agent to check yours? Reply YES. STOP to opt out."),
    ('birthday', 'Birthday Wishes',
     'Happy birthday, {{ first_name }}! Wishing you a wonderful year ahead from all of us at {{ business_name }}.'),
    ('renewals', 'Policy Renewal - 30 Days Before',
     "Hi {{ first_name }}, it's {{ business_name }}. Your policy is up for renewal next month. Want an agent to check for a better rate first? Reply YES"),
    ('renewals', 'Policy Renewal - 1 Week Before',
     'Hi {{ first_name }}, quick reminder from {{ business_name }}: your policy renews next week. Want a licensed agent to compare rates with you? Reply YES'),
    ('renewals', 'Policy Renewal - Due Now',
     "Hi {{ first_name }}, your policy renewal is due. It's not too late to compare rates. Want a quick call from an agent? Reply YES"),
]


def add_missing(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    CampaignTemplate = apps.get_model("campaigns", "CampaignTemplate")
    TemplateCategory = apps.get_model("campaigns", "TemplateCategory")
    for org in Organization.objects.all():
        if not (CampaignTemplate.objects.filter(organization=org).exists()
                or TemplateCategory.objects.filter(organization=org).exists()):
            continue                                   # not set up yet: it gets them all when it is
        names = set(CampaignTemplate.objects.filter(organization=org).values_list("name", flat=True))
        missing = [(category, name, body) for category, name, body in TEMPLATES if name not in names]
        for category in sorted({c for c, _, _ in missing}):
            if not TemplateCategory.objects.filter(organization=org, slug=category).exists():
                TemplateCategory.objects.create(
                    organization=org, slug=category, name=CATEGORY_NAMES.get(category, category.title()),
                    order=TemplateCategory.objects.filter(organization=org).count() + 1)
        CampaignTemplate.objects.bulk_create([
            CampaignTemplate(organization=org, name=name, category=category, body=body, is_default=True)
            for category, name, body in missing
        ])


class Migration(migrations.Migration):

    dependencies = [
        ("campaigns", "0007_automations"),
    ]

    operations = [
        migrations.RunPython(add_missing, migrations.RunPython.noop),
    ]

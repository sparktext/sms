"""Static file URLs that change whenever the file changes, so browsers never keep an old stylesheet."""
import os

from django import template
from django.contrib.staticfiles import finders
from django.templatetags.static import static

register = template.Library()


@register.simple_tag
def static_v(path):
    """{% static_v 'css/app.css' %} -> /static/css/app.css?v=1764057600 (the file's last change).
    After a CSS rebuild the URL changes, so the browser fetches the new file instead of its cached copy."""
    url = static(path)
    try:
        found = finders.find(path)
        if isinstance(found, (list, tuple)):
            found = found[0] if found else None
        if found:
            return f"{url}?v={int(os.path.getmtime(found))}"
    except Exception:
        pass
    return url


# Quick-jump (Ctrl+K) pages: (title, subtitle, url name, badge, admins only)
_QUICK_JUMP = (
    ("Inbox", "Two-way SMS conversations", "messaging:inbox", "Page", False),
    ("Calendar", "Calls, follow-ups & meetings for you and your team", "scheduling:calendar", "Page", False),
    ("Contacts", "All subscribers & consent status", "contacts:list", "Page", False),
    ("Contact Lists", "Segmented audience lists", "contacts:lists", "Page", False),
    ("Campaigns", "Broadcast SMS & templates", "campaigns:list", "Page", True),
    ("Create Campaign", "Launch a new SMS broadcast", "campaigns:create", "Action", True),
    ("AI Assistant", "Gemma mode, knowledge & questions", "messaging:ai_assistant_settings", "Page", True),
    ("Compliance Ledger", "TCPA/CTIA opt-in & opt-out logs", "compliance:dashboard", "Page", True),
    ("Phone Numbers & Routing", "Manage 10DLC & sending lines", "messaging:phone_numbers_settings", "Settings", True),
    ("Team & Lead Routing", "Staff roster, roles, live workload & lead distribution", "team_members", "Settings", True),
    ("Slack", "Post hot leads, calls to claim and hand-offs to your Slack channel", "slack_settings", "Settings", True),
    ("Notification Sounds", "Select notification chime & custom audio", "notification_sound_settings", "Settings", True),
)


@register.simple_tag(takes_context=True)
def app_config(context):
    """What the app's script files (static/js/*.js) need from the server, as a JSON block they read:
    {% app_config %} -> <script id="app-config" type="application/json">{...}</script>.
    The scripts used to have these values written into them, which kept them inside every page."""
    from django.urls import reverse
    from django.utils.html import json_script

    request = context.get("request")
    user = getattr(request, "user", None)
    org = getattr(user, "organization", None) if user is not None and user.is_authenticated else None
    is_admin = bool(org and user.is_admin_or_owner)
    custom_sound = getattr(org, "custom_notification_sound", None) if org else None
    config = {
        "userId": user.id if org else None,
        "orgId": org.id if org else None,
        "isAdmin": is_admin,
        "notificationSound": (getattr(org, "notification_sound", "") or "sales_flourish") if org else "sales_flourish",
        "customSoundUrl": custom_sound.url if custom_sound else "",
        "urls": {
            "toggleAvailability": reverse("toggle_my_availability"),
            "markCallMade": reverse("scheduling:mark_call_made", args=[0]),
            "quickSearch": reverse("messaging:global_quick_search"),
            "hotLeads": reverse("scheduling:hot_leads"),
            "existingConversations": reverse("messaging:existing_conversations"),
            "callOptions": reverse("scheduling:call_options"),
            "scheduleCall": reverse("scheduling:schedule_call"),
            "createList": reverse("contacts:create_list"),
        },
        "quickJump": [{"title": t, "subtitle": s, "url": reverse(n), "badge": b}
                      for t, s, n, b, admin_only in _QUICK_JUMP if is_admin or not admin_only],
    }
    return json_script(config, "app-config")

"""The {{ tags }} every SMS editor offers (campaigns, templates, continuous, automations, follow-ups, quick replies).

What each one is filled with lives in campaigns/services.py (render_campaign_message / lead_profile_tags); this is
the one list the editors show as buttons, with a sample value for their previews.
"""

# (key, button label, sample for previews, what it is)
MERGE_TAGS = [
    ("first_name", "First name", "John", "The lead's first name ('there' when unknown)"),
    ("last_name", "Last name", "Miller", "The lead's last name"),
    ("business_name", "Business", "", "Your business name (AI Assistant settings, else the workspace name)"),
    ("phone", "Phone", "+1 (650) 253-0000", "The lead's phone number"),
    ("assistant_name", "Assistant name", "Emma", "Who's texting: the assistant name for the lead's gender (AI "
                                                 "Assistant settings). Without it, the chat has no assistant name"),
    ("insurance_type", "Insurance", "auto", "What they asked a quote for: auto, home, life..."),
    ("vehicle", "Car make & model", "Honda Civic", "The lead's car ('your vehicle' if none is on file)"),
    ("vehicles", "All cars", "Honda, Toyota and Ford", "All the lead's cars"),
    ("asked_ago", "When they asked", "last week", "When they asked, counted to the day it's sent: yesterday, "
                                                 "last week, last month..."),
    ("city", "City", "Millbrae", "The lead's city"),
    ("state", "State", "California", "The lead's state"),
    ("zip", "ZIP", "94030", "The lead's ZIP code"),
]
KEYS = [key for key, *_ in MERGE_TAGS]


def tag_list(business_name: str = "", assistant_name: str = "") -> list[dict]:
    own = {"business_name": business_name, "assistant_name": assistant_name}     # the workspace's own values
    return [{"key": k, "label": label, "sample": own.get(k) or sample, "help": help_}
            for k, label, sample, help_ in MERGE_TAGS]


def samples(business_name: str = "", assistant_name: str = "") -> dict:
    return {t["key"]: t["sample"] for t in tag_list(business_name, assistant_name)}

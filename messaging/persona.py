"""
The assistant's name for a lead: {{ assistant_name }} in texts, and how Gemma introduces itself.

AI Assistant settings hold a name for male leads, one for female leads and a default (unknown gender).

A chat only has a name if the lead has actually SEEN one:
- A campaign text that names the assistant ({{ assistant_name }}, or a name typed into the text) gives the chat that
  name, kept for the whole chat, so nobody's assistant changes name mid-conversation.
- A campaign text WITHOUT a name leaves the chat nameless: Gemma doesn't make one up (it's "the assistant for
  <business>"). A later campaign text that does name the assistant gives the chat its name then.
- A chat Gemma starts itself (the lead texted first, no campaign) uses the name for the lead's gender.

remember_assistant_name is called just before each campaign / AI text is saved.
"""
import re

from contacts.gender import FEMALE, MALE, lead_gender


def _config(organization):
    if organization is None:
        return None
    try:
        return organization.ai_config
    except Exception:
        from .models import AIAssistantConfig
        return AIAssistantConfig.objects.filter(organization=organization).first()


def name_by_gender(contact, organization, config=None) -> str:
    """The name the gender rule gives this lead (no chat history considered)."""
    config = config or _config(organization)
    if config is None:
        return ""
    default = (config.assistant_name or "").strip()
    gender = lead_gender(contact)
    if gender == MALE:
        return (config.assistant_name_male_leads or "").strip() or default
    if gender == FEMALE:
        return (config.assistant_name_female_leads or "").strip() or default
    return default


def name_for_text(contact, organization, config=None) -> str:
    """What {{ assistant_name }} becomes in a text: the name a chat with this lead already has, else the gender rule.
    (A tag always needs a value; once the lead sees it, that chat keeps it.)"""
    from .models import Conversation
    if getattr(contact, "pk", None):
        named = (Conversation.objects.filter(organization=organization, contact=contact).exclude(assistant_name="")
                 .order_by("-last_message_at").values_list("assistant_name", flat=True).first())
        if named:
            return named
    return name_by_gender(contact, organization, config)


def name_in_text(body, contact, organization, config=None) -> str:
    """The assistant name a text shows the lead, if any: the name for their gender first, then any name set in
    AI Assistant settings. A name that's also the lead's own first name only counts when it appears twice
    ("Hi Emma, it's Emma"), so "Hi Emma, thanks for your request" isn't taken as the assistant's name."""
    config = config or _config(organization)
    if config is None or not body:
        return ""
    candidates = [name_by_gender(contact, organization, config), config.assistant_name,
                  config.assistant_name_male_leads, config.assistant_name_female_leads]
    lead_first = str(getattr(contact, "first_name", "") or "").strip().lower()
    seen = set()
    for name in candidates:
        name = (name or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        found = len(re.findall(rf"(?<!\w){re.escape(name)}(?!\w)", body, flags=re.I))
        if found >= (2 if name.lower() == lead_first else 1):
            return name
    return ""


def assistant_name_for(contact, organization, conversation=None, config=None) -> str:
    """Who Gemma is in this chat: the chat's own name; "" (no name) if campaigns texted the lead without one;
    else (Gemma started the chat) the name for the lead's gender."""
    from .models import Message
    if conversation is None:
        return name_for_text(contact, organization, config)
    if getattr(conversation, "assistant_name", ""):
        return conversation.assistant_name
    if not getattr(conversation, "pk", None):
        return name_by_gender(contact, organization, config)
    campaign_texts = list(Message.objects.filter(conversation=conversation, direction=Message.Direction.OUTBOUND,
                                                 sender_type=Message.SenderType.CAMPAIGN)
                          .order_by("created_at").values_list("body", flat=True)[:20])
    if campaign_texts:
        # Chats texted before names were saved: the name their texts showed (e.g. "it's Emma"), else none
        for body in campaign_texts:
            name = name_in_text(body, contact, organization, config)
            if name:
                return name
        return ""
    return name_by_gender(contact, organization, config)


def remember_assistant_name(conversation, body: str = "", sender_type: str = "") -> str:
    """Before a campaign / AI text goes out: give the chat its name if this text is the first to show the lead one.
    A campaign text without a name leaves the chat nameless. A named chat never changes."""
    from .models import Message
    if conversation is None or getattr(conversation, "assistant_name", ""):
        return getattr(conversation, "assistant_name", "")
    if sender_type == Message.SenderType.CAMPAIGN:
        name = name_in_text(body, conversation.contact, conversation.organization)
    else:
        name = assistant_name_for(conversation.contact, conversation.organization, conversation)
    if name:
        type(conversation).objects.filter(pk=conversation.pk, assistant_name="").update(assistant_name=name)
        conversation.assistant_name = name
    return name

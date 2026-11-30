from django import template

register = template.Library()


@register.filter
def get_item(dictionary, key):
    """
    Looks up key in dictionary safely: {{ dictionary|get_item:key }}
    """
    if isinstance(dictionary, dict):
        return dictionary.get(key, "")
    return ""


@register.filter
def get_custom_field(contact, key):
    """
    Returns contact's custom field value safely: {{ contact|get_custom_field:key }}
    """
    if hasattr(contact, "custom_fields") and isinstance(contact.custom_fields, dict):
        return contact.custom_fields.get(key, "")
    return ""



@register.filter
def lead_name(contact):
    """A lead's name the way people write it ("john atchison" / "JOHN ATCHISON" -> "John Atchison"; names with their
    own capitals stay as typed), or their phone number if there's no name: {{ contact|lead_name }}"""
    from contacts.utils import proper_name
    if contact is None:
        return ""
    name = " ".join(p for p in (proper_name(getattr(contact, "first_name", "")),
                                proper_name(getattr(contact, "last_name", ""))) if p)
    return name or getattr(contact, "phone", "") or ""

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


@register.simple_tag
def lead_stages():
    """[{"value", "label"}] for stage pickers, in order (contacts/stages.py)."""
    from contacts.stages import LEAD_STAGES
    return [{"value": value, "label": f"{emoji} {value}"} for value, emoji in LEAD_STAGES]


@register.simple_tag
def stage_choices(contact, current):
    """The options of a stage picker that saves when changed (inbox Lead Info, lead page). Each: value, label,
    selected, and for the lead's current stage (contacts/stages.py keep_stage):
    - "keep": it reads "🏆 Keep as <stage>" (its own icon, highlighted) in its usual place: picking it keeps the stage and, if the lead is waiting
      for a person, stops those reminders. (A picker can't tell someone picking the stage it already shows, so...)
    - "shown": ...the box shows the stage from a hidden copy of it, so picking "Keep as" is a real change.
    A stage that isn't one of ours (an older / imported one) is added at the end. No stage yet: the plain list."""
    from contacts.stages import LEAD_STAGES, STAGE_VALUES
    current = (current or "").strip()
    options = [{"value": value, "label": f"{emoji} {value}", "selected": value == current}
               for value, emoji in LEAD_STAGES]
    if current and current not in STAGE_VALUES:
        options.append({"value": current, "label": current, "selected": True})
    for opt in options:
        if opt["selected"]:
            shown = {**opt, "shown": True}
            icon = opt["label"][:-len(current)] if opt["label"].endswith(current) else ""     # "🏆 " (none for an older one)
            opt.update(selected=False, keep=True, plain=opt["label"], label=f"{icon}Keep as {current}")
            options.insert(0, shown)
            break
    return options


@register.simple_tag
def lead_stage_values():
    """The stage values, to tell a stage from the list apart from an older / custom one."""
    from contacts.stages import STAGE_VALUES
    return STAGE_VALUES


@register.filter
def note_link(body):
    """A chat note ending in " · /calls/123/transcript/": [text, link]; otherwise [body, ""]."""
    import re
    m = re.match(r"^(.*?) · (/calls/\d+/transcript/)$", str(body or ""), re.S)
    return [m.group(1), m.group(2)] if m else [body, ""]


@register.filter
def without_opt_out(text):
    """A campaign text without its "STOP to opt out" line (the text box shows this; the line is added on sending)."""
    from campaigns.services import strip_opt_out
    return strip_opt_out(text)


@register.filter
def with_opt_out(text):
    """A campaign text as it goes out: with the "Reply STOP to opt out." line at the end."""
    from campaigns.services import with_opt_out as add
    return add(text)

from django import template

from campaigns.merge_tags import samples, tag_list

register = template.Library()


def _org(context):
    request = context.get("request")
    return getattr(getattr(request, "user", None), "organization", None)


def _business(context) -> str:
    org = _org(context)
    if org is None:
        return ""
    from campaigns.services import business_name_of
    return business_name_of(org)


def _assistant(context) -> str:
    """The workspace's default assistant name (AI Assistant settings), for previews."""
    org = _org(context)
    if org is None:
        return ""
    from messaging.persona import _config
    config = _config(org)
    return (getattr(config, "assistant_name", "") or "").strip()


@register.simple_tag(takes_context=True)
def merge_tag_list(context):
    """[{key, label, sample, help}] for every {{ tag }} SMS editors offer."""
    return tag_list(_business(context), _assistant(context))


@register.inclusion_tag("campaigns/partials/merge_tag_buttons.html", takes_context=True)
def merge_tag_buttons(context, target: str):
    """A row of "+ tag" buttons that insert into the textarea with this id (and fire its input event)."""
    business, assistant = _business(context), _assistant(context)
    return {"tags": tag_list(business, assistant), "target": target, "samples": samples(business, assistant)}


@register.inclusion_tag("campaigns/partials/merge_tag_buttons.html", takes_context=True)
def merge_tag_samples(context):
    """Only the sample values (window.MERGE_TAG_SAMPLES) for a preview, without the "+ tag" buttons."""
    business, assistant = _business(context), _assistant(context)
    return {"tags": [], "target": "", "samples": samples(business, assistant)}

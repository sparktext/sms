from django import template

from campaigns.merge_tags import samples, tag_list

register = template.Library()


def _business(context) -> str:
    request = context.get("request")
    org = getattr(getattr(request, "user", None), "organization", None)
    if org is None:
        return ""
    from campaigns.services import business_name_of
    return business_name_of(org)


@register.simple_tag(takes_context=True)
def merge_tag_list(context):
    """[{key, label, sample, help}] for every {{ tag }} SMS editors offer."""
    return tag_list(_business(context))


@register.inclusion_tag("campaigns/partials/merge_tag_buttons.html", takes_context=True)
def merge_tag_buttons(context, target: str):
    """A row of "+ tag" buttons that insert into the textarea with this id (and fire its input event)."""
    business = _business(context)
    return {"tags": tag_list(business), "target": target, "samples": samples(business)}

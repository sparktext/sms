"""
Changing the texts of a live continuous campaign: its first text and its follow-up days' texts.

A campaign keeps its own copy of the text (picking a template copies it), and each lead's text is written out when
the lead joins the queue. So a change here updates the campaign's copy (every lead from now on) and the leads still
waiting in the queue. Texts already sent, or being sent right now, never change.
"""
import logging
from datetime import date
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from .models import Campaign, CampaignFollowUp, CampaignRecipient

logger = logging.getLogger(__name__)

MAX_TEXT = 1600


class TextError(ValueError):
    pass


def clean_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise TextError("Write the text first.")
    if len(text) > MAX_TEXT:
        raise TextError(f"The text is too long ({len(text):,} characters, {MAX_TEXT:,} max).")
    return text


def can_edit(campaign) -> bool:
    """A continuous campaign that still texts leads (live, scheduled or paused)."""
    return campaign.kind == Campaign.Kind.CONTINUOUS and campaign.status in (
        Campaign.Status.SENDING, Campaign.Status.SCHEDULED, Campaign.Status.PAUSED, Campaign.Status.DRAFT)


def _waiting(campaign):
    """Leads in the queue whose text hasn't gone out (not the ones a batch has already picked up)."""
    return (CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipient.Status.PENDING,
                                             message__isnull=True).select_related("contact"))


def _rewrite(rows, render) -> int:
    """Write each waiting lead's text again; a row picked up for sending meanwhile is left alone."""
    updated = 0
    for r in rows:
        body = render(r)
        updated += CampaignRecipient.objects.filter(pk=r.pk, status=CampaignRecipient.Status.PENDING,
                                                    message__isnull=True).update(personalized_body=body)
    return updated


def edit_first_text(campaign, text: str) -> int:
    """The first text every lead gets. Returns how many waiting leads got the new text."""
    from .services import business_name_of, render_campaign_message, saw_opt_out
    text = clean_text(text)
    with transaction.atomic():
        campaign = Campaign.objects.select_for_update().get(pk=campaign.pk)
        campaign.message_template = text
        campaign.save(update_fields=["message_template"])
    rows = list(_waiting(campaign))
    business = business_name_of(campaign.organization)
    seen = saw_opt_out([r.contact_id for r in rows], campaign.organization)
    updated = _rewrite(rows, lambda r: render_campaign_message(
        template=text, contact=r.contact, organization=campaign.organization, business_name=business,
        opt_out_seen=r.contact_id in seen))
    logger.info("Campaign #%s: first text changed (%d waiting leads updated)", campaign.id, updated)
    return updated


def edit_followup_text(root, position: int, text: str) -> int:
    """One follow-up day's text. Returns how many waiting leads got the new text."""
    from . import followups as fu
    from .services import business_name_of, render_campaign_message, saw_opt_out
    text = clean_text(text)
    with transaction.atomic():
        step = CampaignFollowUp.objects.select_for_update().filter(campaign=root, position=position).first()
        if step is None:
            raise TextError("That follow-up day isn't part of this campaign.")
        step.message_template = text
        step.save(update_fields=["message_template", "updated_at"])
        if step.run_id:
            Campaign.objects.filter(pk=step.run_id).update(message_template=text)
    if not step.run_id:
        return 0
    rows = list(_waiting(step.run))
    business = business_name_of(root.organization)
    seen = saw_opt_out([r.contact_id for r in rows], root.organization)

    def render(r) -> str:
        # Written for the day it goes out ("{{ asked_ago }}" counts to that day), as when it was queued
        zone = fu.lead_zone(r.contact, root)
        on: date = (r.send_after or timezone.now()).astimezone(ZoneInfo(zone)).date()
        return render_campaign_message(text, r.contact, root.organization, business_name=business, today=on,
                                       opt_out_seen=r.contact_id in seen)

    updated = _rewrite(rows, render)
    logger.info("Campaign #%s: Day %s follow-up text changed (%d waiting leads updated)", root.id, step.day, updated)
    return updated

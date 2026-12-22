import logging
import re
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from compliance.services import can_send_marketing
from contacts.models import Contact
from core.models import Organization
from messaging.models import Conversation, Message
from messaging.services import send_message
from messaging.utils import format_chat_timestamp

from .models import Campaign, CampaignRecipient

logger = logging.getLogger(__name__)


def business_name_of(organization) -> str:
    """The name texts use for {{ business_name }}: the AI Assistant's business name (what Gemma calls the business
    too, so a text and Gemma's reply to it say the same name), else the workspace name."""
    if organization is None:
        return "SparkText"
    config = getattr(organization, "ai_config", None)
    if config is None and getattr(organization, "pk", None):
        from messaging.models import AIAssistantConfig
        config = AIAssistantConfig.objects.filter(organization=organization).first()
    name = (getattr(config, "business_name", "") or "").strip()
    return name or (organization.name or "").strip() or "SparkText"


def render_campaign_message(
    template: str,
    contact: Contact,
    organization: Organization,
    auto_append_opt_out: bool = True,
    business_name: str | None = None,
    today=None,
    opt_out_seen: bool | None = None,
) -> str:
    """
    Renders message template with personalized contact attributes.
    Supports:
      {{ first_name }}, {{ last_name }}, {{ phone }}, {{ business_name }}
      {{ insurance_type }} (auto, home...), {{ vehicle }}, {{ asked_ago }} ("last week", from `today`, the day it
      goes out), {{ city }}, {{ state }}, {{ zip }}
      and any custom field (e.g. {{ stage }}).
    Ensures standard TCPA opt-out disclosure is present.
    """
    from contacts.utils import proper_name
    first_name = proper_name(contact.first_name)                  # "john" -> "John" (as typed if it has capitals)
    last_name = proper_name(contact.last_name)
    full_name = f"{first_name} {last_name}".strip() or first_name or "Valued Customer"
    if business_name is None:                      # a whole audience passes it in: looked up once
        business_name = business_name_of(organization)

    context_vars = {
        "first_name": first_name or "there",
        "last_name": last_name,
        "full_name": full_name,
        "phone": contact.phone,
        "business_name": business_name,
    }

    # Add custom fields if any
    if isinstance(contact.custom_fields, dict):
        for k, v in contact.custom_fields.items():
            context_vars[k.lower()] = str(v) if v is not None else ""

    # {{ assistant_name }}: who's texting, by the lead's gender (AI Assistant settings); a chat keeps its first name
    if "assistant_name" in template.lower():
        from messaging.persona import name_for_text
        context_vars.setdefault("assistant_name", name_for_text(contact, organization))

    # {{ vehicle }} / {{ vehicles }}: the lead's car(s), tidied, found whatever the lead file called the columns
    from .vehicles import vehicle_tags
    cars = vehicle_tags(contact.custom_fields)
    for key, val in cars.items():
        context_vars.setdefault(key, val)
    for key, val in lead_profile_tags(contact, today=today).items():
        if val or key not in context_vars:             # a lead's own field stays when we can't tell better
            context_vars[key] = val
    if not cars["vehicle_make"] and not cars["vehicle_model"]:
        # no car on file: "a quote for your {{ vehicle }}" -> "your vehicle", not "your your vehicle"
        template = re.sub(r"(?i)\b(your|the|my)\s+\{\{\s*vehicles?\s*\}\}", r"\1 vehicle", template)

    rendered = template
    for key, val in context_vars.items():
        pattern = re.compile(r"\{\{\s*" + re.escape(key) + r"\s*\}\}", re.IGNORECASE)
        rendered = pattern.sub(val, rendered)

    # Clean up any un-matched {{ ... }} placeholders cleanly, without leaving gaps ("FORD  Following" / "car .")
    from .vehicles import tidy_spacing
    rendered = tidy_spacing(re.sub(r"\{\{\s*[\w\.\-_]+\s*\}\}", "", rendered))

    # The opt-out line, only for a lead who has never had it from us (once they know how to stop, it isn't repeated)
    if auto_append_opt_out:
        seen = opt_out_seen if opt_out_seen is not None else bool(saw_opt_out([getattr(contact, "pk", None)], organization))
        if not seen:
            rendered = with_opt_out(rendered)

    return rendered.strip()


# The opt-out line every campaign text ends with. The campaign page doesn't show it in the text box (nobody can take it
# out by accident); it shows in the preview and is added when the text goes out.
OPT_OUT_LINE = "Reply STOP to opt out."
_OPT_OUT_RE = re.compile(
    r"[ \t]*(?:\b(?:reply|text|txt)\s+)?\bSTOP\b\s*(?:to|=)\s*(?:opt[\s-]?out|unsubscribe|stop|end|cancel|quit)\b[.!]?",
    re.IGNORECASE,
)


_REPLY_STOP_RE = re.compile(r"\b(?:reply|text|txt|send)\s+[\"']?STOP\b", re.IGNORECASE)


_CITY_KEYS = {"city", "town", "mailing_city", "address_city", "person_address_city"}
_ZIP_KEYS = {"zip", "zipcode", "zip_code", "postal_code", "postalcode", "postcode", "pincode", "pin_code",
             "mailing_zip", "address_zip", "person_address_zip"}


def _find_value(data, keys: set, depth: int = 0) -> str:
    """The first filled value under one of these keys (any capitals / spacing), top level first, then nested."""
    import json
    if isinstance(data, str) and data.strip().startswith("{") and depth:
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return ""
    if not isinstance(data, dict) or depth > 4:
        return ""
    nested = []
    for key, value in data.items():
        if isinstance(value, (dict, list)) or (isinstance(value, str) and value.strip().startswith("{")):
            nested.append(value)
            continue
        norm = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
        text = " ".join(str(value or "").split())
        if norm in keys and text and text.lower() not in ("none", "null", "n/a", "-"):
            return text
    for value in nested:
        for item in (value if isinstance(value, list) else [value])[:5]:
            found = _find_value(item, keys, depth + 1)
            if found:
                return found
    return ""


def lead_profile_tags(contact, today=None) -> dict:
    """Tags about the lead's request: insurance type, when they asked (in words), city, state, ZIP.
    Empty when unknown (the sentence closes up around them)."""
    from compliance.quiet_hours import state_name
    from scheduling.calls import lead_state

    from .followups import asked_ago
    from .vehicles import tidy_name
    fields = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
    today = today or timezone.localdate()
    kind = lead_kind(contact) or ""
    zip_code = _find_value(fields, _ZIP_KEYS)
    code = lead_state(contact)
    return {
        "insurance_type": kind.lower(),
        "asked_ago": asked_ago(lead_received_on(contact), today),
        "city": tidy_name(_find_value(fields, _CITY_KEYS)),
        "state": state_name(code) if code else "",
        "zip": zip_code.split("-")[0].split(".")[0][:5] if zip_code else "",
    }


def has_opt_out(text: str) -> bool:
    """True when the text already tells people how to opt out ("STOP to opt out", "To cancel reply stop anytime"...).
    A plain "stop by our office" doesn't count."""
    return bool(_OPT_OUT_RE.search(text or "") or _REPLY_STOP_RE.search(text or ""))


def strip_opt_out(text: str) -> str:
    """The text without its opt-out sentence: what the campaign text box shows."""
    out = _OPT_OUT_RE.sub("", text or "")
    return re.sub(r"[ \t]+(\n|$)", r"\1", out).strip()


# Texts the lead got (or is about to): a failed one never reached them
_REACHED = ("queued", "sending", "sent", "delivered")


def saw_opt_out(contact_ids, organization) -> set:
    """Which of these leads have already had a text from us saying how to opt out ("Reply STOP to opt out"):
    those never get the line again."""
    from messaging.models import Message
    ids = [i for i in contact_ids if i]
    if not ids:
        return set()
    texts = (Message.objects.filter(organization=organization, direction=Message.Direction.OUTBOUND,
                                    status__in=_REACHED, conversation__contact_id__in=ids, body__icontains="stop")
             .values_list("conversation__contact_id", "body"))
    return {cid for cid, body in texts.iterator(chunk_size=2000) if has_opt_out(body)}


ALREADY_CONTACTED_REASON = "Already contacted before (this campaign skips contacted leads)"


def _own_campaign_ids(campaign) -> list[int]:
    """This campaign and its follow-up days: their own texts don't count as "contacted before"."""
    if campaign is None or not campaign.pk:
        return []
    root = campaign.parent if campaign.parent_id else campaign
    return [root.pk, *Campaign.objects.filter(parent=root).values_list("id", flat=True)]


def contacted_before(organization, contact_ids, campaign=None) -> set:
    """Which of these leads already got a text from us (another campaign, one-on-one from the inbox, AI,
    automation), not counting this campaign's own texts. contact_ids: ids or a values("id") queryset. One query."""
    from messaging.models import Message
    if isinstance(contact_ids, (list, tuple, set)):
        contact_ids = [i for i in contact_ids if i]
        if not contact_ids:
            return set()
    texts = Message.objects.filter(organization=organization, direction=Message.Direction.OUTBOUND,
                                   status__in=_REACHED, conversation__contact_id__in=contact_ids)
    own = _own_campaign_ids(campaign)
    if own:
        texts = texts.exclude(id__in=CampaignRecipient.objects.filter(campaign_id__in=own, message__isnull=False)
                              .values("message_id"))
    return set(texts.values_list("conversation__contact_id", flat=True).distinct())


def skips_contacted(campaign) -> bool:
    """Does this campaign skip leads already contacted? Only on an explicit No; follow-up days text their own
    campaign's leads again by design."""
    return campaign.recontact_leads is False and not campaign.parent_id


def with_opt_out(text: str) -> str:
    """The text with the opt-out line at the end (once)."""
    text = (text or "").rstrip()
    if not text or has_opt_out(text):
        return text
    return f"{text}{'. ' if text[-1].isalnum() else ' '}{OPT_OUT_LINE}"


def resolve_campaign_contacts(
    organization: Organization,
    list_ids: list[int] = None,
    filter_criteria: dict[str, Any] = None,
):
    """
    Resolves the targeted contact queryset based on selected contact lists
    and custom field criteria (e.g. {'stage': 'Intake'}).
    Returns a distinct queryset of Contact objects belonging to the organization.
    """
    qs = Contact.objects.filter(organization=organization)

    if list_ids:
        qs = qs.filter(lists__id__in=list_ids)

    if filter_criteria and isinstance(filter_criteria, dict):
        for field_key, expected_val in filter_criteria.items():
            if field_key and expected_val is not None:
                cleaned_val = str(expected_val).strip()
                if cleaned_val:
                    # Filter matching JSON field key
                    qs = qs.filter(custom_fields__contains={field_key: cleaned_val})

    return qs.distinct()


@transaction.atomic
def build_campaign_recipients(campaign: Campaign) -> tuple[int, int]:
    """
    Populates CampaignRecipient rows for a campaign:
    - Renders personalized message for each contact.
    - Evaluates can_send_marketing:
        * Opted In -> status=PENDING
        * Opted Out -> status=SKIPPED (reason="Contact opted out")
        * Unknown -> status=SKIPPED (reason="No opt-in consent on file")
    Returns (total_recipients, eligible_count).
    """
    # Delete any existing recipient rows (in case editing a draft)
    campaign.recipients.all().delete()

    list_ids = list(campaign.lists.values_list("id", flat=True))
    contacts = resolve_campaign_contacts(
        organization=campaign.organization,
        list_ids=list_ids,
        filter_criteria=campaign.filter_criteria,
    )

    recipients_to_create = []
    eligible_count = 0
    skipped_count = 0

    business_name = business_name_of(campaign.organization)          # once, not once per lead
    seen = saw_opt_out(list(contacts.values_list("id", flat=True)), campaign.organization)    # one query, not one per lead
    contacted = (contacted_before(campaign.organization, contacts.values("id"), campaign)
                 if skips_contacted(campaign) else set())
    for contact in contacts.iterator(chunk_size=1000):
        is_opted_in = can_send_marketing(contact)
        personalized = render_campaign_message(
            template=campaign.message_template,
            contact=contact,
            organization=campaign.organization,
            business_name=business_name,
            opt_out_seen=contact.pk in seen,
        )

        if not is_opted_in:
            skipped_count += 1
            if contact.sms_status == Contact.SMSStatus.OPTED_OUT:
                reason = "Contact opted out (STOP received)"
            else:
                reason = "No active opt-in consent on file"

            recipients_to_create.append(
                CampaignRecipient(
                    campaign=campaign,
                    contact=contact,
                    status=CampaignRecipient.Status.SKIPPED,
                    skip_reason=reason,
                    personalized_body=personalized,
                )
            )
        elif contact.pk in contacted:
            skipped_count += 1
            recipients_to_create.append(CampaignRecipient(
                campaign=campaign, contact=contact, status=CampaignRecipient.Status.SKIPPED,
                skip_reason=ALREADY_CONTACTED_REASON, personalized_body=personalized))
        else:
            eligible_count += 1
            recipients_to_create.append(
                CampaignRecipient(
                    campaign=campaign,
                    contact=contact,
                    status=CampaignRecipient.Status.PENDING,
                    personalized_body=personalized,
                )
            )

    if recipients_to_create:
        CampaignRecipient.objects.bulk_create(recipients_to_create, batch_size=500)

    total = len(recipients_to_create)
    campaign.total_recipients = total
    campaign.skipped_count = skipped_count
    campaign.save(update_fields=["total_recipients", "skipped_count"])

    return total, eligible_count


# A batch's claim on recipients that never got sent (a crashed run) is released after this long
QUEUED_CLAIM_TIMEOUT = timedelta(minutes=10)


def can_text_now(contact, organization, now=None) -> bool:
    """Quiet hours: may a campaign text go to this contact right now? Federal TCPA (8 AM-9 PM their time) plus the
    stricter rules of their state, wherever they are (lead details, else phone area code, else "safe everywhere").
    The same fixed rules for every SparkText customer: see compliance/quiet_hours.py."""
    from compliance.quiet_hours import can_text_at
    try:
        return can_text_at(contact, now or timezone.now(), org=organization)
    except Exception:
        logger.exception("Quiet-hours check failed for contact %s; holding the text", getattr(contact, "id", None))
        return False


CAMPAIGN_WORKER_HEARTBEAT = "campaign_worker"
CAMPAIGN_WORKER_STALE = timedelta(minutes=2)


def record_worker_heartbeat() -> None:
    from scheduling.models import WorkerHeartbeat
    WorkerHeartbeat.objects.update_or_create(name=CAMPAIGN_WORKER_HEARTBEAT, defaults={"last_seen": timezone.now()})


def campaign_worker_running() -> bool:
    """Has the campaign worker checked in recently? (It sends everything after the first batch, scheduled
    campaigns, and texts that waited for allowed hours.)"""
    from scheduling.models import WorkerHeartbeat
    beat = WorkerHeartbeat.objects.filter(name=CAMPAIGN_WORKER_HEARTBEAT).values_list("last_seen", flat=True).first()
    return bool(beat and timezone.now() - beat < CAMPAIGN_WORKER_STALE)


def _in_about(delta) -> str:
    minutes = max(1, round(delta.total_seconds() / 60))
    if minutes < 60:
        return f"in {minutes} minute{'s' if minutes != 1 else ''}"
    hours = round(minutes / 60)
    return f"in about {hours} hour{'s' if hours != 1 else ''}"


def _day_word(moment_local, now_local) -> str:
    if moment_local.date() == now_local.date():
        return "today"
    if moment_local.date() == now_local.date() + timedelta(days=1):
        return "tomorrow"
    return moment_local.strftime("%a, %b ") + str(moment_local.day)


def _clock_text(dt) -> str:
    return dt.strftime("%I:%M %p").lstrip("0") + (f" {dt.strftime('%Z')}" if dt.strftime("%Z") else "")


def waiting_summary(campaign, now=None):
    """Why a campaign's texts aren't going out yet, in plain words: who is waiting for allowed texting hours (by
    place: their time now, the hours the law allows there, when it sends), and whether the worker is running."""
    from zoneinfo import ZoneInfo

    from compliance.quiet_hours import allowed_for, lead_location, next_allowed_at, plain_hours, state_name
    now = now or timezone.now()
    org = campaign.organization
    groups = {}
    pending = (CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipient.Status.PENDING)
               .select_related("contact")[:5000])
    total = 0
    for r in pending:
        total += 1
        where = lead_location(r.contact, org)
        groups.setdefault(where, {"where": where, "count": 0})["count"] += 1
    sendable, held, earliest = 0, [], None
    for where, g in groups.items():
        if allowed_for(where, now):
            sendable += g["count"]
            continue
        zone = ZoneInfo(where.zones[0])
        local_now = now.astimezone(zone)
        nxt = next_allowed_at(where, now)
        hours, law = plain_hours(where)
        place = state_name(where.state) if where.state else "an unknown location"
        note = {"agency state": "we used your agency's state, since their location isn't known",
                "phone area code": "based on their phone number"}.get(where.source, "")
        item = {
            "count": g["count"],
            "place": place,
            "place_note": note,
            "law": law,
            "hours": hours,
            "local_now": _clock_text(local_now).rsplit(" ", 1)[0] if local_now.strftime("%Z") else _clock_text(local_now),
            "unknown": where.source == "unknown",
            "next_at": None, "next_time": "", "next_day": "", "wait": "",
        }
        if nxt:
            nxt_local = nxt.astimezone(zone)
            item.update(next_at=nxt, next_time=_clock_text(nxt_local), next_day=_day_word(nxt_local, local_now),
                        wait=_in_about(nxt - now))
            if earliest is None or nxt < earliest["next_at"]:
                earliest = item
        held.append(item)
    held.sort(key=lambda h: -h["count"])
    next_label = ""
    if earliest:
        next_label = earliest["next_time"] + ("" if earliest["next_day"] == "today" else f" {earliest['next_day']}")
    return {"pending": total, "sendable_now": sendable, "held": held, "next_label": next_label,
            "worker_running": campaign_worker_running()}


def quiet_hours_count(campaign) -> int:
    """How many of the campaign's pending recipients are in quiet hours right now (they get it later)."""
    now = timezone.now()
    pending = CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipient.Status.PENDING).select_related("contact")
    return sum(1 for r in pending if not can_text_now(r.contact, campaign.organization, now))


def refresh_campaign_counts(campaign: Campaign) -> Campaign:
    """
    The campaign's numbers, counted from its recipients (the truth) rather than added up as texts go out. Running
    totals drifted: a batch saved its own stale copy over the delivery receipts that came in meanwhile, and two batches
    at once each lost the other's +1s (a campaign showed 275 dispatched but 307 delivered).
    Dispatched = a send was attempted (sent, delivered or failed); delivered and failed are subsets of it.
    """
    from django.db.models import Count, Q
    S = CampaignRecipient.Status
    # Deleting leads deletes their recipient rows: then a recount would wipe this campaign's history, so the
    # numbers stay at their last true count instead
    if CampaignRecipient.objects.filter(campaign=campaign).count() < (campaign.total_recipients or 0):
        return campaign
    counts = CampaignRecipient.objects.filter(campaign=campaign).aggregate(
        sent_count=Count("id", filter=Q(status__in=[S.SENT, S.DELIVERED, S.FAILED])),
        delivered_count=Count("id", filter=Q(status=S.DELIVERED)),
        failed_count=Count("id", filter=Q(status=S.FAILED)),
        skipped_count=Count("id", filter=Q(status=S.SKIPPED)),
    )
    Campaign.objects.filter(pk=campaign.pk).update(**counts)
    for key, value in counts.items():
        setattr(campaign, key, value)
    return campaign


def process_campaign_batch(campaign: Campaign, limit: int = 50) -> int:
    """
    Dispatches a batch of pending recipients for a campaign.
    Uses messaging.services.send_message with sender_type=CAMPAIGN.
    Returns the number of messages processed in this batch.
    """
    if campaign.status not in [Campaign.Status.SCHEDULED, Campaign.Status.SENDING]:
        return 0

    if campaign.status == Campaign.Status.SCHEDULED:
        campaign.status = Campaign.Status.SENDING
        campaign.started_at = timezone.now()
        campaign.save(update_fields=["status", "started_at"])

    now = timezone.now()
    root = campaign.parent if campaign.parent_id else None
    # Continuous campaigns, and their follow-up days, never finish: they wait for the next lead
    keeps_open = campaign.is_continuous or (root is not None and root.is_continuous)
    if root is not None and root.is_continuous and root.status != Campaign.Status.SENDING:
        return 0                            # its continuous campaign is paused: follow-ups wait too
    if campaign.is_continuous:
        from .send_window import in_window
        if not in_window(campaign, now):
            return 0                        # scheduled: queued leads wait for the next send window
    if root is not None:
        from .followups import roll_missed
        roll_missed(campaign, now)          # missed its hour (closed hours there, worker down): same hour tomorrow
    # A claim that never sent (the run crashed after claiming) is released so the campaign can finish. Only
    # rows with a claim time: old stuck rows from before this existed are left for a person to decide.
    CampaignRecipient.objects.filter(
        campaign=campaign, status=CampaignRecipient.Status.QUEUED, message__isnull=True,
        queued_at__lt=now - QUEUED_CLAIM_TIMEOUT,
    ).update(status=CampaignRecipient.Status.PENDING, queued_at=None)

    # Atomically claim pending recipients for this batch using select_for_update
    # and mark them as QUEUED so concurrent workers or requests never process the same recipients.
    # Quiet hours: nobody is texted before 8 AM or after 9 PM in their own time; they stay pending until then.
    with transaction.atomic():
        # Locked re-check: if someone paused it for editing (back to draft) a moment ago, send nothing
        current = (Campaign.objects.select_for_update().filter(id=campaign.id)
                   .values_list("status", flat=True).first())
        if current not in (Campaign.Status.SCHEDULED, Campaign.Status.SENDING):
            return 0
        candidates = list(
            CampaignRecipient.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(
                campaign=campaign,
                status=CampaignRecipient.Status.PENDING,
            )
            .filter(Q(send_after__isnull=True) | Q(send_after__lte=now))       # follow-ups: not before their hour
            .select_related("contact")
            .order_by("send_after", "id")[:limit * 20]
        )
        if root is not None:                  # follow-ups: federal hours only (8 AM-9 PM their time), no state rules
            from .followups import federal_ok
            pending_ids = [r.id for r in candidates if federal_ok(r.contact, root, now)][:limit]
        else:
            pending_ids = [r.id for r in candidates if can_text_now(r.contact, campaign.organization, now)][:limit]
        if not pending_ids:
            if candidates or (root is not None and CampaignRecipient.objects.filter(
                    campaign=campaign, status=CampaignRecipient.Status.PENDING).exists()):
                return 0              # everyone left is in quiet hours: the worker sends once it's morning there
            # Check if all recipients have finished
            remaining = CampaignRecipient.objects.filter(
                campaign=campaign,
                status__in=[CampaignRecipient.Status.PENDING, CampaignRecipient.Status.QUEUED],
            ).count()
            if remaining == 0 and campaign.status == Campaign.Status.SENDING and not keeps_open:
                campaign.status = Campaign.Status.COMPLETED
                campaign.completed_at = timezone.now()
                campaign.save(update_fields=["status", "completed_at"])
                try:
                    from .ws_broadcast import broadcast_campaign_progress
                    broadcast_campaign_progress(campaign, [])
                except Exception:
                    pass
            return 0

        CampaignRecipient.objects.filter(id__in=pending_ids).update(
            status=CampaignRecipient.Status.QUEUED, queued_at=now,
        )

    # Fetch only the claimed QUEUED recipients
    recipients = (
        CampaignRecipient.objects.filter(
            id__in=pending_ids,
            campaign=campaign,
            status=CampaignRecipient.Status.QUEUED,
        )
        .select_related("contact")
        .order_by("id")
    )

    processed = 0
    recipient_updates = []
    # Texted by something else since it was queued (two "skip contacted" campaigns launched together, a one-on-one)
    contacted_since = (contacted_before(campaign.organization,
                                        list(recipients.values_list("contact_id", flat=True)), campaign)
                       if skips_contacted(campaign) else set())

    for recip in recipients:
        contact = recip.contact
        if contact.pk in contacted_since:
            recip.status = CampaignRecipient.Status.SKIPPED
            recip.skip_reason = ALREADY_CONTACTED_REASON
            recip.save(update_fields=["status", "skip_reason"])
            campaign.skipped_count += 1
            processed += 1
            continue

        # Follow-ups: stop on a reply / opt-out / stage / failed text / 90 days
        followup_skip = ""
        if root is not None:
            from .followups import skip_reason_now
            followup_skip = skip_reason_now(recip, root, timezone.now())
        # Re-check consent before dispatch (in case contact opted out since creation)
        if followup_skip or not can_send_marketing(contact):
            recip.status = CampaignRecipient.Status.SKIPPED
            recip.skip_reason = followup_skip or "Contact opted out prior to delivery"
            recip.save(update_fields=["status", "skip_reason"])
            campaign.skipped_count += 1
            processed += 1
            recipient_updates.append({
                "id": recip.id,
                "status": recip.status,
                "status_display": recip.get_status_display(),
                "sent_at": "",
                "conversation_id": None,
                "error_message": "",
                "skip_reason": recip.skip_reason,
            })
            continue

        # Get or create 2-way conversation for this contact and sender phone number
        conversation, _ = Conversation.objects.get_or_create(
            organization=campaign.organization,
            contact=contact,
            phone_number=campaign.phone_number,
            defaults={"status": Conversation.Status.OPEN, "last_campaign": campaign},
        )
        if conversation.last_campaign_id != campaign.id:
            conversation.last_campaign = campaign
            conversation.save(update_fields=["last_campaign"])

        try:
            msg = send_message(
                conversation=conversation,
                body=recip.personalized_body,
                user=campaign.created_by,
                sender_type=Message.SenderType.CAMPAIGN,
            )
            recip.message = msg
            recip.status = CampaignRecipient.Status.SENT
            recip.sent_at = timezone.now()
            recip.save(update_fields=["message", "status", "sent_at"])
            campaign.sent_count += 1

            if msg.status == Message.Status.DELIVERED:
                recip.status = CampaignRecipient.Status.DELIVERED
                recip.save(update_fields=["status"])
                campaign.delivered_count += 1

        except Exception as exc:
            logger.error("Failed to dispatch campaign message for recipient %s: %s", recip.id, exc)
            recip.status = CampaignRecipient.Status.FAILED
            recip.error_message = str(exc)
            recip.save(update_fields=["status", "error_message"])
            campaign.failed_count += 1

        processed += 1
        recipient_updates.append({
            "id": recip.id,
            "status": recip.status,
            "status_display": recip.get_status_display(),
            "sent_at": format_chat_timestamp(recip.sent_at, org=campaign.organization) if recip.sent_at else "",
            "conversation_id": recip.message.conversation_id if recip.message else (conversation.id if conversation else None),
            "error_message": recip.error_message,
            "failure_reason": recip.failure_reason[0] if recip.status == CampaignRecipient.Status.FAILED else "",
            "skip_reason": recip.skip_reason,
            "contact_id": contact.id,
            "contact_name": f"{contact.first_name} {contact.last_name}".strip() or contact.phone,
            "contact_phone": contact.phone,
        })

    # Check if all recipients have finished
    remaining = CampaignRecipient.objects.filter(
        campaign=campaign,
        status__in=[CampaignRecipient.Status.PENDING, CampaignRecipient.Status.QUEUED],
    ).count()

    if remaining == 0 and not keeps_open:      # a continuous campaign waits for the next lead
        campaign.status = Campaign.Status.COMPLETED
        campaign.completed_at = timezone.now()
        campaign.save(update_fields=["status", "completed_at"])
    refresh_campaign_counts(campaign)          # counted from the recipients, never saved from this batch's copy

    # Broadcast real-time progress update to all WebSocket viewers on /campaigns/<id>/
    try:
        from .ws_broadcast import broadcast_campaign_progress
        broadcast_campaign_progress(campaign, recipient_updates)
    except Exception as exc:
        logger.warning("Failed to broadcast campaign progress for %s: %s", campaign.id, exc)

    return processed


def cancel_campaign(campaign: Campaign) -> bool:
    """
    Cancels an active or scheduled campaign.
    Marks any remaining pending recipients as skipped.
    """
    if campaign.status in [Campaign.Status.COMPLETED, Campaign.Status.CANCELLED]:
        return False

    campaign.status = Campaign.Status.CANCELLED
    campaign.save(update_fields=["status"])

    CampaignRecipient.objects.filter(
        campaign=campaign,
        status__in=[CampaignRecipient.Status.PENDING, CampaignRecipient.Status.QUEUED],
    ).update(
        status=CampaignRecipient.Status.SKIPPED,
        skip_reason="Campaign cancelled by user",
    )

    try:
        from .ws_broadcast import broadcast_campaign_progress
        broadcast_campaign_progress(campaign)
    except Exception as exc:
        logger.warning("Failed to broadcast campaign cancellation for %s: %s", campaign.id, exc)

    return True


def check_and_dispatch_due_campaigns(organization: Organization = None, limit: int = 50) -> int:
    """
    Checks for any SCHEDULED campaigns whose scheduled_at has arrived (or is null),
    and dispatches them. Safe to call on page load or from background tasks.
    """
    now = timezone.now()
    qs = Campaign.objects.filter(
        Q(status=Campaign.Status.SCHEDULED, scheduled_at__lte=now)
        | Q(status=Campaign.Status.SCHEDULED, scheduled_at__isnull=True)
        | Q(status=Campaign.Status.SENDING)
    )
    if organization:
        qs = qs.filter(organization=organization)

    total_dispatched = 0
    for camp in qs.order_by("created_at")[:10]:
        try:
            total_dispatched += process_campaign_batch(camp, limit=limit)
        except Exception as exc:
            logger.error("Error processing due campaign #%s: %s", camp.id, exc)
    return total_dispatched


DEFAULT_CAMPAIGN_TEMPLATES: list[dict[str, Any]] = [
    # The starter templates every account gets (the pilot agency's 12, word for word). Existing accounts got any
    # they were missing from migration campaigns/0008: keep the two lists in step.
    {
        "name": 'Auto Insurance Annual Review',
        "category": 'marketing',
        "body": 'Hi {{ first_name }}, this is {{ business_name }}. Drivers in your area are saving an average of $450/year by reviewing their auto coverage. Reply YES to compare your rates today! Reply STOP to opt out.',
    },
    {
        "name": 'Home & Auto Bundle Promotion',
        "category": 'marketing',
        "body": 'Exclusive VIP Deal: Hi {{ first_name }}, bundle your home and auto policies with {{ business_name }} this month to unlock up to 25% in multi-policy savings! Reply REVIEW to see your numbers. Reply STOP to opt out.',
    },
    {
        "name": 'Office Hours & Location',
        "category": 'quick_reply',
        "body": 'Our office is located at 475 El Camino Real, Suite 301, Millbrae, CA 94030. We are open Mon - Fri, 9:00 AM - 6:00 PM PST. Feel free to call us anytime!',
    },
    {
        "name": 'Quote In Progress Update',
        "category": 'quick_reply',
        "body": 'Thank you for your patience! A licensed agent from our team is reviewing your details to prepare your customized quotes and will message you shortly.',
    },
    {
        "name": 'Quick Phone Call Invitation',
        "category": 'quick_reply',
        "body": 'Would you prefer a quick 5-minute phone call to go over the policy options and rates together? Let us know what time works best for you!',
    },
    {
        "name": 'Auto Quote 1 - New lead (1-7 days)',
        "category": 'follow_up',
        "body": "Hi {{ first_name }}, it's {{ assistant_name }} from Pacific Haven Insurance agency in Millbrae. Thanks for requesting an auto quote! Can an agent call for 5 min to check which discounts you qualify for? Reply YES or a good time. STOP to opt out.",
    },
    {
        "name": 'Auto Quote 2 - Follow-up (8-30 days)',
        "category": 'follow_up',
        "body": 'Hi {{ first_name }}, {{ assistant_name }} from Pacific Haven, your local Allstate agency. Following up on your auto insurance inquiry. An agent can check which discounts you may qualify for in a quick call. Today or tomorrow? Reply TODAY or TOMORROW. STOP to opt out.',
    },
    {
        "name": 'Auto Quote 3 - Older lead (30+ days)',
        "category": 'follow_up',
        "body": "Hi {{ first_name }}, {{ assistant_name }} from Pacific Haven, your local Allstate agency. You asked about auto insurance a while back. Many drivers find discounts they didn't know about. Want an agent to check yours? Reply YES. STOP to opt out.",
    },
    {
        "name": 'Home Quote 1 - New lead (1-7 days)',
        "category": 'follow_up',
        "body": "Hi {{ first_name }}, it's {{ assistant_name }} from Pacific Haven Insurance agency in Millbrae. Thanks for requesting a home insurance quote! Can an agent call for 5 min to check which discounts you qualify for? Reply YES or a good time. STOP to opt out.",
    },
    {
        "name": 'Home Quote 2 - Follow-up (8-30 days)',
        "category": 'follow_up',
        "body": 'Hi {{ first_name }}, {{ assistant_name }} from Pacific Haven, your local Allstate agency. Following up on your home insurance inquiry. An agent can check which discounts you may qualify for in a quick call. Today or tomorrow? Reply TODAY or TOMORROW. STOP to opt out.',
    },
    {
        "name": 'Home Quote 3 - Older lead (30+ days)',
        "category": 'follow_up',
        "body": "Hi {{ first_name }}, {{ assistant_name }} from Pacific Haven, your local Allstate agency. You asked about home insurance a while back. Many homeowners find discounts they didn't know about. Want an agent to check yours? Reply YES. STOP to opt out.",
    },
    {
        "name": 'Birthday Wishes',
        "category": 'birthday',
        "body": 'Happy birthday, {{ first_name }}! Wishing you a wonderful year ahead from all of us at {{ business_name }}.',
    },
    {
        "name": 'Policy Renewal - 30 Days Before',
        "category": 'renewals',
        "body": "Hi {{ first_name }}, it's {{ business_name }}. Your policy is up for renewal next month. Want an agent to check for a better rate first? Reply YES",
    },
    {
        "name": 'Policy Renewal - 1 Week Before',
        "category": 'renewals',
        "body": 'Hi {{ first_name }}, quick reminder from {{ business_name }}: your policy renews next week. Want a licensed agent to compare rates with you? Reply YES',
    },
    {
        "name": 'Policy Renewal - Due Now',
        "category": 'renewals',
        "body": "Hi {{ first_name }}, your policy renewal is due. It's not too late to compare rates. Want a quick call from an agent? Reply YES",
    },
]


def ensure_default_campaign_templates(organization):
    """
    Ensures starter categories and templates are initialized ONCE per organization.
    If the organization later deletes or renames any categories (including defaults),
    we respect those changes permanently instead of resurrecting deleted defaults.
    """
    from core.models import Organization

    from .models import CampaignTemplate, TemplateCategory

    # Check fresh DB flag to avoid stale in-memory instances re-seeding
    is_seeded = Organization.objects.filter(id=organization.id, templates_seeded=True).exists()
    if is_seeded:
        return

    has_templates = CampaignTemplate.objects.filter(organization=organization).exists()
    has_categories = TemplateCategory.objects.filter(organization=organization).exists()

    if not has_templates and not has_categories:
        # Brand new workspace: create starter categories
        for idx, (slug, name) in enumerate(CampaignTemplate.Category.choices):
            TemplateCategory.objects.get_or_create(
                organization=organization,
                slug=slug,
                defaults={"name": str(name), "order": idx + 1},
            )
        # Create starter templates
        created_list = []
        for item in DEFAULT_CAMPAIGN_TEMPLATES:
            created_list.append(
                CampaignTemplate(
                    organization=organization,
                    name=item["name"],
                    category=item["category"],
                    body=item["body"],
                    is_default=True,
                )
            )
        CampaignTemplate.objects.bulk_create(created_list)
    elif has_templates and not has_categories:
        # Backfill existing workspace categories once
        standard_labels = dict(CampaignTemplate.Category.choices)
        existing_slugs = list(
            CampaignTemplate.objects.filter(organization=organization)
            .values_list("category", flat=True)
            .distinct()
        )
        order_idx = 1
        for slug, label in CampaignTemplate.Category.choices:
            TemplateCategory.objects.get_or_create(
                organization=organization,
                slug=slug,
                defaults={"name": str(label), "order": order_idx},
            )
            order_idx += 1
        for slug in existing_slugs:
            if slug and slug not in standard_labels:
                TemplateCategory.objects.get_or_create(
                    organization=organization,
                    slug=slug,
                    defaults={"name": slug.replace("_", " ").title(), "order": order_idx},
                )
                order_idx += 1

    Organization.objects.filter(id=organization.id).update(templates_seeded=True)
    organization.templates_seeded = True


# Alias
ensure_default_templates = ensure_default_campaign_templates



# ---------------------------------------------------------------------------
# New campaign: a name and a template suggested from the leads it goes to
# ---------------------------------------------------------------------------

_POLICY_KINDS = (("autoPolicy", "auto"), ("homePolicy", "home"), ("lifePolicy", "life"))
_TEMPLATE_CATEGORY_ORDER = ("follow_up", "marketing", "quick_reply", "renewals", "birthday")


# A lead file says the kind in its own columns: "Vendor Campaign (CID)" = "Auto (Entire State)" / "Home", a "Vertical",
# "Product" or "Insurance Type" column... (never a phone / address column: "Phone Type" = "Home" is not a home lead)
_KINDS = ("auto", "home", "life", "renters", "condo", "motorcycle", "commercial", "health", "boat")
_KIND_COLUMN_RE = re.compile(r"campaign|vertical|product|line|lob|insurance|coverage|policy_type|lead_type|request|"
                             r"quote_type|category")
_NOT_KIND_COLUMN_RE = re.compile(r"phone|address|residence|email|status|date|insurer|carrier|name")
_KIND_WORD_RE = re.compile(r"\b(" + "|".join(_KINDS) + r")\b")
# Read first: the columns that name the lead's line of business outright
_KIND_COLUMN_FIRST_RE = re.compile(r"vertical|campaign|lead_type|quote_type|insurance_type|line_of_business|lob")
_HOME_DETAIL_RE = re.compile(r"year_built|dwelling|square_f|sq_ft|roof|property_type|home_value")


def lead_kind(contact) -> str | None:
    """What the lead asked a quote for ("auto", "home", "life"...): their quote request's "vertical" (or whichever
    policy section is filled in); else a kind column from their file ("Vendor Campaign (CID)" = "Auto (Entire
    State)"); else their details (vehicles: auto; year built / dwelling: home). None when it can't be told."""
    import json
    fields = contact.custom_fields or {}
    detail = fields.get("detail")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except (TypeError, ValueError):
            detail = None
    if isinstance(detail, dict):
        vertical = re.sub(r"[^a-z]", "", str(detail.get("vertical") or "").lower())
        if vertical:
            return vertical
        for key, kind in _POLICY_KINDS:
            if isinstance(detail.get(key), dict) and any(v not in (None, "", [], {}) for v in detail[key].values()):
                return kind
    columns = [(str(k).lower(), v) for k, v in fields.items()
               if k != "detail" and v and _KIND_COLUMN_RE.search(str(k).lower())
               and not _NOT_KIND_COLUMN_RE.search(str(k).lower())]
    columns.sort(key=lambda kv: not _KIND_COLUMN_FIRST_RE.search(kv[0]))     # campaign / vertical columns first
    for _name, value in columns:
        found = _KIND_WORD_RE.search(str(value).lower())
        if found:
            return found.group(1)
    filled = [str(k).lower() for k, v in fields.items() if v not in (None, "", "0")]
    if any("vehicle" in k for k in filled):
        return "auto"
    if any(_HOME_DETAIL_RE.search(k) for k in filled):
        return "home"
    return None

def _next_campaign_name(organization, base: str, exclude_id: int | None = None) -> str:
    """"Auto Campaign", or "Auto Campaign 2", "3"... after the ones this workspace already has (any capitals). The
    campaign being edited doesn't count (or a draft named "Home Campaign 2" would become "3" on every visit)."""
    pattern = re.compile(rf"^{re.escape(base.lower())}(?:\s+(\d+))?$")
    others = Campaign.objects.filter(organization=organization, name__istartswith=base).exclude(id=exclude_id or 0)
    other_names = [n.strip().lower() for n in others.values_list("name", flat=True)]
    if exclude_id:
        # A campaign already named for this kind keeps its name ("Auto Campaign 6" stays 6 even when 7 exists),
        # unless another campaign has the very same name
        own = (Campaign.objects.filter(id=exclude_id, organization=organization).values_list("name", flat=True)
               .first() or "").strip()
        if pattern.match(own.lower()) and own.lower() not in other_names:
            return own
    used = [int(m.group(1) or 1) for m in (pattern.match(n) for n in other_names) if m]
    # numbers of campaigns deleted since are remembered too, so a number is never handed out twice
    from .models import CampaignNameCounter
    remembered = CampaignNameCounter.highest_for(organization, base)
    if exclude_id and remembered:
        own_base, own_number = CampaignNameCounter.split(
            Campaign.objects.filter(id=exclude_id).values_list("name", flat=True).first() or "")
        if own_base == base.lower() and own_number == remembered and own_number not in used:
            remembered = max(used, default=0)       # the number is this very campaign's: it doesn't count
    if remembered:
        used.append(remembered)
    if not used:
        return base
    return f"{base} {max(used) + 1}"


# How old a lead is picks the quote template: Quote 1 (1-7 days), Quote 2 (8-30 days), Quote 3 (over 30 days)
AGE_STAGES = ((7, 1, "1-7 days"), (30, 2, "8-30 days"), (None, 3, "30+ days"))
_AGE_SCAN_LIMIT = 5000
_AGE_COLUMNS = ("lead_created_at", "created_at", "lead_date", "received_at", "date_received", "lead_received_at",
                "submitted_at", "date")
_DATE_FORMATS = ("%m/%d/%Y %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y",
                 "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d")


def _to_date(value):
    """A date from "2026-08-31T05:30:40.000Z", "08/31/2026 05:36", "08/31/2026"... or None."""
    from datetime import datetime
    text = str(value or "").strip()
    if not text or len(text) > 40:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def lead_received_on(contact):
    """When the lead came in: the quote request's "receivedAt", else a date column from their file
    ("lead_created_at", "created_at"...), else the day they were added to SparkText."""
    import json
    fields = contact.custom_fields or {}
    detail = fields.get("detail")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except (TypeError, ValueError):
            detail = None
    if isinstance(detail, dict):
        found = _to_date(detail.get("receivedAt"))
        if found:
            return found
    for key in _AGE_COLUMNS:
        found = _to_date(fields.get(key))
        if found:
            return found
    added = getattr(contact, "created_at", None)
    return timezone.localdate(added) if added else None


def lead_age_stage(contact, today=None) -> tuple[int, str]:
    """(1, "1-7 days"), (2, "8-30 days") or (3, "30+ days"): how old the lead is."""
    today = today or timezone.localdate()
    received = lead_received_on(contact) or today
    days = (today - received).days
    for limit, stage, label in AGE_STAGES:
        if limit is None or days <= limit:
            return stage, label
    return AGE_STAGES[-1][1], AGE_STAGES[-1][2]


def _template_for_kind(organization, kind: str, stage: int | None = None):
    """The template for these leads: "Auto Quote 2 - Follow-up (8-30 days)" for auto leads 8-30 days old; without a
    stage (or no such template), the first one named for the kind, follow-ups first."""
    from .models import CampaignTemplate
    if stage:
        exact = (CampaignTemplate.objects.filter(organization=organization, name__istartswith=f"{kind} quote {stage}")
                 .order_by("name").first())
        if exact:
            return exact
    found = list(CampaignTemplate.objects.filter(organization=organization, name__icontains=kind))
    if not found:
        return None
    rank = {c: i for i, c in enumerate(_TEMPLATE_CATEGORY_ORDER)}
    found.sort(key=lambda t: (rank.get(str(t.category or ""), len(rank)), t.name.lower()))
    return found[0]


def suggest_campaign(organization, contacts, exclude_id: int | None = None) -> dict | None:
    """From the leads this campaign goes to (opted-in ones first): what MOST of them asked a quote for (auto / home)
    gives the kind, how old most of those are picks Quote 1 / 2 / 3, and the name follows ("Auto Campaign 2").
    None when no lead's kind can be told."""
    from collections import Counter
    pool = contacts.filter(sms_status=Contact.SMSStatus.OPTED_IN)
    if not pool.exists():
        pool = contacts
    today = timezone.localdate()
    leads = [(lead_kind(c), c) for c in pool.order_by("-created_at", "-id")[:_AGE_SCAN_LIMIT]]
    kinds = Counter(k for k, _ in leads if k)                # newest first, so a tie goes to the newest leads' kind
    if not kinds:
        return None
    kind, count = kinds.most_common(1)[0]
    known = sum(kinds.values())
    stages = Counter(lead_age_stage(c, today) for k, c in leads if k == kind)
    (stage, age_label), aged = stages.most_common(1)[0] if stages else ((None, ""), 0)
    template = _template_for_kind(organization, kind, stage)
    reason = (f"all {count} lead{'s' if count != 1 else ''} asked for {kind} quotes" if count == known
              else f"{count} of {known} leads asked for {kind} quotes")
    if stage:
        reason += f", {'all' if aged == count else f'{aged} of them'} {age_label} old"
    return {
        "kind": kind,
        "stage": stage,
        "age": age_label,
        "name": _next_campaign_name(organization, f"{kind.title()} Campaign", exclude_id),
        "template_id": template.id if template else None,
        "template_name": template.name if template else "",
        "reason": reason,
    }

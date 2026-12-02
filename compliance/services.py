import re
import string

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from contacts.models import Contact

from .models import ConsentEvent, OptOut


class NumberOptedOut(ValidationError):
    """Raised when something other than the person's own START tries to opt a number on the opt-out list back in."""


OPTED_OUT_MESSAGE = _("This number texted STOP, so it stays opted out. Only a START text from them can opt it back in.")


def is_opted_out(organization, phone: str) -> bool:
    """True when the number is on the workspace's opt-out list (never text it)."""
    if not organization or not phone:
        return False
    org_id = getattr(organization, "pk", organization)
    return OptOut.objects.filter(organization_id=org_id, phone=phone).exists()

STOP_KEYWORDS = frozenset(["STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"])
START_KEYWORDS = frozenset(["START", "UNSTOP"])
HELP_KEYWORDS = frozenset(["HELP"])

# Opt-outs in the lead's own words. Consent can be revoked "by any reasonable means" (FCC), so these count
# as STOP too. Each needs a texting-related object, so "cancel the call" or "stop by the office" don't.
_STOP_PHRASE_RE = re.compile(
    r"\b(stop|quit|cease)\s+(all\s+)?(the\s+)?(texting|texts?|messaging|messages?|sending|contacting|"
    r"text(ing)?\s+me|messag(e|ing)\s+me|contact(ing)?\s+me|bugging\s+me|spamming)\b"
    r"|\b(don'?t|dont|do\s+not|never)\s+(ever\s+)?(text|message|sms|contact|call\s+or\s+text)\s+me\b"
    r"|\b(remove|take|delete)\s+(me|my\s+(number|info))\s+(off|from)\b"
    r"|\b(remove|delete)\s+my\s+number\b"
    r"|\bunsubscribe\b|\bopt\s*(me\s+)?out\b|\bno\s+more\s+(texts|messages)\b|\blose\s+my\s+number\b"
    r"|\bleave\s+me\s+alone\b|\bnot\s+interested[,.!\s]+stop\b",
    re.I,
)
_NOT_STOP_RE = re.compile(r"\b(don'?t|do\s+not|never)\s+stop\b", re.I)
_POLITE_STOP_WORDS = {"PLEASE", "PLS", "PLZ", "NOW", "THANKS", "THANK", "YOU", "OK", "OKAY", "JUST", "STOP", "STOPALL"}


def is_stop_phrase(text: str | None) -> bool:
    """An opt-out in the lead's own words ("please stop texting me", "remove me from your list"),
    as opposed to the bare STOP keyword that carriers answer automatically."""
    if not text or _NOT_STOP_RE.search(text):
        return False
    if _STOP_PHRASE_RE.search(text):
        return True
    # "stop please", "please stop!", "STOP NOW"
    words = re.findall(r"[A-Za-z]+", text.upper())
    return "STOP" in words and len(words) > 1 and set(words) <= _POLITE_STOP_WORDS


def classify_keyword(text: str | None) -> str | None:
    """
    Classify incoming text into STOP, START, HELP or None.
    - Case-insensitive.
    - Ignores surrounding whitespace and punctuation.
    - Recognizes standard STOP synonyms: STOP, STOPALL, UNSUBSCRIBE, CANCEL, END, QUIT.
    - Recognizes START synonyms: START, UNSTOP.
    - HELP is recognized as HELP.
    - 'yes' must NOT be treated as START, on purpose, because the AI may ask yes/no questions.
    - Opt-outs in plain words ("please stop texting me", "remove me from your list") are STOP too.
    """
    if not text:
        return None

    # Strip surrounding punctuation and whitespace
    cleaned = text.strip()
    # Strip leading/trailing punctuation characters (e.g. "STOP!", ".start.", "#help?")
    cleaned = cleaned.strip(string.punctuation + string.whitespace).upper()

    # Safety check: if empty after stripping
    if not cleaned:
        return None

    # Explicit check: 'YES' must NEVER be treated as START
    if cleaned == "YES":
        return None

    if cleaned in STOP_KEYWORDS:
        return "STOP"

    if cleaned in START_KEYWORDS:
        return "START"

    if cleaned in HELP_KEYWORDS:
        return "HELP"

    if is_stop_phrase(text):
        return "STOP"

    return None


def record_consent(
    contact: Contact,
    event_type: str,
    source: str,
    proof_text: str,
    user=None,
) -> ConsentEvent:
    """
    Writes the ConsentEvent row AND updates contact.sms_status in one atomic transaction, and keeps the opt-out list
    in step: an opt-out puts the number on it; only the person's own START (source=keyword) takes it off. Any other
    opt-in for a number on the list raises NumberOptedOut and changes nothing.
    """
    if event_type not in ConsentEvent.EventType.values:
        raise ValidationError(_("Invalid event_type: '%(type)s'"), params={"type": event_type})

    if source not in ConsentEvent.Source.values:
        raise ValidationError(_("Invalid source: '%(src)s'"), params={"src": source})

    if not proof_text or not str(proof_text).strip():
        raise ValidationError(_("proof_text cannot be blank."))

    from django.utils import timezone

    with transaction.atomic():
        # Determine target sms_status
        if event_type == ConsentEvent.EventType.OPT_IN:
            target_status = Contact.SMSStatus.OPTED_IN
        elif event_type == ConsentEvent.EventType.OPT_OUT:
            target_status = Contact.SMSStatus.OPTED_OUT
        else:
            raise ValidationError(_("Unhandled event type."))

        listed = OptOut.objects.select_for_update().filter(organization_id=contact.organization_id, phone=contact.phone)
        if event_type == ConsentEvent.EventType.OPT_IN:
            if listed.exists():
                if source != ConsentEvent.Source.KEYWORD:
                    raise NumberOptedOut(OPTED_OUT_MESSAGE)
                listed.delete()                                   # they texted START themselves
        else:
            OptOut.objects.update_or_create(
                organization_id=contact.organization_id, phone=contact.phone,
                defaults={"source": source, "proof_text": proof_text.strip(), "opted_out_at": timezone.now(),
                          "added_by": user},
            )

        # Create append-only ledger entry
        event = ConsentEvent.objects.create(
            contact=contact,
            organization=contact.organization,
            phone=contact.phone,
            event_type=event_type,
            source=source,
            proof_text=proof_text.strip(),
        )

        # Update contact status atomically
        contact.sms_status = target_status
        contact.save(update_fields=["sms_status", "updated_at"])

    from messaging.ws_broadcast import broadcast_dashboard_refresh
    broadcast_dashboard_refresh(contact.organization_id)        # the dashboard's opt-out count changed

    return event


def can_send_marketing(contact: Contact) -> bool:
    """
    True ONLY if sms_status == opted_in.
    """
    if not contact:
        return False
    return contact.sms_status == Contact.SMSStatus.OPTED_IN


def can_reply(contact: Contact) -> bool:
    """
    True unless sms_status == opted_out.
    This covers customers who text first (unknown status can receive replies).
    """
    if not contact:
        return False
    return contact.sms_status != Contact.SMSStatus.OPTED_OUT



def add_number_to_opt_out_list(organization, phone: str, user, reason: str = "") -> OptOut:
    """Someone asked not to be texted (a call, an email...): block the number by hand. If it's a lead, the lead is
    opted out too (with the consent history); if not, the number still goes on the list for when it shows up."""
    from django.utils import timezone

    from contacts.utils import normalize_phone
    phone = normalize_phone(phone)
    who = getattr(user, "email", "") or "a teammate"
    proof = f"Added to the opt-out list by {who}" + (f": {reason.strip()}" if reason and reason.strip() else ".")
    contact = Contact.objects.filter(organization=organization, phone=phone).first()
    if contact:
        record_consent(contact, ConsentEvent.EventType.OPT_OUT, ConsentEvent.Source.MANUAL, proof, user=user)
        return OptOut.objects.get(organization=organization, phone=phone)
    with transaction.atomic():
        entry, _created = OptOut.objects.update_or_create(
            organization=organization, phone=phone,
            defaults={"source": ConsentEvent.Source.MANUAL, "proof_text": proof, "opted_out_at": timezone.now(),
                      "added_by": user},
        )
        ConsentEvent.objects.create(contact=None, organization=organization, phone=phone,
                                    event_type=ConsentEvent.EventType.OPT_OUT, source=ConsentEvent.Source.MANUAL,
                                    proof_text=proof)
    from messaging.ws_broadcast import broadcast_dashboard_refresh
    broadcast_dashboard_refresh(organization.id)
    return entry

"""The lead stages, in order: the one list every stage picker, the call popup and the AI use."""

# (value stored on the lead, emoji shown in pickers)
LEAD_STAGES = [
    ("New Lead", "🟢"),
    ("Called", "📞"),
    ("No Answer", "📵"),
    ("Voicemail", "📨"),
    ("Talked", "🗣️"),
    ("Qualified", "⭐"),
    ("Not Qualified", "🚫"),
    ("Quote Sent", "📄"),
    ("Quoted - Not Interested", "🙅"),
    ("Sold", "🏆"),
]
STAGE_VALUES = [value for value, _ in LEAD_STAGES]

# Asked right after a call ("How did the call go?")
CALL_STAGES = ["No Answer", "Voicemail", "Talked"]
# The call didn't reach them: it stays on the calendar as not done
CALL_NOT_REACHED = {"No Answer", "Voicemail"}

# Set by an agent; the AI's qualification never changes them ("Won" / "Lost": older names, kept for old leads)
AGENT_STAGES = {"Quote Sent", "Quoted - Not Interested", "Sold", "Won", "Lost"}

# Nobody talked: no transcript is asked for after these
NO_TRANSCRIPT_STAGES = {"Called", "No Answer", "Voicemail"}


def set_stage(contact, stage: str, by=None) -> None:
    """A person sets the lead's stage: saved with who did it (Contact.stage_changed_by), e.g. for "Quote Sent" the
    agent who sent the quote is the one reminded when the lead goes quiet (contacts/reminders.py)."""
    fields = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
    fields["stage"] = stage
    contact.custom_fields = fields
    contact._stage_by = by
    contact.save(update_fields=["custom_fields"])


def post_stage_note(contact, old: str, new: str, by) -> None:
    """A person changed the lead's stage by hand (the stage picker, the lead form): a line in the lead's chat, so the
    chat shows it ("🏷️ Stage changed from Quote Sent to Sold by Admin."). Before, the chat still ended with the call's
    "stage: Quote Sent" after the lead was marked Sold.
    It also stops the "waiting for a person" reminders: a person has dealt with the lead (a new text from them
    starts them again). And a call booked with them around now counts as made, with this stage as its result: no
    "did you call?" for it (scheduling/calls.py calls_done_by_stage)."""
    old, new = (old or "").strip(), (new or "").strip()
    if by is None or old == new or not new:
        return
    from django.db.models import F

    from messaging.models import Conversation
    from messaging.reply_watch import on_agent_reply
    from scheduling.calls import post_chat_note
    for waiting in Conversation.objects.filter(contact=contact, awaiting_reply_since__isnull=False):
        on_agent_reply(waiting)
    chat = (Conversation.objects.filter(contact=contact)
            .order_by(F("last_message_at").desc(nulls_last=True), "-id").first())
    if chat is not None:
        who = by.first_name or by.email
        post_chat_note(chat, f"🏷️ Stage changed from {old} to {new} by {who}." if old
                       else f"🏷️ Stage set to {new} by {who}.")
    _call_made(contact, new, by)
    _needs_agent_bar(contact, new, by)


def _needs_agent_bar(contact, stage: str, by) -> None:
    """A chat waiting for an agent shows why in its yellow bar ("📞 Called · Voicemail (Arjun) · next try Wed 9:00
    AM"). A person setting (or keeping) the stage is the latest news: the bar says it ("🏷️ Talked (Arjun)"). Live, it
    still showed the voicemail and a next try that was cancelled after the agent and the lead had talked. The chat
    stays in Needs Agent until someone moves it."""
    from messaging.models import Conversation
    who = getattr(by, "first_name", "") or getattr(by, "email", "")
    Conversation.objects.filter(contact=contact, status=Conversation.Status.NEEDS_HUMAN).update(
        handoff_reason=f"🏷️ {stage} ({who})"[:500])


def _call_made(contact, stage: str, by) -> None:
    """A call booked with the lead, around now: setting their stage means it was made (scheduling/calls.py)."""
    try:
        from scheduling.calls import calls_done_by_stage
        calls_done_by_stage(contact, stage, by)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Booked call not marked for contact %s: %s", contact.pk, exc)


def keep_stage(contact, by) -> bool:
    """The stage is still right: they picked "🏆 Keep as <stage>" in a stage picker. The chat says who checked it
    ("🏷️ Stage kept as Sold by Xander."), and a lead waiting for a person was dealt with: the "waiting for a person"
    reminders stop (a new text from the lead starts them again). The stage and its clock (stage_changed_at, the
    "Quote Sent" reminders) stay as they are. Returns whether anything was waiting."""
    from django.db.models import F

    from messaging.models import Conversation
    from messaging.reply_watch import on_agent_reply
    from scheduling.calls import post_chat_note
    if by is None:
        return False
    chats = list(Conversation.objects.filter(contact=contact)
                 .order_by(F("last_message_at").desc(nulls_last=True), "-id"))
    waiting = [c for c in chats if c.awaiting_reply_since is not None]
    for chat in waiting:
        on_agent_reply(chat)
    if chats:
        fields = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
        post_chat_note((waiting or chats)[0],
                       f"🏷️ Stage kept as {fields.get('stage') or 'New Lead'} by {by.first_name or by.email}.")
    fields = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
    _call_made(contact, fields.get("stage") or "New Lead", by)
    _needs_agent_bar(contact, fields.get("stage") or "New Lead", by)
    return bool(waiting)

"""Translate a conversation for a team member who doesn't speak the lead's language.

The agent clicks "Translate" in the chat; each text that isn't in their language is translated by the
AI model once and saved on the message (Message.translations), so reopening the chat costs nothing.
Only the agent sees the translation: what was sent to / received from the lead never changes.
"""
import logging
from concurrent.futures import ThreadPoolExecutor

from core.languages import detect_language, language_label
from messaging.ai import get_ai_client
from messaging.models import Message

logger = logging.getLogger(__name__)

TRANSLATABLE = (
    Message.SenderType.CUSTOMER,
    Message.SenderType.AI,
    Message.SenderType.HUMAN,
    Message.SenderType.CAMPAIGN,
)
MAX_PER_REQUEST = 40
_PARALLEL_CALLS = 4


def reading_language(user) -> str:
    """The language a team member reads translations in: English if they speak it, else their first language."""
    langs = list(getattr(user, "languages", None) or [])
    return "en" if not langs or "en" in langs else langs[0]


def understands(user, code) -> bool:
    return code in (getattr(user, "languages", None) or ["en"])


def translation_hint(conversation, user) -> dict:
    """For the chat header: does this person need the Translate button highlighted?"""
    from messaging.routing import lead_language

    lead = lead_language(conversation)
    target = reading_language(user)
    return {
        "needed": bool(lead) and not understands(user, lead),
        "lead_label": language_label(lead) if lead else "",
        "target_label": language_label(target),
    }


def _ai_translate(client, text: str, source: str, target: str) -> str:
    system = (
        f"You translate SMS text messages from {language_label(source)} to {language_label(target)}. "
        "Reply with ONLY the translation: no quotes, notes, explanations or other text. "
        "Keep names, numbers, prices, dates, phone numbers, links and emojis exactly as they are."
    )
    response = client.generate(system, [{"role": "user", "content": text}])
    out = (response.text or "").strip()
    if len(out) >= 2 and out[0] == out[-1] and out[0] in "\"'“”":
        out = out[1:-1].strip()
    return out


def translate_messages(messages, target: str) -> tuple[dict, int]:
    """Translate the given messages into `target`.

    Returns ({message_id: {"text", "from", "from_label"}}, number_that_failed).
    Messages already in `target` (or too short to tell) are skipped. Results are cached on the message.
    """
    results, todo = {}, []
    for msg in messages:
        if msg.sender_type not in TRANSLATABLE:
            continue
        source = detect_language(msg.body)
        if not source or source == target:
            continue
        cached = (msg.translations or {}).get(target)
        if cached:
            results[msg.id] = {"text": cached, "from": source, "from_label": language_label(source)}
        else:
            todo.append((msg, source))

    client = get_ai_client() if todo else None   # one client, shared by the parallel calls

    def work(item):
        msg, source = item
        try:
            return item, _ai_translate(client, msg.body, source, target)
        except Exception as exc:
            logger.warning("Translating message %s failed: %s", msg.id, exc)
            return item, ""

    failed = 0
    if todo:
        with ThreadPoolExecutor(max_workers=min(_PARALLEL_CALLS, len(todo))) as pool:
            done = list(pool.map(work, todo))
        for (msg, source), text in done:
            if not text:
                failed += 1
                continue
            msg.translations = {**(msg.translations or {}), target: text}
            msg.save(update_fields=["translations"])
            results[msg.id] = {"text": text, "from": source, "from_label": language_label(source)}
    return results, failed

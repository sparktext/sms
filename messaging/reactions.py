"""
Emoji reactions from iPhones. A text message can't carry a reaction, so when someone on an iPhone taps 👍 on our text,
their phone sends a new text in words instead: Liked “Awesome! I've got you down for 5 PM.”

We spot these, link them to the message they react to (shown as a 👍 on that bubble), and treat them as a reaction,
not a reply: Gemma doesn't answer a thumbs-up, and it doesn't start or repeat an agent's reminders. It still counts as
the lead being active (e.g. a 👍 to the quote is an answer).
"""
import re
from dataclasses import dataclass

_VERBS = {"Liked": "👍", "Loved": "❤️", "Laughed at": "😂", "Emphasized": "‼️", "Disliked": "👎", "Questioned": "❓"}
_REMOVED = {"a like": "👍", "a heart": "❤️", "a laugh": "😂", "an exclamation": "‼️", "an exclamation mark": "‼️",
            "a dislike": "👎", "a question mark": "❓"}
_QUOTE = r"[“\"”](?P<quote>.+)[”\"“]"
_MEDIA = r"an? (?:image|photo|video|movie|attachment|audio message|sticker)"
_PATTERNS = [
    (re.compile(rf"^(?P<verb>{'|'.join(_VERBS)}) (?:{_QUOTE}|(?P<media>{_MEDIA}))$", re.S), False),
    (re.compile(rf"^Reacted (?P<emoji>\S{{1,8}}) to (?:{_QUOTE}|(?P<media>{_MEDIA}))$", re.S), False),
    (re.compile(rf"^Removed (?P<what>{'|'.join(_REMOVED)}|\S{{1,8}}) from (?:{_QUOTE}|(?P<media>{_MEDIA}))$", re.S),
     True),
]
REMOVED_PREFIX = "-"                         # Message.reaction "-👍": they took their 👍 back


@dataclass
class Reaction:
    emoji: str
    quote: str                               # the text they reacted to ("" for a photo)
    removed: bool = False

    @property
    def stored(self) -> str:
        return f"{REMOVED_PREFIX}{self.emoji}" if self.removed else self.emoji


def parse(body: str) -> Reaction | None:
    """The reaction in an inbound text, or None when it's an ordinary text."""
    text = (body or "").strip()
    if not text or len(text) > 1700:
        return None
    for pattern, removed in _PATTERNS:
        m = pattern.match(text)
        if not m:
            continue
        groups = m.groupdict()
        if groups.get("verb"):
            emoji = _VERBS[groups["verb"]]
        elif groups.get("what"):
            emoji = _REMOVED.get(groups["what"], groups["what"])
        else:
            emoji = groups["emoji"]
        return Reaction(emoji=emoji, quote=(groups.get("quote") or "").strip(), removed=removed)
    return None


def _norm(text: str) -> str:
    text = (text or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return " ".join(text.split())


def find_target(conversation, reaction: Reaction, before=None):
    """The message they reacted to: our latest text with those words (a long one may come cut short with "…")."""
    if not reaction.quote:
        return None
    from .models import Message
    quote = _norm(reaction.quote)
    cut = quote.endswith("…") or quote.endswith("...")
    start = quote.rstrip(".…").strip()
    texts = conversation.messages.exclude(sender_type=Message.SenderType.SYSTEM).filter(reaction="")
    if before is not None:
        texts = texts.filter(created_at__lte=before)
    for msg in texts.order_by("-created_at", "-id")[:200]:
        body = _norm(msg.body)
        if body == quote or (cut and start and body.startswith(start)):
            return msg
    return None


def badges(messages) -> dict:
    """{message id: emoji} for the messages that have a reaction now (the latest one counts; a removal clears it)."""
    from .models import Message
    ids = [m.id for m in messages if getattr(m, "id", None)]
    current: dict[int, str] = {}
    for target_id, reaction in (Message.objects.filter(reaction_to_id__in=ids).order_by("created_at", "id")
                                .values_list("reaction_to_id", "reaction")):
        if reaction.startswith(REMOVED_PREFIX):
            current.pop(target_id, None)
        else:
            current[target_id] = reaction
    return current


def attach_badges(messages) -> list:
    """Sets msg.reaction_badge (the emoji, or "") on each message, for the chat page."""
    found = badges(messages)
    for msg in messages:
        msg.reaction_badge = found.get(msg.id, "")
        msg.reaction_text = describe(msg) if msg.reaction else ""
    return messages


def describe(msg) -> str:
    """"👍 to “Awesome! I've got you…”" for a reaction message (chat line, inbox preview)."""
    reaction = msg.reaction or ""
    removed = reaction.startswith(REMOVED_PREFIX)
    emoji = reaction.removeprefix(REMOVED_PREFIX)
    target = getattr(msg, "reaction_to", None)
    quoted = (target.body if target is not None else (parse(msg.body).quote if parse(msg.body) else "")) or ""
    short = quoted if len(quoted) <= 60 else quoted[:57].rstrip() + "…"
    about = f" “{short}”" if short else ""
    return f"Took back {emoji} from{about}" if removed else f"Reacted {emoji} to{about}"


def payload(msg) -> dict:
    """Extra chat fields for a reaction message (live and when loading older messages)."""
    if not msg.reaction:
        return {}
    return {"reaction": msg.reaction, "reaction_to_id": msg.reaction_to_id, "reaction_text": describe(msg)}

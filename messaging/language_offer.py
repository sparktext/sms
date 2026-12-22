"""Texting in Spanish or Chinese, for a lead who struggles with English.

- Gemma replies in the language the lead writes in (prompt rule 9): a lead who starts in Spanish gets Spanish.
- A lead who writes in English but struggles with it ("I am. Need. It. Id card. Sorry. Tell me") is offered Spanish
  and Chinese once: after 2 of their texts read as hard English (Gemma judges each one, "english_hard"), or straight
  away if they say their English isn't good. Only the languages someone on the team speaks are offered; the one the
  lead file points to ("spanish_speaking: Yes") comes first. Typos, texting slang and short replies never count.
- Their reply settles it: "Español" / "中文" / anything written in it (or "1" / "2", as listed) and Gemma texts in that
  language from then on; "English", "no" or carrying on in English and it's never offered again.
- Gemma texts in the chosen language only once they've chosen it: the lead file alone never switches the language.
- The language only changes how we text them: never their quote, priority or stage.
"""
import logging
import re

from django.utils import timezone

logger = logging.getLogger(__name__)

OFFERED = ("es", "zh")                                  # the languages we offer, in the default order
NAMES = {"es": "Español", "zh": "中文"}
REPLY_WORD = {"es": "ESPAÑOL", "zh": "中文"}
LABELS = {"es": "Spanish", "zh": "Chinese", "en": "English"}
HARD_TEXTS_NEEDED = 2

# They say so themselves: "my english not good", "sorry my english", "no hablo inglés", "英文不好"
_SAYS_HARD_RE = re.compile(
    r"\bmy\s+english\s+(is\s+)?(not|no|bad|poor|little|very\s+bad|weak)\b|\bsorry\s+(for\s+)?(my|bad|for\s+my)\s+english"
    r"|\b(no|not|don'?t|do\s+not|can'?t)\s+(speak|talk|understand|read|write)\s+(much\s+|good\s+|well\s+)?english"
    r"|\benglish\s+(is\s+)?(no|not)\s+(good|so\s+good|well)\b|\blittle\s+english\b|\bpoco\s+ingl[eé]s"
    r"|\bno\s+(hablo|entiendo)\s+(el\s+)?ingl[eé]s|\bingl[eé]s\s+no\b|英文不好|英语不好|我不会英|不会说英|看不懂英",
    re.I)
_CHOOSE = {
    "es": re.compile(r"\b(espa[nñ]ol|spanish|castellano|s[ií])\b", re.I),
    "zh": re.compile(r"中文|汉语|漢語|普通话|國語|国语|广东话|廣東話|粤语|粵語|\b(chinese|mandarin|cantonese)\b", re.I),
}
_NO_ENGLISH_RE = re.compile(r"\bno\s+(speak\s+)?english\b|\benglish\s+(no|not|little|poco)\b|\blittle\s+english\b"
                            r"|\bno\s+ingl[eé]s", re.I)
# They don't speak English at all (not "my english no good" / "little english": that's English that is hard)
_NONE_RE = re.compile(r"\bno\s+(speak\s+)?english\b|\benglish\s+no\b(?!\s+(good|great|very|so|well|perfect|much))"
                      r"|\b(don'?t|do\s+not|can'?t|cannot|not)\s+(speak|talk|understand|read)\s+english\b"
                      r"(?!\s+(well|very|good|much))|\bno\s+ingl[eé]s", re.I)
_ENGLISH_RE = re.compile(r"\b(english|ingl[eé]s|no|nope|no\s+thanks?|not\s+needed|i'?m\s+fine|it'?s\s+fine)\b", re.I)


def team_languages(org) -> list[str]:
    """Which of the offered languages someone on the team speaks (Chinese: Mandarin or Cantonese)."""
    from core.models import User
    spoken = set()
    for langs in User.objects.filter(organization=org, is_active=True).values_list("languages", flat=True):
        spoken |= set(langs or [])
    if "yue" in spoken:
        spoken.add("zh")
    return [code for code in OFFERED if code in spoken]


def lead_file_language(contact) -> str | None:
    """What the lead file says about their language ("spanish_speaking: Yes", "language: Chinese"). Top-level fields
    only, so it's instant."""
    fields = contact.custom_fields if isinstance(getattr(contact, "custom_fields", None), dict) else {}
    for key, value in fields.items():
        k, v = str(key).lower(), str(value or "").strip().lower()
        if not v or v in ("no", "false", "0", "n", "none", "null"):
            continue
        yes = v in ("yes", "true", "1", "y", "si", "sí")
        if re.search(r"spanish|hispanic|espa[nñ]ol", k) and yes:
            return "es"
        if re.search(r"chinese|mandarin|cantonese", k) and yes:
            return "zh"
        if re.search(r"lang", k):
            if re.search(r"spanish|espa[nñ]ol|^es\b", v):
                return "es"
            if re.search(r"chinese|mandarin|cantonese|中文|^zh|^yue", v):
                return "zh"
    return None


def says_english_is_hard(text: str) -> bool:
    return bool(_SAYS_HARD_RE.search(text or ""))


def offer_order(conversation) -> list[str]:
    """The languages to offer, the one the lead file points to first; none if nobody on the team speaks them."""
    langs = team_languages(conversation.organization)
    first = lead_file_language(conversation.contact)
    return sorted(langs, key=lambda code: code != first)


def _writes_in_it(text: str) -> str | None:
    """The lead writes in one of the offered languages (Gemma already answers in it)."""
    from core.languages import detect_language
    code = detect_language(text or "")
    return "zh" if code in ("zh", "yue") else code if code in OFFERED else None


def may_offer(conversation, message) -> bool:
    """The offer is still open for this chat: nothing settled, not offered yet, the lead writes in English."""
    return (not conversation.language and conversation.language_offered_at is None
            and _writes_in_it(getattr(message, "body", "")) is None)


def _worth_checking(text: str) -> bool:
    """1-2 word texts ("Ok", "Happy", "sure") never count as hard English: too short to tell."""
    return len(re.findall(r"[A-Za-z']+", text or "")) >= 3


# ---------------------------------------------------------------------------------------------------------------
# Gemma's part: does this text read as hard English? (only asked while the offer is still open: no cost otherwise)

ENGLISH_CHECK = (
    "\nENGLISH CHECK: also set \"english_hard\": true ONLY if the customer can't write normal English: broken "
    "word-by-word phrases (\"I am. Need. It. Id card. Sorry. Tell me\"), words in the wrong order (\"Yes car have\", "
    "\"Insurance need for wife also\"), \"me no understand\", or they say their English isn't good. Set false for "
    "typos (\"i need insurnce\"), texting slang (\"wat time u call\"), short replies (\"ok\", \"yes 3pm\") and fluent "
    "texts without punctuation. Never offer other languages or mention their English in your reply because of this.\n"
)


def with_english_check(conversation, message, system_prompt: str, reply_format: dict) -> tuple[str, dict]:
    """Adds the English check to Gemma's instructions and reply format while an offer could still be made."""
    try:
        if (not may_offer(conversation, message) or not _worth_checking(getattr(message, "body", ""))
                or not team_languages(conversation.organization)):
            return system_prompt, reply_format
    except Exception as exc:
        logger.warning("Language offer check failed for conversation %s: %s", conversation.id, exc)
        return system_prompt, reply_format
    # First in the reply format: Gemma decides it before writing, and the rest of its answer stays as it was
    props = {"english_hard": {"type": "boolean",
                              "description": "True only if the customer can't write normal English (see ENGLISH CHECK)."},
             **(reply_format.get("properties") or {})}
    required = ["english_hard", *(reply_format.get("required") or [])]
    return system_prompt + ENGLISH_CHECK, {**reply_format, "properties": props, "required": required}


def language_rule(conversation) -> str:
    """For Gemma, once the lead chose Spanish or Chinese: text in it from now on."""
    code = conversation.language
    if code not in OFFERED:
        return ""
    name = ("Spanish (polite \"usted\", never \"tú\")" if code == "es"
            else "Chinese (simplified characters, unless they write traditional ones; the polite 您, never 你)")
    return (f"\nLANGUAGE: the customer chose to text in {name}. Write your reply ONLY in {name}, even if they write "
            f"in English or only wrote \"{NAMES[code]}\". If they only just chose it, start by saying (in it) "
            "that you'll keep texting in it, then carry on with the conversation.\n")


# ---------------------------------------------------------------------------------------------------------------
# The offer, and their answer

def offer_line(conversation) -> str:
    codes = offer_order(conversation)
    if not codes:
        return ""
    names = " or ".join(NAMES[c] for c in codes)
    words = " or ".join(REPLY_WORD[c] for c in codes)
    return f"{OFFER_START}{names} too! Just reply {words}."


# The offer goes out as its own short text right after Gemma's reply (one segment, where both in one text took
# three because 中文 makes an SMS hold only 70 characters). Code that reads "our last text" (what we asked, did
# we offer a call...) skips it, so the lead's answer to Gemma's question still counts as that answer.
OFFER_START = "Happy to text in "


def without_offer(messages):
    """A queryset of our texts, minus the language offer."""
    return messages.exclude(body__startswith=OFFER_START)


def after_reply(conversation, message, parsed_data: dict, reply_body: str) -> str:
    """After Gemma's reply is written: counts a hard-English text. Returns the offer when it's due now (sent as its
    own text right after the reply, then marked with mark_offered), else ""."""
    from .models import Conversation
    if not reply_body or not may_offer(conversation, message):
        return ""
    hard = bool(parsed_data.get("english_hard")) and _worth_checking(getattr(message, "body", ""))
    said = says_english_is_hard(getattr(message, "body", ""))
    if not (hard or said):
        return ""
    count = conversation.english_hard_texts + 1
    Conversation.objects.filter(pk=conversation.pk).update(english_hard_texts=count)
    conversation.english_hard_texts = count
    if count < HARD_TEXTS_NEEDED and not said:
        return ""
    line = offer_line(conversation)
    if line:
        parsed_data["language_offer"] = line
    return line


def mark_offered(conversation, why: str = "English looked hard for the lead") -> None:
    """The offer went out (or into the agent's draft): never again in this chat, and a line in the chat says so."""
    from scheduling.calls import post_chat_note

    from .models import Conversation
    now = timezone.now()
    Conversation.objects.filter(pk=conversation.pk).update(language_offered_at=now)
    conversation.language_offered_at = now
    post_chat_note(conversation, "🌐 Offered texting in " + " or ".join(LABELS[c] for c in offer_order(conversation))
                   + f": {why}.")


NO_ENGLISH_WHY = "the lead said they don't speak English"


def no_english(conversation, message) -> str:
    """They told us, in English, that they don't speak it ("no english", "no speak english", "little english") and
    haven't chosen a language. We never guess one (from their name, or Gemma's hunch): their lead file's language
    is chosen if it says one the team speaks, so returns "es" / "zh"; else "ask": we ask which language they want,
    out of the ones the team speaks (at most twice in a chat). "" when it doesn't apply."""
    from scheduling.calls import post_chat_note

    from .models import Conversation, Message
    text = (getattr(message, "body", "") or "").strip()
    if conversation.language in OFFERED or not _NONE_RE.search(text) or _writes_in_it(text):
        return ""
    team = team_languages(conversation.organization)
    if not team:
        return ""
    named = [code for code in team if _CHOOSE[code].search(text)]
    from_file = lead_file_language(conversation.contact)
    code = named[0] if len(named) == 1 else from_file if from_file in team else ""
    if code:
        Conversation.objects.filter(pk=conversation.pk).update(language=code)
        conversation.language = code
        post_chat_note(conversation, f"🌐 Lead doesn't speak English: texting in {LABELS[code]}"
                       + (" (they asked for it)." if named else " (from their lead file)."))
        return code
    asked = Message.objects.filter(conversation=conversation, direction=Message.Direction.OUTBOUND,
                                   body__startswith=OFFER_START).count()
    return "ask" if asked < 2 else ""


def ask_line(conversation) -> str:
    """Our question when they said they don't speak English: which of the team's languages (one SMS segment)."""
    codes = offer_order(conversation)
    return f"{OFFER_START}{' or '.join(NAMES[c] for c in codes)}! Just reply {' or '.join(REPLY_WORD[c] for c in codes)}."


NO_ENGLISH_TURN = ("They told us they don't speak English, so we text them in {name} from now on: start by saying (in "
                   "{name}) that we'll text in {name}, then answer what they asked or carry on with the conversation, in "
                   "{name}.")


def read_answer(conversation, message) -> str | None:
    """The lead's text after our offer (or after they chose a language): what they want now ("es" / "zh" / "en"),
    saved on the chat with a line saying so. None if it settles nothing."""
    from scheduling.calls import post_chat_note

    from .models import Conversation, Message
    text = (getattr(message, "body", "") or "").strip()
    if not text:
        return None
    chosen = None
    if conversation.language in OFFERED:
        # They chose a language before: only "English please" changes it
        if re.search(r"\b(english|ingl[eé]s)\b|英文|英语", text, re.I) and not _CHOOSE[conversation.language].search(text):
            chosen = "en"
    elif conversation.language_offered_at and not conversation.language:
        codes = offer_order(conversation)
        replies = Message.objects.filter(conversation=conversation, direction=Message.Direction.INBOUND,
                                         created_at__gt=conversation.language_offered_at,
                                         created_at__lte=message.created_at).count()
        picked = [code for code in codes if _CHOOSE[code].search(text)]
        number = re.fullmatch(r"\W*([12])\W*", text)
        if len(picked) == 1:
            chosen = picked[0]
        elif _writes_in_it(text) in codes:
            chosen = _writes_in_it(text)
        elif number and replies <= 1 and int(number.group(1)) <= len(codes):
            chosen = codes[int(number.group(1)) - 1]                  # "1" / "2", only as the answer to the offer
        elif _NO_ENGLISH_RE.search(text) or says_english_is_hard(text):
            chosen = None                       # "no english": they DON'T speak it (they haven't picked one yet)
        elif replies <= 1 and (_ENGLISH_RE.search(text) or len(text.split()) >= 3):
            chosen = "en"                                               # no, or they just carry on in English
    if chosen is None or chosen == conversation.language:
        return None
    Conversation.objects.filter(pk=conversation.pk).update(language=chosen)
    conversation.language = chosen
    post_chat_note(conversation, f"🌐 Lead chose {LABELS[chosen]}." if chosen != "en"
                   else "🌐 Lead is staying in English.")
    return chosen


_PICK_FILLER = {"please", "pls", "por", "favor", "in", "en", "ok", "okay", "yes", "i", "want", "prefer", "the", "one",
                "number", "option", "quiero", "prefiero", "el", "es", "is", "fine", "good"}
_PICK_WORDS = {"1", "2", "español", "espanol", "spanish", "castellano", "sí", "si", "chinese", "mandarin", "cantonese"}


def just_a_pick(text: str) -> bool:
    """The text only picks a language ("1", "Español", "Spanish please", "中文", "我想用中文"): it answers our offer and
    nothing else (not a yes to the call question that came before it)."""
    text = (text or "").strip()
    if re.search(r"[\u4e00-\u9fff]", text):
        return bool(_CHOOSE["zh"].search(text)) and len(re.sub(r"\s|[。！!.,，]", "", text)) <= 8
    words = re.findall(r"[\wñ]+", text.lower())
    return bool(words) and set(words) <= _PICK_WORDS | _PICK_FILLER and bool(set(words) & _PICK_WORDS)


PICKED_TURN = ("They just chose to text in {name}: say (in {name}) that you'll keep texting in {name}, then ask again, "
               "in {name}, what our last question before the language offer asked them (e.g. the time for the call). Don't book, confirm or "
               "promise anything from their pick: it only answers the language question.")


def _translate(client, text: str, code: str, limit: int = 160) -> str:
    target = 'Spanish (polite "usted", never "tú")' if code == "es" else "Simplified Chinese (polite 您, never 你)"
    system = (f"You translate SMS text messages from English to {target}. Reply with ONLY the translation: no quotes, "
              "notes, explanations or other text. Keep names, numbers, prices, dates, times, phone numbers, links and "
              f"emojis exactly as they are. Keep it under {limit} characters: say it more briefly if needed (e.g. leave out "
              "the weekday or the date in brackets), but keep the time and its meaning: a question stays a question, "
              "and never say something is booked or scheduled unless the English says so.")
    for _ in range(2):                                 # (once more if the translation turned a question into a statement)
        out = (client.generate(system, [{"role": "user", "content": text}]).text or "").strip()
        if len(out) >= 2 and out[0] == out[-1] and out[0] in "\"'“”":
            out = out[1:-1].strip()
        if "?" not in text or re.search(r"[?？¿]", out):
            return out
    logger.warning("Translation dropped the question; sending the English: %r", text)
    return ""                                          # (the English goes out: better than a wrong meaning)


def their_language(conversation, message=None) -> str:
    """The language we text this lead in: the one they chose, else the one they write in themselves (Spanish /
    Chinese, from their latest text that shows a language). "" for English."""
    from core.languages import detect_language

    from .models import Message
    if conversation.language in OFFERED:
        return conversation.language
    if conversation.language:                          # they chose English
        return ""
    texts = Message.objects.filter(conversation=conversation, direction=Message.Direction.INBOUND)
    if message is not None and getattr(message, "created_at", None):
        texts = texts.filter(created_at__lte=message.created_at)
    for body in texts.order_by("-created_at").values_list("body", flat=True)[:3]:
        lang = detect_language(body or "")
        if lang in ("es", "zh", "yue", "en"):
            return {"es": "es", "zh": "zh", "yue": "zh"}.get(lang, "")
    return ""


def in_their_language(client, conversation, reply_body: str, message=None) -> str:
    """A reply written in English (a fixed sentence: "A licensed agent can go over that with you! Would 11:15 AM
    work...?") goes out in the lead's language: the one they chose, or the one they write in."""
    from core.languages import detect_language
    code = their_language(conversation, message)
    if code not in OFFERED or not (reply_body or "").strip():
        return reply_body
    if detect_language(reply_body) != "en":
        return reply_body                             # already theirs (or too short to tell: left as Gemma wrote it)
    try:
        config = getattr(conversation.organization, "ai_config", None)
        out = _translate(client, reply_body, code, getattr(config, "max_reply_chars", 0) or 160)
        return out or reply_body
    except Exception as exc:
        logger.warning("Reply not translated for conversation %s: %s", conversation.id, exc)
        return reply_body

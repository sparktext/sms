"""Languages a team member speaks (asked when an Admin or Agent account is created).

Stored as a list of codes on User.languages / OrganizationInvite.languages, e.g. ["en", "es"].
The list favours languages common among California leads; extend it freely (codes must stay stable).
"""
import re

LANGUAGE_CHOICES = [
    ("en", "English"),
    ("es", "Spanish"),
    ("zh", "Chinese (Mandarin)"),
    ("yue", "Chinese (Cantonese)"),
    ("tl", "Tagalog / Filipino"),
    ("vi", "Vietnamese"),
    ("ko", "Korean"),
    ("hy", "Armenian"),
    ("fa", "Persian (Farsi)"),
    ("ar", "Arabic"),
    ("ru", "Russian"),
    ("hi", "Hindi"),
    ("pa", "Punjabi"),
    ("ja", "Japanese"),
    ("pt", "Portuguese"),
    ("fr", "French"),
]

_LABELS = dict(LANGUAGE_CHOICES)


def clean_languages(values) -> list[str]:
    """Keep only known codes, in the canonical order, without duplicates."""
    wanted = {str(v).strip().lower() for v in (values or [])}
    return [code for code, _ in LANGUAGE_CHOICES if code in wanted]


def language_labels(codes) -> list[str]:
    return [_LABELS[c] for c in (codes or []) if c in _LABELS]


# ---------------------------------------------------------------------------
# Detecting the language a lead writes in (used by smart lead routing).
# Plain code, no model call: non-Latin scripts are recognised by their alphabet, Latin-script
# languages by their most common short words. Returns None when the text is too short/unclear.
# ---------------------------------------------------------------------------
_SCRIPTS = [
    # (code, unicode ranges)
    ("ko", [(0xAC00, 0xD7AF), (0x1100, 0x11FF), (0x3130, 0x318F)]),
    ("ja", [(0x3040, 0x30FF)]),                       # hiragana + katakana (Japanese also uses kanji)
    ("zh", [(0x4E00, 0x9FFF), (0x3400, 0x4DBF)]),     # Chinese characters (Mandarin or Cantonese)
    ("hy", [(0x0530, 0x058F)]),
    ("ar", [(0x0600, 0x06FF), (0x0750, 0x077F), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF)]),
    ("ru", [(0x0400, 0x04FF)]),
    ("hi", [(0x0900, 0x097F)]),
    ("pa", [(0x0A00, 0x0A7F)]),
]
# Written Cantonese has its own everyday characters
_CANTONESE_MARKERS = set("嘅咗唔係冇佢啲嚟喺乜嘢咩睇")
# Letters Persian uses and Arabic doesn't
_PERSIAN_MARKERS = set("پچژگیک")
# Vietnamese letters/tone marks no other listed language uses
_VIETNAMESE_MARKERS = set("ơưđăƠƯĐĂ") | {chr(c) for c in range(0x1EA0, 0x1EFA)}

_COMMON_WORDS = {
    "en": "the is are you your i'm im what how can want need have my me yes hello hi thanks thank please "
          "would like interested when today tomorrow this that with for and not don't dont will about just "
          "call quote insurance car home looking get got do does",
    "es": "hola gracias quiero necesito sí si por favor para con el la los las es está esta estoy tengo que qué "
          "cómo como cuánto cuanto usted buenos días dias tardes llamar llámame llamame carro casa también "
          "tambien pero muy bien ahora mañana manana yo puede puedo hablo español espanol seguro",
    "pt": "olá obrigado obrigada quero preciso você voce não nao sim tenho estou é muito bom meu minha uma "
          "isso agora amanhã amanha falo português portugues também",
    "fr": "bonjour merci je suis vous oui non est c'est et pour avec une le les des mon ma voiture maison "
          "assurance parle français francais appeler demain aujourd'hui pas ne ça",
    "tl": "po opo salamat ako ikaw kayo ng mga sa ang hindi oo gusto kailangan magkano kumusta kamusta "
          "paano ba naman lang ito iyan nga din rin tagalog",
    "vi": "toi khong duoc chao xin muon nhieu tieng viet bao",
    "hi": "hai nahi nahin kya mujhe aap haan kaise chahiye karna raha rahi tha thi bhai ji kitna kitne "
          "accha acha theek thik hindi mera meri hum kab",
}
_WORDS = {code: set(words.split()) for code, words in _COMMON_WORDS.items()}
_TOKEN = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")


def _script_of(ch: str):
    cp = ord(ch)
    for code, ranges in _SCRIPTS:
        if any(lo <= cp <= hi for lo, hi in ranges):
            return code
    return None


def detect_language(text: str):
    """Best guess of the language code (from LANGUAGE_CHOICES) `text` is written in, or None."""
    text = (text or "").strip()
    if not text:
        return None

    # 1. Non-Latin alphabets
    counts = {}
    for ch in text:
        code = _script_of(ch)
        if code:
            counts[code] = counts.get(code, 0) + 1
    if counts.get("ja"):
        return "ja"            # kana only appear in Japanese (kanji alone would look Chinese)
    if counts:
        code = max(counts, key=counts.get)
        if code == "zh":
            return "yue" if any(ch in _CANTONESE_MARKERS for ch in text) else "zh"
        if code == "ar":
            return "fa" if any(ch in _PERSIAN_MARKERS for ch in text) else "ar"
        if counts[code] >= 2:
            return code

    # 2. Latin script
    if any(ch in _VIETNAMESE_MARKERS for ch in text):
        return "vi"
    tokens = [t.lower().replace("’", "'") for t in _TOKEN.findall(text)]
    scores = {code: sum(1 for t in tokens if t in words) for code, words in _WORDS.items()}
    lowered = text.lower()
    scores["es"] += sum(lowered.count(c) for c in "ñ¿¡")
    scores["pt"] += sum(lowered.count(c) for c in "ãõ")
    scores["fr"] += sum(lowered.count(c) for c in "èêœù")
    best = max(scores.values())
    if best < 1:
        return None
    winners = [code for code, score in scores.items() if score == best]
    return winners[0] if len(winners) == 1 else None


def language_label(code) -> str:
    return _LABELS.get(code, "")

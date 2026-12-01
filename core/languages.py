"""Languages a team member speaks (asked when an Admin or Agent account is created).

Stored as a list of codes on User.languages / OrganizationInvite.languages, e.g. ["en", "es"].
The list favours languages common among California leads; extend it freely (codes must stay stable).
"""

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

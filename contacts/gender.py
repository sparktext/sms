"""
A lead's gender, for choosing the assistant's name: from the lead data when the file or API gave it ("gender" column,
or person.gender inside API lead data), otherwise a guess from the first name. The guess uses US Social Security
baby-name data (public domain) and only names that are clearly one gender (95%+): "Maria" -> female, "Jose" -> male,
"Jordan" / "Taylor" or a rare name -> no guess (None), so the default name is used rather than a wrong one.
"""
import json
from functools import lru_cache
from pathlib import Path

MALE, FEMALE = "male", "female"
_WORDS = {"m": MALE, "male": MALE, "man": MALE, "f": FEMALE, "female": FEMALE, "woman": FEMALE}


@lru_cache(maxsize=1)
def _names() -> tuple[frozenset, frozenset]:
    data = json.loads((Path(__file__).parent / "data" / "first_name_gender.json").read_text(encoding="utf-8"))
    return frozenset(data["male"]), frozenset(data["female"])


def gender_from_name(first_name) -> str | None:
    """A guess from the first name, only when the name is clearly one gender; otherwise None."""
    first = str(first_name or "").strip().split(" ")[0]
    word = "".join(ch for ch in first.lower() if ch.isalpha())
    if not word:
        return None
    male, female = _names()
    return FEMALE if word in female else MALE if word in male else None


def _from_data(custom_fields) -> str | None:
    if not isinstance(custom_fields, dict):
        return None
    for key, value in custom_fields.items():
        k = str(key).lower()
        if ("gender" in k or k in ("sex", "field_sex")) and str(value).strip().lower() in _WORDS:
            return _WORDS[str(value).strip().lower()]
    for value in custom_fields.values():                 # API lead data kept as JSON text (Everquote "detail")
        if isinstance(value, str) and value.strip()[:1] == "{" and '"gender"' in value and len(value) < 500_000:
            try:
                data = json.loads(value)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            auto = data.get("autoPolicy") if isinstance(data.get("autoPolicy"), dict) else {}
            driver = auto.get("primaryDriver") if isinstance(auto.get("primaryDriver"), dict) else {}
            for person in (data.get("person"), driver.get("person")):
                g = str((person or {}).get("gender") or "").strip().lower() if isinstance(person, dict) else ""
                if g in _WORDS:
                    return _WORDS[g]
    return None


def lead_gender(contact) -> str | None:
    """'male', 'female' or None (not in the lead data, and the first name doesn't tell)."""
    return _from_data(getattr(contact, "custom_fields", None)) or gender_from_name(getattr(contact, "first_name", ""))

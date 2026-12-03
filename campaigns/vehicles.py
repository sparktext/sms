"""
The lead's car(s), for messages: {{ vehicle }} -> "Honda Civic", {{ vehicles }} -> "Honda, Toyota and Ford".

Lead files name the columns differently ("1st Vehicle Make", "Vehicle 2 Make", "Make"...): every column is kept as a
custom field (field_1st_vehicle_make, vehicle_2_make, make...), so the car is found by name, whatever the vendor.
Vendors also SHOUT ("MERCEDES-BENZ"): names are tidied ("Mercedes-Benz"). No car on file -> "your vehicle", so a
sentence like "a quote for your {{ vehicle }}" always reads.
"""
import re

FALLBACK = "your vehicle"

# "field_1st_vehicle_make", "vehicle_2_model", "2nd_vehicle_year", "vehicle1make", "car_make", "make"
_KEY_RE = re.compile(
    r"^(?:field_)?(?:(?P<n1>\d)(?:st|nd|rd|th)?_?)?(?:vehicle|veh|car|auto)?_?(?P<n2>\d)?_?(?P<part>make|model|year)$")
# Brands written in capitals, and model codes, stay as they are
_KEEP_UPPER = {"BMW", "GMC", "MINI", "AMC", "VW", "SRT", "AMG", "GT", "GTI", "SUV", "XL", "LX", "EX", "SE", "LE"}


def _tidy(word: str) -> str:
    if not word:
        return word
    if word.upper() in _KEEP_UPPER:
        return word.upper()                                               # "BMW", "GTI"
    if any(ch.isdigit() for ch in word):
        # short codes stay in capitals ("RAV4", "F-150", "CX-5"); longer names don't ("4RUNNER" -> "4Runner")
        parts = []
        for part in word.split("-"):
            letters = sum(ch.isalpha() for ch in part)
            if letters <= 3:
                parts.append(part.upper())
            else:
                i = next(k for k, ch in enumerate(part) if ch.isalpha())
                parts.append(part[:i] + part[i].upper() + part[i + 1:].lower())
        return "-".join(parts)
    return "-".join(part[:1].upper() + part[1:].lower() for part in word.split("-"))


def tidy_name(text) -> str:
    """ "MERCEDES-BENZ" -> "Mercedes-Benz", "toyota camry" -> "Toyota Camry", "F-150" / "RAV4" stay."""
    text = " ".join(str(text or "").split())
    if not text:
        return ""
    if not (text.isupper() or text.islower()):
        return text                                   # already written properly ("McLaren", "CR-V")
    return " ".join(_tidy(w) for w in text.split(" "))


def vehicles_of(custom_fields) -> list[dict]:
    """The lead's cars, in order: [{"make": "Honda", "model": "Civic", "year": "2019"}, ...]."""
    cars: dict[int, dict] = {}
    if not isinstance(custom_fields, dict):
        return []
    for key, value in custom_fields.items():
        m = _KEY_RE.match(re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_"))
        text = " ".join(str(value or "").split())
        if not m or not text or text.lower() in ("none", "null", "n/a", "na", "-", "0"):
            continue
        n = int(m.group("n1") or m.group("n2") or 1)
        cars.setdefault(n, {})[m.group("part")] = text
    found = [cars[n] for n in sorted(cars) if cars[n].get("make") or cars[n].get("model")]
    if not found:
        # Leads from an API (e.g. Everquote) keep the whole record as nested data, often a JSON text column:
        # {"autoPolicy": {"primaryCar": {"make": "GMC", ...}, "additionalCars": [...]}}
        for value in custom_fields.values():
            _nested_cars(value, found, depth=0)
    out, seen = [], set()
    for car in found:
        item = {"make": tidy_name(car.get("make")), "model": tidy_name(car.get("model")),
                "year": str(car.get("year") or "").split(".")[0]}
        key = (item["make"].lower(), item["model"].lower(), item["year"])
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _nested_cars(value, found: list, depth: int) -> None:
    """Anything shaped like a car (a make plus a model or year), in the order it appears: main car, then others."""
    if depth > 6 or len(found) >= 10:
        return
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in "{[" and len(text) < 500_000 and '"make"' in text.lower():
            import json
            try:
                value = json.loads(text)
            except ValueError:
                return
        else:
            return
    if isinstance(value, dict):
        lowered = {str(k).lower(): v for k, v in value.items()}
        make, model, year = lowered.get("make"), lowered.get("model"), lowered.get("year")
        if isinstance(make, (str, int)) and (isinstance(model, (str, int)) or isinstance(year, (str, int))) \
                and str(make).strip():
            found.append({"make": str(make), "model": str(model or ""), "year": str(year or "")})
            return
        for child in value.values():
            _nested_cars(child, found, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _nested_cars(child, found, depth + 1)


def _join(names: list[str]) -> str:
    names = [n for i, n in enumerate(names) if n and n not in names[:i]]
    if len(names) <= 1:
        return names[0] if names else ""
    return ", ".join(names[:-1]) + " and " + names[-1]


def vehicle_tags(custom_fields) -> dict:
    """The merge tags: vehicle, vehicles, vehicle_make, vehicle_model, vehicle_year (never empty for vehicle(s))."""
    cars = vehicles_of(custom_fields)
    first = cars[0] if cars else {}
    one = " ".join(p for p in (first.get("make"), first.get("model")) if p)
    return {
        "vehicle": one or FALLBACK,
        "vehicles": _join([c["make"] or c["model"] for c in cars]) or FALLBACK,
        "vehicle_make": first.get("make", ""),
        "vehicle_model": first.get("model", ""),
        "vehicle_year": first.get("year", ""),
    }


def tidy_spacing(text: str) -> str:
    """After a tag came out empty: no double spaces, no space before punctuation ("FORD  ." -> "Ford.")."""
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+([,.!?;:])", r"\1", text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()

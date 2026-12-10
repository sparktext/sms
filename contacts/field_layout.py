"""
The lead's custom fields, laid out for reading.

Lead vendors (Ricochet360 especially) send a long FLAT list of keys: driver_4_model_of_vehicle,
field_2nd_vehicle_vin, ftc_start_helper, dwelling... Each becomes a workspace custom field, so a lead page
used to show every one of them, mostly empty, as an input box. Here they are:
  - grouped by meaning (Applicant, Drivers, Vehicles, Home, Current insurance... and a collapsed
    "Tracking & system" for vendor/CRM bookkeeping),
  - with drivers and vehicles gathered into one card each whatever the key spelling (1st/first/one/1),
  - with values shown the way a person reads them (1 -> Yes, SomeCollege -> Some college, 20:59:59 -> 8:59 PM).
Nothing here changes what is stored: the edit inputs still carry the raw values.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from .lead_dossier import _iso_to_str, _phone, label_for

# ---------------------------------------------------------------------------
# Drivers and vehicles: "field_1st_driver_s_dob", "driver_4_model_of_vehicle", "vehicle_one_collision"
# ---------------------------------------------------------------------------

_ORDINALS = {
    "1": 1, "1st": 1, "first": 1, "one": 1,
    "2": 2, "2nd": 2, "second": 2, "two": 2,
    "3": 3, "3rd": 3, "third": 3, "three": 3,
    "4": 4, "4th": 4, "fourth": 4, "four": 4,
    "5": 5, "5th": 5, "fifth": 5, "five": 5,
    "6": 6, "6th": 6, "sixth": 6, "six": 6,
}
_ORD = "(" + "|".join(sorted(_ORDINALS, key=len, reverse=True)) + ")"
_ENTITY = r"(driver|vehicle|car|auto)"
# "1st_driver_s_dob", "2nd_drivers_license", "3rd_vehicle_make"
_ORD_FIRST = re.compile(rf"^{_ORD}_{_ENTITY}s?(?:_s)?_(.+)$")
# "driver_4_model_of_vehicle", "vehicle_one_collision", "driver4_dob"
_ENTITY_FIRST = re.compile(rf"^{_ENTITY}_?{_ORD}_(.+)$")
# Ricochet keys lose their leading digits on import: "1st_driver_first_name" is stored as "st_driver_first_name",
# "2nd_vehicle_make" as "nd_vehicle_make" (3rd -> rd_, 4th and up -> th_)
_CLIPPED = {"st": 1, "nd": 2, "rd": 3, "th": 4}
_CLIPPED_FIRST = re.compile(rf"^(st|nd|rd|th)_{_ENTITY}s?(?:_s)?_(.+)$")
# "primary_driver_credit_rating", "primary_driver_sr_22": the applicant, Driver 1
_PRIMARY_DRIVER = re.compile(r"^primary_driver_(.+)$")

_REST_LABELS = {"dob": "Date of birth", "s_dob": "Date of birth", "birthdate": "Date of birth", "sr_22": "SR-22", "vin": "VIN", "license": "License",
                "s_last_name": "Last name", "s_first_name": "First name"}


def entity_of(key: str) -> tuple[str, int, str] | None:
    """("driver" | "vehicle", number, rest of the key) for a numbered driver/vehicle key, else None."""
    k = re.sub(r"^field_", "", str(key).lower())
    m = _ORD_FIRST.match(k)
    clipped = _CLIPPED_FIRST.match(k)
    primary = _PRIMARY_DRIVER.match(k)
    if m:
        number, kind, rest = _ORDINALS[m.group(1)], m.group(2), m.group(3)
    elif clipped:
        number, kind, rest = _CLIPPED[clipped.group(1)], clipped.group(2), clipped.group(3)
    elif primary:
        number, kind, rest = 1, "driver", primary.group(1)
    else:
        m = _ENTITY_FIRST.match(k)
        if not m:
            return None
        kind, number, rest = m.group(1), _ORDINALS[m.group(2)], m.group(3)
    kind = "driver" if kind == "driver" else "vehicle"
    # Ricochet files vehicle facts under the driver: driver_4_model_of_vehicle -> vehicle 4's model
    if kind == "driver" and (rest.endswith("_of_vehicle") or rest.startswith("vehicle_")):
        kind, rest = "vehicle", re.sub(r"(_of_vehicle$|^vehicle_)", "", rest)
    return kind, number, rest


def _rest_label(rest: str) -> str:
    return _REST_LABELS.get(rest) or label_for(rest).replace(" S ", " ").strip()


# ---------------------------------------------------------------------------
# Topics for everything else (first match wins, so the order matters)
# ---------------------------------------------------------------------------

TRACKING = "tracking"
SECTIONS: list[dict[str, Any]] = [
    {"id": "applicant", "title": "Applicant", "icon": "👤"},
    {"id": "address", "title": "Address & residence", "icon": "📍"},
    {"id": "drivers", "title": "Drivers", "icon": "🧑"},
    {"id": "vehicles", "title": "Vehicles", "icon": "🚗"},
    {"id": "insurance", "title": "Current insurance", "icon": "🛡️"},
    {"id": "home", "title": "Home", "icon": "🏠"},
    {"id": "life", "title": "Life & health", "icon": "❤️"},
    {"id": "quote", "title": "Quote", "icon": "💲"},
    {"id": "referral", "title": "Referral", "icon": "🤝"},
    {"id": "activity", "title": "Lead activity", "icon": "📞"},
    {"id": "other", "title": "Other details", "icon": "📋"},
    {"id": TRACKING, "title": "Tracking & system", "icon": "⚙️", "collapsed": True},
]

_TOPIC_RULES: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    # (section id, exact keys, key prefixes / fragments matched at the start)
    (TRACKING, ("lead_id", "lead_type_id", "ricochet_lead_id", "ref_id", "lead_source", "main_state", "imported", "merged",
                "posted", "pulled", "in_es", "is_test", "is_inbound", "is_outbound", "order_number", "bid_price",
                "dd_checked", "external_crm_lead_id", "wufooemail", "email_consent", "email_subscribe", "is_dnc",
                "is_dnt", "lead_main_state", "leadreturn", "assignment", "universal_leadid", "ip_address",
                "user_agent", "landing_page", "sub_id", "affiliate_id", "detail", "lead_data", "payload"),
     ("ftc_", "form", "enhanced_targeting", "eqlead", "vendor_", "utm_", "tcpa", "trusted_form", "trustedform",
      "jornaya", "leadid", "click_id", "gclid", "fbclid", "source_id", "campaign_id", "ping_", "post_",
      "company_campaign", "campaign_stop", "completed_drip", "in_big_data", "perfect_vm", "undelivered_",
      "unreachable_")),
    ("referral", (), ("referral", "referrer", "referred")),
    ("activity", ("notes", "status", "total_calls", "product", "lead_type", "age_in_days"),
     ("lead_status", "lead_owner", "lead_tags", "lead_notes", "lead_created", "first_call", "last_call",
      "last_status", "return_reason", "call_", "disposition", "next_follow")),
    ("quote", ("total_quoted", "savings"), ("our_price", "quote", "quoted_")),
    ("life", ("height", "weight", "family_death"),
     ("life_", "requested_life", "medication", "tobacco", "smoker", "health", "beneficiary")),
    ("home", ("foundation", "stories", "bathrooms", "bedrooms", "square_feet", "year_built", "fire_places",
              "fireplaces", "purchase_price", "pool"),
     ("dwelling", "garage", "exterior_wall", "roof", "property", "hazard", "mortgagee", "home_", "construction",
      "heating", "alarm", "sprinkler", "swimming", "mortgage", "purchase_year", "loan_to_value", "additional_cash",
      "minimum_payment")),
    ("insurance", ("cost", "deductible", "uninsured", "insured_since", "have_insurance", "denied_coverage",
                   "tort_option", "bodily"),
     ("current", "insurer", "carrier", "policy", "coverage", "continuous", "prior_", "bodily", "liability",
      "level_of_coverage", "requested_coverage", "years_at_current_insurer", "years_with")),
    ("address", ("city", "state", "county", "country"),
     ("address", "zip", "postal", "residence", "years_at_res", "months_at_res", "own_rent", "street")),
    ("applicant", ("gender", "dob", "birthdate", "age", "education", "occupation", "student", "credit",
                   "bankruptcy", "company_name", "military", "homeowner", "spanish_speaking"),
     ("marital", "birth", "age_", "license", "suspended", "relation", "phone", "email", "employ", "language",
      "first_name", "last_name")),
]


def topic_of(key: str) -> str:
    k = str(key).lower()
    for section_id, exact, prefixes in _TOPIC_RULES:
        if k in exact or k.startswith(prefixes):
            return section_id
    return "other"


# ---------------------------------------------------------------------------
# Values, the way a person reads them
# ---------------------------------------------------------------------------

_BOOL_KEY = re.compile(
    r"^(is_|has_|have_|currently_|email_|sms_|enhanced_targeting|uninsured|student|spanish|bankruptcy|denied|"
    r"family_death|license_suspended|suspended|homeowner|military|quoted$)|(_consent|_subscribe|_intent|_opt_in|_flag)$")
_MONEY_KEY = re.compile(r"(price|cost|value|amount|savings|premium|income|deductible|cash|payment)")
# A "0" here means the vendor had nothing (mortgage fields on an auto lead)
_ZERO_IS_NONE = re.compile(r"(year|make|model|vin|name|dob|_interest|mileage)(_of_vehicle)?$")
_TRUE, _FALSE = {"true", "yes", "y"}, {"false", "no", "n"}
_BIRTH_KEY = re.compile(r"(dob|birth_?date|date_of_birth)$")


def _birth_text(text: str, today: date | None = None) -> str:
    """"12/22/1974", "1974-12-22" or "1974/12/22" -> "Dec 22, 1974 · age 51" ("" when it isn't a date)."""
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    parts = (m.group(3), m.group(1), m.group(2)) if m else None
    m = re.fullmatch(r"(\d{4})[-/](\d{2})[-/](\d{2})", text)
    if m:
        parts = m.groups()
    if not parts:
        return ""
    try:
        born = date(int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return ""
    today = today or date.today()
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    shown = f"{born:%b} {born.day}, {born.year}"
    return f"{shown} · age {age}" if 0 <= age < 120 else shown


def display_value(key: str, value: Any) -> str:
    """Friendly text for a stored value ("" means: nothing to show)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    text = str(value).strip()
    if not text or text.lower() in ("null", "none", "n/a", "-"):
        return ""
    k = str(key).lower()
    low = text.lower()
    if low in _TRUE:
        return "Yes"
    if low in _FALSE:
        return "No"
    if text in ("1", "0") and _BOOL_KEY.search(k):
        return "Yes" if text == "1" else "No"
    if text == "0" and (k.endswith(("_id", "uuid")) or k == "id"):
        return ""                                            # a "0" id means "none"
    if text == "0" and _ZERO_IS_NONE.search(k):
        return ""                                            # an unused vehicle/driver slot ("Vehicle 3: year 0")
    if "phone" in k:
        return _phone(text)
    if _BIRTH_KEY.search(k):
        born = _birth_text(text)
        if born:
            return born
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", text)
    if m and int(m.group(1)) < 24:
        hour, minute = int(m.group(1)), m.group(2)
        return f"{(hour % 12) or 12}:{minute} {'AM' if hour < 12 else 'PM'}"
    m = re.fullmatch(r"(\d{4})[-/](\d{2})[-/](\d{2})", text)
    if m:
        try:
            d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return f"{d:%b} {d.day}, {d.year}"
        except ValueError:
            return text
    iso = _iso_to_str(text)
    if iso:
        return iso
    if "mileage" in k and re.fullmatch(r"\d{4,}", text):
        return f"{int(text):,}"
    if _MONEY_KEY.search(k) and re.fullmatch(r"\$?\d[\d,]*(\.\d+)?", text):
        number = float(text.replace("$", "").replace(",", ""))
        if number == 0:
            return ""                                        # "$0 property value" means the vendor didn't have it
        return f"${number:,.0f}" if number == int(number) else f"${number:,.2f}"
    # "SomeCollege" -> "Some college", "single_family" -> "Single family"
    if re.fullmatch(r"[A-Z][a-z]+(?:[A-Z][a-z]+)+", text):
        words = re.findall(r"[A-Z][a-z]+", text)
        return " ".join([words[0]] + [w.lower() for w in words[1:]])
    if re.fullmatch(r"[a-z]+(?:_[a-z]+)+", text):
        return text.replace("_", " ").capitalize()
    return text


# ---------------------------------------------------------------------------
# The layout
# ---------------------------------------------------------------------------

def _entity_title(kind: str, number: int, fields: list[dict]) -> str:
    """"Vehicle 1 · 2019 Honda Civic", "Driver 2 · Maria Lopez"."""
    by_rest = {f["rest"]: f["display"] for f in fields if f["display"]}
    base = f"{kind.title()} {number}"
    if kind == "vehicle":
        name = " ".join(by_rest[p] for p in ("year", "make", "model") if by_rest.get(p))
    else:
        first = next((v for r, v in by_rest.items() if r.endswith("first_name")), "")
        last = next((v for r, v in by_rest.items() if r.endswith("last_name")), "")
        name = f"{first} {last}".strip()
    return f"{base} · {name}" if name else base


def identity_items(contact) -> list[dict[str, Any]]:
    """Who the lead is (name, phone, email, source), shown first under Applicant. Read-only here: they're
    edited in the lead's own boxes above, so there is never a second copy to get out of step."""
    name = f"{contact.first_name} {contact.last_name}".strip()
    rows = [("name", "Name", name), ("phone", "Phone", _phone(contact.phone or "")),
            ("email", "Email", contact.email), ("source", "Source", contact.source)]
    return [{"key": key, "label": label, "value": value, "display": value or "", "empty": not value,
             "readonly": True, "goto": True} for key, label, value in rows]


# Driver 1 is the applicant on these forms, but the vendor files most of that person's details under the
# applicant. The Driver 1 card shows them too, read-only (edited under Applicant, so there's one copy).
# (rest, label, applicant keys): rest is what the card sorts on and what Driver 1's own data is checked
# against, so a detail the vendor did send for Driver 1 isn't shown twice.
_APPLICANT_AS_DRIVER = (
    ("dob", "Date of birth", ("dob", "birthdate", "birth_date", "date_of_birth")),
    ("gender", "Gender", ("gender",)),
    ("marital_status", "Marital status", ("marital_status",)),
    ("license_status", "License status", ("license_status",)),
    ("age_licensed", "Age licensed", ("age_licensed",)),
    ("education", "Education", ("education",)),
    ("occupation", "Occupation", ("occupation",)),
)
# How a driver card's rows are ordered (matched on the end of each row's "rest")
_DRIVER_ORDER = ("first_name", "last_name", "name", "dob", "birthdate", "gender", "marital_status",
                 "relation", "license_status", "age_licensed", "suspen", "sr_22", "credit", "education",
                 "occupation")
_VEHICLE_ORDER = ("year", "make", "model", "vin", "ownership", "primary_use", "estimated")
# "Relation to applicant" always arrives with a second driver: it says who that driver is to the applicant
_RELATION_KEYS = ("relation_to_applicant", "relationship_to_applicant", "relation")
# Ricochet sends the 3rd vehicle's VIN under "primary_phone_result" (seen on every lead that has it)
_MISFILED_VIN_KEYS = ("primary_phone_result",)
_VIN_LIKE = re.compile(r"[A-HJ-NPR-Z0-9*]{17}")


def _applicant_as_driver(contact, applicant_items: list[dict], own: list[dict]) -> list[dict]:
    by_key = {i["key"].lower(): i for i in applicant_items if not i.get("readonly") and not i["empty"]}
    own_filled = [i["rest"] for i in own if not i["empty"]]
    has_own = lambda *ends: any(r.endswith(ends) for r in own_filled)  # noqa: E731
    rows = []
    if not has_own("name"):
        rows.append(("name", "Name", f"{contact.first_name} {contact.last_name}".strip()))
    for rest, label, keys in _APPLICANT_AS_DRIVER:
        if rest == "dob" and has_own("dob", "birthdate", "birth_date"):
            continue
        if not has_own(rest):
            rows.append((rest, label, next((by_key[k]["display"] for k in keys if k in by_key), "")))
    return [{"key": f"applicant_{rest}", "label": label, "value": value, "display": value, "empty": not value,
             "readonly": True, "goto": False, "rest": rest} for rest, label, value in rows]


def build_field_layout(fields, contact=None) -> dict[str, Any]:
    """
    fields: objects with .key, .display_label, .current_value (as the lead page builds them).
    contact: when given, its name/phone/email/source lead the Applicant section, and Driver 1 (the applicant
    on these lead forms) is titled with its name when the lead data names no driver.
    -> {"sections": [{"id", "title", "icon", "collapsed", "cards": [{"title", "fields": [field]}],
                      "filled", "total"}], "filled", "empty"}
    with field = {"key", "label", "value" (raw, for the input), "display", "empty"}.
    """
    plain: dict[str, list[dict]] = {}
    entities: dict[tuple[str, int], list[dict]] = {}
    for f in fields:
        raw = "" if f.current_value is None else f.current_value
        item = {"key": f.key, "label": f.display_label, "value": raw, "display": display_value(f.key, raw)}
        item["empty"] = item["display"] == ""
        ent = entity_of(f.key)
        if ent:
            kind, number, rest = ent
            item["label"], item["rest"] = _rest_label(rest), rest
            entities.setdefault((kind, number), []).append(item)
        elif f.key.lower() == "age_in_days" or (f.key.lower() == "age" and not str(raw).strip().isdigit()):
            # Ricochet's "age" is how old the lead is ("2 weeks ago"), not the person
            item["label"] = "Lead age" if f.key.lower() == "age" else "Lead age (days)"
            plain.setdefault("activity", []).append(item)
        else:
            plain.setdefault(topic_of(f.key), []).append(item)
    if contact is not None:
        plain["applicant"] = identity_items(contact) + plain.get("applicant", [])

    v3 = entities.get(("vehicle", 3))
    if v3 and not any(i["rest"].endswith("vin") and not i["empty"] for i in v3):
        for items in plain.values():
            vin = next((i for i in items if i["key"].lower() in _MISFILED_VIN_KEYS
                        and _VIN_LIKE.fullmatch(str(i["value"]).strip().upper())), None)
            if vin:
                items.remove(vin)
                v3.append(dict(vin, label="VIN", rest="vin"))
                break

    if ("driver", 2) in entities:
        applicant = plain.get("applicant", [])
        relation = next((i for i in applicant if i["key"].lower() in _RELATION_KEYS), None)
        if relation:
            applicant.remove(relation)
            entities[("driver", 2)].append(dict(relation, label="Relation to applicant", rest="relation"))

    sections = []
    for spec in SECTIONS:
        cards = []
        if spec["id"] in ("drivers", "vehicles"):
            kind = spec["id"][:-1]
            # Driver 1 is the applicant on these forms: its card carries the applicant's own details
            # (date of birth, gender, licence...) next to whatever the vendor sent for Driver 1 itself.
            # Only on an auto lead (the vendor filled in a driver or a vehicle): a home lead gets the account's
            # driver and vehicle fields too, all empty, and has no Driver 1.
            auto_lead = any(not i["empty"] for items in entities.values() for i in items)
            if kind == "driver" and contact is not None and auto_lead:
                own = entities.setdefault(("driver", 1), [])
                entities[("driver", 1)] = _applicant_as_driver(contact, plain.get("applicant", []), own) + own
            order = _DRIVER_ORDER if kind == "driver" else _VEHICLE_ORDER
            for (k, number), items in sorted(entities.items(), key=lambda e: e[0][1]):
                if k != kind:
                    continue
                items.sort(key=lambda i: next((n for n, p in enumerate(order) if p in i["rest"]), 99))
                title = _entity_title(kind, number, items)
                lead_name = f"{contact.first_name} {contact.last_name}".strip() if contact is not None else ""
                if kind == "driver" and number == 1 and " · " not in title and lead_name and auto_lead:
                    title = f"{title} · {lead_name}"
                cards.append({"title": title, "fields": items, "filled": sum(1 for i in items if not i["empty"])})
        elif plain.get(spec["id"]):
            items = plain[spec["id"]]
            cards.append({"title": "", "fields": items, "filled": sum(1 for i in items if not i["empty"])})
        if not cards:
            continue
        all_items = [i for c in cards for i in c["fields"]]
        sections.append({**spec, "collapsed": spec.get("collapsed", False), "cards": cards,
                         "total": len(all_items), "filled": sum(1 for i in all_items if not i["empty"])})
    filled = sum(s["filled"] for s in sections)
    return {"sections": sections, "filled": filled, "empty": sum(s["total"] for s in sections) - filled}

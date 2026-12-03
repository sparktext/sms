"""Ricochet360 API v4 client (https://<company>.ricochet.me/api/v4, header X-Auth-Token).

What the API does (checked against a live account):
  GET /statuses        -> {"data": {"statuses": [{"id": 8, "name": "0.0 NEW"}, ...]}}   (also a good key check)
  GET /leads?page&limit-> {"data": {"leads": {"total_pages": n, "0": {...}, "1": {...}}}}, NEWEST FIRST.
                          Filters by status/date are ignored by the API: we filter ourselves.
  GET /leads/{id}      -> {"data": {"lead": {...}}}: the full lead, incl. "LeadType" (Auto, Home...) = category.
"""
import logging
import re
import time
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

from .errors import LeadSourceAuthError, LeadSourceError

logger = logging.getLogger(__name__)

TIMEOUT = (5, 20)                 # connect, read seconds
RETRIES = 2
PAGE_SIZE = 200                   # a 200-lead page takes about as long as a 50-lead one (measured)
POOL_SIZE = 16                    # keep-alive connections, enough for the parallel detail fetches
_HOST_RE = re.compile(r"^[a-z0-9-]+\.ricochet\.me$")


def normalize_base_url(raw: str) -> str:
    """"rizwan.ricochet.me", "https://rizwan.ricochet.me/api/v4/leads" -> "https://rizwan.ricochet.me".
    Only https://<company>.ricochet.me is accepted: the server must never be pointed at any other address."""
    text = (raw or "").strip()
    if not text:
        raise LeadSourceError("Enter your Ricochet address, e.g. https://yourcompany.ricochet.me", retryable=False)
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not _HOST_RE.match(host) or parsed.port not in (None, 443):
        raise LeadSourceError("That doesn't look like a Ricochet address. It should be like "
                              "https://yourcompany.ricochet.me", retryable=False)
    return f"https://{host}"


def parse_ricochet_time(value, tz_name: str):
    """"12/02/2026 11:04:23 PM" (list) or "2026-12-02 23:04:23" (detail), in the account's local time."""
    text = str(value or "").strip()
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=ZoneInfo(tz_name))
        except ValueError:
            continue
    return None


def _truthy(value) -> bool:
    return value is True or str(value).strip().lower() in ("1", "yes", "true", "y")


class RicochetClient:
    def __init__(self, base_url: str, api_key: str, session: requests.Session | None = None):
        self.base = normalize_base_url(base_url) + "/api/v4"
        self.api_key = (api_key or "").strip()
        if session is None:
            session = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=POOL_SIZE)
            session.mount("https://", adapter)
        self.session = session

    # -- transport ---------------------------------------------------------------------------------------------
    def _get(self, path: str, **params) -> dict:
        url = f"{self.base}{path}"
        headers = {"X-Auth-Token": self.api_key, "Accept": "application/json",
                   "User-Agent": "SparkText-LeadSync/1.0"}
        last = None
        for attempt in range(RETRIES + 1):
            try:
                resp = self.session.get(url, headers=headers, params=params, timeout=TIMEOUT)
            except requests.RequestException as exc:
                last = LeadSourceError(f"Couldn't reach Ricochet ({type(exc).__name__}).")
                logger.warning("Ricochet GET %s failed (attempt %d): %s", path, attempt + 1, type(exc).__name__)
            else:
                if resp.status_code in (401, 403):
                    logger.warning("Ricochet rejected the API key (HTTP %s) for %s", resp.status_code, self.base)
                    raise LeadSourceAuthError()
                if resp.status_code == 429 or resp.status_code >= 500:
                    last = LeadSourceError(f"Ricochet is busy or having trouble (HTTP {resp.status_code}).")
                    logger.warning("Ricochet GET %s -> HTTP %s (attempt %d)", path, resp.status_code, attempt + 1)
                    if attempt < RETRIES:
                        wait = resp.headers.get("Retry-After", "")
                        time.sleep(min(float(wait), 10.0) if wait.replace(".", "", 1).isdigit() else 1.0 + attempt)
                    continue
                if resp.status_code == 404:
                    raise LeadSourceError("Ricochet couldn't find that (HTTP 404).", retryable=False)
                if resp.status_code >= 400:
                    raise LeadSourceError(f"Ricochet refused the request (HTTP {resp.status_code}).", retryable=False)
                try:
                    data = resp.json()
                except ValueError:
                    raise LeadSourceError("Ricochet sent back something that isn't JSON.") from None
                if isinstance(data, dict) and data.get("status") is False:
                    msg = str(data.get("message") or "")[:120]
                    if re.search(r"token|auth|unauthori[sz]ed|api key", msg, re.I):
                        raise LeadSourceAuthError()
                    raise LeadSourceError(f"Ricochet said: {msg or 'request failed'}")
                return data if isinstance(data, dict) else {}
            if attempt < RETRIES:
                time.sleep(1.0 + attempt)
        raise last or LeadSourceError("Ricochet request failed.")

    # -- API ---------------------------------------------------------------------------------------------------
    def new_status_ids(self) -> list[int]:
        """Check the key and find the "new lead" statuses (names containing NEW). Raises on a bad key."""
        statuses = ((self._get("/statuses").get("data") or {}).get("statuses")) or []
        ids = [int(s["id"]) for s in statuses
               if isinstance(s, dict) and str(s.get("id", "")).isdigit() and re.search(r"\bnew\b", str(s.get("name", "")), re.I)]
        return ids or [8]

    def list_page(self, page: int) -> tuple[list[dict], int]:
        """One page of leads, newest first, and the number of pages."""
        block = ((self._get("/leads", page=page, limit=PAGE_SIZE).get("data") or {}).get("leads")) or {}
        if not isinstance(block, dict):
            return [], 0
        rows = [block[k] for k in sorted((k for k in block if str(k).isdigit()), key=int) if isinstance(block[k], dict)]
        return rows, int(block.get("total_pages") or 0)

    def lead_detail(self, lead_id: int) -> dict:
        lead = ((self._get(f"/leads/{int(lead_id)}").get("data") or {}).get("lead"))
        if not isinstance(lead, dict):
            raise LeadSourceError(f"Ricochet returned no details for lead {lead_id}.", retryable=False)
        return lead


# ----------------------------------------------------------------------------------------------------------------
# Turning a Ricochet lead into what SparkText stores
# ----------------------------------------------------------------------------------------------------------------

# Ricochet bookkeeping / empty-template columns that are useless as contact fields
_SKIP_FIELDS = {
    "id", "office_id", "company_id", "areacode_id", "areacode_state_id", "main_state_id", "state_id",
    "property_state_id", "current_lead_owner_id", "current_status_id", "status_id", "owner_id", "vendor_id",
    "is_being_called", "application_taken", "sale_made", "has_restricted_tags", "call_count", "last_statused_at",
    "last_called_at", "timewithoutcall", "call_attempts", "updated_at", "imgUrl", "facebook", "gPlus", "linkedin",
    "twitter", "skype_id", "notified", "follow", "ssn", "luser_id", "leadKey", "leadId", "prospectId", "modified_by",
    "count_callrecordings", "actions", "actions_totals", "lead_social_data", "phones", "custom_fields", "lead_data",
    "stars", "revenue", "rating", "fax",
    # handled separately
    "phone", "phone1", "phone2", "phone3", "officePhone", "firstName", "lastName", "name", "email", "LeadType",
    "lead_type", "created_at", "lead_source", "vendor", "do_not_text", "do_not_call", "dnc_list_member", "stoppost",
    "status",
}


def lead_category(detail: dict) -> str:
    """The lead's line of business ("Auto", "Home"...), as Ricochet's LeadType says; "Other" when it doesn't."""
    raw = str(detail.get("LeadType") or detail.get("lead_type") or "").strip()
    if not raw:
        return "Other"
    raw = raw[:80]
    return raw if raw.isupper() and len(raw) <= 3 else raw.title()      # "CRM" stays, "auto"/"HOME" -> Auto/Home


def do_not_text_reason(detail: dict, row: dict | None = None) -> str:
    """Why this lead must not be texted per Ricochet ("" = fine)."""
    for data in (detail, row or {}):
        if _truthy(data.get("do_not_text")):
            return "Marked Do Not Text in Ricochet"
        if _truthy(data.get("dnc_list_member")):
            return "On the Do Not Call list in Ricochet"
    return ""


def first_phone(detail: dict, row: dict | None = None) -> str:
    for data in (detail, row or {}):
        for key in ("phone", "phone1", "phone2", "phone3"):
            if str(data.get(key) or "").strip():
                return str(data[key]).strip()
        for item in data.get("phones") or []:
            if isinstance(item, dict) and str(item.get("value") or "").strip():
                return str(item["value"]).strip()
    return ""


def field_key(raw) -> str:
    """A Ricochet column name as a SparkText custom field key: lowercase snake_case starting with a letter
    ("VehicleMake" -> "vehicle_make", "RefID" -> "ref_id"); "" when it can't be one (reserved / no letters)."""
    from contacts.models import KEY_REGEX, RESERVED_FIELD_NAMES
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(raw or "").strip())        # camelCase -> camel_Case
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", text)                        # HTMLCode -> HTML_Code
    text = re.sub(r"[^a-z0-9_]", "_", text.lower())
    text = re.sub(r"_+", "_", re.sub(r"^[^a-z]+", "", text)).strip("_")[:60]
    if not text or text in RESERVED_FIELD_NAMES or not KEY_REGEX.match(text):
        return ""
    return text


CORE_FIELDS = ("lead_type", "lead_source", "ricochet_lead_id", "lead_created_at")


def to_ingest_dict(detail: dict, row: dict | None, *, lead_id: int, vendor: str, category: str) -> dict:
    """The dict contacts.services.ingest_lead_data understands."""
    row = row or {}
    fields = {}
    for key, value in detail.items():
        if key in _SKIP_FIELDS or value in (None, "", [], {}) or isinstance(value, (dict, list)):
            continue
        clean = field_key(key)
        if clean and clean not in fields:
            fields[clean] = str(value)[:500]
    fields.update({
        "lead_type": category,                      # lets lead_kind() / template matching read the category
        "lead_source": vendor,
        "ricochet_lead_id": str(lead_id),
        "lead_created_at": str(detail.get("created_at") or row.get("created_at") or ""),
    })
    return {
        "phone": first_phone(detail, row),
        "first_name": str(detail.get("firstName") or row.get("firstName") or "").strip(),
        "last_name": str(detail.get("lastName") or row.get("lastName") or "").strip(),
        "email": str(detail.get("email") or row.get("email") or "").strip(),
        "source": f"Ricochet · {vendor}" if vendor else "Ricochet",
        "form": f"Ricochet360 lead {lead_id}" + (f" ({vendor})" if vendor else ""),    # consent proof text
        "custom_fields": fields,
    }

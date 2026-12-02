"""
Why a text failed, in plain words. Carriers (through Twilio or Telnyx) report a failure as an error code
(30007, 30006...); people need "Carrier filtered it as spam", not a number.
"""
import re

# code -> (short reason, what it means / what to do)
_REASONS = {
    # Twilio delivery failures (reported by the carrier after sending)
    "30001": ("Sending too fast", "Twilio's queue for this number was full. Send in smaller batches."),
    "30002": ("Twilio account suspended", "Check the Twilio account."),
    "30003": ("Phone unreachable", "The phone is off, out of service or can't get texts right now."),
    "30004": ("Blocked", "The person or their carrier blocks texts from this number."),
    "30005": ("Number doesn't exist", "Unknown or disconnected number."),
    "30006": ("Landline or can't receive texts", "A landline, or a carrier that can't take texts."),
    "30007": ("Carrier filtered it as spam", "The carrier blocked the message content or the sending number."),
    "30008": ("Carrier gave no reason", "Unknown error from the carrier."),
    "30010": ("Price limit", "The message cost more than the account's maximum price."),
    "30017": ("Carrier network busy", "Congestion on the carrier's network. Usually goes through on a retry."),
    "30018": ("Sender not registered with the carrier", "The carrier needs the sending number registered first."),
    "30019": ("Message too long for the carrier", "Shorten the message."),
    "30022": ("Over the 10DLC sending limit", "The number sent more per second than its registration allows."),
    "30023": ("Daily limit reached", "The number hit its daily cap for this carrier (10DLC)."),
    "30024": ("Sender not set up", "The sending number isn't provisioned with the carrier."),
    "30032": ("Toll-free number not verified", "Verify the toll-free number with Twilio."),
    "30034": ("Number not registered for business texting", "Register the sending number for A2P 10DLC."),
    # Twilio refused before sending
    "21211": ("Invalid phone number", "The number isn't a valid phone number."),
    "21408": ("Country not enabled", "Texting to this country isn't enabled on the account."),
    "21610": ("They replied STOP", "They unsubscribed from this number earlier."),
    "21612": ("Can't text this number", "Not reachable from this sending number."),
    "21614": ("Not a mobile number", "The number can't receive texts."),
    "21659": ("Sending number not on the Twilio account", "The 'From' number isn't a Twilio number of this account."),
    # Telnyx
    "40001": ("Not a mobile number", "The number can't receive texts."),
    "40002": ("Carrier filtered it as spam", "The carrier blocked the message."),
    "40008": ("Undeliverable", "The carrier couldn't deliver it."),
    "40300": ("They replied STOP", "They unsubscribed from this number earlier."),
}


def explain_failure(code: str = "", raw: str = "") -> tuple[str, str]:
    """(short reason, detail) for a failed text, from its error code or, failing that, the raw error text."""
    code = str(code or "").strip()
    if not code:
        m = re.search(r"\b(2\d{4}|3\d{4}|4\d{4})\b", raw or "")
        code = m.group(1) if m else ""
    if code in _REASONS:
        return _REASONS[code]
    text = re.sub(r"[\[\]{}'\"]|non_field_errors:?", "", str(raw or "")).strip(" :")
    if code:
        return (f"Carrier error {code}", text[:160])
    if text:
        return (text[:80], "")
    return ("Carrier didn't say why", "")

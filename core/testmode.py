"""
Local test mode: TEST_IGNORE_TIME_LIMITS=1 in .env turns OFF every time limit, so calls and campaigns can be tried at any
hour: team call hours and days, closed days / holidays, the legal 8 AM-9 PM calling window, and campaign texting hours.

TEST_NUMBERS=+15551234567,... does the same for texts from those numbers ONLY (Gemma's replies and the calls it books
or rings for them); every other lead and every campaign keeps the real rules. Safer for testing on your own phone.

Both only work with DEBUG=True and never under the test suite (sparktext/settings.py), so they can't be switched on in
production, where these limits are the law (TCPA) for real leads. Every page shows a banner while the first is on.
"""
import re
from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings

# True while handling a text from one of the TEST_NUMBERS (per thread / task, so other leads are never affected)
_test_lead = ContextVar("sparktext_test_lead", default=False)


def time_limits_off() -> bool:
    return bool(getattr(settings, "TEST_IGNORE_TIME_LIMITS", False)) or _test_lead.get()


def _digits(phone) -> str:
    return re.sub(r"\D", "", str(phone or ""))


def is_test_number(phone) -> bool:
    numbers = {_digits(n) for n in getattr(settings, "TEST_NUMBERS", None) or []} - {""}
    return bool(numbers) and _digits(phone) in numbers


@contextmanager
def for_lead(contact):
    """Handle this lead's text with no time limits if it's one of the TEST_NUMBERS (local only); otherwise as usual."""
    token = _test_lead.set(bool(contact is not None and is_test_number(getattr(contact, "phone", ""))))
    try:
        yield
    finally:
        _test_lead.reset(token)

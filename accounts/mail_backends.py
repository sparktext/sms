"""
accounts/mail_backends.py
-------------------------
FailoverEmailBackend: send through Brevo, and if Brevo fails send the same email through SMTP (Hostinger),
so signup, password reset, invites and reminders keep going out during a Brevo outage.

    EMAIL_BACKEND = "accounts.mail_backends.FailoverEmailBackend"
    EMAIL_FAILOVER_BACKENDS = ["anymail.backends.brevo.EmailBackend",
                               "django.core.mail.backends.smtp.EmailBackend"]

- Each email is tried on its own, so a failure half-way through a batch never re-sends the ones already out.
- A provider that just failed is skipped for EMAIL_FAILOVER_COOLDOWN seconds (default 300), so during an
  outage every email doesn't first wait for Brevo's timeout. Once the cooldown ends Brevo is tried again.
  If every provider is cooling down, all are tried anyway rather than giving up.
- Only if every provider fails is the error raised (and the caller logs it as FAILED in EmailLog).
"""
from __future__ import annotations

import logging
from email.utils import formataddr, parseaddr

from django.conf import settings
from django.core.cache import cache
from django.core.mail import get_connection
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)

SMTP_BACKEND = "django.core.mail.backends.smtp.EmailBackend"


def _down_key(path: str) -> str:
    return f"email-backend-down:{path}"


def _short(path: str) -> str:
    return "SMTP" if path == SMTP_BACKEND else path.split(".")[-2] if path.count(".") >= 2 else path


class FailoverEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently: bool = False, **kwargs) -> None:
        super().__init__(fail_silently=fail_silently)
        self.backend_paths = list(getattr(settings, "EMAIL_FAILOVER_BACKENDS", []))
        self.cooldown = int(getattr(settings, "EMAIL_FAILOVER_COOLDOWN", 300))

    def _order(self) -> list[str]:
        """Healthy providers first (in configured order), then the ones cooling down after a failure."""
        down = [p for p in self.backend_paths if cache.get(_down_key(p))]
        return [p for p in self.backend_paths if p not in down] + down

    @staticmethod
    def _fit_sender_for_smtp(message) -> None:
        """An SMTP server only lets the logged-in mailbox send (Hostinger refuses other From addresses).
        Brevo may be allowed a different sender, so on the SMTP path send from EMAIL_HOST_USER, keeping the
        display name, and point replies at the original address."""
        login = (getattr(settings, "EMAIL_HOST_USER", "") or "").strip()
        name, addr = parseaddr(message.from_email or settings.DEFAULT_FROM_EMAIL)
        if not login or "@" not in login or addr.lower() == login.lower():
            return
        message.from_email = formataddr((name or "SparkText", login))
        if addr and not message.reply_to:
            message.reply_to = [addr]

    def _send_one(self, message) -> bool:
        errors = []
        for path in self._order():
            if path == SMTP_BACKEND:
                self._fit_sender_for_smtp(message)
            try:
                sent = get_connection(path, fail_silently=False).send_messages([message])
            except Exception as exc:
                cache.set(_down_key(path), True, self.cooldown)
                errors.append(f"{_short(path)}: {exc}")
                logger.warning("Email via %s failed (%s); trying the next provider", _short(path), exc)
                continue
            if errors:
                logger.warning("Email to %s sent via fallback %s after: %s",
                               ", ".join(message.to), _short(path), "; ".join(errors))
            cache.delete(_down_key(path))
            return bool(sent)
        raise RuntimeError("All email providers failed: " + "; ".join(errors or ["none configured"]))

    def send_messages(self, email_messages) -> int:
        count = 0
        for message in email_messages or []:
            try:
                if self._send_one(message):
                    count += 1
            except Exception:
                if not self.fail_silently:
                    raise
        return count

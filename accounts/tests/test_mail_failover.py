"""The fail-safe mail backend: Brevo first, SMTP whenever Brevo fails."""
from __future__ import annotations

from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.mail import EmailMessage, get_connection
from django.core.mail.backends.base import BaseEmailBackend
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import EmailLog

FAILOVER = "accounts.mail_backends.FailoverEmailBackend"
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
SMTP = "django.core.mail.backends.smtp.EmailBackend"
DOWN = "accounts.tests.test_mail_failover.DownBackend"
FLAKY = "accounts.tests.test_mail_failover.FailsOnSecondBackend"
CALLS = {"down": 0, "flaky": 0}


class DownBackend(BaseEmailBackend):
    """Brevo during an outage."""

    def send_messages(self, email_messages):
        CALLS["down"] += 1
        raise ConnectionError("brevo unreachable")


class FailsOnSecondBackend(BaseEmailBackend):
    """Sends the first email it is given, fails on every later one."""

    def send_messages(self, email_messages):
        CALLS["flaky"] += 1
        if CALLS["flaky"] > 1:
            raise ConnectionError("brevo went down mid-batch")
        mail.outbox.extend(email_messages)
        return len(email_messages)


def message(to="a@new.test", from_email="SparkText <info@sparktext.si>"):
    return EmailMessage("Hi", "Body", from_email, [to])


class FailoverTests(TestCase):
    def setUp(self):
        cache.clear()
        CALLS.update(down=0, flaky=0)

    def send(self, *messages, fail_silently=False):
        return get_connection(FAILOVER, fail_silently=fail_silently).send_messages(list(messages))

    @override_settings(EMAIL_FAILOVER_BACKENDS=[LOCMEM, DOWN])
    def test_primary_working_is_used_alone(self):
        self.assertEqual(self.send(message()), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(CALLS["down"], 0)

    @override_settings(EMAIL_FAILOVER_BACKENDS=[DOWN, LOCMEM])
    def test_primary_down_falls_back(self):
        self.assertEqual(self.send(message()), 1)
        self.assertEqual([m.to for m in mail.outbox], [["a@new.test"]])

    @override_settings(EMAIL_FAILOVER_BACKENDS=[DOWN, LOCMEM], EMAIL_FAILOVER_COOLDOWN=300)
    def test_failed_primary_is_skipped_during_cooldown(self):
        self.send(message())
        self.send(message("b@new.test"))
        self.assertEqual(CALLS["down"], 1)          # second email went straight to the fallback
        self.assertEqual(len(mail.outbox), 2)
        cache.clear()                               # cooldown over: Brevo is tried again
        self.send(message("c@new.test"))
        self.assertEqual(CALLS["down"], 2)

    @override_settings(EMAIL_FAILOVER_BACKENDS=[DOWN, DOWN])
    def test_all_down_raises_or_returns_zero_when_silent(self):
        with self.assertRaises(RuntimeError):
            self.send(message())
        self.assertEqual(self.send(message(), fail_silently=True), 0)

    @override_settings(EMAIL_FAILOVER_BACKENDS=[FLAKY, LOCMEM], EMAIL_FAILOVER_COOLDOWN=0)
    def test_failure_mid_batch_does_not_resend_earlier_emails(self):
        self.assertEqual(self.send(message("1@new.test"), message("2@new.test")), 2)
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["1@new.test", "2@new.test"])

    @override_settings(EMAIL_FAILOVER_BACKENDS=[DOWN, SMTP], EMAIL_HOST_USER="info@sparktext.si")
    def test_smtp_fallback_sends_from_the_smtp_login(self):
        msg = message(from_email="SparkText <sparktext_auth@sparktext.si>")
        with patch(f"{SMTP}.send_messages", return_value=1) as smtp:
            self.assertEqual(self.send(msg), 1)
        smtp.assert_called_once()
        self.assertEqual(msg.from_email, "SparkText <info@sparktext.si>")
        self.assertEqual(msg.reply_to, ["sparktext_auth@sparktext.si"])

    @override_settings(EMAIL_FAILOVER_BACKENDS=[DOWN, SMTP], EMAIL_HOST_USER="info@sparktext.si")
    def test_smtp_fallback_keeps_a_matching_sender(self):
        msg = message(from_email="SparkText <info@sparktext.si>")
        with patch(f"{SMTP}.send_messages", return_value=1):
            self.send(msg)
        self.assertEqual(msg.from_email, "SparkText <info@sparktext.si>")
        self.assertEqual(msg.reply_to, [])


@override_settings(EMAIL_BACKEND=FAILOVER, EMAIL_FAILOVER_BACKENDS=[DOWN, LOCMEM], AXES_ENABLED=False)
class BrevoOutageJourneyTests(TestCase):
    """With Brevo down, a new person still gets their verification email and can finish signing up."""

    def setUp(self):
        cache.clear()

    def test_signup_verification_email_arrives_via_fallback(self):
        r = self.client.post(reverse("account_signup"),
                             {"email": "outage@new.test", "password1": "Zx!9qwerty77", "password2": "Zx!9qwerty77"})
        self.assertRedirects(r, reverse("accounts:check_email"), fetch_redirect_response=False)
        self.assertEqual([m.to for m in mail.outbox], [["outage@new.test"]])
        self.assertEqual(EmailLog.objects.get(to_address="outage@new.test").state, EmailLog.State.SENT)

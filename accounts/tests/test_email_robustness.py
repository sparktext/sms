"""Sign-up, sign-in and password reset keep working when the mail provider (Brevo / SMTP) is down, and the
"Resend verification email" button really resends."""
from __future__ import annotations

from allauth.account.models import EmailAddress
from django.core import mail
from django.core.cache import cache
from django.core.mail.backends.base import BaseEmailBackend
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import EmailLog, User

STRONG = "Zx!9qwerty77"
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
FAILING = "accounts.tests.test_email_robustness.FailingBackend"


class FailingBackend(BaseEmailBackend):
    """A mail provider that is down."""

    def send_messages(self, email_messages):
        raise ConnectionRefusedError("mail server unreachable")


@override_settings(EMAIL_BACKEND=FAILING, AXES_ENABLED=False)
class MailProviderDownTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_signup_still_reaches_check_email(self):
        r = self.client.post(reverse("account_signup"),
                             {"email": "down@new.test", "password1": STRONG, "password2": STRONG})
        self.assertRedirects(r, reverse("accounts:check_email"), fetch_redirect_response=False)
        self.assertTrue(User.objects.filter(email="down@new.test").exists())
        log = EmailLog.objects.get(to_address="down@new.test")
        self.assertEqual(log.state, EmailLog.State.FAILED)
        self.assertIn("unreachable", log.error)
        self.assertEqual(self.client.get(r["Location"]).status_code, 200)

    def test_signup_with_taken_email_does_not_crash(self):
        User.objects.create_user(email="taken@new.test", password=STRONG)
        r = self.client.post(reverse("account_signup"),
                             {"email": "taken@new.test", "password1": STRONG, "password2": STRONG})
        self.assertLess(r.status_code, 500)

    def test_unverified_login_does_not_crash(self):
        self.client.post(reverse("account_signup"),
                         {"email": "later@new.test", "password1": STRONG, "password2": STRONG})
        self.client.logout()
        cache.clear()
        r = self.client.post(reverse("account_login"), {"login": "later@new.test", "password": STRONG})
        self.assertLess(r.status_code, 500)

    def test_password_reset_still_shows_done_page(self):
        User.objects.create_user(email="forgot@new.test", password=STRONG)
        r = self.client.post(reverse("account_reset_password"), {"email": "forgot@new.test"})
        self.assertRedirects(r, reverse("account_reset_password_done"), fetch_redirect_response=False)

    def test_resend_reports_the_failure(self):
        self.client.post(reverse("account_signup"),
                         {"email": "down2@new.test", "password1": STRONG, "password2": STRONG})
        cache.clear()   # past allauth's 3-minute cooldown
        data = self.client.post(reverse("accounts:resend_verification")).json()
        self.assertEqual(data["status"], "error")

    def test_password_change_notice_failure_does_not_break_the_change(self):
        user = User.objects.create_user(email="pw@new.test", password=STRONG)
        self.client.force_login(user)
        r = self.client.post(reverse("accounts:account_settings"), {
            "action": "change_password", "old_password": STRONG,
            "new_password1": "Ny!8asdfgh66", "new_password2": "Ny!8asdfgh66"})
        self.assertEqual(r.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.check_password("Ny!8asdfgh66"))


@override_settings(EMAIL_BACKEND=LOCMEM, AXES_ENABLED=False)
class ResendVerificationTests(TestCase):
    def setUp(self):
        cache.clear()

    def signup(self, email="resend@new.test"):
        self.client.post(reverse("account_signup"), {"email": email, "password1": STRONG, "password2": STRONG})

    def resend(self):
        return self.client.post(reverse("accounts:resend_verification")).json()

    def test_right_after_signup_asks_to_wait(self):
        self.signup()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.resend()["status"], "wait")
        self.assertEqual(len(mail.outbox), 1)

    def test_after_cooldown_sends_a_new_link(self):
        self.signup()
        cache.clear()
        self.assertEqual(self.resend()["status"], "sent")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[-1].to, ["resend@new.test"])

    def test_already_verified(self):
        self.signup()
        EmailAddress.objects.filter(email="resend@new.test").update(verified=True)
        self.assertEqual(self.resend()["status"], "verified")

    def test_without_a_signup_in_this_browser_sends_nothing(self):
        self.assertEqual(self.resend()["status"], "unknown")
        self.assertEqual(len(mail.outbox), 0)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(reverse("accounts:resend_verification")).status_code, 405)

    def test_check_email_page_points_at_the_resend_endpoint(self):
        self.signup()
        page = self.client.get(reverse("accounts:check_email")).content.decode()
        self.assertIn(reverse("accounts:resend_verification"), page)

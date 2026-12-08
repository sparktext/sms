"""End-to-end journeys through sign-up, verification, login, password reset, invites and deletion,
following the emails the way a person would."""
from __future__ import annotations

import re

from allauth.account.models import EmailAddress
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import Organization, OrganizationInvite, User

STRONG = "Zx!9qwerty77"
NEW_STRONG = "Ny!8asdfgh66"


def link_in(message) -> str:
    """The first link to this site in an email (the path part)."""
    body = message.body + "".join(a[0] for a in getattr(message, "alternatives", []))
    url = re.search(r"https?://testserver(/[^\s\"'<>]+)", body).group(1)
    return url.replace("&amp;", "&")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", AXES_ENABLED=False)
class JourneyTests(TestCase):
    def setUp(self):
        cache.clear()

    def login(self, email, password):
        return self.client.post(reverse("account_login"), {"login": email, "password": password})

    def lands_on_dashboard(self, response):
        final = self.client.get(response["Location"], follow=True)
        return final.request["PATH_INFO"]

    def sign_up_and_verify(self, email):
        r = self.client.post(reverse("account_signup"), {"email": email, "password1": STRONG, "password2": STRONG})
        self.assertRedirects(r, reverse("accounts:check_email"), fetch_redirect_response=False)
        confirm = [m for m in mail.outbox if "Verify" in m.subject or "Confirm" in m.subject][-1]
        r = self.client.post(link_in(confirm))
        self.assertTrue(EmailAddress.objects.get(email=email).verified)
        return r

    def test_new_owner_signs_up_verifies_onboards_and_logs_back_in(self):
        r = self.sign_up_and_verify("owner@new.test")
        self.client.get(r["Location"], follow=True)
        r = self.client.post(reverse("accounts:onboarding"), {"full_name": "Olive Owner", "company": "Olive Co"})
        user = User.objects.get(email="owner@new.test")
        self.assertEqual((user.role, user.organization.name), ("owner", "Olive Co"))
        self.client.logout()
        r = self.login("owner@new.test", STRONG)
        self.assertRedirects(r, f"/app/{user.public_id}/", fetch_redirect_response=False)
        self.assertNotIn("onboarding", self.lands_on_dashboard(r))

    def test_verify_link_opened_in_another_browser_confirms_but_does_not_log_in(self):
        from django.test import Client
        self.client.post(reverse("account_signup"), {"email": "far@new.test", "password1": STRONG,
                                                      "password2": STRONG})
        other = Client()
        other.post(link_in([m for m in mail.outbox if "Verify" in m.subject][-1]))
        self.assertTrue(EmailAddress.objects.get(email="far@new.test").verified)
        self.assertNotIn("_auth_user_id", other.session)

    def test_unverified_user_cannot_log_in_until_confirmed(self):
        self.client.post(reverse("account_signup"), {"email": "slow@new.test", "password1": STRONG,
                                                      "password2": STRONG})
        self.client.logout()
        r = self.login("slow@new.test", STRONG)
        self.assertRedirects(r, reverse("accounts:check_email"), fetch_redirect_response=False)

    def test_wrong_password_and_google_only_messages(self):
        User.objects.create_user(email="pw@new.test", password=STRONG)
        r = self.login("pw@new.test", "not-it-123")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "alert-error")
        User.objects.create_user(email="g@new.test", password=None, signup_method="google")
        self.assertContains(self.login("g@new.test", "anything-12"), "created with Google")

    def test_forgot_password_by_email_then_log_in_with_the_new_one(self):
        user = User.objects.create_user(email="forget@new.test", password=STRONG)
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.post(reverse("account_reset_password"), {"email": "forget@new.test"})
        reset = [m for m in mail.outbox if "reset" in m.subject.lower()][-1]
        page = self.client.get(link_in(reset), follow=True)
        form_url = page.request["PATH_INFO"]
        self.assertEqual(page.status_code, 200)
        r = self.client.post(form_url, {"password1": NEW_STRONG, "password2": NEW_STRONG})
        self.assertEqual(r.status_code, 302)
        self.client.logout()
        self.assertEqual(self.login("forget@new.test", NEW_STRONG).status_code, 302)
        self.client.logout()
        self.assertEqual(self.login("forget@new.test", STRONG).status_code, 200)     # old one no longer works

    def test_existing_user_without_a_workspace_accepts_an_invite_by_signing_in(self):
        org = Organization.objects.create(name="Team", slug="team")
        user = User.objects.create_user(email="solo@new.test", password=STRONG)
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        invite = OrganizationInvite.objects.create(organization=org, email="solo@new.test", role="agent")
        page = self.client.get(f"/join/{invite.token}/")
        self.assertContains(page, "Sign in to accept")
        r = self.client.post(f"{reverse('account_login')}?next=/join/{invite.token}/",
                             {"login": "solo@new.test", "password": STRONG, "next": f"/join/{invite.token}/"})
        self.assertEqual(r["Location"], f"/join/{invite.token}/")
        self.client.post(f"/join/{invite.token}/", {"first_name": "Solo", "languages": ["en"]})
        user.refresh_from_db()
        self.assertEqual((user.organization, user.role), (org, "agent"))

    def test_member_of_another_workspace_is_blocked(self):
        other = Organization.objects.create(name="Other", slug="other")
        org = Organization.objects.create(name="Team", slug="team")
        user = User.objects.create_user(email="busy@new.test", password=STRONG, organization=other, role="agent")
        invite = OrganizationInvite.objects.create(organization=org, email="busy@new.test", role="agent")
        self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        self.assertContains(self.client.get(f"/join/{invite.token}/"), "another SparkText workspace")

    def test_revoked_or_expired_invite_shows_the_expired_page(self):
        org = Organization.objects.create(name="Team", slug="team")
        invite = OrganizationInvite.objects.create(organization=org, email="late@new.test", role="agent",
                                                   status=OrganizationInvite.Status.REVOKED)
        page = self.client.get(f"/join/{invite.token}/")
        self.assertTemplateUsed(page, "core/accept_invite_expired.html")

    def test_removed_google_member_rejoins_by_choosing_a_password(self):
        org = Organization.objects.create(name="Team", slug="team")
        user = User.objects.create_user(email="gg@new.test", password=None, signup_method="google",
                                        is_active=False)
        invite = OrganizationInvite.objects.create(organization=org, email="gg@new.test", role="agent")
        page = self.client.get(f"/join/{invite.token}/")
        self.assertNotContains(page, 'name="current_password"')
        self.assertContains(page, 'name="confirm_password"')
        r = self.client.post(f"/join/{invite.token}/", {"first_name": "G", "languages": ["en"],
                                                         "password": STRONG, "confirm_password": STRONG})
        self.assertRedirects(r, "/inbox/", fetch_redirect_response=False)
        user.refresh_from_db()
        self.assertTrue(user.is_active and user.check_password(STRONG))

    def test_deleted_account_signs_up_again_with_the_same_email_and_gets_a_new_workspace(self):
        self.sign_up_and_verify("again@new.test")
        self.client.post(reverse("accounts:onboarding"), {"full_name": "First Time", "company": "First Co"})
        old = User.objects.get(email="again@new.test")
        self.client.post(reverse("accounts:account_delete"), {"confirm": "CONFIRM"})
        self.assertEqual(self.login("again@new.test", STRONG).status_code, 200)      # the old login is gone
        mail.outbox.clear()
        cache.clear()      # allauth sends 1 verification email per address per 3 minutes
        self.sign_up_and_verify("again@new.test")
        self.client.post(reverse("accounts:onboarding"), {"full_name": "Second Time", "company": "Second Co"})
        new = User.objects.get(email="again@new.test")
        self.assertNotEqual(new.pk, old.pk)
        self.assertEqual(new.organization.name, "Second Co")

    def test_google_user_sets_a_password_and_can_then_use_either(self):
        user = User.objects.create_user(email="both@new.test", password=None, signup_method="google")
        self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        self.client.post(reverse("accounts:account_settings"), {
            "action": "change_password", "new_password1": STRONG, "new_password2": STRONG})
        r = self.client.post(reverse("accounts:check_auth_method"), '{"email": "both@new.test"}',
                             content_type="application/json")
        self.assertEqual(r.json()["status"], "both")

    def test_every_auth_page_renders(self):
        for name in ("account_login", "account_signup", "account_reset_password", "account_reset_password_done",
                     "accounts:check_email", "account_inactive"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        user = User.objects.create_user(email="pages@new.test", password=STRONG)
        self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        for name in ("accounts:account_settings", "accounts:account_delete", "accounts:onboarding"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

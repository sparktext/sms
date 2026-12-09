"""Rejoining a team after removal, Google linking safety, deleted accounts freeing their email,
and Google sign-ups setting a password."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.adapters import SocialAccountAdapter
from core.models import Organization, OrganizationInvite, User

PW = "pw-123456789"
AUTH = {"EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend", "AXES_ENABLED": False}


@override_settings(**AUTH)
class RejoinAfterRemovalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.org = Organization.objects.create(name="Acme", slug="acme")
        self.owner = User.objects.create_user(email="o@x.test", password=PW, organization=self.org, role="owner")
        self.member = User.objects.create_user(email="m@x.test", password=PW, organization=self.org, role="agent",
                                               first_name="Mia")
        self.client.force_login(self.owner, backend="django.contrib.auth.backends.ModelBackend")
        self.client.post(f"/settings/team/members/{self.member.id}/remove/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.client.logout()
        self.invite = OrganizationInvite.objects.create(organization=self.org, email="m@x.test", role="agent")

    def accept(self, **extra):
        data = {"first_name": "Mia", "languages": ["en"], **extra}
        return self.client.post(f"/join/{self.invite.token}/", data)

    def test_removed_member_rejoins_with_their_own_password(self):
        page = self.client.get(f"/join/{self.invite.token}/")
        self.assertNotContains(page, "Sign in to accept")            # signing in is impossible while switched off
        self.assertContains(page, 'name="current_password"')
        self.assertEqual(self.accept(current_password="wrong-password").status_code, 200)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_active)
        self.assertRedirects(self.accept(current_password=PW), "/inbox/", fetch_redirect_response=False)
        self.member.refresh_from_db()
        self.assertEqual((self.member.is_active, self.member.organization), (True, self.org))
        self.assertTrue(self.member.check_password(PW))              # the invite never changed their password

    def test_wrong_passwords_are_limited(self):
        for _ in range(5):
            self.accept(current_password="nope")
        r = self.accept(current_password=PW)
        self.assertContains(r, "Too many wrong passwords")
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_active)

    def test_forgotten_password_is_reset_by_email_then_they_rejoin(self):
        with patch("accounts.email_service.send_rejoin_password_email") as send:
            r = self.accept(action="forgot")
            self.assertContains(r, "We emailed a link to m@x.test")
            self.accept(action="forgot")                                   # a second click within a minute
        send.assert_called_once()
        user, _org, url = send.call_args.args
        self.assertEqual(user, self.member)
        self.assertNotContains(r, url)                                     # the link is never shown on the page
        path = url.split("testserver", 1)[-1]

        self.assertContains(self.client.get(path), "Choose a new password")
        r = self.client.post(path, {"password": "Brand-new-pw-42", "confirm_password": "Brand-new-pw-42"})
        self.assertRedirects(r, f"/join/{self.invite.token}/?password_reset=1", fetch_redirect_response=False)
        self.assertContains(self.client.get(r["Location"]), "Your new password is saved")
        self.assertContains(self.client.get(path), "This link has expired")  # works once
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_active)                            # not rejoined until they accept
        self.assertRedirects(self.accept(current_password="Brand-new-pw-42"), "/inbox/",
                             fetch_redirect_response=False)

    def test_reset_link_needs_a_valid_token(self):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode
        uid = urlsafe_base64_encode(force_bytes(self.member.pk))
        r = self.client.post(f"/join/{self.invite.token}/new-password/{uid}/forged-token/",
                             {"password": "Brand-new-pw-42", "confirm_password": "Brand-new-pw-42"})
        self.assertContains(r, "This link has expired")
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password(PW))

    def test_suspended_account_cannot_rejoin_through_an_invite(self):
        User.objects.filter(pk=self.member.pk).update(status="suspended")
        self.assertContains(self.client.get(f"/join/{self.invite.token}/"), "Sign in to accept")

    def test_removed_member_sees_a_proper_inactive_page(self):
        r = self.client.post(reverse("account_login"), {"login": "m@x.test", "password": PW}, follow=True)
        self.assertContains(r, "This account is switched off")


@override_settings(**AUTH)
class GoogleLinkingTests(TestCase):
    def sociallogin(self, email, verified=True):
        connected = []
        login = SimpleNamespace(is_existing=False,
                                account=SimpleNamespace(extra_data={"email": email, "email_verified": verified}),
                                connect=lambda request, user: connected.append(user))
        return login, connected

    def test_unconfirmed_account_loses_the_password_someone_else_may_have_set(self):
        squatter = User.objects.create_user(email="victim@gmail.test", password="attacker-pw-1")
        EmailAddress.objects.create(user=squatter, email="victim@gmail.test", verified=False, primary=True)
        login, connected = self.sociallogin("victim@gmail.test")
        SocialAccountAdapter().pre_social_login(None, login)
        squatter.refresh_from_db()
        self.assertEqual(connected, [squatter])
        self.assertFalse(squatter.has_usable_password())
        self.assertTrue(EmailAddress.objects.get(user=squatter).verified)

    def test_confirmed_account_keeps_its_password(self):
        user = User.objects.create_user(email="real@gmail.test", password=PW)
        EmailAddress.objects.create(user=user, email="real@gmail.test", verified=True, primary=True)
        login, connected = self.sociallogin("real@gmail.test")
        SocialAccountAdapter().pre_social_login(None, login)
        user.refresh_from_db()
        self.assertEqual(connected, [user])
        self.assertTrue(user.check_password(PW))

    def test_removed_member_using_google_is_matched_to_their_account(self):
        user = User.objects.create_user(email="gone@gmail.test", password=PW, is_active=False)
        login, connected = self.sociallogin("gone@gmail.test")
        SocialAccountAdapter().pre_social_login(None, login)
        self.assertEqual(connected, [user])                 # allauth then shows the "switched off" page

    def test_email_google_did_not_verify_is_never_linked(self):
        User.objects.create_user(email="x@gmail.test", password=PW)
        login, connected = self.sociallogin("x@gmail.test", verified=False)
        SocialAccountAdapter().pre_social_login(None, login)
        self.assertEqual(connected, [])


@override_settings(**AUTH)
class DeletedAccountTests(TestCase):
    def test_deleting_frees_the_email_for_a_new_signup_right_away(self):
        user = User.objects.create_user(email="d@x.test", password=PW)
        EmailAddress.objects.create(user=user, email="d@x.test", verified=True, primary=True)
        self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        self.client.post(reverse("accounts:account_delete"), {"confirm": "CONFIRM"})
        user.refresh_from_db()
        self.assertEqual(user.status, "deleted")
        self.assertTrue(user.email.endswith("@deleted.invalid"))
        self.assertFalse(EmailAddress.objects.filter(email__iexact="d@x.test").exists())

        mail.outbox.clear()
        self.client.post(reverse("account_signup"),
                         {"email": "d@x.test", "password1": "Zx!9qwerty77", "password2": "Zx!9qwerty77"})
        self.assertEqual(User.objects.filter(email="d@x.test").exclude(pk=user.pk).count(), 1)
        self.assertNotIn("[SparkText] Account Already Exists", [m.subject for m in mail.outbox])


@override_settings(**AUTH)
class GoogleUserSetsPasswordTests(TestCase):
    def test_google_user_sets_a_password_without_a_current_one(self):
        user = User.objects.create_user(email="g@x.test", password=None, signup_method="google")
        self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        page = self.client.get(reverse("accounts:account_settings"))
        self.assertNotContains(page, 'name="old_password"')
        self.assertContains(page, "Set password")
        self.client.post(reverse("accounts:account_settings"), {
            "action": "change_password", "new_password1": "Zx!9qwerty77", "new_password2": "Zx!9qwerty77"})
        user.refresh_from_db()
        self.assertTrue(user.check_password("Zx!9qwerty77"))

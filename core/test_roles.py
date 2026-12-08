"""Roles: Owner (everything) > Admins (any number, manage agents, take leads) > Agent (works their leads)."""
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import AccountEvent, Organization, OrganizationInvite, User

AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


class RolesBase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific Test", slug="pacific-test")
        self.owner = User.objects.create_user(email="owner@p.test", password=None, organization=self.org,
                                              role=User.Role.OWNER, first_name="Olive")
        self.admin = User.objects.create_user(email="admin@p.test", password=None, organization=self.org,
                                              role=User.Role.ADMIN, first_name="Adam")
        self.agent = User.objects.create_user(email="agent@p.test", password=None, organization=self.org,
                                              role=User.Role.AGENT, first_name="Ava")

    def as_user(self, user):
        self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        return self.client

    def role_of(self, user):
        user.refresh_from_db()
        return user.role


class ManyAdminsTests(RolesBase):
    def test_a_workspace_can_have_several_admins(self):
        User.objects.create_user(email="admin2@p.test", password=None, organization=self.org, role=User.Role.ADMIN)
        self.assertEqual(User.objects.filter(organization=self.org, role=User.Role.ADMIN).count(), 2)

    def test_owner_makes_an_agent_admin_and_the_existing_admin_stays_admin(self):
        r = self.as_user(self.owner).post(f"/settings/team/members/{self.agent.id}/role/", {"role": "admin"}, **AJAX)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((self.role_of(self.agent), self.role_of(self.admin)), (User.Role.ADMIN, User.Role.ADMIN))

    def test_owner_removes_an_admin_role(self):
        r = self.as_user(self.owner).post(f"/settings/team/members/{self.admin.id}/role/", {"role": "agent"}, **AJAX)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.role_of(self.admin), User.Role.AGENT)
        self.assertEqual(self.role_of(self.owner), User.Role.OWNER)

    def test_owner_role_cannot_be_changed(self):
        r = self.as_user(self.owner).post(f"/settings/team/members/{self.owner.id}/role/", {"role": "agent"}, **AJAX)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.role_of(self.owner), User.Role.OWNER)

    def test_nobody_can_be_made_owner_from_the_team_page(self):
        r = self.as_user(self.owner).post(f"/settings/team/members/{self.agent.id}/role/", {"role": "owner"}, **AJAX)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.role_of(self.agent), User.Role.AGENT)

    def test_admin_and_agent_cannot_change_roles(self):
        for user in (self.admin, self.agent):
            r = self.as_user(user).post(f"/settings/team/members/{self.agent.id}/role/", {"role": "admin"}, **AJAX)
            self.assertEqual(r.status_code, 403, user.role)
        self.assertEqual(self.role_of(self.agent), User.Role.AGENT)


@patch("accounts.email_service.send_team_invite_email")
class InviteTests(RolesBase):
    def invite(self, user, **data):
        return self.as_user(user).post("/settings/team/invite/", data, **AJAX)

    def test_admin_invites_an_agent_with_languages_and_it_is_emailed(self, send_email):
        r = self.invite(self.admin, email="New@P.test", role="agent", languages=["es", "en", "xx"])
        self.assertEqual(r.status_code, 201, r.content)
        inv = OrganizationInvite.objects.get(email="new@p.test")
        self.assertEqual((inv.role, inv.languages), (User.Role.AGENT, ["en", "es"]))   # unknown code dropped
        send_email.assert_called_once()
        self.assertEqual(send_email.call_args.args[0], inv)
        self.assertIn(f"/join/{inv.token}/", send_email.call_args.args[1])

    def test_invite_needs_only_email_and_role(self, send_email):
        # The invited person fills in name, languages and password themselves on the accept page.
        r = self.invite(self.owner, email="n@p.test", role="agent")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(OrganizationInvite.objects.get(email="n@p.test").languages, [])
        send_email.assert_called_once()

    def test_admin_cannot_invite_an_admin(self, send_email):
        r = self.invite(self.admin, email="n@p.test", role="admin", languages=["en"])
        self.assertEqual(r.status_code, 403)

    def test_agents_cannot_invite(self, send_email):
        r = self.invite(self.agent, email="n@p.test", role="agent", languages=["en"])
        self.assertEqual(r.status_code, 403)

    def test_owner_can_invite_more_admins(self, send_email):
        self.assertEqual(self.invite(self.owner, email="a1@p.test", role="admin").status_code, 201)
        self.assertEqual(self.invite(self.owner, email="a2@p.test", role="admin").status_code, 201)
        self.assertEqual(OrganizationInvite.objects.filter(role=User.Role.ADMIN, status="pending").count(), 2)

    def test_invite_role_options(self, send_email):
        page = self.as_user(self.owner).get("/settings/team/")
        self.assertTrue(page.context["can_invite_admin"])
        self.assertContains(page, '<option value="admin">')
        self.assertNotContains(page, '<option value="owner"')
        page = self.as_user(self.admin).get("/settings/team/")
        self.assertNotContains(page, '<option value="admin">')                  # only the owner invites admins

    def test_admin_can_only_revoke_agent_invites(self, send_email):
        agent_inv = OrganizationInvite.objects.create(organization=self.org, email="x@p.test", role=User.Role.AGENT)
        admin_inv = OrganizationInvite.objects.create(organization=self.org, email="y@p.test", role=User.Role.ADMIN)
        c = self.as_user(self.admin)
        self.assertEqual(c.post(f"/settings/team/invites/{admin_inv.id}/revoke/", **AJAX).status_code, 403)
        self.assertEqual(c.post(f"/settings/team/invites/{agent_inv.id}/revoke/", **AJAX).status_code, 200)


class RemoveAndLanguagesTests(RolesBase):
    def test_admin_removes_agents_only(self):
        c = self.as_user(self.admin)
        self.assertEqual(c.post(f"/settings/team/members/{self.owner.id}/remove/", **AJAX).status_code, 400)
        self.assertEqual(c.post(f"/settings/team/members/{self.admin.id}/remove/", **AJAX).status_code, 400)
        self.assertEqual(c.post(f"/settings/team/members/{self.agent.id}/remove/", **AJAX).status_code, 200)
        self.agent.refresh_from_db()
        self.assertEqual((self.agent.organization, self.agent.is_active), (None, False))

    def test_owner_removes_the_admin(self):
        r = self.as_user(self.owner).post(f"/settings/team/members/{self.admin.id}/remove/", **AJAX)
        self.assertEqual(r.status_code, 200)
        self.admin.refresh_from_db()
        self.assertEqual((self.admin.organization, self.admin.role), (None, User.Role.AGENT))

    def test_languages_edit_permissions(self):
        url = f"/settings/team/members/{self.agent.id}/languages/"
        r = self.as_user(self.admin).post(url, {"languages": ["vi", "en"]}, **AJAX)
        self.assertEqual(r.status_code, 200)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.languages, ["en", "vi"])
        r = self.client.post(f"/settings/team/members/{self.owner.id}/languages/", {"languages": ["en"]}, **AJAX)
        self.assertEqual(r.status_code, 403)                                  # admin can't edit the owner
        r = self.as_user(self.agent).post(url, {"languages": ["en"]}, **AJAX)
        self.assertEqual(r.status_code, 403)                                  # agents don't manage the team
        r = self.as_user(self.owner).post(url, {"languages": []}, **AJAX)
        self.assertEqual(r.status_code, 400)                                  # at least one language


class AcceptInviteTests(RolesBase):
    def post_accept(self, invite, **extra):
        data = {"first_name": "Nia", "last_name": "New", "password": "pw-123456789",
                "confirm_password": "pw-123456789", "languages": ["es"]}
        data.update(extra)
        return self.client.post(f"/join/{invite.token}/", data)

    def test_new_member_chooses_languages(self):
        inv = OrganizationInvite.objects.create(organization=self.org, email="nia@p.test", role=User.Role.AGENT,
                                                languages=["en"])
        page = self.client.get(f"/join/{inv.token}/")
        self.assertContains(page, 'value="en" checked')                       # pre-filled from the invite
        self.assertEqual(self.post_accept(inv, languages=[]).status_code, 200)  # none chosen: form again
        self.assertFalse(User.objects.filter(email="nia@p.test").exists())
        self.assertRedirects(self.post_accept(inv, languages=["en", "es"]), "/inbox/", fetch_redirect_response=False)
        self.assertEqual(User.objects.get(email="nia@p.test").languages, ["en", "es"])

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_new_member_logs_in_again_without_verifying_or_onboarding(self):
        # The invite was emailed to them, so the address is already proven: no "check your email" at the
        # next login, and no new-workspace onboarding.
        inv = OrganizationInvite.objects.create(organization=self.org, email="nia@p.test", role=User.Role.AGENT)
        self.post_accept(inv)
        self.client.logout()
        mail.outbox.clear()
        r = self.client.post(reverse("account_login"), {"login": "nia@p.test", "password": "pw-123456789"})
        user = User.objects.get(email="nia@p.test")
        self.assertRedirects(r, f"/app/{user.public_id}/", fetch_redirect_response=False)
        self.assertEqual(mail.outbox, [])
        self.assertIsNotNone(user.email_verified_at)
        self.assertEqual(user.profile.full_name, "Nia New")
        self.assertEqual(self.client.get(f"/app/{user.public_id}/").status_code, 302)
        self.assertNotIn("onboarding", self.client.get(f"/app/{user.public_id}/")["Location"])

    def test_admin_invite_joins_as_admin_even_when_there_already_is_one(self):
        inv = OrganizationInvite.objects.create(organization=self.org, email="second@p.test", role=User.Role.ADMIN)
        self.post_accept(inv)
        self.assertEqual(User.objects.get(email="second@p.test").role, User.Role.ADMIN)
        self.assertEqual(self.role_of(self.admin), User.Role.ADMIN)

    def test_invite_link_never_resets_an_existing_accounts_password(self):
        victim = User.objects.create_user(email="victim@else.test", password="pw-123456789")
        original_hash = victim.password
        inv = OrganizationInvite.objects.create(organization=self.org, email="victim@else.test", role=User.Role.AGENT)
        page = self.client.get(f"/join/{inv.token}/")
        self.assertContains(page, "Sign in to accept")
        self.post_accept(inv, password="x" * 12, confirm_password="x" * 12)        # "attacker" picks a password
        victim.refresh_from_db()
        self.assertEqual(victim.password, original_hash)
        self.assertIsNone(victim.organization)
        inv.refresh_from_db()
        self.assertEqual(inv.status, OrganizationInvite.Status.PENDING)

    def test_existing_user_signed_in_as_themselves_can_accept(self):
        user = User.objects.create_user(email="back@p.test", password="pw-123456789")
        inv = OrganizationInvite.objects.create(organization=self.org, email="back@p.test", role=User.Role.AGENT)
        self.as_user(user)
        self.post_accept(inv, password="", confirm_password="")
        user.refresh_from_db()
        self.assertEqual((user.organization, user.role, user.languages), (self.org, User.Role.AGENT, ["es"]))
        self.assertTrue(user.check_password("pw-123456789"))                # password untouched


class AgentAccessTests(RolesBase):
    def test_agents_work_their_leads(self):
        c = self.as_user(self.agent)
        for url in ("/inbox/", "/contacts/", "/calendar/", "/campaigns/templates/api/list/?category=quick_reply"):
            self.assertEqual(c.get(url).status_code, 200, url)

    def test_agents_cannot_reach_management_pages(self):
        c = self.as_user(self.agent)
        for url in ("/campaigns/", "/campaigns/new/", "/campaigns/templates/", "/campaigns/automations/",
                    "/ai-assistant/", "/contacts/export/"):
            self.assertRedirects(c.get(url), "/dashboard/", fetch_redirect_response=False, msg_prefix=url)
        r = c.post("/contacts/bulk-action/", {"action": "delete"}, **AJAX)
        self.assertEqual(r.status_code, 403)

    def test_agents_dont_see_management_links(self):
        page = self.as_user(self.agent).get("/inbox/").content.decode()
        self.assertNotIn('title="Campaigns"', page)
        self.assertNotIn('title="AI Assistant"', page)
        page = self.as_user(self.admin).get("/inbox/").content.decode()
        self.assertIn('title="Campaigns"', page)

    def test_admin_runs_campaigns_and_the_ai(self):
        c = self.as_user(self.admin)
        for url in ("/campaigns/", "/campaigns/automations/", "/ai-assistant/"):
            self.assertEqual(c.get(url).status_code, 200, url)


class OwnershipTests(TestCase):
    def test_the_person_who_creates_a_workspace_is_its_owner(self):
        user = User.objects.create_user(email="founder@new.test", password="pw-123456789")
        self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        self.client.post(reverse("accounts:onboarding"), {"full_name": "Fay Founder", "company": "Fay Insurance"})
        user.refresh_from_db()
        self.assertIsNotNone(user.organization)
        self.assertEqual(user.role, User.Role.OWNER)

    def test_migration_turns_existing_workspace_creators_into_owners(self):
        from importlib import import_module

        from django.apps import apps
        migration = import_module("core.migrations.0014_roles_languages_one_admin")
        org = Organization.objects.create(name="Old", slug="old")
        creator = User.objects.create_user(email="creator@old.test", password=None, organization=org,
                                           role=User.Role.ADMIN)
        agent = User.objects.create_user(email="agent@old.test", password=None, organization=org)
        migration.fix_existing_roles(apps, None)
        creator.refresh_from_db()
        agent.refresh_from_db()
        self.assertEqual((creator.role, agent.role), (User.Role.OWNER, User.Role.AGENT))


@patch("accounts.email_service.send_team_invite_email")
class TeamAuditTrailTests(RolesBase):
    """Every significant team-management step leaves an AccountEvent saying who did what."""

    def events(self, event_type):
        return list(AccountEvent.objects.filter(event_type=event_type).order_by("id"))

    def test_invite_sent_revoked_and_accepted_are_recorded(self, send_email):
        c = self.as_user(self.owner)
        c.post("/settings/team/invite/", {"email": "new@p.test", "role": "admin"}, **AJAX)
        [sent] = self.events(AccountEvent.EventType.TEAM_INVITE_SENT)
        self.assertEqual(sent.user, self.owner)
        self.assertEqual((sent.metadata["email"], sent.metadata["role"], sent.metadata["by_email"],
                          sent.metadata["org_id"]), ("new@p.test", "admin", "owner@p.test", self.org.id))

        inv = OrganizationInvite.objects.get(email="new@p.test")
        c.post(f"/settings/team/invites/{inv.id}/revoke/", **AJAX)
        [revoked] = self.events(AccountEvent.EventType.TEAM_INVITE_REVOKED)
        self.assertEqual(revoked.metadata["invite_id"], inv.id)

        inv2 = OrganizationInvite.objects.create(organization=self.org, email="joiner@p.test", role=User.Role.AGENT,
                                                 invited_by=self.admin)
        self.client.logout()
        self.client.post(f"/join/{inv2.token}/", {"first_name": "Jo", "languages": ["en", "es"],
                                                  "password": "pw-123456789", "confirm_password": "pw-123456789"})
        [accepted] = self.events(AccountEvent.EventType.TEAM_INVITE_ACCEPTED)
        self.assertEqual(accepted.user.email, "joiner@p.test")
        self.assertEqual((accepted.metadata["role"], accepted.metadata["languages"], accepted.metadata["invited_by"],
                          accepted.metadata["org_id"]), ("agent", ["en", "es"], "admin@p.test", self.org.id))

    def test_role_change_languages_and_removal_are_recorded(self, send_email):
        c = self.as_user(self.owner)
        c.post(f"/settings/team/members/{self.agent.id}/role/", {"role": "admin"}, **AJAX)
        [role] = self.events(AccountEvent.EventType.TEAM_ROLE_CHANGED)
        self.assertEqual((role.user, role.metadata["old_role"], role.metadata["new_role"]),
                         (self.agent, "agent", "admin"))

        c.post(f"/settings/team/members/{self.agent.id}/languages/", {"languages": ["vi"]}, **AJAX)
        [langs] = self.events(AccountEvent.EventType.TEAM_LANGUAGES_CHANGED)
        self.assertEqual((langs.metadata["old_languages"], langs.metadata["new_languages"]), ([], ["vi"]))

        c.post(f"/settings/team/members/{self.agent.id}/remove/", **AJAX)
        [removed] = self.events(AccountEvent.EventType.TEAM_MEMBER_REMOVED)
        self.assertEqual((removed.user, removed.metadata["old_role"], removed.metadata["org_id"]),
                         (self.agent, "admin", self.org.id))

    def test_availability_and_routing_changes_are_recorded(self, send_email):
        c = self.as_user(self.admin)
        c.post("/settings/availability/toggle/", {"is_available": "false"}, **AJAX)
        c.post("/settings/availability/toggle/", {"is_available": "false"}, **AJAX)       # no change: no event
        [away] = self.events(AccountEvent.EventType.TEAM_AVAILABILITY_CHANGED)
        self.assertEqual((away.user, away.metadata["available"], away.metadata["set_by_self"]),
                         (self.admin, False, True))

        c.post("/settings/routing/", {"lead_routing_strategy": "round_robin", "max_leads_per_agent": "5"}, **AJAX)
        [routing] = self.events(AccountEvent.EventType.TEAM_ROUTING_CHANGED)
        self.assertEqual((routing.metadata["before"]["strategy"], routing.metadata["after"]["strategy"]),
                         ("smart", "round_robin"))

    def test_refused_actions_are_recorded(self, send_email):
        self.as_user(self.agent).post("/settings/team/invite/", {"email": "x@p.test", "role": "agent"}, **AJAX)
        self.as_user(self.admin).post(f"/settings/team/members/{self.owner.id}/role/", {"role": "agent"}, **AJAX)
        denied = self.events(AccountEvent.EventType.TEAM_ACCESS_DENIED)
        self.assertEqual([(e.metadata["by_email"], e.metadata["path"]) for e in denied], [
            ("agent@p.test", "/settings/team/invite/"),
            ("admin@p.test", f"/settings/team/members/{self.owner.id}/role/"),
        ])

    def test_a_failing_audit_write_never_breaks_the_action(self, send_email):
        with patch("core.models.AccountEvent.objects.create", side_effect=RuntimeError("db down")):
            r = self.as_user(self.owner).post(f"/settings/team/members/{self.agent.id}/role/", {"role": "admin"},
                                              **AJAX)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.role_of(self.agent), User.Role.ADMIN)

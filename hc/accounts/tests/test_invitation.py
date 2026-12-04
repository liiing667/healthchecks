from __future__ import annotations

import threading

from django.conf import settings
from django.core import mail
from django.db import close_old_connections
from django.test import Client, TransactionTestCase
from django.urls import reverse

from hc.accounts.models import Invitation, InvitationError, Member, Profile, Project, User
from hc.test import BaseTestCase


class InvitationWorkflowTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/projects/{self.project.code}/settings/"
        self.invitee_email = "frank@example.org"
        self.recipient = Client()

    def invite(self, email: str = "frank@example.org", role: str = "w"):
        self.client.login(username="alice@example.org", password="password")
        return self.client.post(
            self.url,
            {
                "invite_team_member": "1",
                "email": email,
                "role": role,
            },
        )

    def invitation_path(self, invitation: Invitation) -> str:
        return reverse("hc-accept-invitation", args=[invitation.code])

    def test_invite_creates_pending_invitation_before_membership(self) -> None:
        self.project.name = "Alice's Project"
        self.project.save()
        r = self.invite()
        self.assertEqual(r.status_code, 200)

        self.assertContains(r, "Pending Invitations")
        self.assertContains(r, self.invitee_email)
        self.assertContains(r, "Invitation sent to")

        # Alice is the owner and Bob is the only existing Member.
        self.assertEqual(self.project.member_set.count(), 1)

        invitation = Invitation.objects.get(
            project=self.project, email=self.invitee_email
        )
        self.assertEqual(invitation.status, Invitation.Status.PENDING)
        self.assertEqual(invitation.role, Member.Role.REGULAR)
        self.assertEqual(invitation.invited_by_id, self.alice.id)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        expected_subject = (
            f"alice@example.org invited you to join Alice's Project "
            f"on {settings.SITE_NAME}"
        )
        self.assertEqual(message.subject, expected_subject)
        self.assertIn(self.invitation_path(invitation), message.body)
        self.assertIn("Accept invitation", message.alternatives[0][0])

    def test_accept_link_creates_member_with_selected_role(self) -> None:
        self.invite(role=Member.Role.MANAGER)
        invitation = Invitation.objects.get(
            project=self.project, email=self.invitee_email
        )
        path = self.invitation_path(invitation)

        r = self.recipient.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Accept invitation")
        self.assertContains(r, "Manager")

        r = self.recipient.post(path, {"accept_invitation": "1"})
        self.assertRedirects(
            r,
            f"/projects/{self.project.code}/settings/",
            fetch_redirect_response=False,
        )

        member = Member.objects.get(
            project=self.project, user__email=self.invitee_email
        )
        self.assertEqual(member.role, Member.Role.MANAGER)
        self.assertFalse(member.user.project_set.exists())

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.ACCEPTED)
        self.assertEqual(invitation.member_id, member.id)
        self.assertIsNotNone(invitation.accepted_at)

        # The administrator's open settings page and a second administrator
        # window both see the same completed member state after refresh.
        admin_r1 = self.client.get(self.url)
        admin_r2 = self.client.get(self.url)
        self.assertContains(admin_r1, self.invitee_email)
        self.assertContains(admin_r2, self.invitee_email)
        self.assertNotContains(admin_r1, "Pending Invitations")
        self.assertNotContains(admin_r2, "Pending Invitations")

        # The recipient's invitation window is now authenticated and can open
        # the same project settings page.
        recipient_settings = self.recipient.get(self.url)
        self.assertEqual(recipient_settings.status_code, 200)
        self.assertContains(recipient_settings, self.invitee_email)

        # Refreshing the accepted invitation link shows the final state.
        accepted_link = self.recipient.get(path)
        self.assertContains(accepted_link, "Invitation accepted")
        self.assertContains(accepted_link, self.invitee_email)

    def test_resend_replaces_old_link_and_uses_new_role(self) -> None:
        self.invite(role=Member.Role.REGULAR)
        first = Invitation.objects.get(project=self.project, email=self.invitee_email)

        self.invite(role=Member.Role.READONLY)
        first.refresh_from_db()
        second = Invitation.objects.get(
            project=self.project,
            email=self.invitee_email,
            status=Invitation.Status.PENDING,
        )

        self.assertEqual(first.status, Invitation.Status.SUPERSEDED)
        self.assertNotEqual(first.code, second.code)
        self.assertEqual(second.role, Member.Role.READONLY)
        self.assertEqual(len(mail.outbox), 2)

        old_path = self.invitation_path(first)
        old_get = self.recipient.get(old_path)
        self.assertContains(old_get, "Invitation link no longer valid")
        self.assertNotContains(old_get, 'name="accept_invitation"')

        old_post = self.recipient.post(old_path, {"accept_invitation": "1"})
        self.assertEqual(old_post.status_code, 200)
        self.assertContains(old_post, "already been used, revoked, or replaced")
        self.assertEqual(self.project.member_set.count(), 1)

        new_path = self.invitation_path(second)
        accept = self.recipient.post(new_path, {"accept_invitation": "1"})
        self.assertRedirects(
            accept,
            f"/projects/{self.project.code}/settings/",
            fetch_redirect_response=False,
        )

        member = Member.objects.get(
            project=self.project, user__email=self.invitee_email
        )
        self.assertEqual(member.role, Member.Role.READONLY)

    def test_revoke_pending_invitation_invalidates_link(self) -> None:
        self.invite()
        invitation = Invitation.objects.get(
            project=self.project, email=self.invitee_email
        )

        r = self.client.post(
            self.url,
            {
                "revoke_invitation": "1",
                "invitation_id": str(invitation.id),
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Invitation for")

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.REVOKED)
        self.assertEqual(self.project.member_set.count(), 1)

        path = self.invitation_path(invitation)
        page = self.recipient.get(path)
        self.assertContains(page, "Invitation revoked")
        self.assertNotContains(page, 'name="accept_invitation"')

        post = self.recipient.post(path, {"accept_invitation": "1"})
        self.assertEqual(post.status_code, 200)
        self.assertContains(post, "revoked")
        self.assertFalse(
            Member.objects.filter(
                project=self.project, user__email=self.invitee_email
            ).exists()
        )

    def test_revoking_accepted_invitation_does_not_remove_member(self) -> None:
        self.invite()
        invitation = Invitation.objects.get(
            project=self.project, email=self.invitee_email
        )
        path = self.invitation_path(invitation)
        self.recipient.post(path, {"accept_invitation": "1"})

        member = Member.objects.get(
            project=self.project, user__email=self.invitee_email
        )

        r = self.client.post(
            self.url,
            {
                "revoke_invitation": "1",
                "invitation_id": str(invitation.id),
            },
        )
        self.assertEqual(r.status_code, 200)

        member.refresh_from_db()
        invitation.refresh_from_db()
        self.assertTrue(Member.objects.filter(id=member.id).exists())
        self.assertEqual(invitation.status, Invitation.Status.ACCEPTED)
        self.assertEqual(self.project.member_set.count(), 2)

    def test_concurrent_accept_calls_are_idempotent(self) -> None:
        invitation = Invitation.objects.create(
            project=self.project,
            email=self.invitee_email,
            role=Member.Role.REGULAR,
            invited_by=self.alice,
        )

        first_member = invitation.accept()
        second_member = Invitation.objects.get(pk=invitation.pk).accept()

        self.assertEqual(first_member.id, second_member.id)
        self.assertEqual(self.project.member_set.count(), 2)  # Bob + Frank
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.ACCEPTED)

    def test_non_manager_cannot_manage_invitations(self) -> None:
        self.client.login(username="bob@example.org", password="password")

        invite = self.client.post(
            self.url,
            {
                "invite_team_member": "1",
                "email": self.invitee_email,
                "role": "w",
            },
        )
        self.assertEqual(invite.status_code, 403)

        invitation = Invitation.objects.create(
            project=self.project,
            email=self.invitee_email,
            role=Member.Role.REGULAR,
            invited_by=self.alice,
        )

        revoke = self.client.post(
            self.url,
            {"revoke_invitation": "1", "invitation_id": str(invitation.id)},
        )
        self.assertEqual(revoke.status_code, 403)

        resend = self.client.post(
            self.url,
            {"resend_invitation": "1", "invitation_id": str(invitation.id)},
        )
        self.assertEqual(resend.status_code, 403)

    def test_unknown_invitation_link_returns_404(self) -> None:
        response = self.recipient.get(
            reverse(
                "hc-accept-invitation",
                args=["00000000-0000-0000-0000-000000000000"],
            )
        )
        self.assertEqual(response.status_code, 404)


class InvitationConcurrencyTransactionTestCase(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = User.objects.create_user(
            username="alice", email="alice@example.org", password="password"
        )
        self.project = Project.objects.create(
            owner=self.alice,
            name="Alice's Project",
            badge_key="alice",
        )
        Profile.objects.create(user=self.alice)

    def test_parallel_accept_requests_create_one_member(self) -> None:
        invitation = Invitation.objects.create(
            project=self.project,
            email="race@example.org",
            role=Member.Role.MANAGER,
            invited_by=self.alice,
        )
        barrier = threading.Barrier(2)
        member_ids: list[int] = []
        errors: list[BaseException] = []

        def accept() -> None:
            try:
                barrier.wait(timeout=10)
                current = Invitation.objects.get(pk=invitation.pk)
                member = current.accept()
                member_ids.append(member.id)
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=accept) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(len(member_ids), 2)
        self.assertEqual(member_ids[0], member_ids[1])
        self.assertEqual(Member.objects.filter(project=self.project).count(), 1)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.ACCEPTED)

    def test_accept_and_revoke_race_has_one_consistent_outcome(self) -> None:
        for round_number in range(5):
            email = f"race-{round_number}@example.org"
            invitation = Invitation.objects.create(
                project=self.project,
                email=email,
                role=Member.Role.REGULAR,
                invited_by=self.alice,
            )
            barrier = threading.Barrier(2)
            outcome: dict[str, object] = {}
            errors: list[BaseException] = []

            def accept() -> None:
                try:
                    barrier.wait(timeout=10)
                    current = Invitation.objects.get(pk=invitation.pk)
                    current.accept()
                    outcome["accepted"] = True
                except InvitationError:
                    outcome["accepted"] = False
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    close_old_connections()

            def revoke() -> None:
                try:
                    barrier.wait(timeout=10)
                    current = Invitation.objects.get(pk=invitation.pk)
                    outcome["revoked"] = current.revoke()
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    close_old_connections()

            threads = [
                threading.Thread(target=accept),
                threading.Thread(target=revoke),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

            self.assertEqual(errors, [])
            invitation.refresh_from_db()
            member_count = Member.objects.filter(
                project=self.project, user__email=email
            ).count()

            if invitation.status == Invitation.Status.ACCEPTED:
                self.assertTrue(outcome.get("accepted"))
                self.assertFalse(outcome.get("revoked"))
                self.assertEqual(member_count, 1)
            else:
                self.assertEqual(invitation.status, Invitation.Status.REVOKED)
                self.assertFalse(outcome.get("accepted"))
                self.assertTrue(outcome.get("revoked"))
                self.assertEqual(member_count, 0)

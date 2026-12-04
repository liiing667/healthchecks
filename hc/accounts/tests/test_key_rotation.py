from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta as td

from django.contrib.auth.models import User
from django.test import TransactionTestCase
from django.utils.timezone import now

from hc.accounts.models import Project, WriteKeyRotation
from hc.test import BaseTestCase


class WriteKeyRotationModelTests(BaseTestCase):
    def _hashed_write_key(self, project: Project | None = None) -> str:
        project = project or self.project
        key = project.set_api_key()
        project.save(update_fields=["api_key"])
        return key

    def test_overlap_accepts_both_keys_and_completion_retires_old(self) -> None:
        old_key = self._hashed_write_key()
        rotation, new_key = self.project.start_write_key_rotation(overlap=300)

        self.assertEqual(rotation.version, 2)
        self.assertEqual(rotation.status, WriteKeyRotation.Status.PENDING)
        self.assertNotEqual(old_key, new_key)

        old_project = Project.objects.for_api_key(old_key, True, False)
        new_project = Project.objects.for_api_key(new_key, True, False)
        self.assertEqual(old_project is not None and old_project.pk, self.project.pk)
        self.assertEqual(new_project is not None and new_project.pk, self.project.pk)
        self.assertIsNotNone(Project.objects.for_api_key(old_key, True, True))

        readonly_key = self.project.set_api_key_readonly()
        self.project.save(update_fields=["api_key_readonly"])
        self.assertIsNotNone(Project.objects.for_api_key(readonly_key, True, True))
        self.assertIsNone(Project.objects.for_api_key(readonly_key, True, False))

        other_old = self.bobs_project.set_api_key()
        self.bobs_project.save(update_fields=["api_key"])
        other_rotation, other_new = self.bobs_project.start_write_key_rotation(
            overlap=300
        )
        self.assertIsNotNone(Project.objects.for_api_key(other_old, True, False))
        self.assertIsNotNone(Project.objects.for_api_key(other_new, True, False))
        self.assertEqual(other_rotation.project_id, self.bobs_project.pk)

        completed = self.project.complete_write_key_rotation(rotation.id)
        self.assertEqual(completed.status, WriteKeyRotation.Status.COMPLETED)
        self.assertIsNotNone(Project.objects.for_api_key(new_key, True, False))
        self.assertIsNone(Project.objects.for_api_key(old_key, True, False))

        repeated = self.project.complete_write_key_rotation(rotation.id)
        self.assertEqual(repeated.status, WriteKeyRotation.Status.COMPLETED)
        self.assertIsNone(Project.objects.for_api_key(old_key, True, True))

    def test_rollback_restores_old_and_completed_cannot_revive_it(self) -> None:
        old_key = self._hashed_write_key()
        rotation, new_key = self.project.start_write_key_rotation(overlap=300)

        rolled_back = self.project.rollback_write_key_rotation(rotation.id)
        self.assertEqual(rolled_back.status, WriteKeyRotation.Status.ROLLED_BACK)
        self.project.refresh_from_db()
        self.assertEqual(self.project.api_key, rotation.old_key_hash)
        self.assertIsNotNone(Project.objects.for_api_key(old_key, True, False))
        self.assertIsNone(Project.objects.for_api_key(new_key, True, False))

        second, second_new = self.project.start_write_key_rotation(overlap=300)
        self.assertEqual(second.version, rotation.version + 1)
        self.assertNotEqual(second.id, rotation.id)

        self.project.complete_write_key_rotation(second.id)
        with self.assertRaises(WriteKeyRotation.InvalidTransition):
            self.project.rollback_write_key_rotation(second.id)

        self.assertIsNone(Project.objects.for_api_key(old_key, True, False))
        self.assertIsNotNone(Project.objects.for_api_key(second_new, True, False))

    def test_expired_retry_returns_same_version_and_old_stops(self) -> None:
        old_key = self._hashed_write_key()
        rotation, new_key = self.project.start_write_key_rotation(overlap=300)

        WriteKeyRotation.objects.filter(pk=rotation.pk).update(
            expires_at=now() - td(seconds=1)
        )
        self.assertIsNone(Project.objects.for_api_key(old_key, True, False))
        self.assertIsNotNone(Project.objects.for_api_key(new_key, True, False))

        self.assertEqual(WriteKeyRotation.reconcile_expired(project=self.project), 1)
        rotation.refresh_from_db()
        self.assertEqual(rotation.status, WriteKeyRotation.Status.EXPIRED)

        reused, reused_key = self.project.start_write_key_rotation(overlap=300)
        self.assertEqual(reused.id, rotation.id)
        self.assertIsNone(reused_key)
        self.assertEqual(
            WriteKeyRotation.objects.filter(project=self.project).count(), 1
        )

        completed = self.project.complete_write_key_rotation(rotation.id)
        self.assertEqual(completed.status, WriteKeyRotation.Status.COMPLETED)
        self.assertIsNone(Project.objects.for_api_key(old_key, True, False))

    def test_repeated_start_is_idempotent(self) -> None:
        self._hashed_write_key()
        first, first_key = self.project.start_write_key_rotation(overlap=300)
        second, second_key = self.project.start_write_key_rotation(overlap=300)

        self.assertEqual(first.id, second.id)
        self.assertEqual(first.version, second.version)
        self.assertIsNotNone(first_key)
        self.assertIsNone(second_key)
        self.assertEqual(
            WriteKeyRotation.objects.filter(project=self.project).count(), 1
        )

    def test_revoking_write_key_closes_unresolved_rotation(self) -> None:
        old_key = self._hashed_write_key()
        rotation, new_key = self.project.start_write_key_rotation(overlap=300)

        self.project.api_key = ""
        self.project.active_write_rotation = None
        self.project.save(update_fields=["api_key", "active_write_rotation_id"])
        WriteKeyRotation.objects.filter(pk=rotation.pk).update(
            status=WriteKeyRotation.Status.REVOKED
        )

        self.assertIsNone(Project.objects.for_api_key(old_key, True, False))
        self.assertIsNone(Project.objects.for_api_key(new_key, True, False))


class WriteKeyRotationConcurrencyTests(TransactionTestCase):
    def test_concurrent_starts_return_one_version_and_one_secret(self) -> None:
        user = User.objects.create_user(
            username="concurrency", email="concurrency@example.org", password="x"
        )
        project = Project(owner=user, name="Concurrency", badge_key="concurrency")
        project.save()
        project.set_api_key()
        project.save()

        def start(_: int) -> tuple[WriteKeyRotation, str | None]:
            fresh = Project.objects.get(pk=project.pk)
            return fresh.start_write_key_rotation(overlap=300)

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(start, range(8)))

        rotation_ids = {rotation.id for rotation, _ in results}
        versions = {rotation.version for rotation, _ in results}
        plaintext_keys = [key for _, key in results if key is not None]

        self.assertEqual(len(rotation_ids), 1)
        self.assertEqual(versions, {2})
        self.assertEqual(len(plaintext_keys), 1)
        self.assertEqual(WriteKeyRotation.objects.count(), 1)
        self.assertEqual(
            Project.objects.get(pk=project.pk).active_write_rotation_id,
            next(iter(rotation_ids)),
        )

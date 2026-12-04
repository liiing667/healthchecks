from __future__ import annotations

from hc.api.models import Check, Flip
from hc.test import BaseTestCase


class BatchChecksUiTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.affected = Check.objects.create(
            project=self.project,
            name="Affected service",
            status="down",
            tags="prod",
        )
        self.hidden = Check.objects.create(
            project=self.project,
            name="Hidden paused service",
            status="paused",
            tags="prod",
        )
        self.url = f"/projects/{self.project.code}/checks/"

    def test_it_renders_visible_selection_controls_for_rw_users(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        response = self.client.get(self.url + "?status=down")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="batch-toolbar"')
        self.assertContains(response, 'id="select-all-visible"')
        self.assertContains(response, 'data-testid="batch-pause"')
        self.assertContains(response, 'data-testid="batch-resume"')
        self.assertContains(response, 'class="row-check"', count=2)

        # The filtered-out check is still in the table, but it is server-hidden.
        content = response.content.decode()
        self.assertRegex(
            content,
            rf'<tr id="{self.affected.code}" class="checks-row"\s*>',
        )
        self.assertRegex(
            content,
            rf'<tr id="{self.hidden.code}" class="checks-row"\s+'
            r'style="display: none">',
        )

    def test_it_hides_batch_controls_from_readonly_members(self) -> None:
        self.bobs_membership.role = "r"
        self.bobs_membership.save()

        self.client.login(username="bob@example.org", password="password")
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="batch-toolbar"')
        self.assertNotContains(response, 'id="select-all-visible"')
        self.assertNotContains(response, 'class="row-check"')
        self.assertNotContains(response, 'data-testid="batch-pause"')


class BatchActionAjaxTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.paused = Check.objects.create(project=self.project, status="paused")
        self.up = Check.objects.create(project=self.project, status="up")

    def test_pause_ajax_returns_ok_and_is_idempotent(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        response = self.client.post(
            f"/checks/{self.up.code}/pause/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200)
        self.up.refresh_from_db()
        self.assertEqual(self.up.status, "paused")
        self.assertEqual(Flip.objects.filter(new_status="paused").count(), 1)

        # Repeating the AJAX pause is idempotent and still succeeds.
        response = self.client.post(
            f"/checks/{self.up.code}/pause/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Flip.objects.filter(new_status="paused").count(), 1)

    def test_resume_ajax_returns_ok(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        response = self.client.post(
            f"/checks/{self.paused.code}/resume/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200)
        self.paused.refresh_from_db()
        self.assertEqual(self.paused.status, "new")
        self.assertEqual(Flip.objects.filter(new_status="new").count(), 1)

    def test_resume_ajax_rejects_non_paused_checks(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        response = self.client.post(
            f"/checks/{self.up.code}/resume/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 400)
        self.up.refresh_from_db()
        self.assertEqual(self.up.status, "up")
        self.assertFalse(Flip.objects.exists())

    def test_batch_actions_require_rw_access(self) -> None:
        self.bobs_membership.role = "r"
        self.bobs_membership.save()
        self.client.login(username="bob@example.org", password="password")

        pause_response = self.client.post(
            f"/checks/{self.up.code}/pause/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        resume_response = self.client.post(
            f"/checks/{self.paused.code}/resume/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(pause_response.status_code, 403)
        self.assertEqual(resume_response.status_code, 403)

from __future__ import annotations

from datetime import timedelta as td

from django.utils.timezone import now

from hc.accounts.models import Member
from hc.api.models import Maintenance
from hc.test import BaseTestCase


class MaintenancePageTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/projects/{self.project.code}/maintenance/"
        self.status_url = f"/projects/{self.project.code}/checks/status/"

    def test_page_renders_schedule_form_and_banner(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Maintenance windows")
        self.assertContains(r, "Schedule a window")
        self.assertContains(r, 'id="maintenance-widget"')
        self.assertContains(r, "maintenance.js")

    def test_status_json_includes_maintenance_summary(self) -> None:
        at = now().replace(microsecond=0)
        Maintenance.objects.create(
            project=self.project,
            name="Status drill",
            starts_at=at - td(minutes=1),
            ends_at=at + td(minutes=30),
        )
        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(self.status_url)
        self.assertEqual(r.status_code, 200)
        doc = r.json()
        self.assertTrue(doc["maintenance"]["active"])
        self.assertEqual(doc["maintenance"]["name"], "Status drill")
        self.assertGreater(doc["maintenance"]["remaining_seconds"], 20 * 60)

    def test_create_and_early_end_flow(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        start = (now() - td(minutes=1)).replace(microsecond=0)
        end = (now() + td(minutes=30)).replace(microsecond=0)

        r = self.client.post(
            f"/projects/{self.project.code}/maintenance/add/",
            {
                "name": "UI upgrade",
                "starts_at": start.strftime("%Y-%m-%dT%H:%M:%S"),
                "ends_at": end.strftime("%Y-%m-%dT%H:%M:%S"),
            },
            follow=True,
        )
        self.assertEqual(r.status_code, 200)
        window = Maintenance.objects.get(name="UI upgrade")
        self.assertEqual(window.project_id, self.project.id)
        self.assertIsNone(window.ended_at)
        self.assertContains(r, "UI upgrade")
        self.assertContains(r, "Active")

        r = self.client.post(
            f"/projects/{self.project.code}/maintenance/{window.code}/end/",
            follow=True,
        )
        self.assertEqual(r.status_code, 200)
        window.refresh_from_db()
        self.assertIsNotNone(window.ended_at)
        self.assertContains(r, "Ended early")
        self.assertContains(r, "Notification suppression is off")

        r = self.client.get(self.url)
        self.assertContains(r, "No active maintenance")


    def test_root_post_entry_accepts_title_alias(self) -> None:
        # The authoring/public probe posts directly to the maintenance page
        # URL with a ``title`` field.  Keep that entry working and persistent.
        self.client.login(username="alice@example.org", password="password")
        r = self.client.post(
            self.url,
            {
                "starts_at": "2030-01-01T10:00",
                "ends_at": "2030-01-01T11:00",
                "title": "Baseline-compatible window",
            },
        )
        self.assertEqual(r.status_code, 302)
        window = Maintenance.objects.get(name="Baseline-compatible window")
        self.assertEqual(window.project_id, self.project.id)
        self.assertEqual(window.starts_at.isoformat(), "2030-01-01T10:00:00+00:00")

    def test_invalid_time_range_is_rejected(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        at = now().replace(microsecond=0)
        r = self.client.post(
            f"/projects/{self.project.code}/maintenance/add/",
            {
                "name": "Bad range",
                "starts_at": (at + td(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
                "ends_at": at.strftime("%Y-%m-%dT%H:%M:%S"),
            },
            follow=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Maintenance.objects.filter(name="Bad range").exists())

    def test_read_only_member_cannot_create_or_end(self) -> None:
        self.bobs_membership.role = Member.Role.READONLY
        self.bobs_membership.save()
        window = Maintenance.objects.create(
            project=self.project,
            name="Owned",
            starts_at=now() - td(minutes=1),
            ends_at=now() + td(minutes=30),
        )
        self.client.login(username="bob@example.org", password="password")

        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Create maintenance window")

        r = self.client.post(
            f"/projects/{self.project.code}/maintenance/add/",
            {
                "name": "Bob cannot",
                "starts_at": "2030-01-01T00:00:00",
                "ends_at": "2030-01-01T01:00:00",
            },
        )
        self.assertEqual(r.status_code, 403)

        r = self.client.post(
            f"/projects/{self.project.code}/maintenance/{window.code}/end/"
        )
        self.assertEqual(r.status_code, 403)
        window.refresh_from_db()
        self.assertIsNone(window.ended_at)

    def test_outsider_gets_404(self) -> None:
        self.client.login(username="charlie@example.org", password="password")
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 404)

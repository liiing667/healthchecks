from __future__ import annotations

from datetime import timedelta as td
from unittest.mock import patch

from django.utils.timezone import now

from hc.api.maintenance import (
    active_project_codes,
    covering_maintenance,
    maintenance_summary,
)
from hc.api.management.commands.sendalerts import notify
from hc.api.models import Channel, Check, Flip, Maintenance
from hc.test import BaseTestCase


class MaintenanceServiceTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.at = now().replace(microsecond=0)

    def test_window_covers_interval_and_returns_remaining(self) -> None:
        window = Maintenance.objects.create(
            project=self.project,
            name="Upgrade",
            starts_at=self.at - td(minutes=10),
            ends_at=self.at + td(minutes=20),
            created_by=self.alice,
        )

        self.assertTrue(window.is_active(self.at))
        self.assertEqual(window.remaining_seconds(self.at), 20 * 60)
        covered = covering_maintenance(self.project.id, self.at)
        self.assertEqual(covered.pk, window.pk)

        summary = maintenance_summary(self.project, self.at)
        self.assertTrue(summary["active"])
        self.assertEqual(summary["remaining_seconds"], 20 * 60)
        self.assertIn(str(self.project.code), active_project_codes(self.at))

    def test_early_end_releases_project_immediately(self) -> None:
        window = Maintenance.objects.create(
            project=self.project,
            name="Upgrade",
            starts_at=self.at - td(minutes=10),
            ends_at=self.at + td(minutes=30),
        )

        self.assertTrue(window.end_early(at=self.at))
        window.refresh_from_db()

        self.assertIsNotNone(window.ended_at)
        self.assertFalse(window.is_active(self.at))
        self.assertIsNone(covering_maintenance(self.project.id, self.at + td(seconds=1)))
        self.assertNotIn(str(self.project.code), active_project_codes(self.at))

        summary = maintenance_summary(self.project, self.at)
        self.assertFalse(summary["active"])

    def test_overlapping_windows_union_and_one_early_end_keeps_other(self) -> None:
        first = Maintenance.objects.create(
            project=self.project,
            name="First",
            starts_at=self.at - td(minutes=10),
            ends_at=self.at + td(minutes=10),
        )
        second = Maintenance.objects.create(
            project=self.project,
            name="Second",
            starts_at=self.at - td(minutes=5),
            ends_at=self.at + td(minutes=25),
        )

        summary = maintenance_summary(self.project, self.at)
        self.assertTrue(summary["active"])
        self.assertEqual(len(summary["windows"]), 2)
        self.assertEqual(summary["remaining_seconds"], 25 * 60)

        first.end_early(at=self.at)
        summary = maintenance_summary(self.project, self.at)
        self.assertTrue(summary["active"])
        self.assertEqual(len(summary["windows"]), 1)
        self.assertEqual(summary["windows"][0]["code"], str(second.code))

        # An event after the first window's original end is still covered by
        # the overlapping second window.
        later = self.at + td(minutes=20)
        covered = covering_maintenance(self.project.id, later)
        self.assertEqual(covered.pk, second.pk)

        second.end_early(at=later)
        self.assertIsNone(covering_maintenance(self.project.id, later + td(seconds=1)))
        self.assertNotIn(str(self.project.code), active_project_codes(later + td(seconds=1)))

    def test_faulty_clock_cannot_permanently_silence_future_faults(self) -> None:
        # The scheduled interval is 10:00-11:00.  A faulty clock records an
        # early end at 09:00 (before the window starts).  The effective end is
        # clamped to that timestamp, so later real events are not covered.
        window = Maintenance.objects.create(
            project=self.project,
            name="Clock drill",
            starts_at=self.at.replace(hour=10, minute=0),
            ends_at=self.at.replace(hour=11, minute=0),
        )
        faulty_now = self.at.replace(hour=9, minute=0)
        window.end_early(at=faulty_now)
        window.refresh_from_db()

        self.assertEqual(window.ended_at, faulty_now)
        failure_time = self.at.replace(hour=10, minute=30)
        self.assertIsNone(covering_maintenance(self.project.id, failure_time))

        # A later failure creates a fresh transition and must not be suppressed.
        check = Check.objects.create(project=self.project, name="clock-check")
        channel = Channel.objects.create(project=self.project, kind="webhook")
        channel.checks.add(check)
        flip = Flip.objects.create(
            owner=check,
            created=failure_time,
            old_status="up",
            new_status="down",
            reason="fail",
        )

        with patch("hc.api.models.Channel.transport") as transport:
            transport.is_noop.return_value = False
            result = notify(flip)

        self.assertNotIn("suppressed", result or "")
        transport.notify.assert_called_once()


class MaintenanceWorkerTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.check = Check.objects.create(
            project=self.project, name="api-demo", status="up"
        )
        self.channel = Channel.objects.create(project=self.project, kind="webhook")
        self.channel.checks.add(self.check)

    def test_worker_suppresses_window_flip_but_processes_later_flip(self) -> None:
        at = now().replace(microsecond=0)
        window = Maintenance.objects.create(
            project=self.project,
            name="Worker drill",
            starts_at=at - td(minutes=5),
            ends_at=at + td(minutes=30),
        )

        suppressed_flip = Flip.objects.create(
            owner=self.check,
            created=at,
            old_status="up",
            new_status="down",
            reason="fail",
        )

        with patch("hc.api.models.Channel.transport") as transport:
            transport.is_noop.return_value = False
            result = notify(suppressed_flip)

        self.assertIsNotNone(result)
        self.assertIn("suppressed by maintenance", result)
        transport.notify.assert_not_called()
        self.assertEqual(suppressed_flip.select_channels(), [])

        # End the window early and simulate a new real failure transition.
        window.end_early(at=at + td(minutes=1))
        recovered_at = at + td(minutes=2)
        later_flip = Flip.objects.create(
            owner=self.check,
            created=recovered_at,
            old_status="up",
            new_status="down",
            reason="fail",
        )

        with patch("hc.api.models.Channel.transport") as transport:
            transport.is_noop.return_value = False
            result = notify(later_flip)

        self.assertIsNotNone(result)
        self.assertIn("webhook) OK", result)
        transport.notify.assert_called_once()
        self.assertEqual(self.channel.notification_set.count(), 1)

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock, patch

from django.utils.timezone import now

from hc.api.management.commands.sendalerts import notify
from hc.api.models import (
    Channel,
    Check,
    Flip,
    Notification,
    NotificationDelivery,
)
from hc.lib.curl import CurlError
from hc.test import BaseTestCase


class WebhookPatchDeliveryTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.check = Check.objects.create(project=self.project)
        self.flip = Flip.objects.create(
            owner=self.check,
            created=now(),
            old_status="new",
            new_status="down",
            reason="timeout",
        )
        self.value = json.dumps(
            {
                "method_down": "PATCH",
                "url_down": "http://example.org/down",
                "body_down": "down body",
                "headers_down": {"X-Test": "yes"},
                "method_up": "GET",
                "url_up": "",
                "body_up": "",
                "headers_up": {},
            }
        )
        self.channel = Channel.objects.create(
            project=self.project, kind="webhook", value=self.value
        )
        self.channel.checks.add(self.check)
        self.notification = Notification.objects.create(
            channel=self.channel,
            owner=self.check,
            check_status="down",
            error="Sending",
        )

    def make_delivery(self, **overrides: object) -> NotificationDelivery:
        spec = {
            "method": "PATCH",
            "url": "http://persisted.example/patch",
            "body": "persisted body",
            "headers": {"X-Persisted": "1"},
        }
        defaults: dict[str, Any] = {
            "channel": self.channel,
            "notification": self.notification,
            "owner": self.check,
            "flip": self.flip,
            "check_status": "down",
            "method": "PATCH",
            "spec": spec,
            "status": NotificationDelivery.Status.PENDING,
        }
        defaults.update(overrides)
        return NotificationDelivery.objects.create(**defaults)

    @patch("hc.api.transports.curl.request", autospec=True)
    def test_sendalerts_schedules_pending_patch_recovery(self, mock_request: Mock) -> None:
        mock_request.return_value.status_code = 202

        logs = notify(self.flip)

        self.assertIsNotNone(logs)
        delivery = NotificationDelivery.objects.get()
        self.assertEqual(delivery.method, "PATCH")
        self.assertEqual(delivery.status, NotificationDelivery.Status.SUCCEEDED)
        self.assertEqual(delivery.spec["method"], "PATCH")
        mock_request.assert_called_once()
        self.assertEqual(mock_request.call_args.args[0], "patch")

    @patch("hc.api.transports.curl.request", autospec=True)
    def test_restart_replay_uses_persisted_patch_spec_and_does_not_resend_success(
        self, mock_request: Mock
    ) -> None:
        mock_request.return_value.status_code = 204
        delivery = self.make_delivery(status=NotificationDelivery.Status.SENDING)

        processed = NotificationDelivery.recover_pending()

        self.assertEqual(processed, 1)
        mock_request.assert_called_once()
        args, kwargs = mock_request.call_args
        self.assertEqual(args, ("patch", "http://persisted.example/patch"))
        self.assertEqual(kwargs["data"], b"persisted body")
        self.assertEqual(kwargs["headers"], {"X-Persisted": "1"})

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SUCCEEDED)
        self.assertEqual(delivery.attempts, 1)

        # A confirmed delivery must not be replayed after another restart.
        self.make_delivery(status=NotificationDelivery.Status.SUCCEEDED)
        self.assertEqual(NotificationDelivery.recover_pending(), 0)
        self.assertEqual(mock_request.call_count, 1)

    def test_channel_deletion_removes_pending_patch_task(self) -> None:
        delivery = self.make_delivery()
        delivery_code = delivery.code

        self.channel.delete()

        self.assertFalse(NotificationDelivery.objects.filter(code=delivery_code).exists())
        self.assertEqual(NotificationDelivery.objects.count(), 0)

    @patch("hc.api.models.statsd")
    @patch("hc.api.transports.curl.request", autospec=True)
    def test_network_retries_emit_one_final_network_metric(
        self, mock_request: Mock, mock_statsd: Mock
    ) -> None:
        mock_request.side_effect = CurlError("Connection timed out")
        delivery = self.make_delivery()

        error = delivery.dispatch()

        self.assertEqual(error, "Connection timed out")
        self.assertEqual(mock_request.call_count, 3)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.FAILED)
        self.assertEqual(delivery.error_kind, "network")

        metric_names = [call.args[0] for call in mock_statsd.incr.call_args_list]
        self.assertIn("hc.notifications.webhook.patch.send", metric_names)
        network_metrics = [name for name in metric_names if "network" in name]
        self.assertEqual(
            network_metrics,
            ["hc.notifications.webhook.patch.network_failure"],
        )

    @patch("hc.api.models.statsd")
    @patch("hc.api.transports.curl.request", autospec=True)
    def test_http_404_is_classified_as_config_error_after_retries(
        self, mock_request: Mock, mock_statsd: Mock
    ) -> None:
        mock_request.return_value = Mock(status_code=404)
        delivery = self.make_delivery()

        error = delivery.dispatch()

        self.assertEqual(error, "Received status code 404")
        self.assertEqual(mock_request.call_count, 3)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.FAILED)
        self.assertEqual(delivery.error_kind, "config")

        metric_names = [call.args[0] for call in mock_statsd.incr.call_args_list]
        self.assertIn("hc.notifications.webhook.patch.config_error", metric_names)
        self.assertNotIn("hc.notifications.webhook.patch.network_failure", metric_names)

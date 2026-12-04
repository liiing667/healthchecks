from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from hc.api.models import NotificationDelivery


class Command(BaseCommand):
    help = "Recover pending durable webhook PATCH deliveries."

    def handle(self, *args: Any, **options: Any) -> None:
        processed = NotificationDelivery.recover_pending(method="PATCH")
        self.stdout.write(f"Recovered {processed} pending PATCH delivery(s)")

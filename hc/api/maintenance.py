from __future__ import annotations

from datetime import datetime
from typing import Any

from django.db.models import Q
from django.utils.timezone import now

from hc.api.models import Maintenance


def active_maintenances(project_id: int, at: datetime | None = None):
    """Return windows that are active for a project at ``at``."""
    at = at or now()
    return (
        Maintenance.objects.filter(project_id=project_id, starts_at__lte=at)
        .filter(
            Q(ended_at__isnull=True, ends_at__gt=at)
            | Q(ended_at__gt=at)
        )
        .order_by("ends_at", "id")
    )


def covering_maintenance(
    project_id: int, when: datetime | None = None
) -> Maintenance | None:
    """Return a window covering an event timestamp.

    This is intentionally based on the event/flip time rather than the worker
    processing time.  A notification triggered inside a window stays suppressed
    even if the worker is slightly delayed.  The effective end respects early
    termination, so a failure after an early end is never covered.
    """
    when = when or now()
    candidates = Maintenance.objects.filter(
        project_id=project_id, starts_at__lte=when
    ).order_by("-starts_at", "-id")

    for window in candidates:
        if when < window.effective_end(when):
            return window
    return None


def maintenance_for_flip(flip: Any) -> Maintenance | None:
    """Return the maintenance window covering a Flip's status transition."""
    return covering_maintenance(flip.owner.project_id, flip.created)


def serialize_maintenance(window: Maintenance, at: datetime | None = None) -> dict[str, Any]:
    at = at or now()
    return {
        "code": str(window.code),
        "name": window.name,
        "starts_at": window.starts_at.isoformat(),
        "ends_at": window.ends_at.isoformat(),
        "effective_ends_at": window.effective_end(at).isoformat(),
        "ended_at": window.ended_at.isoformat() if window.ended_at else None,
        "active": window.is_active(at),
        "remaining_seconds": window.remaining_seconds(at),
    }


def maintenance_summary(project: Any, at: datetime | None = None) -> dict[str, Any]:
    """Build the JSON/context summary used by pages and polling endpoints."""
    at = at or now()
    active = list(active_maintenances(project.id, at))

    if active:
        starts = [window.starts_at for window in active]
        ends = [window.effective_end(at) for window in active]
        # Overlapping windows form one suppression union.  The page countdown
        # follows the latest effective end; each window still has its own
        # early-end action in the management table.
        primary = max(active, key=lambda w: w.effective_end(at))
        latest_end = max(ends)
        return {
            "active": True,
            "project_code": str(project.code),
            "code": str(primary.code),
            "name": primary.name,
            "starts_at": min(starts).isoformat(),
            "ends_at": latest_end.isoformat(),
            "remaining_seconds": max(0, int((latest_end - at).total_seconds())),
            "windows": [serialize_maintenance(w, at) for w in active],
        }

    upcoming = list(
        Maintenance.objects.filter(project_id=project.id, starts_at__gt=at)
        .order_by("starts_at")[:5]
    )
    recent = list(
        Maintenance.objects.filter(project_id=project.id)
        .exclude(ended_at__isnull=True, ends_at__gt=at)
        .order_by("-starts_at")[:10]
    )
    return {
        "active": False,
        "project_code": str(project.code),
        "code": None,
        "name": "",
        "starts_at": None,
        "ends_at": None,
        "remaining_seconds": 0,
        "windows": [serialize_maintenance(w, at) for w in upcoming + recent],
        "upcoming": [serialize_maintenance(w, at) for w in upcoming],
        "recent": [serialize_maintenance(w, at) for w in recent],
    }


def active_project_ids(at: datetime | None = None) -> set[int]:
    at = at or now()
    return set(
        Maintenance.objects.filter(starts_at__lte=at)
        .filter(Q(ended_at__isnull=True, ends_at__gt=at) | Q(ended_at__gt=at))
        .values_list("project_id", flat=True)
    )


def active_project_codes(at: datetime | None = None) -> set[str]:
    at = at or now()
    return {
        str(code)
        for code in Maintenance.objects.filter(starts_at__lte=at)
        .filter(Q(ended_at__isnull=True, ends_at__gt=at) | Q(ended_at__gt=at))
        .values_list("project__code", flat=True)
    }

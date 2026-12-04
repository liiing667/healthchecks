"""Atomic, idempotent batch import of check definitions into a project.

The import pipeline has three stages:

1. Parse the versioned JSON document (``{"checks": [...]}``).
2. Validate every definition *before* any write: slug identity, the real
   cron/OnCalendar/timezone validators used by the web/API forms, and channel
   references resolved inside the target project only.
3. Publish the whole batch inside a single transaction with a conflict
   policy (``skip`` or ``update``), a durable ``ImportBatch`` identity and
   per-item results.

Re-submitting the same batch key replays the stored result; re-importing the
same slugs with the ``skip`` policy is a no-op. A failed batch keeps its
payload and can be retried through ``retry_batch``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from django.contrib.auth.models import User
from django.db import transaction
from django.utils.text import slugify
from django.utils.timezone import now
from pydantic import ValidationError as PydanticValidationError

from hc.api.models import Channel, Check, ImportBatch, Project
from hc.api.views import Spec, _update, format_first_error

logger = logging.getLogger(__name__)

POLICY_SKIP = "skip"
POLICY_UPDATE = "update"
VALID_POLICIES = (POLICY_SKIP, POLICY_UPDATE)

# Sanity bound so a single upload cannot exhaust request/DB resources.
MAX_ITEMS = 500


class ImportDocumentError(ValueError):
    """The uploaded document is not a usable JSON import document."""


@dataclass
class PlannedItem:
    index: int
    raw: dict[str, Any]
    spec: Spec
    slug: str
    # None means the document did not reference channels (leave untouched).
    channels: list[Channel] | None
    existing: Check | None
    action: str  # "created" | "updated" | "skipped"


@dataclass
class ImportPlan:
    items: list[PlannedItem] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors

    @property
    def summary(self) -> dict[str, int]:
        return {
            "total": len(self.items) + len(self.errors),
            "created": sum(1 for i in self.items if i.action == "created"),
            "updated": sum(1 for i in self.items if i.action == "updated"),
            "skipped": sum(1 for i in self.items if i.action == "skipped"),
            "errors": len(self.errors),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "items": [
                {
                    "index": item.index,
                    "slug": item.slug,
                    "name": item.spec.name or "",
                    "action": item.action,
                    "channels": [c.name or c.kind for c in (item.channels or [])],
                }
                for item in self.items
            ],
            "errors": self.errors,
        }


def parse_document(raw: bytes | str | dict[str, Any]) -> dict[str, Any]:
    """Parse and minimally shape-check an import document."""
    if isinstance(raw, dict):
        doc = raw
    else:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            doc = json.loads(text)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ImportDocumentError(f"Invalid JSON document: {exc}") from exc

    if not isinstance(doc, dict):
        raise ImportDocumentError("Import document must be a JSON object.")

    # Accept an optional wrapped envelope: {"document": {"checks": [...]}}.
    if "checks" not in doc and isinstance(doc.get("document"), dict):
        doc = doc["document"]

    checks = doc.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ImportDocumentError(
            "Import document must contain a non-empty 'checks' list."
        )
    if len(checks) > MAX_ITEMS:
        raise ImportDocumentError(f"At most {MAX_ITEMS} checks can be imported per batch.")
    return doc


def extract_options(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract envelope-level options from a parsed document."""
    policy = str(
        doc.get("conflict") or doc.get("on_conflict") or POLICY_SKIP
    ).strip().lower()
    if policy not in VALID_POLICIES:
        raise ImportDocumentError(
            f"Invalid conflict policy '{policy}'. Use 'skip' or 'update'."
        )

    batch_key = str(
        doc.get("batch_id")
        or doc.get("idempotency_key")
        or doc.get("batch_key")
        or ""
    ).strip()[:128]

    return {
        "policy": policy,
        "batch_key": batch_key,
        "dry_run": bool(doc.get("dry_run") or doc.get("preview")),
        "source_name": str(doc.get("source") or doc.get("filename") or "")[:255],
        "default_all_channels": bool(
            doc.get("assign_all_channels") or doc.get("default_channels")
        ),
    }


def _normalize_item(item: Any) -> dict[str, Any]:
    """Return a copy of one definition with channels normalized to a string."""
    if not isinstance(item, dict):
        return {}
    data = dict(item)
    channels = data.get("channels")
    if isinstance(channels, (list, tuple)):
        data["channels"] = ",".join(str(part).strip() for part in channels if str(part).strip())
    return data


def resolve_channels(
    project: Project, channels_spec: str | None
) -> tuple[list[Channel] | None, str | None]:
    """Resolve a channel reference string inside the target project only.

    Mirrors the semantics of ``hc.api.views._update``: ``None`` means the
    channel set is unspecified, ``"*"`` means all project channels, ``""``
    means no channels, and otherwise a comma-separated list of channel codes
    or names. Any reference that does not resolve to exactly one channel in
    this project is an error (this is what prevents cross-project/mislinked
    channels).
    """
    if channels_spec is None:
        return None, None
    if channels_spec == "*":
        return list(Channel.objects.filter(project=project)), None
    if channels_spec == "":
        return [], None

    available = list(Channel.objects.filter(project=project))
    resolved: set[Channel] = set()
    for identifier in channels_spec.split(","):
        if identifier == "":
            return None, "empty channel identifier"
        matches = [c for c in available if str(c.code) == identifier or c.name == identifier]
        if len(matches) == 0:
            return None, f"invalid channel identifier: {identifier}"
        if len(matches) > 1:
            return None, f"non-unique channel identifier: {identifier}"
        resolved.add(matches[0])
    return list(resolved), None


def _effective_slug(spec: Spec) -> str:
    if spec.slug:
        return spec.slug
    # The API auto-generates slugs from names for v1/v2 clients; the import
    # uses the same ASCII slugification for its conflict identity.
    return slugify(spec.name or "")


def build_plan(
    project: Project,
    document: dict[str, Any],
    policy: str = POLICY_SKIP,
    *,
    default_all_channels: bool = False,
) -> ImportPlan:
    """Validate the whole document and classify each item against current state.

    This performs no writes. All domain validation (slug pattern, schedule
    semantics, timezone, numeric bounds, channel ownership) happens here so a
    failing batch can be rejected before the single publish transaction.
    """
    plan = ImportPlan()
    seen_slugs: set[str] = set()

    for index, raw_item in enumerate(document.get("checks", [])):
        raw = _normalize_item(raw_item)
        label = f"checks[{index}]"
        if not raw:
            plan.errors.append(
                {"index": index, "slug": "", "message": f"{label}: definition must be an object"}
            )
            continue

        try:
            spec = Spec.model_validate(raw, strict=True)
        except PydanticValidationError as exc:
            message = format_first_error(exc)
            plan.errors.append(
                {
                    "index": index,
                    "slug": str(raw.get("slug") or ""),
                    "message": f"{label}: {message}",
                }
            )
            continue

        slug = _effective_slug(spec)
        if not slug:
            plan.errors.append(
                {
                    "index": index,
                    "slug": str(spec.slug or ""),
                    "message": (
                        f"{label}: a valid slug is required "
                        "(provide 'slug' or an ASCII 'name')"
                    ),
                }
            )
            continue

        if slug in seen_slugs:
            plan.errors.append(
                {
                    "index": index,
                    "slug": slug,
                    "message": f"{label}: duplicate slug '{slug}' within the import document",
                }
            )
            continue
        seen_slugs.add(slug)

        channels_spec = spec.channels
        if channels_spec is None and default_all_channels:
            channels_spec = "*"
            spec.channels = "*"

        channels, channel_error = resolve_channels(project, channels_spec)
        if channel_error is not None:
            plan.errors.append(
                {
                    "index": index,
                    "slug": slug,
                    "message": f"{label}: channel reference error: {channel_error}",
                }
            )
            continue

        existing = Check.objects.filter(project=project, slug=slug).order_by("id").first()
        if existing is not None and policy == POLICY_SKIP:
            action = "skipped"
        elif existing is not None:
            action = "updated"
        else:
            action = "created"

        plan.items.append(
            PlannedItem(
                index=index,
                raw=raw,
                spec=spec,
                slug=slug,
                channels=channels,
                existing=existing,
                action=action,
            )
        )

    return plan


def _channel_labels(check: Check) -> list[str]:
    return [c.name or c.kind for c in check.channel_set.all()]


def _apply_planned_item(project: Project, item: PlannedItem, policy: str) -> dict[str, Any]:
    if item.existing is not None and policy == POLICY_SKIP:
        check = item.existing
        return {
            "index": item.index,
            "slug": item.slug,
            "name": check.name,
            "action": "skipped",
            "check_code": str(check.code),
            "check_url": check.details_url(),
            "channels": _channel_labels(check),
            "error": None,
        }

    check = item.existing or Check(project=project)
    # The effective slug is the batch identity; make sure the spec carries it
    # so _update persists it (v3 Spec does not auto-generate slugs).
    item.spec.slug = item.slug
    # Reuse the API's domain writer: field assignment, schedule validation
    # already done, save (insert or partial update) and M2M channel set.
    _update(check, item.spec, 3)

    action = "updated" if item.existing is not None else "created"
    return {
        "index": item.index,
        "slug": item.slug,
        "name": check.name,
        "action": action,
        "check_code": str(check.code),
        "check_url": check.details_url(),
        "channels": _channel_labels(check),
        "error": None,
    }


def _batch_kwargs(
    *,
    project: Project,
    user: User | None,
    document: dict[str, Any],
    policy: str,
    batch_key: str,
    source_name: str,
) -> dict[str, Any]:
    return {
        "project": project,
        "created_by": user if isinstance(user, User) and user.pk else None,
        "batch_key": batch_key,
        "source_name": source_name,
        "conflict_policy": policy,
        "payload": document,
    }


def _record_failed_batch(
    *,
    project: Project,
    user: User | None,
    document: dict[str, Any],
    result: list[dict[str, Any]],
    policy: str,
    batch_key: str,
    source_name: str,
    prior: ImportBatch | None,
    error: str = "",
) -> ImportBatch:
    """Persist a failed batch in its own (already rolled-back) transaction."""
    kwargs = _batch_kwargs(
        project=project,
        user=user,
        document=document,
        policy=policy,
        batch_key=batch_key,
        source_name=source_name,
    )
    if prior is not None:
        batch = prior
        for key, value in kwargs.items():
            setattr(batch, key, value)
        batch.status = ImportBatch.Status.FAILED
        batch.total = len(result)
        batch.created_count = 0
        batch.updated_count = 0
        batch.skipped_count = 0
        batch.result = result
        batch.error = error or "Import validation failed"
        batch.applied_at = None
        batch.save()
        return batch

    return ImportBatch.objects.create(
        status=ImportBatch.Status.FAILED,
        total=len(result),
        result=result,
        error=error or "Import validation failed",
        **kwargs,
    )


def import_document(
    *,
    project: Project,
    user: User | None,
    document: dict[str, Any],
    policy: str = POLICY_SKIP,
    batch_key: str = "",
    source_name: str = "",
    default_all_channels: bool = False,
    existing_batch: ImportBatch | None = None,
) -> ImportBatch:
    """Validate and publish one import document atomically.

    Returns the persisted ``ImportBatch``. A failed batch is returned with
    ``status=failed`` (and no check/channel changes are committed); the caller
    maps it to an HTTP error response.
    """
    if policy not in VALID_POLICIES:
        raise ImportDocumentError(f"Invalid conflict policy '{policy}'.")

    batch_key = (batch_key or "").strip()[:128]

    prior = existing_batch
    if prior is None and batch_key:
        prior = ImportBatch.objects.filter(project=project, batch_key=batch_key).first()
        if prior is not None and prior.status == ImportBatch.Status.APPLIED:
            # Same batch identity retried: return the stored, retryable result.
            prior.replayed = True  # type: ignore[attr-defined]
            return prior

    plan = build_plan(
        project, document, policy, default_all_channels=default_all_channels
    )

    if not plan.valid:
        return _record_failed_batch(
            project=project,
            user=user,
            document=document,
            result=plan.errors,
            policy=policy,
            batch_key=batch_key or (prior.batch_key if prior is not None else ""),
            source_name=source_name,
            prior=prior,
        )

    creates = sum(1 for item in plan.items if item.action == "created")
    if project.num_checks_available() < creates:
        message = (
            f"Project check limit reached: {creates} new check(s) requested but "
            f"only {project.num_checks_available()} slot(s) available."
        )
        return _record_failed_batch(
            project=project,
            user=user,
            document=document,
            result=[{"index": -1, "slug": "", "message": message}],
            policy=policy,
            batch_key=batch_key or (prior.batch_key if prior is not None else ""),
            source_name=source_name,
            prior=prior,
            error=message,
        )

    try:
        with transaction.atomic():
            # Serialize concurrent imports for this project. On PostgreSQL this
            # is a row lock on the project; on SQLite the IMMEDIATE transaction
            # mode already takes a database write lock.
            Project.objects.select_for_update().filter(pk=project.pk).first()

            outcomes = [
                _apply_planned_item(project, item, policy) for item in plan.items
            ]

            created = sum(1 for o in outcomes if o["action"] == "created")
            updated = sum(1 for o in outcomes if o["action"] == "updated")
            skipped = sum(1 for o in outcomes if o["action"] == "skipped")

            kwargs = _batch_kwargs(
                project=project,
                user=user,
                document=document,
                policy=policy,
                batch_key=batch_key or (prior.batch_key if prior is not None else ""),
                source_name=source_name,
            )
            if prior is not None:
                batch = prior
                for key, value in kwargs.items():
                    setattr(batch, key, value)
                batch.status = ImportBatch.Status.APPLIED
                batch.total = len(outcomes)
                batch.created_count = created
                batch.updated_count = updated
                batch.skipped_count = skipped
                batch.result = outcomes
                batch.error = ""
                batch.applied_at = now()
                batch.save()
            else:
                batch = ImportBatch.objects.create(
                    status=ImportBatch.Status.APPLIED,
                    total=len(outcomes),
                    created_count=created,
                    updated_count=updated,
                    skipped_count=skipped,
                    result=outcomes,
                    applied_at=now(),
                    **kwargs,
                )
    except Exception as exc:  # noqa: BLE001 - must roll back and record failure
        logger.exception("Check import batch failed for project %s", project.code)
        return _record_failed_batch(
            project=project,
            user=user,
            document=document,
            result=[{"index": -1, "slug": "", "message": str(exc)}],
            policy=policy,
            batch_key=batch_key or (prior.batch_key if prior is not None else ""),
            source_name=source_name,
            prior=prior,
            error=str(exc),
        )

    batch.replayed = False  # type: ignore[attr-defined]
    return batch


def retry_batch(batch: ImportBatch, user: User | None) -> ImportBatch:
    """Re-run a persisted (typically failed) batch from its stored payload."""
    document = batch.payload if isinstance(batch.payload, dict) else {}
    return import_document(
        project=batch.project,
        user=user,
        document=document,
        policy=batch.conflict_policy,
        batch_key=batch.batch_key,
        source_name=batch.source_name,
        existing_batch=batch,
    )

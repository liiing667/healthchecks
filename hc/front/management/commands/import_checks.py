from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from hc.accounts.models import Project
from hc.front import imports as import_svc


class Command(BaseCommand):
    help = "Import a batch of check definitions from a JSON configuration file."

    def add_arguments(self, parser):
        parser.add_argument("config", help="Path to the JSON import document.")
        parser.add_argument(
            "--project",
            help="Target project code (UUID). Overrides --owner/--project-name.",
        )
        parser.add_argument(
            "--owner",
            help="Owner email of the target project (used with --project-name).",
        )
        parser.add_argument(
            "--project-name",
            help="Target project name when resolving via --owner.",
        )
        parser.add_argument(
            "--conflict",
            choices=import_svc.VALID_POLICIES,
            default=import_svc.POLICY_SKIP,
            help="How to handle checks whose slug already exists (default: skip).",
        )
        parser.add_argument("--batch-key", default="", help="Idempotency batch key.")
        parser.add_argument(
            "--default-all-channels",
            action="store_true",
            help="Link all project channels for items without a channel reference.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate and print the plan without writing anything.",
        )

    def handle(self, *args, **options):
        config_path = Path(options["config"])
        try:
            raw = config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CommandError(f"Cannot read config file {config_path}: {exc}") from exc

        try:
            document = import_svc.parse_document(raw)
            envelope = import_svc.extract_options(document)
        except import_svc.ImportDocumentError as exc:
            raise CommandError(str(exc)) from exc

        project = self._resolve_project(options)
        policy = options["conflict"]
        batch_key = options["batch_key"] or envelope["batch_key"]
        default_all = options["default_all_channels"] or envelope["default_all_channels"]
        source_name = config_path.name

        if options["dry_run"]:
            plan = import_svc.build_plan(
                project, document, policy, default_all_channels=default_all
            )
            self.stdout.write(json.dumps(plan.to_dict(), indent=2, ensure_ascii=False))
            if not plan.valid:
                raise CommandError("Validation failed; no changes would be made.")
            self.stdout.write(self.style.SUCCESS("Dry-run validation passed."))
            return

        batch = import_svc.import_document(
            project=project,
            user=None,
            document=document,
            policy=policy,
            batch_key=batch_key,
            source_name=source_name,
            default_all_channels=default_all,
        )

        self.stdout.write(
            json.dumps(batch.to_dict(), indent=2, ensure_ascii=False, default=str)
        )

        if batch.status == import_svc.ImportBatch.Status.FAILED:
            raise CommandError(batch.error or "Import failed; project unchanged.")

        if getattr(batch, "replayed", False):
            self.stdout.write(
                self.style.WARNING(
                    f"Replayed existing batch {batch.code} "
                    "(same batch key); no checks were created or changed."
                )
            )
            return

        self.stdout.write(
            self.style.SUCCESS(
                f"Import batch {batch.code}: {batch.created_count} created, "
                f"{batch.updated_count} updated, {batch.skipped_count} skipped."
            )
        )

    def _resolve_project(self, options) -> Project:
        if options["project"]:
            try:
                code = UUID(options["project"])
            except ValueError as exc:
                raise CommandError("--project must be a UUID.") from exc
            try:
                return Project.objects.get(code=code)
            except Project.DoesNotExist as exc:
                raise CommandError(f"No project with code {code}.") from exc

        owner_email = options["owner"]
        if not owner_email:
            raise CommandError(
                "Provide --project <uuid> or --owner <email> [--project-name <name>]."
            )

        try:
            owner = User.objects.get(email=owner_email)
        except User.DoesNotExist as exc:
            raise CommandError(f"No user with email {owner_email}.") from exc

        projects = Project.objects.filter(owner=owner).order_by("created")
        if options["project_name"]:
            projects = projects.filter(name=options["project_name"])
        project = projects.first()
        if project is None:
            raise CommandError(
                f"No project found for owner {owner_email}"
                + (f" named {options['project_name']!r}." if options["project_name"] else ".")
            )
        return project

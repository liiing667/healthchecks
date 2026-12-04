from __future__ import annotations

import io
import json
import tempfile
from datetime import timedelta as td
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client

from hc.api.models import Channel, Check, ImportBatch
from hc.front import imports as import_svc
from hc.test import BaseTestCase


def import_url(project_code: object) -> str:
    return f"/projects/{project_code}/checks/import/"


def result_url(project_code: object, batch_code: object) -> str:
    return f"/projects/{project_code}/imports/{batch_code}/"


def make_channel(project, *, name: str, kind: str = "email", value: str | None = None) -> Channel:
    if value is None:
        if kind == "email":
            value = json.dumps({"value": f"{name.lower().replace(' ', '.')}@example.org"})
        elif kind == "webhook":
            value = json.dumps({"url": "https://example.com/hook", "method": "POST"})
        else:
            value = "{}"
    return Channel.objects.create(project=project, name=name, kind=kind, value=value)


class ImportChecksViewTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.login(username="alice@example.org", password="password")
        self.email_channel = make_channel(self.project, name="Email Ops", kind="email")
        self.webhook_channel = make_channel(
            self.project, name="Ops Webhook", kind="webhook"
        )

    def post_json(self, payload: dict, *, url: str | None = None):
        return self.client.post(
            url or import_url(self.project.code),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_get_import_page_renders_entry(self) -> None:
        response = self.client.get(import_url(self.project.code))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("data-import-form", body)
        self.assertIn("Import Checks", body)
        self.assertIn("Email Ops", body)

    def test_baseline_smoke_payload_from_authoring_probe(self) -> None:
        # This is the exact document used by the batch baseline probe.
        response = self.client.post(
            import_url(self.project.code),
            data=(
                '{"checks":[{"name":"Imported","kind":"simple",'
                '"timeout":3600,"grace":300}]}'
            ),
            content_type="application/json",
        )
        self.assertIn(response.status_code, (200, 201, 409))
        self.assertEqual(response.status_code, 201)

        check = Check.objects.get(project=self.project, slug="imported")
        self.assertEqual(check.name, "Imported")
        self.assertEqual(check.kind, "simple")
        self.assertEqual(check.timeout, td(seconds=3600))
        self.assertEqual(check.grace, td(seconds=300))

        batch = ImportBatch.objects.get(project=self.project)
        self.assertEqual(batch.status, ImportBatch.Status.APPLIED)
        self.assertEqual(batch.created_count, 1)
        self.assertEqual(batch.total, 1)

        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["batch"]["batch_id"], str(batch.code))
        self.assertEqual(data["batch"]["items"][0]["check_code"], str(check.code))

    def test_dry_run_preview_writes_nothing(self) -> None:
        payload = {
            "dry_run": True,
            "checks": [
                {"slug": "a", "name": "A", "timeout": 3600, "grace": 300},
                {"slug": "b", "name": "B", "schedule": "*/10 * * * *", "tz": "UTC"},
            ],
        }
        response = self.post_json(payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["plan"]["summary"]["created"], 2)
        self.assertEqual(Check.objects.filter(project=self.project).count(), 0)
        self.assertEqual(ImportBatch.objects.filter(project=self.project).count(), 0)

    def test_apply_creates_checks_and_links_referenced_channels(self) -> None:
        payload = {
            "batch_id": "demo-batch-1",
            "conflict": "skip",
            "checks": [
                {
                    "slug": "api-cron",
                    "name": "API cron",
                    "schedule": "*/5 * * * *",
                    "tz": "Asia/Shanghai",
                    "tags": "prod api",
                    "channels": [str(self.email_channel.code), self.webhook_channel.name],
                },
                {
                    "slug": "simple-all",
                    "name": "Simple all channels",
                    "timeout": 3600,
                    "grace": 600,
                    "channels": ["*"],
                },
                {"slug": "no-channels", "name": "No channels"},
            ],
        }
        response = self.post_json(payload)
        self.assertEqual(response.status_code, 201, response.content.decode())

        cron = Check.objects.get(project=self.project, slug="api-cron")
        self.assertEqual(cron.kind, "cron")
        self.assertEqual(cron.schedule, "*/5 * * * *")
        self.assertEqual(cron.tz, "Asia/Shanghai")
        self.assertEqual(cron.tags, "prod api")
        self.assertEqual(
            set(cron.channel_set.values_list("code", flat=True)),
            {self.email_channel.code, self.webhook_channel.code},
        )

        simple_all = Check.objects.get(project=self.project, slug="simple-all")
        self.assertEqual(
            set(simple_all.channel_set.values_list("code", flat=True)),
            {self.email_channel.code, self.webhook_channel.code},
        )

        no_channels = Check.objects.get(project=self.project, slug="no-channels")
        self.assertEqual(no_channels.channel_set.count(), 0)

        batch = ImportBatch.objects.get(project=self.project, batch_key="demo-batch-1")
        self.assertEqual(batch.created_count, 3)
        self.assertEqual(batch.skipped_count, 0)
        self.assertEqual(len(batch.result), 3)

    def test_invalid_cron_rejects_whole_batch_before_write(self) -> None:
        payload = {
            "checks": [
                {"slug": "good-one", "name": "Good", "timeout": 3600, "grace": 300},
                {"slug": "bad-cron", "name": "Bad", "schedule": "99 * * * *"},
            ],
        }
        response = self.post_json(payload)
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertIn("cron", data["errors"][0]["message"].lower())
        self.assertEqual(data["errors"][0]["index"], 1)

        # The valid sibling must not have been partially created.
        self.assertFalse(Check.objects.filter(project=self.project).exists())
        failed = ImportBatch.objects.filter(
            project=self.project, status=ImportBatch.Status.FAILED
        )
        self.assertTrue(failed.exists())

    def test_invalid_timezone_rejected(self) -> None:
        response = self.post_json(
            {"checks": [{"slug": "tz-bad", "name": "T", "tz": "Not/ATimezone"}]}
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Check.objects.filter(project=self.project).exists())

    def test_cross_project_channel_reference_rejected(self) -> None:
        foreign = make_channel(self.bobs_project, name="Bob Email", kind="email")

        response = self.post_json(
            {
                "checks": [
                    {
                        "slug": "wrong-channel",
                        "name": "Wrong",
                        "channels": [str(foreign.code)],
                    }
                ]
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("channel", response.json()["error"].lower())
        self.assertFalse(Check.objects.filter(project=self.project).exists())
        # The foreign channel itself is untouched and still belongs to Bob.
        self.assertEqual(Channel.objects.get(code=foreign.code).project, self.bobs_project)

    def test_unknown_channel_identifier_rejected(self) -> None:
        response = self.post_json(
            {"checks": [{"slug": "ghost-channel", "name": "G", "channels": ["nope"]}]}
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Check.objects.filter(project=self.project).exists())

    def test_duplicate_slug_inside_document_rejected(self) -> None:
        response = self.post_json(
            {
                "checks": [
                    {"slug": "dup", "name": "First"},
                    {"slug": "dup", "name": "Second"},
                ]
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Check.objects.filter(project=self.project).exists())

    def test_conflict_skip_then_update(self) -> None:
        existing = Check.objects.create(
            project=self.project,
            slug="svc",
            name="Old Name",
            kind="simple",
            timeout=td(hours=1),
            grace=td(hours=1),
        )

        skip_payload = {
            "conflict": "skip",
            "checks": [
                {"slug": "svc", "name": "New Name", "timeout": 7200, "grace": 300}
            ],
        }
        response = self.post_json(skip_payload)
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertEqual(response.json()["summary"]["skipped"], 1)
        existing.refresh_from_db()
        self.assertEqual(existing.name, "Old Name")
        self.assertEqual(existing.timeout, td(hours=1))

        update_payload = dict(skip_payload, conflict="update")
        response = self.post_json(update_payload)
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertEqual(response.json()["summary"]["updated"], 1)
        existing.refresh_from_db()
        self.assertEqual(existing.name, "New Name")
        self.assertEqual(existing.timeout, td(seconds=7200))
        self.assertEqual(existing.grace, td(seconds=300))
        # Still exactly one check with this slug.
        self.assertEqual(
            Check.objects.filter(project=self.project, slug="svc").count(), 1
        )

    def test_repeated_import_with_skip_creates_no_duplicates(self) -> None:
        payload = {
            "conflict": "skip",
            "checks": [
                {"slug": "repeat-a", "name": "A", "channels": [str(self.email_channel.code)]},
                {"slug": "repeat-b", "name": "B", "channels": [self.webhook_channel.name]},
            ],
        }
        for _ in range(3):
            response = self.post_json(payload)
            self.assertIn(response.status_code, (200, 201))

        self.assertEqual(Check.objects.filter(project=self.project).count(), 2)
        self.assertEqual(
            Check.objects.filter(project=self.project, slug="repeat-a").count(), 1
        )
        check_a = Check.objects.get(project=self.project, slug="repeat-a")
        self.assertEqual(
            list(check_a.channel_set.values_list("code", flat=True)),
            [self.email_channel.code],
        )

    def test_batch_key_replay_returns_same_result(self) -> None:
        payload = {
            "batch_id": "stable-key-42",
            "checks": [{"slug": "keyed", "name": "Keyed"}],
        }
        first = self.post_json(payload)
        self.assertEqual(first.status_code, 201)
        first_batch_id = first.json()["batch"]["batch_id"]

        second = self.post_json(payload)
        self.assertEqual(second.status_code, 200)
        data = second.json()
        self.assertTrue(data["replayed"])
        self.assertEqual(data["batch"]["batch_id"], first_batch_id)

        self.assertEqual(
            ImportBatch.objects.filter(
                project=self.project, batch_key="stable-key-42"
            ).count(),
            1,
        )
        self.assertEqual(Check.objects.filter(project=self.project).count(), 1)

    def test_mid_batch_failure_rolls_back_everything(self) -> None:
        document = {
            "checks": [
                {"slug": "rollback-0", "name": "Zero"},
                {"slug": "rollback-1", "name": "One"},
                {"slug": "rollback-2", "name": "Two"},
            ]
        }
        real_apply = import_svc._apply_planned_item

        def flaky(project, item, policy):
            if item.index == 1:
                raise RuntimeError("simulated mid-batch failure")
            return real_apply(project, item, policy)

        with patch("hc.front.imports._apply_planned_item", side_effect=flaky):
            batch = import_svc.import_document(
                project=self.project, user=self.alice, document=document
            )

        self.assertEqual(batch.status, ImportBatch.Status.FAILED)
        self.assertIn("simulated mid-batch failure", batch.error)
        # The first item's write was rolled back with the transaction.
        self.assertFalse(Check.objects.filter(project=self.project).exists())

    def test_result_page_visible_to_second_session_and_team_member(self) -> None:
        payload = {
            "batch_id": "witness-batch",
            "checks": [
                {
                    "slug": "witness-check",
                    "name": "Witness Check",
                    "schedule": "*/7 * * * *",
                    "tz": "UTC",
                    "channels": [str(self.email_channel.code)],
                }
            ],
        }
        response = self.post_json(payload)
        self.assertEqual(response.status_code, 201)
        batch_code = response.json()["batch"]["batch_id"]
        check = Check.objects.get(project=self.project, slug="witness-check")

        # First browser window: batch result page.
        result = self.client.get(result_url(self.project.code, batch_code))
        self.assertEqual(result.status_code, 200)
        body = result.content.decode()
        self.assertIn("data-import-result-page", body)
        self.assertIn("Witness Check", body)
        self.assertIn(str(check.code), body)

        # Second browser window: a brand-new session for the same owner.
        second_window = Client()
        self.assertTrue(second_window.login(username="alice@example.org", password="password"))
        listing = second_window.get(import_url(self.project.code).replace("checks/import/", "checks/"))
        self.assertEqual(listing.status_code, 200)
        self.assertIn("witness-check", listing.content.decode())

        details = second_window.get(f"/checks/{check.code}/details/")
        self.assertEqual(details.status_code, 200)
        details_body = details.content.decode()
        self.assertIn("witness-check", details_body)
        self.assertIn("Email Ops", details_body)

        result_second = second_window.get(result_url(self.project.code, batch_code))
        self.assertEqual(result_second.status_code, 200)
        self.assertIn("Witness Check", result_second.content.decode())

        # A team member (Bob, read/write regular member) sees the same result.
        bob_client = Client()
        self.assertTrue(bob_client.login(username="bob@example.org", password="password"))
        bob_listing = bob_client.get(f"/projects/{self.project.code}/checks/")
        self.assertEqual(bob_listing.status_code, 200)
        self.assertIn("witness-check", bob_listing.content.decode())
        bob_result = bob_client.get(result_url(self.project.code, batch_code))
        self.assertEqual(bob_result.status_code, 200)

    def test_anonymous_and_outside_user_are_rejected(self) -> None:
        anonymous = Client()
        response = anonymous.get(import_url(self.project.code))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

        charlie = Client()
        charlie.login(username="charlie@example.org", password="password")
        response = charlie.post(
            import_url(self.project.code),
            data=json.dumps({"checks": [{"slug": "x"}]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    def test_form_preview_then_apply_redirects_to_result(self) -> None:
        config = json.dumps(
            {"checks": [{"slug": "form-one", "name": "Form One", "timeout": 3600, "grace": 300}]}
        )
        preview = self.client.post(
            import_url(self.project.code),
            data={"stage": "preview", "config": config, "conflict": "skip"},
        )
        self.assertEqual(preview.status_code, 200)
        self.assertIn("Preview", preview.content.decode())
        self.assertIn("form-one", preview.content.decode())
        self.assertIn("1 to create", preview.content.decode())

        apply = self.client.post(
            import_url(self.project.code),
            data={"stage": "apply", "config": config, "conflict": "skip",
                  "batch_key": "form-batch"},
        )
        self.assertEqual(apply.status_code, 302)
        self.assertIn("/imports/", apply["Location"])

        follow = self.client.get(apply["Location"])
        self.assertEqual(follow.status_code, 200)
        self.assertIn("Form One", follow.content.decode())
        self.assertTrue(Check.objects.filter(slug="form-one").exists())

    def test_retry_failed_batch_view(self) -> None:
        # Persist a failed batch whose stored payload is actually valid.
        failed = ImportBatch.objects.create(
            project=self.project,
            created_by=self.alice,
            status=ImportBatch.Status.FAILED,
            conflict_policy="skip",
            total=1,
            payload={"checks": [{"slug": "retried", "name": "Retried"}]},
            result=[{"index": 0, "message": "simulated failure"}],
            error="simulated failure",
        )
        response = self.client.post(
            f"/projects/{self.project.code}/imports/{failed.code}/retry/"
        )
        self.assertEqual(response.status_code, 302)
        failed.refresh_from_db()
        self.assertEqual(failed.status, ImportBatch.Status.APPLIED)
        self.assertEqual(failed.created_count, 1)
        self.assertTrue(Check.objects.filter(project=self.project, slug="retried").exists())


class ImportCommandTestCase(BaseTestCase):
    def test_command_imports_config_file(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        config = {
            "batch_id": "cli-batch",
            "checks": [
                {"slug": "cli-check", "name": "CLI Check", "timeout": 3600, "grace": 300}
            ],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = str(Path(tmpdir) / "config.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(config, f)

            out = io.StringIO()
            call_command(
                "import_checks",
                path,
                "--project",
                str(self.project.code),
                "--conflict",
                "skip",
                stdout=out,
            )
            self.assertIn("cli-check", out.getvalue())
            self.assertTrue(
                Check.objects.filter(project=self.project, slug="cli-check").exists()
            )
            self.assertTrue(
                ImportBatch.objects.filter(project=self.project, batch_key="cli-batch").exists()
            )

            # Dry run on the same document must not write another batch.
            batches_before = ImportBatch.objects.filter(
                project=self.project, batch_key="cli-batch"
            ).count()
            out2 = io.StringIO()
            call_command(
                "import_checks",
                path,
                "--project",
                str(self.project.code),
                "--dry-run",
                stdout=out2,
            )
            self.assertIn("Dry-run validation passed", out2.getvalue())
            self.assertEqual(
                ImportBatch.objects.filter(
                    project=self.project, batch_key="cli-batch"
                ).count(),
                batches_before,
            )

from __future__ import annotations

from django.test import Client

from hc.accounts.models import Project
from hc.test import BaseTestCase


class WriteKeyRotationViewTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.settings_url = f"/projects/{self.project.code}/settings/"
        self.api_base = f"/projects/{self.project.code}/api-keys/write"
        self.client.force_login(self.alice)
        self.second_window = Client()
        self.second_window.force_login(self.alice)

    def test_settings_page_and_json_endpoints_share_same_rotation(self) -> None:
        rotate_response = self.client.post(
            f"{self.api_base}/rotate/", {"overlap_seconds": "300"}
        )
        self.assertEqual(rotate_response.status_code, 201, rotate_response.content)
        data = rotate_response.json()
        new_key = data["new_key"]
        rotation_id = data["rotation"]["id"]
        version = data["rotation"]["version"]
        self.assertEqual(version, 2)

        # BaseTestCase seeds the project with the legacy plain-text write key.
        old_key = "X" * 32
        self.assertIsNotNone(
            Project.objects.for_api_key(old_key, accept_rw=True, accept_ro=False)
        )
        self.assertIsNotNone(
            Project.objects.for_api_key(new_key, accept_rw=True, accept_ro=False)
        )

        page = self.second_window.get(f"{self.settings_url}?show_api_keys=1")
        self.assertEqual(page.status_code, 200, page.content[:1000])
        body = page.content.decode()
        self.assertIn('id="write-key-rotation"', body)
        self.assertIn(f"Rotation v{version} is in overlap", body)
        self.assertIn(rotation_id, body)
        self.assertIn(data["rotation"]["new_key_prefix"], body)
        self.assertNotIn(new_key, body)

        status = self.client.get(f"{self.api_base}/status/")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["rotation"]["status"], "pending")

        complete = self.client.post(
            self.settings_url,
            {"complete_write_rotation": "1", "rotation_id": rotation_id},
        )
        self.assertEqual(complete.status_code, 302)

        self.assertIsNone(
            Project.objects.for_api_key(old_key, accept_rw=True, accept_ro=False)
        )
        self.assertIsNotNone(
            Project.objects.for_api_key(new_key, accept_rw=True, accept_ro=False)
        )

        second_page = self.second_window.get(f"{self.settings_url}?show_api_keys=1")
        self.assertEqual(second_page.status_code, 200)
        second_body = second_page.content.decode()
        self.assertIn(f"Rotation v{version} completed", second_body)
        self.assertNotIn("Complete rotation", second_body)

        retry = self.client.post(
            f"{self.api_base}/complete/", {"rotation_id": rotation_id}
        )
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["rotation"]["status"], "completed")

        rollback = self.client.post(
            f"{self.api_base}/rollback/", {"rotation_id": rotation_id}
        )
        self.assertEqual(rollback.status_code, 409)
        self.assertIsNone(
            Project.objects.for_api_key(old_key, accept_rw=True, accept_ro=False)
        )

    def test_settings_form_rollback_is_visible_in_second_window(self) -> None:
        rotate = self.client.post(f"{self.api_base}/rotate/", {"overlap_seconds": "300"})
        rotation_id = rotate.json()["rotation"]["id"]
        new_key = rotate.json()["new_key"]
        old_key = "X" * 32

        rollback = self.client.post(
            self.settings_url,
            {"rollback_write_rotation": "1", "rotation_id": rotation_id},
        )
        self.assertEqual(rollback.status_code, 302)

        self.assertIsNotNone(
            Project.objects.for_api_key(old_key, accept_rw=True, accept_ro=False)
        )
        self.assertIsNone(
            Project.objects.for_api_key(new_key, accept_rw=True, accept_ro=False)
        )

        second_page = self.second_window.get(f"{self.settings_url}?show_api_keys=1")
        self.assertEqual(second_page.status_code, 200)
        self.assertIn("Rotation v2 rolled back", second_page.content.decode())

    def test_form_start_shows_new_key_modal_once(self) -> None:
        form_response = self.client.post(
            self.settings_url, {"rotate_write_key": "1"}
        )
        self.assertEqual(form_response.status_code, 200)
        form_body = form_response.content.decode()
        self.assertIn('id="key-created-modal"', form_body)
        form_new_key = form_response.context["new_key"]
        self.assertTrue(form_new_key.startswith("hcw_"))
        self.assertIn(f"Rotation v2 is in overlap", form_body)
        self.assertIn(form_new_key, form_body)

    def test_readonly_member_cannot_rotate(self) -> None:
        self.bobs_membership.role = "r"
        self.bobs_membership.save()
        self.client.force_login(self.bob)

        response = self.client.post(f"{self.api_base}/rotate/", {"overlap_seconds": "300"})
        self.assertEqual(response.status_code, 403)

        page = self.client.get(self.settings_url)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('name="rotate_write_key"', page.content.decode())

    def test_public_write_api_accepts_rotation_keys_in_header_and_body(self) -> None:
        old_key = self.project.set_api_key()
        self.project.save(update_fields=["api_key"])

        rotate = self.client.post(
            f"{self.api_base}/rotate/", {"overlap_seconds": "300"}
        )
        self.assertEqual(rotate.status_code, 201, rotate.content)
        rotation_id = rotate.json()["rotation"]["id"]
        new_key = rotate.json()["new_key"]

        old_header = self.client.post(
            "/api/v2/checks/",
            {"name": "old-key deployment"},
            content_type="application/json",
            HTTP_X_API_KEY=old_key,
        )
        self.assertEqual(old_header.status_code, 201, old_header.content)

        old_body = self.client.post(
            "/api/v2/checks/",
            {"name": "old-key body carrier", "api_key": old_key},
            content_type="application/json",
        )
        self.assertEqual(old_body.status_code, 201, old_body.content)

        new_header = self.client.post(
            "/api/v2/checks/",
            {"name": "new-key deployment"},
            content_type="application/json",
            HTTP_X_API_KEY=new_key,
        )
        self.assertEqual(new_header.status_code, 201, new_header.content)

        complete = self.client.post(
            f"{self.api_base}/complete/", {"rotation_id": rotation_id}
        )
        self.assertEqual(complete.status_code, 200, complete.content)

        retired_header = self.client.post(
            "/api/v2/checks/",
            {"name": "old-key after completion"},
            content_type="application/json",
            HTTP_X_API_KEY=old_key,
        )
        self.assertEqual(retired_header.status_code, 401)

        retired_body = self.client.post(
            "/api/v2/checks/",
            {"name": "old-body after completion", "api_key": old_key},
            content_type="application/json",
        )
        self.assertEqual(retired_body.status_code, 401)

        current_new = self.client.post(
            "/api/v2/checks/",
            {"name": "new-key after completion"},
            content_type="application/json",
            HTTP_X_API_KEY=new_key,
        )
        self.assertEqual(current_new.status_code, 201, current_new.content)

        settings_page = self.second_window.get(f"{self.settings_url}?show_api_keys=1")
        self.assertEqual(settings_page.status_code, 200)
        self.assertIn("Rotation v2 completed", settings_page.content.decode())

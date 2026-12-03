from __future__ import annotations

import base64
import json
import re
from datetime import timedelta as td

from django.utils.timezone import now

from hc.api.models import Channel, Check, Flip, Notification, Ping
from hc.front.views import (
    CHECK_EVENTS_PAGE_LIMIT,
    _decode_cursor,
    _encode_cursor,
    _event_key,
    _events_before_cursor,
)
from hc.test import BaseTestCase


def _extract_ping_numbers(html: str) -> list[int]:
    # log_row.html renders the ping sequence number in the first <td>.
    return [int(match) for match in re.findall(r"<tr[^>]*>\s*<td>(\d+)</td>", html)]


class CheckEventsTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.check = Check.objects.create(project=self.project, name="Alice")
        self.url = f"/checks/{self.check.code}/events/"

    def test_it_requires_authentication(self) -> None:
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 403)

    def test_it_checks_ownership(self) -> None:
        self.client.login(username="charlie@example.org", password="password")
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 404)

    def test_it_allows_team_access(self) -> None:
        Ping.objects.create(owner=self.check, n=1, ua="team-access")
        self.client.login(username="bob@example.org", password="password")
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "team-access")

    def test_it_allows_readonly_team_access(self) -> None:
        self.bobs_membership.role = "r"
        self.bobs_membership.save()
        Ping.objects.create(owner=self.check, n=1, ua="ro-access")

        self.client.login(username="bob@example.org", password="password")
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "ro-access")

    def test_it_handles_bad_uuid(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        r = self.client.get("/checks/not-uuid/events/")
        self.assertEqual(r.status_code, 404)

    def test_it_handles_missing_uuid(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(
            "/checks/6837d6ec-fc08-4da5-a67f-08a9ed1ccf62/events/"
        )
        self.assertEqual(r.status_code, 404)

    def test_it_returns_empty_list_message(self) -> None:
        # A successful request against a check without events must return an
        # explicit empty result, never a blank payload.
        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        doc = r.json()
        self.assertIn("not received any pings yet", doc["events"])
        self.assertFalse(doc["has_more"])
        self.assertIsNone(doc["next_cursor"])

    def test_it_returns_recent_events(self) -> None:
        p = Ping.objects.create(owner=self.check, n=1, ua="recent-ping")
        self.check.last_ping = p.created
        self.check.status = "up"
        self.check.save()

        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(self.url)
        doc = r.json()

        self.assertEqual(r.status_code, 200)
        self.assertIn("recent-ping", doc["events"])
        # The rendered fragment uses the same log table as the details page
        self.assertIn('id="log"', doc["events"])
        self.assertIn(f"/checks/{self.check.code}/log/", doc["events"])
        self.assertFalse(doc["has_more"])
        self.assertIsNone(doc["next_cursor"])

    def test_it_includes_all_event_kinds(self) -> None:
        ch = Channel(kind="email", project=self.project)
        ch.value = json.dumps({"value": "alice@example.org", "up": True, "down": True})
        ch.save()

        flip = Flip(owner=self.check, old_status="up", new_status="down")
        flip.created = now() - td(hours=2)
        flip.save()

        note = Notification(owner=self.check, channel=ch, check_status="down")
        note.created = now() - td(hours=1)
        note.save()

        ping = Ping.objects.create(owner=self.check, n=1)
        ping.created = now()
        ping.save()

        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(self.url)
        doc = r.json()

        # All three event kinds appear on the first page
        self.assertIn("label-success", doc["events"])
        self.assertIn("Sent an email", doc["events"])
        self.assertIn("up ➔ down", doc["events"])

    def test_it_rejects_invalid_cursor(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(self.url, {"cursor": "not-base64!!!"})
        self.assertEqual(r.status_code, 400)

    def test_it_rejects_cursor_with_bad_payload(self) -> None:
        self.client.login(username="alice@example.org", password="password")
        # Well-formed base64 but not a valid cursor payload
        bogus = base64.urlsafe_b64encode(b"garbage:9:9").decode()
        r = self.client.get(self.url, {"cursor": bogus})
        self.assertEqual(r.status_code, 400)

        # Valid shape but illegal rank
        bogus = base64.urlsafe_b64encode(b"1700000000.0:9:1").decode()
        r = self.client.get(self.url, {"cursor": bogus})
        self.assertEqual(r.status_code, 400)

    def test_http_pagination_returns_distinct_pages(self) -> None:
        total = CHECK_EVENTS_PAGE_LIMIT * 2 + 5
        for i in range(total):
            Ping.objects.create(owner=self.check, n=i + 1)

        self.client.login(username="alice@example.org", password="password")

        r = self.client.get(self.url)
        first = r.json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(first["has_more"])
        self.assertTrue(first["next_cursor"])

        # The same cursor always returns the same page (second tab,
        # re-login, page reload all see identical events).
        r_again = self.client.get(self.url, {"cursor": first["next_cursor"]})
        r_other_tab = self.client.get(self.url, {"cursor": first["next_cursor"]})
        self.assertEqual(r_again.json()["events"], r_other_tab.json()["events"])

        second = r_again.json()
        self.assertTrue(second["has_more"])

        # Rows from the two pages must not overlap
        first_nums = set(_extract_ping_numbers(first["events"]))
        second_nums = set(_extract_ping_numbers(second["events"]))
        self.assertTrue(first_nums.isdisjoint(second_nums))

        third = self.client.get(
            self.url, {"cursor": second["next_cursor"]}
        ).json()
        self.assertFalse(third["has_more"])
        self.assertIsNone(third["next_cursor"])

        third_nums = set(_extract_ping_numbers(third["events"]))
        self.assertEqual(
            first_nums | second_nums | third_nums, set(range(1, total + 1))
        )
        self.assertEqual(
            len(first_nums) + len(second_nums) + len(third_nums), total
        )

    def test_failed_load_is_not_reported_as_empty(self) -> None:
        # A malformed cursor must produce a 400, not a 200 with an
        # empty-list message: the client can therefore tell failures apart
        # from genuine "no events" responses.
        self.client.login(username="alice@example.org", password="password")
        r = self.client.get(self.url, {"cursor": "broken"})
        self.assertEqual(r.status_code, 400)

        # Whereas a genuinely empty event set is an explicit 200 result.
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertIn("not received any pings yet", r.json()["events"])

    def test_paging_past_the_end_returns_explicit_empty_page(self) -> None:
        ping = Ping.objects.create(owner=self.check, n=1)
        self.client.login(username="alice@example.org", password="password")

        first = self.client.get(self.url).json()
        self.assertIsNone(first["next_cursor"])

        # Reaching the end is still a successful, explicit empty result,
        # not an error and not a missing payload.
        # Build a cursor pointing at the single existing event.
        end_cursor = _encode_cursor(_event_key(ping))
        r = self.client.get(self.url, {"cursor": end_cursor})
        self.assertEqual(r.status_code, 200)
        doc = r.json()
        self.assertIn("not received any pings yet", doc["events"])
        self.assertFalse(doc["has_more"])
        self.assertIsNone(doc["next_cursor"])

    def test_exact_page_size_followed_by_explicit_empty_page(self) -> None:
        # Exactly one full page: has_more is True optimistically, and the
        # follow-up request resolves to an explicit successful empty page.
        for i in range(CHECK_EVENTS_PAGE_LIMIT):
            Ping.objects.create(owner=self.check, n=i + 1)

        self.client.login(username="alice@example.org", password="password")
        first = self.client.get(self.url).json()
        self.assertTrue(first["has_more"])
        self.assertTrue(first["next_cursor"])

        second = self.client.get(
            self.url, {"cursor": first["next_cursor"]}
        ).json()
        self.assertFalse(second["has_more"])
        self.assertIsNone(second["next_cursor"])
        self.assertIn("not received any pings yet", second["events"])


class CursorPaginationTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.check = Check.objects.create(project=self.project)
        self.check.created = "2000-01-01T00:00:00+00:00"
        self.check.save()

    def test_cursor_roundtrip(self) -> None:
        p = Ping.objects.create(owner=self.check, n=1)
        key = _event_key(p)
        self.assertEqual(_decode_cursor(_encode_cursor(key)), key)

    def test_decode_rejects_garbage(self) -> None:
        self.assertIsNone(_decode_cursor("@@@"))
        self.assertIsNone(_decode_cursor(_encode_cursor((-1, 0, 1))))
        self.assertIsNone(_decode_cursor(_encode_cursor((1.0, 5, 1))))
        self.assertIsNone(_decode_cursor(_encode_cursor((1.0, 0, 0))))

    def test_pages_are_stable_under_inserts_and_deletes(self) -> None:
        # Create a full first page plus one extra older event
        for i in range(CHECK_EVENTS_PAGE_LIMIT + 1):
            Ping.objects.create(owner=self.check, n=i + 1)

        first_page, cursor_key = _events_before_cursor(
            self.check, CHECK_EVENTS_PAGE_LIMIT, None
        )
        self.assertEqual(len(first_page), CHECK_EVENTS_PAGE_LIMIT)
        self.assertIsNotNone(cursor_key)

        # Simulate a brand new event arriving between page requests
        Ping.objects.create(owner=self.check, n=CHECK_EVENTS_PAGE_LIMIT + 2)

        second_page, _ = _events_before_cursor(
            self.check, CHECK_EVENTS_PAGE_LIMIT, cursor_key
        )

        first_ids = {event.id for event in first_page}
        second_ids = {event.id for event in second_page}
        # The new event must not push an old event onto page 1 again,
        # and no event may appear on both pages.
        self.assertTrue(first_ids.isdisjoint(second_ids))
        # The single older event is the only remaining row for page 2
        self.assertEqual(len(second_page), 1)

        # Delete an event from the first page; paging from the same cursor
        # must still return the same second page (no row skipped past).
        Ping.objects.filter(id=first_page[-1].id).delete()
        second_page_after_delete, _ = _events_before_cursor(
            self.check, CHECK_EVENTS_PAGE_LIMIT, cursor_key
        )
        self.assertEqual(
            [event.id for event in second_page],
            [event.id for event in second_page_after_delete],
        )

    def test_tie_breaking_is_total_and_stable(self) -> None:
        # Multiple events sharing the exact same timestamp must still get
        # distinct, stable ordering positions.
        ts = "2020-01-01T00:00:00+00:00"
        p1 = Ping.objects.create(owner=self.check, n=1)
        p1.created = ts
        p1.save()
        p2 = Ping.objects.create(owner=self.check, n=2)
        p2.created = ts
        p2.save()

        flip = Flip(owner=self.check, old_status="up", new_status="down")
        flip.created = ts
        flip.save()

        page, _ = _events_before_cursor(self.check, 10, None)
        keys = [_event_key(event) for event in page]
        self.assertEqual(len(keys), len(set(keys)))

        # The flip (rank 2) sorts before the same-timestamp pings (rank 0)
        # in the newest-first ordering, mirroring _get_events().
        self.assertIsInstance(page[0], Flip)

    def test_paging_through_everything_visits_each_event_once(self) -> None:
        total = CHECK_EVENTS_PAGE_LIMIT * 3 + 7
        for i in range(total):
            Ping.objects.create(owner=self.check, n=i + 1)

        seen: set[int] = set()
        cursor = None
        pages = 0
        while True:
            page, cursor_key = _events_before_cursor(
                self.check, CHECK_EVENTS_PAGE_LIMIT, cursor
            )
            if not page:
                break
            pages += 1
            for event in page:
                self.assertNotIn(event.id, seen)
                seen.add(event.id)
            self.assertIsNotNone(cursor_key)
            cursor = cursor_key

        self.assertEqual(len(seen), total)
        self.assertEqual(pages, 4)

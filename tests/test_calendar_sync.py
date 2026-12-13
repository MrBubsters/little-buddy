"""Tests for the Google Calendar mirror: event descriptions and multi-day events. Google is faked.

    .venv/bin/python -m unittest tests.test_calendar_sync
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "test.db"))
os.environ.update(GCAL_ENABLED="false", WEB_ENABLED="false", PERSONA_FILE=os.path.join(_tmp, "none.md"),
                  TIMEZONE="UTC", EMBED_MODEL="", LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import confirm, db, skills  # noqa: E402
from core.tools import REGISTRY, ToolContext  # noqa: E402

skills.load()
import skills.planner as planner  # noqa: E402
from skills.planner import gcal, store  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class _Call:
    def __init__(self, result):
        self.result = result

    def execute(self):
        return self.result


class FakeEvents:
    """Stands in for service.events(): one stored event, every request recorded."""

    def __init__(self, event: dict):
        self.event, self.patches, self.inserts = event, [], []

    def get(self, calendarId, eventId):
        return _Call(dict(self.event))

    def patch(self, calendarId, eventId, body):
        self.patches.append(body)
        self.event.update(body)
        return _Call(dict(self.event))

    def insert(self, calendarId, body):
        self.inserts.append(body)
        return _Call({"id": "new1", **body})


class _Clock(unittest.TestCase):
    """Freezes "now" for both the planner (db.now) and its store (store.now)."""

    def set_now(self, dt: datetime) -> None:
        db.now = store.now = lambda: dt

    def setUp(self):
        self._now = (db.now, store.now)
        for table in ("items", "pending_actions"):
            db.conn.execute(f"DELETE FROM {table}")
        db.conn.commit()

    def tearDown(self):
        db.now, store.now = self._now
        gcal.mark_up()


class DescriptionTest(_Clock):
    DESCRIPTION = "Join: https://meet.example.com/abc-defg\nAgenda:\n1. Budget\n2. Hiring"

    def setUp(self):
        super().setUp()
        self.set_now(datetime(2030, 5, 1, 9, 0))
        self.fake = FakeEvents({"id": "g1", "summary": "Planning", "description": self.DESCRIPTION,
                                "start": {"dateTime": "2030-06-01T10:00:00Z"},
                                "end": {"dateTime": "2030-06-01T11:00:00Z"}})
        self._real = (gcal.enabled, gcal._events)
        gcal.enabled = lambda: True
        gcal._events = lambda: self.fake
        store.upsert_gcal(gcal._normalize(self.fake.event))
        db.conn.commit()
        self.item = store.find_gcal("g1")

    def tearDown(self):
        gcal.enabled, gcal._events = self._real
        super().tearDown()

    def update(self, confirmed: bool, **args):
        ctx = ToolContext(extra={"user_text": "add bring laptop to the planning meeting", "confirmed": confirmed})
        return run(REGISTRY.run("update_item", {"item": f"#{self.item['id']}", **args}, ctx))

    def test_notes_on_a_synced_event_ask_before_touching_google(self):
        out = self.update(False, notes="bring laptop")
        self.assertTrue(out.startswith(confirm.PREFIX), out)
        self.assertIn("bring laptop", out)
        self.assertEqual(self.fake.patches, [])

    def test_confirmed_notes_are_appended_to_the_google_description(self):
        out = self.update(True, notes="bring laptop")
        self.assertNotIn("Error", out)
        self.assertEqual(len(self.fake.patches), 1)
        self.assertEqual(self.fake.patches[0]["description"], self.DESCRIPTION + "\n\nbring laptop")
        self.assertIn("bring laptop", store.get_item(self.item["id"])["notes"])

    def test_notes_that_repeat_the_synced_text_only_append_the_new_part(self):
        self.update(True, notes=self.item["notes"] + " bring laptop")
        self.assertEqual(self.fake.patches[0]["description"], self.DESCRIPTION + "\n\nbring laptop")

    def test_title_change_leaves_the_description_alone(self):
        out = self.update(False, title="Quarterly planning")
        self.assertFalse(out.startswith(confirm.PREFIX), out)
        self.assertNotIn("description", self.fake.patches[0])
        self.assertEqual(self.fake.event["description"], self.DESCRIPTION)

    def test_empty_notes_never_clear_the_google_description(self):
        gcal.patch_event("g1", title="Quarterly planning", notes="")
        self.assertNotIn("description", self.fake.patches[0])
        self.assertEqual(self.fake.event["description"], self.DESCRIPTION)

    def test_new_event_gets_the_notes_as_its_description(self):
        gcal.create_event("Dinner", "2030-06-02 19:00", notes="table for 4")
        self.assertEqual(self.fake.inserts[0]["description"], "table for 4")


class MultiDayTest(_Clock):
    TRIP = {"id": "trip1", "summary": "Conference trip",
            "start": {"date": "2030-03-10"}, "end": {"date": "2030-03-13"}}  # 10th to 12th: end.date is exclusive

    def setUp(self):
        super().setUp()
        self.set_now(datetime(2030, 3, 9, 8, 0))

    def sync(self, *events):
        for ev in events:
            store.upsert_gcal(gcal._normalize(ev))
        db.conn.commit()

    def visible(self) -> list[str]:
        return [i["title"] for i in store.list_items(3)]

    def test_all_day_end_is_the_last_day_not_googles_exclusive_end(self):
        ev = gcal._normalize(self.TRIP)
        self.assertEqual(ev["due_at"], "2030-03-10T23:59")
        self.assertEqual(ev["end_at"], "2030-03-12T23:59")

    def test_timed_end_is_converted_to_local_time(self):
        ev = gcal._normalize({"id": "x", "summary": "Hackathon", "start": {"dateTime": "2030-03-10T09:00:00-05:00"},
                              "end": {"dateTime": "2030-03-12T17:00:00-05:00"}})
        self.assertEqual(ev["due_at"], "2030-03-10T14:00")  # TIMEZONE=UTC in these tests
        self.assertEqual(ev["end_at"], "2030-03-12T22:00")

    def test_multi_day_event_stays_listed_until_it_ends(self):
        self.sync(self.TRIP)
        for day in (10, 11, 12):
            self.set_now(datetime(2030, 3, day, 12, 0))
            self.assertIn("Conference trip", self.visible(), f"day {day}")
        self.set_now(datetime(2030, 3, 13, 0, 1))
        self.assertNotIn("Conference trip", self.visible())

    def test_ongoing_event_is_today_in_the_agenda_not_overdue(self):
        self.sync(self.TRIP)
        self.set_now(datetime(2030, 3, 11, 12, 0))
        text = planner.agenda(3, include_work=True)
        self.assertIn("Conference trip", text.split("**Today**")[1])
        self.assertNotIn("Overdue", text)

    def test_timed_multi_day_event_shows_until_its_end_time(self):
        self.sync({"id": "h1", "summary": "Hackathon", "start": {"dateTime": "2030-03-10T09:00:00Z"},
                   "end": {"dateTime": "2030-03-12T17:00:00Z"}})
        self.set_now(datetime(2030, 3, 12, 16, 0))
        self.assertIn("Hackathon", self.visible())
        self.set_now(datetime(2030, 3, 12, 17, 1))
        self.assertNotIn("Hackathon", self.visible())

    def test_event_without_an_end_still_hides_once_it_starts(self):
        store.add_item("Old local event", "event", due_at="2030-03-09 10:00")
        self.assertIn("Old local event", self.visible())
        self.set_now(datetime(2030, 3, 9, 10, 1))
        self.assertNotIn("Old local event", self.visible())

    def test_sync_fills_in_the_end_of_an_already_synced_event(self):
        ev = gcal._normalize(self.TRIP)
        ev.pop("end_at")  # as synced before ends were stored
        store.upsert_gcal(ev)
        db.conn.commit()
        self.assertIsNone(store.find_gcal("trip1")["end_at"])
        self.sync(self.TRIP)
        self.assertEqual(store.find_gcal("trip1")["end_at"], "2030-03-12T23:59")

    def test_ongoing_event_deleted_in_google_is_pruned(self):
        self.sync(self.TRIP)
        store.prune_gcal(set(), "2030-03-11T12:00", "2030-04-11T12:00")  # what sync() passes on the 12th
        self.assertIsNone(store.find_gcal("trip1"))

    def sync_with_google_listing(self, *events) -> None:
        """Run gcal.sync() as if Google's events.list returned exactly `events`."""
        real = gcal.fetch_events
        gcal.fetch_events = lambda: [gcal._normalize(ev) for ev in events]
        try:
            run(gcal.sync())
        finally:
            gcal.fetch_events = real

    def test_event_that_ended_exactly_a_day_ago_survives_the_sync(self):
        meeting = {"id": "m1", "summary": "Standup", "start": {"dateTime": "2030-03-11T09:30:00Z"},
                   "end": {"dateTime": "2030-03-11T10:00:00Z"}}
        self.sync(meeting)
        # A day later to the minute: Google lists only events ending strictly after timeMin (now - 1 day),
        # so it leaves this one out. It still exists, and the recap needs it.
        self.set_now(datetime(2030, 3, 12, 10, 0))
        self.sync_with_google_listing()
        self.assertIsNotNone(store.find_gcal("m1"))

    def test_event_starting_exactly_at_the_end_of_the_window_survives_the_sync(self):
        far = {"id": "f1", "summary": "Far away", "start": {"dateTime": "2030-04-11T08:00:00Z"},
               "end": {"dateTime": "2030-04-11T09:00:00Z"}}
        self.sync(far)
        # Google lists only events starting strictly before timeMax (now + GCAL_SYNC_DAYS).
        self.set_now(datetime(2030, 4, 11, 8, 0) - timedelta(days=gcal.config.GCAL_SYNC_DAYS))
        self.sync_with_google_listing()
        self.assertIsNotNone(store.find_gcal("f1"))

    def test_ongoing_event_deleted_in_google_is_pruned_by_the_sync(self):
        self.sync(self.TRIP)
        self.set_now(datetime(2030, 3, 12, 12, 0))
        self.sync_with_google_listing()
        self.assertIsNone(store.find_gcal("trip1"))

    def test_moving_an_event_drops_its_old_end_until_the_next_sync(self):
        self.sync(self.TRIP)
        item = store.find_gcal("trip1")
        moved = store.update_item(item["id"], due_at="2030-03-20")
        self.assertIsNone(moved["end_at"])

    def test_recap_includes_an_event_that_started_before_the_window(self):
        self.sync(self.TRIP)
        self.set_now(datetime(2030, 3, 12, 12, 0))
        titles = [i["title"] for i in store.events_between(datetime(2030, 3, 12), datetime(2030, 3, 12, 12, 0))]
        self.assertIn("Conference trip", titles)


if __name__ == "__main__":
    unittest.main()

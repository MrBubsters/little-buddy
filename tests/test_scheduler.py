"""Scheduled jobs: what happens when a run fails."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

_tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(_tmp, "test.db"), GCAL_ENABLED="false", WEB_ENABLED="false",
                  PERSONA_FILE=os.path.join(_tmp, "none.md"), TIMEZONE="UTC", EMBED_MODEL="",
                  LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db, scheduler  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def due_job(recurrence="none", action="agent"):
    return scheduler.add("check report", "See if the report is done", db.now() - timedelta(minutes=1),
                         action=action, recurrence=recurrence)


def make_due(job_id):
    db.conn.execute("UPDATE jobs SET next_run=? WHERE id=?", (db.fmt(db.now() - timedelta(seconds=1)), job_id))
    db.conn.commit()


class FailingJobTest(unittest.TestCase):
    def tick_with(self, outcome):
        """One tick where run_job returns outcome, or raises it when it is an exception."""
        async def fake_run_job(j):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        with mock.patch.object(scheduler, "run_job", fake_run_job), \
                mock.patch.object(scheduler.app, "notify", new=mock.AsyncMock()) as notify:
            run(scheduler.tick())
        return notify

    def test_failed_one_off_job_is_retried_later(self):
        j = due_job()
        self.tick_with(ConnectionError("model unreachable"))
        after = scheduler.get(j["id"])
        self.assertEqual(after["enabled"], 1)
        self.assertGreater(after["next_run"], db.fmt(db.now()))
        self.assertIn("will retry", after["last_result"])

    def test_retried_job_that_succeeds_does_not_run_again(self):
        j = due_job()
        self.tick_with(ConnectionError("model unreachable"))
        make_due(j["id"])
        self.tick_with("sent")
        self.assertEqual(scheduler.get(j["id"])["enabled"], 0)
        calls = []

        async def fake_run_job(job):
            calls.append(job["id"])
            return "sent"
        with mock.patch.object(scheduler, "run_job", fake_run_job):
            run(scheduler.tick())
        self.assertEqual(calls, [])

    def test_job_that_keeps_failing_is_reported_with_its_payload_then_dropped(self):
        j = due_job()
        for _ in scheduler.RETRY_DELAYS:
            notify = self.tick_with(ConnectionError("model unreachable"))
            notify.assert_not_called()
            make_due(j["id"])
        notify = self.tick_with(ConnectionError("model unreachable"))
        after = scheduler.get(j["id"])
        self.assertEqual(after["enabled"], 0)
        self.assertIn("gave up", after["last_result"])
        notify.assert_awaited_once()
        self.assertIn("See if the report is done", notify.await_args.args[0])
        self.assertEqual(self.tick_with("sent").await_count, 0)  # nothing left to run

    def test_failed_recurring_job_keeps_its_normal_schedule(self):
        j = due_job(recurrence="daily")
        notify = self.tick_with(ConnectionError("model unreachable"))
        after = scheduler.get(j["id"])
        self.assertEqual(after["enabled"], 1)
        self.assertGreater(db.parse(after["next_run"]), db.now() + timedelta(hours=1))
        self.assertEqual(after["failures"], 0)
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()

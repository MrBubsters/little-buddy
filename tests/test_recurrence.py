"""Recurring planner items and jobs: one reminder per occurrence, postponed reminders, month-end dates.

    .venv/bin/python -m unittest tests.test_recurrence
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(_tmp, "test.db"), GCAL_ENABLED="false", WEB_ENABLED="false",
                  PERSONA_FILE=os.path.join(_tmp, "none.md"), TIMEZONE="UTC", EMBED_MODEL="",
                  LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from core import db, scheduler, skills  # noqa: E402
from core.app import app  # noqa: E402

skills.load()
from skills.planner import store  # noqa: E402

planner = skills.SKILLS["planner"]


def run(coro):
    return asyncio.run(coro)


class ClockTest(unittest.TestCase):
    """A planner with a clock the test sets, and every reminder it sends collected in self.sent."""

    def setUp(self):
        self._saved = (db.now, store.now, store.WORK_DAYS, config.DIGEST_TIME, config.REMIND_LEAD_MINUTES,
                       config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID)
        db.now = store.now = lambda: self.clock
        store.WORK_DAYS = {0, 1, 2, 3, 4}
        config.DIGEST_TIME, config.REMIND_LEAD_MINUTES = "08:00", 30
        config.WORK_CHANNEL_ID = config.PERSONAL_CHANNEL_ID = 0
        db.conn.execute("DELETE FROM items")
        db.conn.execute("DELETE FROM jobs")
        db.conn.commit()
        self.sent = []

        async def notify(text, area):
            self.sent.append(text)
        app.attach("test", notify)
        self.at("2026-11-02 07:00")  # a Monday

    def tearDown(self):
        (db.now, store.now, store.WORK_DAYS, config.DIGEST_TIME, config.REMIND_LEAD_MINUTES,
         config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID) = self._saved

    def at(self, when: str) -> None:
        self.clock = datetime.strptime(when, "%Y-%m-%d %H:%M")

    def tick(self, when: str) -> list[str]:
        """Run the planner's tick at `when` and return the reminders it sent."""
        self.at(when)
        db.set_meta("last_digest", self.clock.strftime("%Y-%m-%d"))  # the digest is not what is tested here
        self.sent.clear()
        run(planner.on_tick())
        return list(self.sent)

    def times(self, item: dict) -> tuple[str | None, str | None]:
        fresh = store.get_item(item["id"])
        return fresh["due_at"], fresh["remind_at"]


class RecurringItemTest(ClockTest):
    def test_daily_task_reminded_then_completed_advances_once(self):
        item = store.add_item("Water plants", "task", due_at="2026-11-02 09:00", recurrence="daily")
        self.assertEqual(len(self.tick("2026-11-02 08:30")), 1)
        self.assertEqual(self.times(item), ("2026-11-02T09:00", "2026-11-02T08:30"))  # still today's occurrence
        self.assertIn("Water plants", planner.agenda(3).split("**Today**")[1])
        self.assertEqual(self.tick("2026-11-02 08:31"), [])
        store.complete_item(item["id"])
        self.assertEqual(self.times(item), ("2026-11-03T09:00", "2026-11-03T08:30"))  # tomorrow, not the day after
        self.assertEqual(self.tick("2026-11-02 12:00"), [])
        self.assertEqual(len(self.tick("2026-11-03 08:30")), 1)

    def test_reminded_and_never_completed_stays_overdue_then_moves_on(self):
        item = store.add_item("Water plants", "task", due_at="2026-11-02 09:00", recurrence="daily")
        self.assertEqual(len(self.tick("2026-11-02 08:30")), 1)
        self.assertEqual(self.tick("2026-11-02 23:59"), [])
        self.assertEqual(self.times(item)[0], "2026-11-02T09:00")
        self.assertIn("Water plants", planner.agenda(3).split("Overdue**")[1])
        self.assertEqual(self.tick("2026-11-03 00:00"), [])  # the next day's occurrence takes over
        self.assertEqual(self.times(item), ("2026-11-03T09:00", "2026-11-03T08:30"))
        sent = self.tick("2026-11-03 08:30")
        self.assertEqual(len(sent), 1)
        self.assertIn("Nov 03 09:00", sent[0])
        self.assertEqual(self.tick("2026-11-03 08:31"), [])

    def test_completed_before_reminder_sends_none_for_that_occurrence(self):
        item = store.add_item("Water plants", "task", due_at="2026-11-02 09:00", recurrence="daily")
        store.complete_item(item["id"])
        self.assertEqual(self.times(item), ("2026-11-03T09:00", "2026-11-03T08:30"))
        self.assertEqual(self.tick("2026-11-02 08:30"), [])
        self.assertEqual(self.tick("2026-11-02 09:30"), [])
        self.assertEqual(len(self.tick("2026-11-03 08:30")), 1)

    def test_occurrences_missed_while_offline_get_one_reminder(self):
        item = store.add_item("Water plants", "task", due_at="2026-11-02 09:00", recurrence="daily")
        sent = self.tick("2026-11-05 10:00")
        self.assertEqual(len(sent), 1)
        self.assertIn("Nov 05 09:00", sent[0])
        self.assertEqual(self.times(item)[0], "2026-11-05T09:00")

    def test_weekly_task_left_open_stays_overdue_until_next_occurrence(self):
        item = store.add_item("Take bins out", "task", due_at="2026-11-02 09:00", recurrence="weekly")
        self.assertEqual(len(self.tick("2026-11-02 08:30")), 1)
        self.assertEqual(self.tick("2026-11-08 23:59"), [])
        self.assertEqual(self.times(item)[0], "2026-11-02T09:00")
        store.complete_item(item["id"])  # late, but before the next one: only this occurrence is closed
        self.assertEqual(self.times(item), ("2026-11-09T09:00", "2026-11-09T08:30"))

    def test_recurring_reminder_without_due_date_moves_to_next_ping(self):
        item = store.add_item("Stretch", "reminder", remind_at="2026-11-02 14:00", recurrence="daily")
        self.assertEqual(len(self.tick("2026-11-02 14:00")), 1)
        self.assertEqual(self.times(item), (None, "2026-11-03T14:00"))
        self.assertEqual(self.tick("2026-11-02 14:01"), [])

    def test_recurring_event_moves_on_once_it_has_started(self):
        item = store.add_item("Team lunch", "event", due_at="2026-11-02 12:00", recurrence="weekly")
        self.assertEqual(len(self.tick("2026-11-02 11:30")), 1)
        self.assertEqual(self.times(item)[0], "2026-11-02T12:00")
        self.tick("2026-11-02 12:01")
        self.assertEqual(self.times(item), ("2026-11-09T12:00", "2026-11-09T11:30"))
        self.assertIn("Team lunch", planner.agenda(7))

    def test_custom_reminder_lead_is_kept_for_next_occurrence(self):
        item = store.add_item("Pay rent", "deadline", due_at="2026-11-05 17:00", remind_at="2026-11-03 09:00",
                              recurrence="monthly")
        store.complete_item(item["id"])
        self.assertEqual(self.times(item), ("2026-12-05T17:00", "2026-12-03T09:00"))

    def test_one_off_reminder_is_sent_once(self):
        item = store.add_item("Call the bank", "task", due_at="2026-11-02 09:00")
        self.assertEqual(len(self.tick("2026-11-02 08:30")), 1)
        self.assertEqual(self.tick("2026-11-03 08:30"), [])
        self.assertEqual(self.times(item), ("2026-11-02T09:00", "2026-11-02T08:30"))


class PostponedReminderTest(ClockTest):
    def test_weekend_postponement_keeps_daily_work_reminder_time(self):
        item = store.add_item("Post standup notes", "reminder", remind_at="2026-11-06 14:00",
                              recurrence="daily", category="work")
        self.assertEqual(len(self.tick("2026-11-06 14:00")), 1)                    # Friday
        self.assertEqual(self.tick("2026-11-07 14:00"), [])                        # Saturday: held back
        self.assertEqual(self.times(item)[1], "2026-11-07T14:00")                  # its own time is untouched
        self.assertEqual(store.get_item(item["id"])["postponed_until"], "2026-11-09T08:00")
        self.assertEqual(self.tick("2026-11-08 14:00"), [])                        # Sunday
        self.assertEqual(self.tick("2026-11-09 07:59"), [])
        self.assertEqual(len(self.tick("2026-11-09 08:00")), 1)                    # Monday at DIGEST_TIME, once
        self.assertEqual(self.times(item)[1], "2026-11-09T14:00")
        self.assertEqual(self.tick("2026-11-09 08:01"), [])
        self.assertEqual(len(self.tick("2026-11-09 14:00")), 1)                    # then back at 14:00
        self.assertEqual(self.times(item)[1], "2026-11-10T14:00")
        self.assertIsNone(store.get_item(item["id"])["postponed_until"])

    def test_weekend_postponement_keeps_daily_work_task_times(self):
        item = store.add_item("Review inbox", "task", due_at="2026-11-06 14:30", recurrence="daily", category="work")
        self.assertEqual(len(self.tick("2026-11-06 14:00")), 1)
        store.complete_item(item["id"])
        for when in ("2026-11-07 00:00", "2026-11-07 14:00", "2026-11-08 00:00", "2026-11-08 14:00",
                     "2026-11-09 00:00", "2026-11-09 08:00"):
            self.assertEqual(self.tick(when), [], when)  # weekend occurrences pass without a ping
        self.assertEqual(self.times(item), ("2026-11-09T14:30", "2026-11-09T14:00"))
        self.assertEqual(len(self.tick("2026-11-09 14:00")), 1)

    def test_postponed_one_off_work_reminder_fires_next_work_morning(self):
        item = store.add_item("Send invoice", "reminder", remind_at="2026-11-07 10:00", category="work")
        self.assertEqual(self.tick("2026-11-07 10:00"), [])
        self.assertIn("⏰ Mon Nov 09 08:00", store.describe(store.get_item(item["id"])))
        self.assertEqual(self.tick("2026-11-08 10:00"), [])
        self.assertEqual(len(self.tick("2026-11-09 08:00")), 1)
        self.assertEqual(self.tick("2026-11-09 08:01"), [])

    def test_daily_item_postponed_before_upgrade_recovers_its_lead(self):
        # What the old code left behind: remind_at overwritten with the next work morning, after the due time.
        item = store.add_item("Review inbox", "task", due_at="2026-11-07 14:30", recurrence="daily", category="work")
        db.conn.execute("UPDATE items SET remind_at='2026-11-09T08:00' WHERE id=?", (item["id"],))
        db.conn.commit()
        self.assertEqual(self.tick("2026-11-08 12:00"), [])
        self.assertEqual(self.tick("2026-11-09 08:00"), [])  # Monday's occurrence is the current one by now
        self.assertEqual(self.times(item), ("2026-11-09T14:30", "2026-11-09T14:00"))
        self.assertEqual(len(self.tick("2026-11-09 14:00")), 1)
        self.assertEqual(self.tick("2026-11-09 14:01"), [])

    def test_weekly_item_postponed_before_upgrade_still_reminds_once(self):
        item = store.add_item("Weekly report", "task", due_at="2026-11-07 14:30", recurrence="weekly", category="work")
        db.conn.execute("UPDATE items SET remind_at='2026-11-09T08:00' WHERE id=?", (item["id"],))
        db.conn.commit()
        self.assertEqual(self.tick("2026-11-08 12:00"), [])
        self.assertEqual(len(self.tick("2026-11-09 08:00")), 1)
        self.assertEqual(self.tick("2026-11-09 08:01"), [])
        self.tick("2026-11-14 00:00")
        self.assertEqual(self.times(item), ("2026-11-14T14:30", "2026-11-14T14:00"))


class MonthEndTest(ClockTest):
    def test_monthly_from_the_31st_keeps_its_day_across_a_year(self):
        self.at("2027-01-01 07:00")
        item = store.add_item("Close the books", "task", due_at="2027-01-31 09:00", recurrence="monthly")
        seen = []
        for _ in range(12):
            store.complete_item(item["id"])
            seen.append(self.times(item)[0][5:10])
        self.assertEqual(seen, ["02-28", "03-31", "04-30", "05-31", "06-30", "07-31", "08-31", "09-30", "10-31",
                                "11-30", "12-31", "01-31"])
        self.assertEqual(self.times(item), ("2028-01-31T09:00", "2028-01-31T08:30"))

    def test_yearly_from_feb_29_returns_to_the_29th_in_leap_years(self):
        self.at("2028-01-01 07:00")
        item = store.add_item("Leap day party", "task", due_at="2028-02-29 18:00", recurrence="yearly")
        seen = []
        for _ in range(4):
            store.complete_item(item["id"])
            seen.append(self.times(item)[0][:10])
        self.assertEqual(seen, ["2029-02-28", "2030-02-28", "2031-02-28", "2032-02-29"])

    def test_monthly_reminder_without_due_date_keeps_its_day(self):
        self.at("2027-01-01 07:00")
        item = store.add_item("Back up photos", "reminder", remind_at="2027-01-31 09:00", recurrence="monthly")
        self.assertEqual(len(self.tick("2027-01-31 09:00")), 1)
        self.assertEqual(len(self.tick("2027-02-28 09:00")), 1)
        self.assertEqual(self.times(item)[1], "2027-03-31T09:00")

    def test_monthly_item_moved_to_another_day_follows_the_new_day(self):
        self.at("2027-01-01 07:00")
        item = store.add_item("Close the books", "task", due_at="2027-01-31 09:00", recurrence="monthly")
        store.complete_item(item["id"])  # Feb 28, still anchored on the 31st
        store.update_item(item["id"], due_at="2027-02-15 09:00")
        store.complete_item(item["id"])
        self.assertEqual(self.times(item)[0], "2027-03-15T09:00")

    def test_shift_without_anchor_uses_the_date_itself(self):
        self.assertEqual(db.shift(datetime(2027, 1, 31, 9), "monthly"), datetime(2027, 2, 28, 9))
        self.assertEqual(db.shift(datetime(2027, 12, 15, 9), "monthly"), datetime(2028, 1, 15, 9))
        self.assertEqual(db.shift(datetime(2028, 2, 29, 9), "yearly"), datetime(2029, 2, 28, 9))
        self.assertEqual(db.shift(datetime(2027, 2, 28, 9), "monthly", 31), datetime(2027, 3, 31, 9))

    def test_monthly_job_from_the_31st_keeps_its_day(self):
        self.at("2027-01-01 07:00")
        job = scheduler.add("month end", "Send the month-end summary", datetime(2027, 1, 31, 9), "message",
                            recurrence="monthly")
        seen = []
        for when in ("2027-01-31 09:00", "2027-02-28 09:00", "2027-03-31 09:00", "2027-04-30 09:00"):
            self.at(when)
            run(scheduler.tick())
            seen.append(scheduler.get(job["id"])["next_run"][:10])
        self.assertEqual(seen, ["2027-02-28", "2027-03-31", "2027-04-30", "2027-05-31"])
        self.assertEqual(len(self.sent), 4)

    def test_yearly_job_from_feb_29_returns_to_the_29th(self):
        job = scheduler.add("leap day", "Happy leap day", datetime(2028, 2, 29, 9), "message", recurrence="yearly")
        seen = []
        for when in ("2028-02-29 09:00", "2029-02-28 09:00", "2030-02-28 09:00", "2031-02-28 09:00"):
            self.at(when)
            run(scheduler.tick())
            seen.append(scheduler.get(job["id"])["next_run"][:10])
        self.assertEqual(seen, ["2029-02-28", "2030-02-28", "2031-02-28", "2032-02-29"])


if __name__ == "__main__":
    unittest.main()

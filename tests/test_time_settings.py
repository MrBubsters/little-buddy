"""Time-of-day settings (DIGEST_TIME, WORK_CHECKIN_TIME, WORK_CHECKIN_UNTIL): read once, compared as times.

    .venv/bin/python -m unittest tests.test_time_settings
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(_tmp, "test.db"), GCAL_ENABLED="false", WEB_ENABLED="false",
                  PERSONA_FILE=os.path.join(_tmp, "none.md"), TIMEZONE="UTC", EMBED_MODEL="",
                  LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from core import db, skills  # noqa: E402
from core.app import app  # noqa: E402

skills.load()
from skills.planner import store  # noqa: E402

planner, checkins = skills.SKILLS["planner"], skills.SKILLS["checkins"]


def read_setting(value: str | None, default: str = "08:00") -> str:
    env = {} if value is None else {"DIGEST_TIME": value}
    with mock.patch.dict(os.environ, env):
        if value is None:
            os.environ.pop("DIGEST_TIME", None)
        return config._time("DIGEST_TIME", default)


class TimeSettingTest(unittest.TestCase):
    def test_unpadded_time_is_normalised(self):
        self.assertEqual(read_setting("8:00"), "08:00")
        self.assertEqual(read_setting(" 9:05 "), "09:05")
        self.assertEqual(read_setting("14:30"), "14:30")
        self.assertEqual(read_setting("0:00"), "00:00")

    def test_missing_or_empty_time_uses_the_default(self):
        self.assertEqual(read_setting(None), "08:00")
        self.assertEqual(read_setting(""), "08:00")

    def test_invalid_time_stops_startup_naming_the_setting(self):
        for bad in ("8", "8am", "25:00", "08:60", "08:5", "8.30", "morning", "08:00:00"):
            with self.assertRaises(ValueError, msg=bad) as caught:
                read_setting(bad)
            self.assertIn("DIGEST_TIME", str(caught.exception))
            self.assertIn(bad, str(caught.exception))

    def test_time_settings_are_loaded_normalised(self):
        for value in (config.DIGEST_TIME, config.WORK_CHECKIN_TIME, config.WORK_CHECKIN_UNTIL):
            self.assertRegex(value, r"^\d\d:\d\d$")


class TimeComparisonTest(unittest.TestCase):
    """Even a time that reached the code unpadded ('8:00') is compared as a time, not as text."""

    def setUp(self):
        self._saved = (db.now, store.now, config.DIGEST_TIME, config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID)
        db.now = store.now = lambda: self.clock
        config.WORK_CHANNEL_ID = config.PERSONAL_CHANNEL_ID = 0
        db.conn.execute("DELETE FROM items")
        db.conn.execute("DELETE FROM meta WHERE key='last_digest' OR key LIKE 'checkin:%'")
        db.conn.commit()
        self.sent = []

        async def notify(text, area):
            self.sent.append(text)
        app.attach("test", notify)

    def tearDown(self):
        db.now, store.now, config.DIGEST_TIME, config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID = self._saved

    def test_digest_is_sent_after_an_unpadded_digest_time(self):
        config.DIGEST_TIME = "8:00"
        self.clock = datetime(2026, 11, 2, 7, 59)
        asyncio.run(planner.on_tick())
        self.assertEqual(self.sent, [])
        self.clock = datetime(2026, 11, 2, 9, 0)
        asyncio.run(planner.on_tick())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Good morning", self.sent[0])
        asyncio.run(planner.on_tick())
        self.assertEqual(len(self.sent), 1)  # once a day

    def test_checkin_window_with_unpadded_times(self):
        checkin = checkins.Checkin("test", "test update", "9:00", "17:00", 30, (0, 1, 2, 3, 4), "?", "??")
        monday = datetime(2026, 11, 2)
        self.assertFalse(checkins.in_window(checkin, monday.replace(hour=8, minute=59)))
        self.assertTrue(checkins.in_window(checkin, monday.replace(hour=9)))
        self.assertTrue(checkins.in_window(checkin, monday.replace(hour=14, minute=30)))
        self.assertFalse(checkins.in_window(checkin, monday.replace(hour=17)))
        self.assertFalse(checkins.in_window(checkin, datetime(2026, 11, 7, 12, 0)))  # a Saturday

    def test_skip_covers_a_checkin_ending_at_an_unpadded_time(self):
        checkin = checkins.Checkin("test", "test update", "7:00", "9:30", 30, (0, 1, 2, 3, 4), "?", "??")
        self.clock = datetime(2026, 11, 2, 9, 0)
        with mock.patch.object(checkins, "CHECKINS", [checkin]):
            self.assertEqual(checkins.skip_today(), [checkin])
            self.assertTrue(checkins.is_done(checkin))


if __name__ == "__main__":
    unittest.main()

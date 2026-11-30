"""Areas: work / personal / main channels each get their own history, skills and notifications.

    .venv/bin/python -m unittest tests.test_areas
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import timedelta

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(_tmp, "test.db"), GCAL_ENABLED="false", WEB_ENABLED="false",
                  PERSONA_FILE=os.path.join(_tmp, "none.md"), TIMEZONE="UTC", EMBED_MODEL="",
                  LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from core import agent, areas, db, llm, scheduler, skills  # noqa: E402
from core.app import app  # noqa: E402
from core.llm import Reply  # noqa: E402
from core.tools import REGISTRY, ToolContext  # noqa: E402

skills.load()
from skills.planner import store  # noqa: E402

planner = skills.SKILLS["planner"]
WORK, PERSONAL, MAIN = 111, 222, 333


class FakeLLM(llm.Provider):
    name = "fake"

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    async def chat(self, messages, tools=None, **kw):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        return self.replies.pop(0) if self.replies else Reply("ok")


def run(coro):
    return asyncio.run(coro)


def ctx(area):
    return ToolContext(conversation=area, area=area)


def names(area):
    return {t.name for t in REGISTRY.available(ctx(area))}


class AreasTest(unittest.TestCase):
    def setUp(self):
        self._saved = (config.CHANNEL_ID, config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID,
                       dict(config.AREA_SKILLS_OFF), store.is_work_day)
        config.CHANNEL_ID, config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID = MAIN, WORK, PERSONAL
        config.AREA_SKILLS_OFF = {"work": {"delegate", "web"}, "personal": {"delegate", "checkins"},
                                  "main": {"planner", "checkins"}}
        store.is_work_day = lambda dt=None: True
        db.conn.execute("DELETE FROM items")
        db.conn.execute("DELETE FROM jobs")
        db.conn.commit()
        db.set_meta("last_digest", db.now().strftime("%Y-%m-%d"))  # keep on_tick from sending the digest
        self.sent = []

        async def notify(text, area):
            self.sent.append((area, text))
        app.attach("test", notify)

    def tearDown(self):
        (config.CHANNEL_ID, config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID,
         config.AREA_SKILLS_OFF, store.is_work_day) = self._saved

    def test_channels_map_to_areas(self):
        self.assertEqual([areas.for_channel(c) for c in (WORK, PERSONAL, MAIN, 999)],
                         ["work", "personal", "main", None])

    def test_each_area_only_sees_its_skills(self):
        self.assertIn("add_item", names("work"))
        self.assertIn("log_checkin", names("work"))
        self.assertNotIn("log_checkin", names("personal"))
        self.assertNotIn("add_item", names("main"))
        self.assertIn("schedule_job", names("main"))
        self.assertIn("Error", run(REGISTRY.run("list_items", {}, ctx("main"))))

        llm.set_provider(fake := FakeLLM(Reply("hi")))
        run(agent.chat("hello", ctx("main")))
        system, newest = fake.calls[0]["messages"][0]["content"], fake.calls[0]["messages"][-1]["content"]
        self.assertNotIn("Planner (events", system)
        self.assertNotIn("Check-ins:", system)
        self.assertIn("main channel", system)
        self.assertNotIn("Calendar for resolving dates", newest)

    def test_main_prompt_is_smaller_than_unsplit(self):
        main, _ = run(agent.build_messages("hi", ctx("main")))
        everything, _ = run(agent.build_messages("hi", ToolContext()))
        schemas = lambda c: sum(llm.tokens(str(t.schema())) for t in REGISTRY.available(c))  # noqa: E731
        self.assertLess(llm.tokens(main[0]["content"]) + schemas(ctx("main")),
                        llm.tokens(everything[0]["content"]) + schemas(ToolContext()) - 1000)

    def test_history_is_per_channel(self):
        llm.set_provider(fake := FakeLLM(Reply("noted"), Reply("sure")))
        run(agent.chat("the quarterly migration plan is due", ctx("work")))
        run(agent.chat("what should I cook tonight?", ctx("personal")))
        seen = " ".join(m["content"] or "" for m in fake.calls[1]["messages"])
        self.assertNotIn("quarterly migration", seen)

    def test_planner_context_and_lists_follow_area(self):
        store.add_item("Ship the release", "task", category="work")
        store.add_item("Buy groceries", "task", category="personal")
        work_ctx = planner.context(ctx("work"), "")
        self.assertIn("Ship the release", work_ctx)
        self.assertNotIn("Buy groceries", work_ctx)
        personal = run(REGISTRY.run("list_items", {}, ctx("personal")))
        self.assertIn("Buy groceries", personal)
        self.assertNotIn("Ship the release", personal)
        # Asking for a category explicitly still works anywhere.
        self.assertIn("Ship the release", run(REGISTRY.run("list_items", {"category": "work"}, ctx("personal"))))

    def test_reminders_go_to_their_channel(self):
        past = db.now() - timedelta(minutes=1)
        store.add_item("Standup", "reminder", remind_at=db.fmt(past), category="work")
        store.add_item("Call mom", "reminder", remind_at=db.fmt(past), category="social")
        run(planner.on_tick())
        where = {text.split("**Reminder:** ")[1].split(" at")[0].strip(): area for area, text in self.sent}
        self.assertEqual(where, {"Standup": "work", "Call mom": "personal"})

    def test_digest_is_split(self):
        store.add_item("Ship the release", "task", category="work")
        store.add_item("Buy groceries", "task", category="personal")
        run(planner.digest())
        by_area = dict(self.sent)
        self.assertIn("Buy groceries", by_area["personal"])
        self.assertNotIn("Ship the release", by_area["personal"])
        self.assertIn("Ship the release", by_area["work"])
        self.assertNotIn("Buy groceries", by_area["work"])

    def test_job_replies_in_the_channel_it_was_made_in(self):
        at = db.fmt(db.now() + timedelta(hours=1)).replace("T", " ")
        run(REGISTRY.run("schedule_job", {"instruction": "Ask how the sprint demo went", "at": at}, ctx("work")))
        db.conn.execute("UPDATE jobs SET next_run=?", (db.fmt(db.now() - timedelta(minutes=1)),))
        db.conn.commit()
        llm.set_provider(fake := FakeLLM(Reply("How did the demo go?")))
        run(scheduler.tick())
        self.assertEqual(self.sent, [("work", "How did the demo go?")])
        self.assertIn("log_checkin", {t["function"]["name"] for t in fake.calls[0]["tools"]})

    def test_single_channel_setup_is_unchanged(self):
        config.WORK_CHANNEL_ID = config.PERSONAL_CHANNEL_ID = 0
        config.AREA_SKILLS_OFF = {"work": set(), "personal": set(), "main": set()}
        self.assertIn("add_item", names("main"))
        self.assertEqual(areas.for_category("work"), "main")
        self.assertEqual(areas.note("main"), "")
        store.add_item("Ship the release", "task", category="work")
        run(planner.digest())
        self.assertEqual([a for a, _ in self.sent], ["main"])
        self.assertIn("Ship the release", self.sent[0][1])


if __name__ == "__main__":
    unittest.main()

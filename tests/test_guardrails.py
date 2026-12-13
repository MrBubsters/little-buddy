"""Tests for the guardrails around the small model: forgiving inputs, confirmation gates, grounding,
shortcuts, the audit log and health. No Ollama, Discord or Google needed.

    .venv/bin/python -m unittest tests.test_guardrails
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "test.db"))
os.environ.update(GCAL_ENABLED="false", WEB_ENABLED="false", PERSONA_FILE=os.path.join(_tmp, "none.md"),
                  TIMEZONE="UTC", EMBED_MODEL="", LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from typing import Literal  # noqa: E402

import config  # noqa: E402
from core import agent, areas, confirm, db, health, llm, router, skills  # noqa: E402
from core.llm import Reply  # noqa: E402
from core.tools import REGISTRY, ToolContext, build_tool  # noqa: E402

skills.load()
import skills.planner as planner  # noqa: E402
from skills.planner import gcal, store  # noqa: E402


class FakeLLM(llm.Provider):
    name = "fake"

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    async def chat(self, messages, tools=None, **kw):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools, **kw})
        r = self.replies.pop(0) if self.replies else Reply("ok")
        if isinstance(r, Exception):
            raise r
        return r


def call(name, **args):
    return {"id": f"c-{name}", "name": name, "arguments": args}


def run(coro):
    return asyncio.run(coro)


def reset():
    for table in ("items", "messages", "pending_actions", "audit_log"):
        db.conn.execute(f"DELETE FROM {table}")
    db.conn.execute("DELETE FROM meta WHERE key='history_floor'")
    db.conn.commit()
    router._recent.clear()
    router._seen.clear()


def said(text, **kw):
    return ToolContext(extra={"user_text": text}, **kw)


class TimeTest(unittest.TestCase):
    def setUp(self):
        self._now = db.now
        db.now = lambda: datetime(2026, 12, 3, 23, 50)  # a Thursday, late

    def tearDown(self):
        db.now = self._now

    def test_formats_models_actually_send(self):
        cases = {
            "Friday 2026-12-04 15:00": "2026-12-04 15:00",     # rejected before: weekday + ISO date
            "Friday 2026-12-04 3:00 PM": "2026-12-04 15:00",
            "Thu Dec 03 18:00": "2026-12-03 18:00",            # the bot's own display format, echoed back
            "Tue Nov 10 10:00": "2026-11-10 10:00",            # ...for an overdue item: the weekday picks the year
            "December 18 at 7": "2026-12-18 19:00",
            "12/18 7pm": "2026-12-18 19:00",
            "3pm tomorrow": "2026-12-04 15:00",
            "tomorrow morning": "2026-12-04 09:00",
            "tomorrow 9": "2026-12-04 09:00",
            "tonight at 9": "2026-12-03 21:00",
            "in 2 days at 5pm": "2026-12-05 17:00",
            "in an hour and a half": "2026-12-04 01:20",
            "end of month": "2026-12-31",
            "monday next week": "2026-12-07",
            "jan 5": "2027-01-05",                              # already past this year
            "2026-12-04T15:00:00Z": "2026-12-04 15:00",
            "Dec 4th, 2026 at 3:00 PM": "2026-12-04 15:00",
        }
        for phrase, want in cases.items():
            self.assertEqual(db.normalize(phrase), want, phrase)

    def test_unreadable_or_contradictory_times_are_refused_not_guessed(self):
        for phrase in ("someday", "5", "25:00", "feb 30", "friday after the thing"):
            self.assertRaises(ValueError, db.normalize, phrase)
        with self.assertRaises(ValueError) as e:
            db.normalize("Saturday 2026-12-04")  # that date is a Friday
        self.assertIn("Friday", str(e.exception))


class ToolInputTest(unittest.TestCase):
    def test_names_enums_and_types_are_read_forgivingly(self):
        seen = {}

        def f(title: str, kind: Literal["event", "task"], due_at: str = None, count: int = 1, urgent: bool = False):
            seen.update(title=title, kind=kind, due_at=due_at, count=count, urgent=urgent)
            return "ok"
        t = build_tool(f, aliases={"when": "due_at", "name": "title"})
        out = run(t.run({"name": "Dentist", "Kind": "Tasks", "when": "friday", "count": "#3", "urgent": "yes",
                         "invented": "x", "extra": None}, ToolContext()))
        self.assertEqual(out, "ok")
        self.assertEqual(seen, {"title": "Dentist", "kind": "task", "due_at": "friday", "count": 3, "urgent": True})

    def test_wrong_values_come_back_as_instructions(self):
        t = build_tool(lambda kind: "ok")
        t.parameters["properties"]["kind"] = {"type": "string", "enum": ["event", "task"]}
        out = run(t.run({"kind": "banana"}, ToolContext()))
        self.assertIn("isn't allowed", out)
        self.assertIn("event, task", out)

        def g(n: int):
            return "ok"
        self.assertIn("whole number", run(build_tool(g).run({"n": "several"}, ToolContext())))

    def test_misspelled_tool_names_resolve(self):
        ctx = ToolContext()
        for name in ("addItem", "planner.add_item", "add-item", "add_items"):
            self.assertEqual(REGISTRY.resolve(name, ctx).name, "add_item", name)
        self.assertIsNone(REGISTRY.resolve("launch_missiles", ctx))

    def test_json_repair(self):
        self.assertEqual(llm.repair_json('```json\n{"a": 1,}\n```'), {"a": 1})
        self.assertEqual(llm.repair_json("{'a': 'b'}"), {"a": "b"})
        self.assertEqual(llm.repair_json('{"a": {"b": 2}'), {"a": {"b": 2}})
        self.assertIsNone(llm.repair_json("not json at all"))


class LlmRetryTest(unittest.TestCase):
    def test_transient_errors_and_garbled_tool_calls_are_retried(self):
        fake = FakeLLM(ConnectionError("reset"), llm.MalformedToolCall("bad json"), Reply("fine"))
        llm.set_provider(fake)
        config.LLM_RETRIES = 2
        self.assertEqual(run(llm.chat([{"role": "user", "content": "hi"}])).content, "fine")
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(fake.calls[2]["temperature"], 0.0)  # after a garbled tool call: no randomness

    def test_other_errors_are_not_retried(self):
        fake = FakeLLM(ValueError("nope"), Reply("never"))
        llm.set_provider(fake)
        with self.assertRaises(ValueError):
            run(llm.chat([{"role": "user", "content": "hi"}]))
        self.assertEqual(len(fake.calls), 1)


class AgentGuardTest(unittest.TestCase):
    def setUp(self):
        reset()

    def test_false_claim_gets_a_forced_json_decision(self):
        """The model says "I've added it" without a tool call: it is asked again with a JSON schema, and the
        call it then names is executed."""
        decision = json.dumps({"intent": "act", "reply": "", "calls": [
            {"tool": "add_item", "arguments": {"title": "Buy stamps", "kind": "task", "category": "personal"}}]})
        fake = FakeLLM(Reply("I've added the task to your list!"), Reply(decision), Reply("Added: buy stamps."))
        llm.set_provider(fake)
        reply = run(agent.chat("add a task to buy stamps", ToolContext(conversation="a1")))
        self.assertIn("-# ✔ Saved", reply)
        self.assertIsNotNone(fake.calls[1].get("schema"))            # the second request was schema-constrained
        names = [v["properties"]["tool"]["const"] for v in fake.calls[1]["schema"]["properties"]["calls"]["items"]["anyOf"]]
        self.assertIn("add_item", names)
        self.assertEqual(len(store.find_open("buy stamps")), 1)

    def test_decision_with_no_calls_uses_its_reply(self):
        decision = json.dumps({"intent": "answer", "calls": [], "reply": "Which task do you mean?"})
        fake = FakeLLM(Reply("I've closed it for you."), Reply(decision))
        llm.set_provider(fake)
        reply = run(agent.chat("close it", ToolContext(conversation="a2")))
        self.assertEqual(reply, "Which task do you mean?")

    def test_a_question_back_is_not_treated_as_a_false_claim(self):
        fake = FakeLLM(Reply("Which list should that go on?"))
        llm.set_provider(fake)
        run(agent.chat("add milk", ToolContext(conversation="a3")))
        self.assertEqual(len(fake.calls), 1)

    def test_false_claims_and_echoes_never_reach_the_models_history(self):
        db.add_message("user", "add a task to X", "h")
        db.add_message("assistant", "I've added the task **X**.\n" + agent._UNSAVED, "h")
        db.add_message("user", "[work update logged] did things", "h")
        db.add_message("assistant", "[work update logged] Nice work!\n-# 🏠 #37 made-up receipt", "h")
        llm.set_provider(FakeLLM())
        msgs, _ = run(agent.build_messages("hello", ToolContext(conversation="h")))
        texts = [m["content"] for m in msgs[1:-1]]
        self.assertEqual(texts[1], agent._RETRACTED)
        self.assertEqual(texts[3], "Nice work!")

    def test_tool_calls_are_replayed_in_history(self):
        fake = FakeLLM(Reply("", [call("add_item", title="Water plants", kind="task", category="personal")]), Reply("Added."))
        llm.set_provider(fake)
        run(agent.chat("add a task to water plants", ToolContext(conversation="t")))
        msgs, _ = run(agent.build_messages("and another", ToolContext(conversation="t")))
        roles = [m["role"] for m in msgs[1:-1]]
        self.assertEqual(roles, ["user", "assistant", "tool", "assistant"])
        self.assertEqual(msgs[2]["tool_calls"][0]["name"], "add_item")

    def test_history_floor_hides_older_messages(self):
        db.add_message("user", "old question", "f")
        db.add_message("assistant", "I can't do that.", "f")
        db.set_meta("history_floor", str(db.conn.execute("SELECT MAX(id) FROM messages").fetchone()[0]))
        try:
            db.add_message("user", "new question", "f")
            self.assertEqual([m["content"] for m in db.recent_messages(10, "f")], ["new question"])
            self.assertEqual(len(db.recent_messages(10, "f", floor=False)), 3)
        finally:  # other test modules share this database and restart message ids after clearing it
            db.conn.execute("DELETE FROM meta WHERE key='history_floor'")
            db.conn.commit()


class ConfirmTest(unittest.TestCase):
    def setUp(self):
        reset()
        self.ran = []

        def wipe(what: str) -> str:
            self.ran.append(what)
            return f"Wiped {what}."
        self.tool = build_tool(wipe, name="wipe_test", writes=True, confirm=lambda a, c: f"Wipe {a['what']}?")
        REGISTRY.add(self.tool)

    def tearDown(self):
        REGISTRY.tools.pop("wipe_test", None)

    def test_gated_tool_waits_then_runs_once(self):
        ctx = ToolContext(conversation="c")
        out = run(REGISTRY.run("wipe_test", {"what": "cache"}, ctx))
        self.assertTrue(out.startswith(confirm.PREFIX))
        self.assertEqual(self.ran, [])
        action = ctx.extra["pending"][0]
        self.assertEqual(run(REGISTRY.run("wipe_test", {"what": "cache"}, ctx)).split(":")[0], out.split(":")[0])  # same question re-used
        self.assertEqual(len(confirm.pending("c")), 1)
        self.assertIn("Wiped cache", run(confirm.resolve(action["id"], True, "Sam")))
        self.assertIn("already", run(confirm.resolve(action["id"], True, "Sam")))  # a double click
        self.assertEqual(self.ran, ["cache"])
        actions = [r["action"] for r in db.audit_recent(10)]
        self.assertIn("confirm:requested", actions)
        self.assertIn("confirm:approved", actions)

    def test_deny_and_plain_yes_no(self):
        ctx = ToolContext(conversation="c")
        run(REGISTRY.run("wipe_test", {"what": "logs"}, ctx))
        self.assertIn("Cancelled", run(router.handle("no", ToolContext(conversation="c"))))
        self.assertEqual(self.ran, [])
        run(REGISTRY.run("wipe_test", {"what": "logs"}, ToolContext(conversation="c")))
        self.assertIn("Wiped logs", run(router.handle("yes please", ToolContext(conversation="c"))))
        self.assertEqual(self.ran, ["logs"])

    def test_expired_questions_dont_run(self):
        ctx = ToolContext(conversation="c")
        run(REGISTRY.run("wipe_test", {"what": "old"}, ctx))
        db.conn.execute("UPDATE pending_actions SET expires_at='2000-01-01T00:00:00'")
        db.conn.commit()
        self.assertIn("expired", run(confirm.resolve(ctx.extra["pending"][0]["id"], True)))
        self.assertEqual(self.ran, [])

    def test_agent_reports_waiting_not_done(self):
        fake = FakeLLM(Reply("", [call("wipe_test", what="cache")]), Reply("I've asked you to confirm."))
        llm.set_provider(fake)
        ctx = ToolContext(conversation="c")
        reply = run(agent.chat("wipe the cache", ctx))
        self.assertIn("-# ⏳ Needs confirmation", reply)
        self.assertNotIn("✔", reply)
        self.assertEqual(len(ctx.extra["pending"]), 1)

    def test_commands(self):
        ctx = ToolContext(conversation="c")
        run(REGISTRY.run("wipe_test", {"what": "tmp"}, ctx))
        self.assertIn("Confirm #", run(router.handle("!pending", ToolContext(conversation="c"))))
        self.assertIn("Wiped tmp", run(router.handle("!confirm", ToolContext(conversation="c"))))


class PlannerGuardTest(unittest.TestCase):
    def setUp(self):
        reset()
        self.split = (config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID)

    def tearDown(self):
        config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID = self.split
        gcal.mark_up()

    def add(self, title, kind="task", category="personal", **kw):
        return store.add_item(title, kind, category=category, **kw)

    def test_close_means_complete_not_delete(self):
        item = self.add("Agent channel")
        out = run(REGISTRY.run("delete_item", {"item": "agent channel"}, said("close the agent channel one")))
        self.assertIn("closed, not deleted", out)
        self.assertTrue(store.get_item(item["id"])["done"])
        other = self.add("Old idea")
        self.assertIn("Deleted", run(REGISTRY.run("delete_item", {"item": "old idea"}, said("delete the old idea task"))))
        self.assertIsNotNone(store.get_item(other["id"])["deleted_at"])

    def test_bare_number_means_list_position_when_no_such_open_item(self):
        a, b, c = self.add("Alpha"), self.add("Bravo"), self.add("Charlie")
        db.conn.execute("UPDATE items SET id=id+30")   # ids 31..33: "3" can only be a position
        db.conn.commit()
        db.add_message("assistant", "1. **Alpha** — no date\n2. **Bravo** — no date\n3. **Charlie** — no date", "p")
        ctx = said("close 3", conversation="p")
        refs, notes = planner.references("close 3", "p", ctx)
        self.assertEqual(refs[3]["title"], "Charlie")
        self.assertIn("number 3 in the list", notes[0])
        # The model resolving it wrongly by title is stopped once and told which item was meant.
        ctx.extra["item_refs"] = refs
        self.assertIn("points at", run(REGISTRY.run("complete_item", {"item": "Alpha"}, ctx)))
        self.assertIn("Charlie", run(REGISTRY.run("complete_item", {"item": "3"}, ctx)))

    def test_ambiguous_number_is_not_guessed(self):
        first = self.add("Has id one")
        self.add("Second")
        db.conn.execute("UPDATE items SET id=40 WHERE id=?", (first["id"] + 1,))
        db.conn.commit()
        db.add_message("assistant", "1. #40 Second", "q")   # "1" = item #1, or the first line (#40)?
        ctx = said("close 1", conversation="q")
        refs, notes = planner.references("close 1", "q", ctx)
        self.assertEqual(refs, {})
        self.assertIn("unclear", notes[0])
        self.assertIn("Nothing was changed", run(REGISTRY.run("complete_item", {"item": "Second"}, ctx)))

    def test_shortcuts_close_and_list_without_the_model(self):
        a, b = self.add("Go links", category="work"), self.add("Docs", category="work")
        fake = FakeLLM()
        llm.set_provider(fake)
        out = run(router.handle(f"Tasks {a['id']} and {b['id']} are all complete", ToolContext(conversation="s"), {}))
        self.assertIn("✅ Closed:", out)
        self.assertTrue(store.get_item(a["id"])["done"] and store.get_item(b["id"])["done"])
        self.add("Buy stamps")
        listing = run(router.handle("list all my tasks", ToolContext(conversation="s"), {}))
        self.assertIn("1. ", listing)
        self.assertIn("Buy stamps", listing)
        self.assertEqual(fake.calls, [])  # the model was never asked
        # ...and "close 1" then means the first line of that list.
        self.assertIn("Buy stamps", run(router.handle("close 1", ToolContext(conversation="s"), {})))
        # A message that is more than the pattern goes to the model.
        self.add("Call mom")
        run(router.handle("close the call mom one and tell me a joke", ToolContext(conversation="s"), {}))
        self.assertEqual(len(fake.calls), 1)

    def test_delete_that_acts_on_the_item_just_made(self):
        fake = FakeLLM(Reply("", [call("add_item", title="Call the dentist", kind="task", category="personal")]), Reply("Added."))
        llm.set_provider(fake)
        run(router.handle("add a task to call the dentist", ToolContext(conversation="d"), {}))
        out = run(router.handle("actually delete that", ToolContext(conversation="d"), {}))
        self.assertIn("Removed", out)
        self.assertEqual(store.find_open("call the dentist"), [])

    def test_invented_details_are_dropped(self):
        ctx = said("add a task to buy stamps")
        out = run(REGISTRY.run("add_item", {"title": "Buy stamps", "kind": "task", "category": "personal",
                                            "due_at": "tomorrow 9am", "notes": "Purchase postage for holiday cards."}, ctx))
        item = store.find_open("buy stamps")[0]
        self.assertIsNone(item["due_at"])       # no date was mentioned
        self.assertEqual(item["notes"], "")     # nor any details
        self.assertIn("no date was given", out)
        ctx = said("remind me to call the dentist tomorrow morning")
        first = run(REGISTRY.run("add_item", {"title": "Call the dentist about the cracked molar", "kind": "reminder",
                                              "category": "personal", "due_at": "tomorrow 9am"}, ctx))
        self.assertIn("didn't say", first)      # "cracked molar" came from nowhere
        ok = run(REGISTRY.run("add_item", {"title": "Call the dentist", "kind": "reminder", "category": "personal",
                                           "due_at": "tomorrow 9am"}, ctx))
        self.assertIn("⏰", ok)                  # a reminder gets a ping time, not a due date

    def test_repeated_request_isnt_saved_twice(self):
        args = {"title": "Promote AI support", "kind": "task", "category": "work"}
        self.assertIn("Saved", run(REGISTRY.run("add_item", dict(args), ToolContext())))
        self.assertIn("Already saved", run(REGISTRY.run("add_item", dict(args), ToolContext())))
        self.assertEqual(len(store.find_open("promote ai support")), 1)

    def test_midnight_nobody_asked_for_is_a_date(self):
        out = run(REGISTRY.run("add_item", {"title": "Review PR #42", "kind": "task", "category": "work",
                                            "due_at": "2030-01-05 00:00"}, said("add a task to review PR #42 due jan 5 2030")))
        self.assertIn("09:00", out)

    def test_loose_titles_match(self):
        item = self.add("Set up the Linux desktop for development")
        self.assertEqual(store.find_open("setup the linux desktop for dev")[0]["id"], item["id"])
        self.assertEqual(store.find_open(f"task #{item['id']}")[0]["id"], item["id"])
        store.complete_item(item["id"])
        self.assertIn("already done", run(REGISTRY.run("complete_item", {"item": "linux desktop"}, ToolContext())))

    def test_event_is_kept_when_google_is_down(self):
        real = (gcal.enabled, gcal.create_event)
        gcal.enabled = lambda: True

        def boom(*a, **k):
            raise RuntimeError("invalid_grant: Bad Request")
        gcal.create_event = boom
        try:
            out = run(REGISTRY.run("add_item", {"title": "Holiday party", "kind": "event", "category": "social",
                                                "due_at": "2030-12-18 19:00"}, ToolContext()))
            self.assertIn("Saved in the bot only for now", out)
            self.assertEqual(len(store.unsynced_events()), 1)   # uploaded by the next successful sync
            self.assertTrue(gcal.STATE["auth"])
            self.assertIn("disconnected", gcal.down_note())
            self.assertGreater(gcal.retry_minutes(), config.GCAL_SYNC_MINUTES - 1)
        finally:
            gcal.enabled, gcal.create_event = real

    def test_changing_a_google_event_asks_first(self):
        item = self.add("Team offsite", kind="event", due_at="2030-06-01 10:00")
        store.set_gcal_id(item["id"], "g123")
        real = gcal.enabled
        gcal.enabled = lambda: True
        try:
            ctx = said("delete the team offsite")
            out = run(REGISTRY.run("delete_item", {"item": "team offsite"}, ctx))
            self.assertTrue(out.startswith(confirm.PREFIX))
            self.assertIsNone(store.get_item(item["id"])["deleted_at"])
            out = run(REGISTRY.run("update_item", {"item": "team offsite", "due_at": "2030-06-02 10:00"}, said("move it")))
            self.assertTrue(out.startswith(confirm.PREFIX))
            self.assertEqual(store.get_item(item["id"])["due_at"], "2030-06-01T10:00")
            # Notes are added to the event's Google description, which guests see: that needs a yes too.
            self.assertTrue(planner._confirm_update({"item": "team offsite", "notes": "bring laptop"}, said("x")))
        finally:
            gcal.enabled = real

    def test_planner_request_in_the_agents_channel_is_rerouted(self):
        config.WORK_CHANNEL_ID, config.PERSONAL_CHANNEL_ID = 111, 222
        off = config.AREA_SKILLS_OFF
        config.AREA_SKILLS_OFF = {"main": {"planner", "checkins"}, "work": {"delegate"}, "personal": {"delegate"}}
        try:
            main = ToolContext(area="main", conversation="main")
            self.assertEqual(planner.reroute("add a task to buy milk", main), "personal")
            self.assertEqual(planner.reroute("remind me about the work standup at 9", main), "work")
            self.assertIsNone(planner.reroute("start an agent to add a task list to deck-helper", main))
            self.assertEqual(planner.reroute("delete the Confirm test event", main), "personal")
            self.assertEqual(planner.reroute("move the team meeting to friday", main), "personal")
            self.assertIsNone(planner.reroute("cancel ticket 4", main))
            self.assertIsNone(planner.reroute("what's a good name for a cat?", main))
            ctx = ToolContext(area="main", conversation="main")
            self.add("Docs", category="work")
            out = run(router.handle("list all work tasks", ctx, {}))
            self.assertIn("Docs", out)
            self.assertIn("↪ handled as part of your work list", out)
        finally:
            config.AREA_SKILLS_OFF = off


class RouterTest(unittest.TestCase):
    def setUp(self):
        reset()

    def test_rate_limit_and_duplicates(self):
        limit, config.RATE_LIMIT_PER_MINUTE = config.RATE_LIMIT_PER_MINUTE, 3
        try:
            llm.set_provider(FakeLLM())
            ctx = lambda: ToolContext(conversation="r", speaker="Sam")  # noqa: E731
            for _ in range(3):
                self.assertNotIn("lot of messages", run(router.handle("!help", ctx(), {})))
            self.assertIn("lot of messages", run(router.handle("!help", ctx(), {})))
        finally:
            config.RATE_LIMIT_PER_MINUTE = limit
        self.assertFalse(router.duplicate(42))
        self.assertTrue(router.duplicate(42))

    def test_mistyped_command_gets_a_suggestion(self):
        llm.set_provider(FakeLLM())
        self.assertIn("`!status`", run(router.handle("!stauts", ToolContext(conversation="r2"), {})))

    def test_model_outage_still_confirms_a_logged_checkin(self):
        llm.set_provider(FakeLLM(*[ConnectionError("down")] * 5))
        config.LLM_RETRIES = 0
        out = run(router.handle("!update shipped the thing", ToolContext(conversation="r3"), {}))
        self.assertIn("Logged", out)
        with self.assertRaises(ConnectionError):
            run(router.handle("hello there", ToolContext(conversation="r3"), {}))
        self.assertIn("model:error", [r["action"] for r in db.audit_recent(5)])


class HealthAndAuditTest(unittest.TestCase):
    def test_health_report(self):
        llm.set_provider(FakeLLM())
        report = run(health.check())
        self.assertTrue(report["checks"]["db"]["ok"])
        self.assertEqual(report["checks"]["db"]["journal_mode"], "wal")
        self.assertIn("planner", report["checks"])
        self.assertNotIn("system", report["checks"])   # it imports the health module; that is not a hook
        self.assertNotIn("Error", health.render(report))
        self.assertIn("database", health.render(report))

    def test_writes_are_audited(self):
        reset()
        run(REGISTRY.run("add_item", {"title": "Audit me", "kind": "task", "category": "personal"},
                         ToolContext(conversation="au", speaker="Sam")))
        run(REGISTRY.run("add_item", {"title": "x"}, ToolContext(conversation="au")))  # fails: missing arguments
        rows = db.audit_recent(5, "tool:")
        self.assertEqual([(r["action"], r["ok"]) for r in rows], [("tool:add_item", 0), ("tool:add_item", 1)])
        self.assertEqual(rows[1]["actor"], "Sam")
        self.assertIn("Audit me", run(router.handle("!audit", ToolContext(conversation="au"), {})))


class DiscordAdapterTest(unittest.TestCase):
    """bot.py without a connection: message splitting, where a message belongs, the buttons."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("DISCORD_TOKEN", "x")
        import bot
        cls.bot = bot

    def test_long_replies_split_at_line_breaks(self):
        text = "\n".join(f"{n}. " + "word " * 30 for n in range(60))
        parts = self.bot.chunks(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= self.bot.LIMIT for p in parts))
        self.assertTrue(all(p.split(".")[0].isdigit() for p in parts))      # each part starts at a list line
        self.assertEqual(self.bot.chunks("x" * 5000)[0], "x" * self.bot.LIMIT)  # nothing to break at: hard cut
        self.assertEqual(self.bot.chunks("   "), [])

    def test_buttons_carry_ids_that_survive_a_restart(self):
        async def go():
            view = self.bot.confirm_view(12)
            ids = [c.custom_id for c in view.children]
            self.assertEqual(ids, ["lb:confirm:12:yes", "lb:confirm:12:no"])
            self.assertIsNone(view.timeout)
            acts = self.bot.actions_view([{"label": "Merge PR", "tool": "merge_pr", "args": {"ticket": 7}, "style": "success"}])
            self.assertEqual(acts.children[0].custom_id, "lb:act:merge_pr:7")
            self.assertIsNone(self.bot.actions_view([]))
        run(go())

    def test_action_button_runs_its_tool_through_the_confirmation(self):
        """Pressing "Discard branch" under a ticket asks to confirm that ticket (it used to be refused as
        "the user didn't name ticket #n")."""
        seen = {}

        def gated(ticket: int) -> str:
            return "ran"
        tool = build_tool(gated, name="button_test", writes=True,
                          confirm=lambda a, c: seen.update(chosen=c.extra.get("ticket_chosen")) or "Sure?")
        REGISTRY.add(tool)
        sent, asked = [], []

        class Msg:
            content = ""

        class Response:
            async def defer(self):
                pass

        class Owner:
            id, display_name = config.OWNER_ID, "Sam"

        class Interaction:
            type = self.bot.discord.InteractionType.component
            data = {"custom_id": "lb:act:button_test:19"}
            user, response, message, channel = Owner(), Response(), Msg(), object()

        async def fake_send(dest, text, view=None):
            sent.append(text)

        async def fake_ask(dest, action):
            asked.append(action)
        real = (self.bot.send, self.bot.ask_confirmation)
        self.bot.send, self.bot.ask_confirmation = fake_send, fake_ask
        try:
            reset()
            run(self.bot.on_interaction(Interaction()))
        finally:
            self.bot.send, self.bot.ask_confirmation = real
            REGISTRY.tools.pop("button_test", None)
        self.assertEqual(seen["chosen"], 19)
        self.assertEqual(sent, [])
        self.assertEqual([a["tool"] for a in asked], ["button_test"])


class GuestAccessTest(unittest.TestCase):
    """Guests (ALLOWED_USER_IDS) chat and use harmless tools; everything else is the owner's."""
    GUEST_COMMANDS = {"!help", "!reset"}
    GUEST_TOOLS = {"calculate", "web_search", "read_webpage"}

    def setUp(self):
        reset()
        self.limit, config.RATE_LIMIT_PER_MINUTE = config.RATE_LIMIT_PER_MINUTE, 0

    def tearDown(self):
        config.RATE_LIMIT_PER_MINUTE = self.limit

    def test_guests_can_run_only_the_commands_meant_for_them(self):
        ran, originals = [], {name: c.fn for name, c in skills.COMMANDS.items()}
        fake = FakeLLM()
        llm.set_provider(fake)
        try:
            for name, c in skills.COMMANDS.items():
                c.fn = lambda args, ctx, name=name: ran.append(name) or "ran"
            for name in skills.COMMANDS:
                reply = run(router.handle(f"{name} 1", ToolContext(conversation="g", speaker="Jo", is_owner=False)))
                if name in self.GUEST_COMMANDS:
                    self.assertEqual(reply, "ran", name)
                else:
                    self.assertEqual(reply, f"Only the owner can use `{name}`.", name)
        finally:
            for name, fn in originals.items():
                skills.COMMANDS[name].fn = fn
        self.assertEqual(sorted(ran), sorted(self.GUEST_COMMANDS))
        self.assertEqual(fake.calls, [])  # a refused command never reaches the model

    def test_owner_commands_are_refused_for_guests(self):
        ctx = ToolContext(conversation="c")
        REGISTRY.add(build_tool(lambda what: f"Wiped {what}.", name="wipe_test", writes=True,
                                confirm=lambda a, c: f"Wipe {a['what']}?"))
        try:
            action = confirm.request("wipe_test", {"what": "cache"}, ctx, "Wipe cache?")
            guest = lambda: ToolContext(conversation="g", speaker="Jo", is_owner=False)  # noqa: E731
            for text in (f"!confirm {action['id']}", f"!deny {action['id']}", "!pending", "!audit"):
                self.assertIn("Only the owner", run(router.handle(text, guest())), text)
            self.assertEqual(len(confirm.pending("c")), 1)
        finally:
            REGISTRY.tools.pop("wipe_test", None)

    def test_guest_help_lists_only_guest_commands(self):
        guest = run(router.handle("!help", ToolContext(conversation="g", speaker="Jo", is_owner=False)))
        self.assertIn("`!help`", guest)
        self.assertIn("`!reset`", guest)
        self.assertNotIn("`!confirm`", guest)
        owner = run(router.handle("!help", ToolContext(conversation="o")))
        for name in skills.COMMANDS:
            self.assertIn(f"`{name}`", owner)

    def test_guests_can_use_only_the_tools_meant_for_them(self):
        guest = ToolContext(conversation="g", speaker="Jo", is_owner=False)
        self.assertEqual({t.name for t in REGISTRY.available(guest)} - self.GUEST_TOOLS, set())
        for name, t in REGISTRY.tools.items():
            self.assertEqual(t.owner_only, name not in self.GUEST_TOOLS, name)
            if t.owner_only and t.is_enabled():
                self.assertEqual(run(REGISTRY.run(name, {}, guest)), "Error: only the owner can do that.", name)

    def test_tools_are_owner_only_unless_opened_to_guests(self):
        self.assertTrue(build_tool(lambda: "ok", name="private_test").owner_only)
        self.assertFalse(build_tool(lambda: "ok", name="public_test", owner_only=False).owner_only)


class CommandParsingTest(unittest.TestCase):
    def setUp(self):
        reset()
        skills.command("!echotest")(lambda args, ctx: f"args={args!r}")

    def tearDown(self):
        skills.COMMANDS.pop("!echotest", None)

    def test_command_name_ends_at_any_whitespace(self):
        for text in ("!echotest\nline one\nline two", "!echotest\tline one\nline two", "!echotest  line one\nline two"):
            self.assertEqual(run(router.handle(text, ToolContext(conversation="p"))), "args='line one\\nline two'", text)
        self.assertEqual(run(router.handle("!EchoTest", ToolContext(conversation="p"))), "args=''")

    def test_update_on_its_own_line_is_logged(self):
        llm.set_provider(FakeLLM(Reply("Nice work.")))
        self.assertEqual(run(router.handle("!update\nshipped the thing", ToolContext(conversation="p2"))), "Nice work.")

    def test_continue_keeps_the_whole_message_after_a_line_break(self):
        from unittest import mock
        delegate = skills.SKILLS["delegate"]
        with mock.patch.object(delegate.runner, "continue_task", return_value="queued") as continue_task:
            for args in ("31\ndo the thing\nand test it", "31 do the thing\nand test it", "#31\tdo the thing\nand test it"):
                self.assertEqual(delegate._continue_cmd(args, ToolContext()), "queued")
                continue_task.assert_called_with(31, "do the thing\nand test it")


class TicketCommandTest(unittest.TestCase):
    def setUp(self):
        reset()
        self.repos, config.AGENT_REPOS = config.AGENT_REPOS, {"demo": _tmp}

    def tearDown(self):
        config.AGENT_REPOS = self.repos

    def test_ticket_command_usage_names_the_command_typed(self):
        for name in ("!merge", "!closepr", "!discard"):
            self.assertEqual(run(router.handle(name, ToolContext(conversation="tk"))), f"Usage: `{name} <ticket number>`")

    def test_ticket_commands_count_as_naming_the_ticket(self):
        tickets = skills.SKILLS["delegate"].store
        for text, question in (("!closepr {}", "without merging"), ("!merge {}", "Merge "), ("!discard {}", "Discard ticket")):
            t = tickets.create_task("Fix the thing.", "demo", "standard", "claude", "sonnet", queued=False)
            tickets.update_task(t["id"], status="awaiting_review", pr_url="https://github.com/o/demo/pull/9",
                                branch="agent/1-fix")
            ctx = ToolContext(conversation="tk")
            self.assertEqual(run(router.handle(text.format(t["id"]), ctx)), "", text)
            self.assertIn(question, ctx.extra["pending"][0]["summary"], text)


if __name__ == "__main__":
    unittest.main()

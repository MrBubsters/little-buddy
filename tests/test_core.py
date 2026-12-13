"""Engine tests with a scripted fake model: no Ollama, Discord or Google needed.

    .venv\\Scripts\\python -m unittest discover tests
"""
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import timedelta

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(_tmp, "test.db"), GCAL_ENABLED="false", WEB_ENABLED="false",
                  PERSONA_FILE=os.path.join(_tmp, "none.md"), TIMEZONE="UTC", EMBED_MODEL="",
                  LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from typing import Annotated, Literal  # noqa: E402

import config  # noqa: E402
from core import agent, db, llm, memory, scheduler, skills  # noqa: E402
from core.app import app  # noqa: E402
from core.llm import Reply  # noqa: E402
from core.tools import REGISTRY, ToolContext, build_tool  # noqa: E402

skills.load()
from skills.planner import store  # noqa: E402  (after load: the skill creates its tables)


class FakeLLM(llm.Provider):
    """Replays scripted replies and records what it was sent."""
    name = "fake"

    def __init__(self, *replies: Reply):
        self.replies, self.calls = list(replies), []

    async def chat(self, messages, tools=None, **kw):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        reply = self.replies.pop(0) if self.replies else Reply("ok")
        if isinstance(reply, Exception):
            raise reply
        return reply


def call(name, **args):
    return {"id": f"c-{name}", "name": name, "arguments": args}


def run(coro):
    return asyncio.run(coro)


@contextlib.contextmanager
def settings(**values):
    """Set config values for one test, whatever environment the first test module to load started with."""
    before = {name: getattr(config, name) for name in values}
    for name, value in values.items():
        setattr(config, name, value)
    try:
        yield
    finally:
        for name, value in before.items():
            setattr(config, name, value)


def request_tokens(messages, schemas):
    """Everything one request sends, as the agent counts it: every message, replayed tool calls, tool schemas."""
    return llm.tokens(json.dumps(schemas)) + sum(
        llm.tokens(m["content"]) + (llm.tokens(json.dumps(m["tool_calls"])) if m.get("tool_calls") else 0)
        for m in messages)


class ToolSchemaTest(unittest.TestCase):
    def test_schema_from_signature(self):
        def f(ctx, title: Annotated[str, "the title"], kind: Literal["a", "b"], n: int = 3, flag: bool = False):
            """Do a thing.

            Longer explanation that should not be in the description."""
        t = build_tool(f)
        p = t.parameters
        self.assertEqual(t.description, "Do a thing.")
        self.assertEqual(p["required"], ["title", "kind"])
        self.assertEqual(p["properties"]["kind"], {"type": "string", "enum": ["a", "b"]})
        self.assertEqual(p["properties"]["title"]["description"], "the title")
        self.assertEqual(p["properties"]["n"]["type"], "integer")
        self.assertNotIn("ctx", p["properties"])
        self.assertTrue(t.wants_ctx)

    def test_coercion_and_errors(self):
        seen = {}

        def g(id: int, note: str = ""):
            seen.update(id=id, note=note)
            return "fine"
        t = build_tool(g)
        self.assertEqual(run(t.run({"id": "#7", "note": "", "junk": 1}, ToolContext())), "fine")
        self.assertEqual(seen, {"id": 7, "note": ""})
        self.assertIn("missing required", run(t.run({}, ToolContext())))

    def test_guests_dont_see_owner_only_tools(self):
        guest = {t.name for t in REGISTRY.available(ToolContext(is_owner=False))}
        owner = {t.name for t in REGISTRY.available(ToolContext())}
        self.assertIn("remember", owner)
        self.assertNotIn("remember", guest)
        self.assertIn("calculate", guest)

    def test_disabled_tools_hidden(self):
        self.assertNotIn("web_search", {t.name for t in REGISTRY.available(ToolContext())})


class SkillsTest(unittest.TestCase):
    def test_all_skills_load(self):
        self.assertEqual(skills.FAILED, {})
        for name in ("planner", "checkins", "memory", "jobs", "utilities", "web", "system"):
            self.assertIn(name, skills.SKILLS)

    def test_commands(self):
        out = run(skills.run_command("!help", ToolContext()))
        self.assertIn("!agenda", out)
        self.assertIsNone(run(skills.run_command("hello", ToolContext())))

    def test_calculate(self):
        self.assertIn("= 190.5", run(REGISTRY.run("calculate", {"expression": "1,250*0.15+max(2,3)"}, ToolContext())))
        self.assertIn("Error", run(REGISTRY.run("calculate", {"expression": "__import__('os')"}, ToolContext())))


class AgentTest(unittest.TestCase):
    def setUp(self):
        db.clear_messages(None)

    def test_tool_loop_receipts_and_history(self):
        fake = FakeLLM(Reply("", [call("remember", fact="Sam's sister is Ana.")]), Reply("Got it, noted!"))
        llm.set_provider(fake)
        reply = run(agent.chat("my sister is Ana", ToolContext()))
        self.assertTrue(reply.startswith("Got it, noted!"))
        self.assertIn("-# ✔ Remembered", reply)
        # The second request saw the tool result.
        self.assertEqual(fake.calls[1]["messages"][-1]["role"], "tool")
        self.assertEqual([m["role"] for m in db.recent_messages(5)], ["user", "assistant"])
        self.assertTrue(any("Ana" in m["content"] for m in memory.entries("fact")))

    def test_prompt_is_general_and_includes_skills(self):
        llm.set_provider(FakeLLM(Reply("hi")))
        msgs, schemas = run(agent.build_messages("hello", ToolContext()))
        system, newest = msgs[0]["content"], msgs[-1]["content"]
        self.assertIn("generalist", system)
        self.assertIn("schedule_job", system)                    # jobs guide
        self.assertIn("Calendar for resolving dates", newest)    # planner's live context
        self.assertTrue(newest.startswith("<context>") and newest.endswith("hello"))
        self.assertTrue(any(s["function"]["name"] == "add_item" for s in schemas))

    def test_system_prompt_is_cacheable(self):
        """Nothing that changes between messages may leak into the system prompt (it breaks prompt caching)."""
        llm.set_provider(FakeLLM())
        first = run(agent.build_messages("what's on today?", ToolContext()))[0][0]["content"]
        run(memory.add("Plays the cello on Tuesdays.", "fact"))
        second = run(agent.build_messages("tell me about cello", ToolContext()))[0][0]["content"]
        self.assertEqual(first, second)
        self.assertNotIn(db.now().strftime("%Y-%m-%d"), first)

    def test_guest_message_is_attributed(self):
        fake = FakeLLM(Reply("hey"))
        llm.set_provider(fake)
        run(agent.chat("hi there", ToolContext(is_owner=False, speaker="Jo", conversation="g")))
        sent = fake.calls[0]["messages"]
        self.assertTrue(sent[-1]["content"].endswith("(Jo says) hi there"))
        self.assertIn("NOT Sam", sent[-1]["content"])
        self.assertEqual(db.recent_messages(2, "g")[0]["content"], "(Jo says) hi there")  # history stays clean

    def test_step_limit_forces_answer(self):
        loops = [Reply("", [call("list_jobs")]) for _ in range(20)]
        fake = FakeLLM(*loops)
        llm.set_provider(fake)
        run(agent.chat("loop forever", ToolContext(conversation="loop")))
        self.assertIsNone(fake.calls[-1]["tools"])  # final step had tools withdrawn

    def test_unbacked_promise_gets_one_nudge(self):
        fake = FakeLLM(Reply("Sure, I'll check in with you in 2 hours."),
                       Reply("", [call("schedule_job", instruction="Ask about the slides", at="in 2 hours")]),
                       Reply("Scheduled, talk soon."))
        llm.set_provider(fake)
        reply = run(agent.chat("in 2 hours check on my slides", ToolContext(conversation="p")))
        self.assertIn("Scheduled", reply)
        self.assertIn("System check", fake.calls[1]["messages"][-1]["content"])

    def test_unbacked_claim_gets_one_nudge(self):
        run(REGISTRY.run("add_item", {"title": "Backlog review", "kind": "task", "category": "work"}, ToolContext()))
        fake = FakeLLM(Reply("Got it! I've updated your task status."),
                       Reply("", [call("complete_item", item="backlog review")]),
                       Reply("Marked the backlog review done."))
        llm.set_provider(fake)
        reply = run(agent.chat("we finished the backlog review", ToolContext(conversation="c")))
        self.assertIn("System check", fake.calls[1]["messages"][-1]["content"])
        self.assertIn("-# ✔ Done:", reply)

    def test_receipts_are_kept_out_of_model_history(self):
        """The model copied old '-# ✔ Done:' lines and 'closed' tasks without calling a tool (ticket #15)."""
        db.add_message("user", "close task 14", "r")
        db.add_message("assistant", "Closed it.\n-# ✔ Done: 💼 #14 [task/work] Go links ✅", "r")
        msgs, _ = run(agent.build_messages("list my tasks", ToolContext(conversation="r")))
        self.assertEqual(msgs[2]["content"], "Closed it.")
        self.assertFalse(any("-# ✔" in (m["content"] or "") for m in msgs))

    def test_fake_receipts_are_stripped_and_nudged(self):
        run(REGISTRY.run("add_item", {"title": "Update go links", "kind": "task", "category": "work"}, ToolContext()))
        fake = FakeLLM(Reply("Sure thing!\n-# ✔ Closed: 💼 #14 [task/work] Update go links ✅"),
                       Reply("", [call("complete_item", item="go links")]),
                       Reply("Done, go links is closed."))
        llm.set_provider(fake)
        reply = run(agent.chat("close the go links task", ToolContext(conversation="f")))
        self.assertIn("System check", fake.calls[1]["messages"][-1]["content"])
        self.assertNotIn("Closed:", reply)
        self.assertIn("-# ✔ Done:", reply)

    def test_claim_still_unbacked_after_nudge_is_flagged(self):
        fake = FakeLLM(Reply("I've closed tasks #14 and #15."), Reply("I've closed tasks #14 and #15."))
        llm.set_provider(fake)
        reply = run(agent.chat("close 14 and 15", ToolContext(conversation="u")))
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("Nothing was changed", reply)
        self.assertNotIn("-# ✔", reply)

    def test_no_claim_nudge_for_logged_checkin_or_plain_reply(self):
        for text, answer in (("[work update logged] shipped it", "I've logged it, nice work!"), ("hi", "Hey!")):
            fake = FakeLLM(Reply(answer))
            llm.set_provider(fake)
            run(agent.chat(text, ToolContext(conversation="c2")))
            self.assertEqual(len(fake.calls), 1, text)

    def test_history_is_budgeted(self):
        for i in range(30):
            db.add_message("user", f"message {i} " + "x" * 2000, "big")
            db.add_message("assistant", "ok", "big")
        llm.set_provider(FakeLLM())
        with settings(LLM_CONTEXT=8192, LLM_REPLY_TOKENS=1024):
            msgs, schemas = run(agent.build_messages("hi", ToolContext(conversation="big")))
        total = sum(llm.tokens(m["content"]) for m in msgs)
        self.assertLess(total, 8192)
        self.assertGreater(len(msgs), 2)
        self.assertLessEqual(request_tokens(msgs, schemas) + 1024, 8192)  # with the tools and the reply's share
        # The previous exchange is there even though its message is long: cut down, not dropped.
        self.assertEqual([m["role"] for m in msgs[-3:]], ["user", "assistant", "user"])
        self.assertTrue(msgs[-3]["content"].startswith("message 29 "))
        self.assertEqual(msgs[-2]["content"], "ok")

    def _chatty_history(self, conversation):
        for i in range(10):
            db.add_message("user", f"what about thing number {i}? tell me a bit more about it", conversation)
            db.add_message("assistant", f"Thing {i} is fine. " + "Here is some detail about it. " * 6, conversation)

    def test_default_context_keeps_the_previous_exchange(self):
        """All skills on the default 6144-token context: the last exchange is sent whole and the request fits."""
        self._chatty_history("small")
        llm.set_provider(FakeLLM())
        ctx = ToolContext(conversation="small")
        with settings(LLM_CONTEXT=6144, LLM_REPLY_TOKENS=1024, AGENT_REPOS={}):
            msgs, schemas = run(agent.build_messages("and the last one?", ctx))
            again, _ = run(agent.build_messages("a different question, to check the system prompt is stable", ctx))
            offered = {t.name for t in REGISTRY.available(ctx)}
            self.assertIn("guides shortened", agent.describe_budget(ctx))     # !status says what gave way
        self.assertLessEqual(request_tokens(msgs, schemas) + 1024, 6144)
        self.assertEqual(msgs[-3]["content"], "what about thing number 9? tell me a bit more about it")
        self.assertTrue(msgs[-2]["content"].startswith("Thing 9 is fine.") and msgs[-2]["content"].endswith("about it."))
        self.assertEqual({s["function"]["name"] for s in schemas}, offered)   # no tool was taken away to make room
        self.assertGreater(len(offered), 15)
        system = msgs[0]["content"]
        for guide in ("Planner (events, deadlines, tasks, reminders):", "Memory:", "Scheduled jobs", "Check-ins:"):
            self.assertIn(guide, system)                                      # guides are shortened, not removed
        self.assertIn("How to work:", system)
        self.assertEqual(system, again[0]["content"])                         # and still cacheable

    def test_small_context_with_coding_tools_still_fits(self):
        """AGENT_REPOS adds nine tools: guides give way before the request overflows or the history goes."""
        self._chatty_history("coding")
        llm.set_provider(FakeLLM())
        ctx = ToolContext(conversation="coding")
        with settings(LLM_CONTEXT=6144, LLM_REPLY_TOKENS=1024, AGENT_REPOS={"demo": "demo"}):
            msgs, schemas = run(agent.build_messages("and the last one?", ctx))
        self.assertIn("open_ticket", {s["function"]["name"] for s in schemas})
        self.assertLessEqual(request_tokens(msgs, schemas) + 1024, 6144)
        self.assertEqual(msgs[-3]["content"], "what about thing number 9? tell me a bit more about it")
        self.assertTrue(msgs[-2]["content"].startswith("Thing 9 is fine."))
        self.assertIn("How to work:", msgs[0]["content"])
        self.assertTrue(msgs[-1]["content"].endswith("and the last one?"))

    def test_long_live_context_is_cut_before_the_previous_exchange(self):
        self._chatty_history("live")
        llm.set_provider(FakeLLM())
        skills.SKILLS["bulky"] = types.SimpleNamespace(context=lambda ctx, query: "FIRST LINE\n" + "an open item\n" * 3000)
        self.addCleanup(skills.SKILLS.pop, "bulky")
        with settings(LLM_CONTEXT=6144, LLM_REPLY_TOKENS=1024, AGENT_REPOS={}):
            msgs, schemas = run(agent.build_messages("and the last one?", ToolContext(conversation="live")))
        self.assertLessEqual(request_tokens(msgs, schemas) + 1024, 6144)
        self.assertEqual(msgs[-3]["content"], "what about thing number 9? tell me a bit more about it")
        self.assertTrue(msgs[-2]["content"].startswith("Thing 9 is fine."))
        newest = msgs[-1]["content"]
        self.assertIn("FIRST LINE", newest)
        self.assertIn("(cut off)", newest)
        self.assertIn("What you know about Sam", newest)
        self.assertTrue(newest.startswith("<context>\nNow: ") and newest.endswith("and the last one?"))

    def test_guides_are_shortened_from_the_end_and_evenly(self):
        long = "Long:\n" + "\n".join(f"- long rule {i} " + "x" * 60 for i in range(10))
        short = "Short:\n- the one rule that matters " + "y" * 120 + "\n- a nicety"
        self.assertEqual(agent._fit_guides([long, short], 10_000), [long, short])
        fitted = agent._fit_guides([long, short], 200)
        self.assertLessEqual(llm.tokens("\n\n".join(fitted)), 200)
        self.assertTrue(long.startswith(fitted[0]) and short.startswith(fitted[1]))   # only ends are dropped
        self.assertIn("- long rule 0", fitted[0])
        self.assertIn("the one rule that matters", fitted[1])   # the short guide isn't emptied to spare the long one
        self.assertNotIn("- long rule 9", fitted[0])
        self.assertEqual(agent._fit_guides([long, short], 0), [])

    def test_roomy_context_keeps_whole_guides(self):
        llm.set_provider(FakeLLM())
        with settings(LLM_CONTEXT=32768, LLM_REPLY_TOKENS=1024):
            system = run(agent.build_messages("hi", ToolContext()))[0][0]["content"]
            self.assertNotIn("guides shortened", agent.describe_budget(ToolContext()))
        for name, mod in skills.SKILLS.items():
            guide = getattr(mod, "GUIDE", None)
            if isinstance(guide, str) and any(t.skill == name and t.is_enabled() for t in REGISTRY.tools.values()):
                self.assertIn(guide.replace("{owner}", "Sam").strip(), system, name)

    def test_model_failure_after_a_tool_ran_keeps_the_receipt_and_history(self):
        fake = FakeLLM(Reply("", [call("remember", fact="Sam's brother is Leo.")]), ConnectionError("down"))
        llm.set_provider(fake)
        with settings(LLM_RETRIES=0):
            reply = run(agent.chat("my brother is Leo", ToolContext(conversation="e1")))
        self.assertIn("-# ✔ Remembered", reply)
        self.assertIn("ConnectionError", reply)
        self.assertIn("-# ⚠", reply)
        saved = db.recent_messages(5, "e1", with_tools=True)
        self.assertEqual([m["role"] for m in saved], ["user", "assistant"])
        self.assertEqual(saved[1]["tools"][0]["name"], "remember")
        self.assertIn("model:error", [r["action"] for r in db.audit_recent(3)])
        # The next message shows the model what was done, so it isn't done twice.
        msgs, _ = run(agent.build_messages("thanks", ToolContext(conversation="e1")))
        replayed = [m for m in msgs if m.get("tool_calls")]
        self.assertEqual(replayed[0]["tool_calls"][0]["name"], "remember")
        self.assertFalse(any("-# " in (m["content"] or "") for m in msgs))

    def test_model_failure_after_a_confirmation_was_requested_still_shows_it(self):
        def launch_rocket(rocket: str):
            """Launch a rocket."""
            return "Launched."
        REGISTRY.add(build_tool(launch_rocket, writes=True, confirm=lambda args, ctx: f"Launch {args['rocket']}?"))
        self.addCleanup(REGISTRY.tools.pop, "launch_rocket")
        llm.set_provider(FakeLLM(Reply("", [call("launch_rocket", rocket="Ariane")]), TimeoutError("slow")))
        ctx = ToolContext(conversation="e2")
        with settings(LLM_RETRIES=0):
            reply = run(agent.chat("launch Ariane", ctx))
        self.assertIn("-# ⏳ Needs confirmation", reply)
        self.assertIn("TimeoutError", reply)
        self.assertNotIn("-# ✔", reply)
        self.assertEqual(len(ctx.extra["pending"]), 1)
        self.assertEqual(len(db.recent_messages(5, "e2")), 2)

    def test_model_failure_before_any_change_is_raised(self):
        for script in ([ConnectionError("down")],
                       [Reply("", [call("list_jobs")]), ConnectionError("down")]):   # only a read ran
            llm.set_provider(FakeLLM(*script))
            with settings(LLM_RETRIES=0), self.assertRaises(ConnectionError):
                run(agent.chat("what's scheduled?", ToolContext(conversation="e3")))
            self.assertEqual(db.recent_messages(5, "e3"), [])


class MemoryTest(unittest.TestCase):
    def test_search_and_preview(self):
        run(memory.add("Favourite food is green curry.", "fact"))
        run(memory.add("Pasta recipe: boil water, add salt, cook 9 minutes.", "note", tags="pasta"))
        self.assertTrue(any("curry" in m["content"] for m in run(memory.search("what food do I like curry"))))
        facts, notes, _ = run(memory.for_prompt("how long to cook pasta", 2000))
        self.assertTrue(any("Pasta" in n["content"] for n in notes))

    def test_long_fact_becomes_preview(self):
        mid = run(memory.add("Project list: " + "detail " * 600, "fact"))
        facts, _, complete = run(memory.for_prompt("unrelated", 300))
        self.assertFalse(complete)
        preview = next(f for f in facts if f["id"] == mid)
        self.assertIn(f"recall '#{mid}'", preview["content"])
        self.assertIn("detail detail", run(REGISTRY.run("recall", {"query": f"#{mid}"}, ToolContext())))

    def test_duplicates_merge(self):
        a = run(memory.add("Likes tea.", "fact"))
        self.assertEqual(a, run(memory.add("likes tea.", "fact")))


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.sent = []

        async def notify(text):
            self.sent.append(text)
        app.attach("test", notify)

    def test_agent_job_runs_and_repeats(self):
        llm.set_provider(FakeLLM(Reply("How did the week go?")))
        j = scheduler.add("weekly review", "Ask how the week went", db.now() - timedelta(minutes=1),
                          recurrence="weekly")
        run(scheduler.tick())
        self.assertEqual(self.sent, ["How did the week go?"])
        self.assertGreater(scheduler.get(j["id"])["next_run"], db.fmt(db.now()))
        self.assertEqual(scheduler.get(j["id"])["enabled"], 1)

    def test_skip_and_one_shot(self):
        llm.set_provider(FakeLLM(Reply("SKIP")))
        j = scheduler.add("check", "Only tell me if X", db.now() - timedelta(minutes=1))
        run(scheduler.tick())
        self.assertEqual(self.sent, [])
        self.assertEqual(scheduler.get(j["id"])["enabled"], 0)

    def test_schedule_job_tool(self):
        at = db.fmt(db.now() + timedelta(hours=1)).replace("T", " ")
        out = run(REGISTRY.run("schedule_job", {"instruction": "Follow up on the report", "at": at}, ToolContext()))
        self.assertIn("Scheduled", out)
        past = run(REGISTRY.run("schedule_job", {"instruction": "x", "at": "2000-01-01 10:00"}, ToolContext()))
        self.assertIn("past", past)


class NaturalTimeTest(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        self._now = db.now
        db.now = lambda: datetime(2026, 11, 6, 0, 30)  # a Friday, just after midnight

    def tearDown(self):
        db.now = self._now

    def test_phrases(self):
        cases = {
            "friday 17:00": "2026-11-06 17:00",       # later today
            "next friday 5pm": "2026-11-13 17:00",
            "every friday at 5": "2026-11-06 17:00",
            "someday": None,
            "monday 9am": "2026-11-09 09:00",
            "tomorrow": "2026-11-07",
            "tomorrow at 9": "2026-11-07 09:00",
            "tonight": "2026-11-06 20:00",
            "in 2 hours": "2026-11-06 02:30",
            "noon": "2026-11-06 12:00",
            "12:15am": "2026-11-07 00:15",            # already passed today
            "2026-12-01 08:00": "2026-12-01 08:00",
            "sat": "2026-11-07",
        }
        for phrase, want in cases.items():
            if want is None:
                self.assertRaises(ValueError, db.normalize, phrase)
            else:
                self.assertEqual(db.normalize(phrase), want, phrase)


class PlannerTest(unittest.TestCase):
    def test_add_list_complete(self):
        due = db.fmt(db.now() + timedelta(days=1)).replace("T", " ")
        out = run(REGISTRY.run("add_item", {"title": "Dentist", "kind": "event", "category": "personal",
                                            "due_at": due}, ToolContext()))
        self.assertTrue(out.startswith("Saved:"), out)
        item_id = int(out.split("#")[1].split()[0])
        self.assertIn("Dentist", run(REGISTRY.run("list_items", {}, ToolContext())))
        self.assertIn("✅", run(REGISTRY.run("complete_item", {"item": f"#{item_id}"}, ToolContext())))
        self.assertIn("Error", run(REGISTRY.run("delete_item", {"item": 99999}, ToolContext())))

    def test_items_found_by_description(self):
        def add(title):
            return run(REGISTRY.run("add_item", {"title": title, "kind": "task", "category": "work"}, ToolContext()))
        add("PRX-558 Update Go Links")
        add("Demo the Dayton skills")
        add("Review migration docs")
        add("Update migration skill tickets")
        self.assertIn("Demo the Dayton skills", run(REGISTRY.run("complete_item", {"item": "the demo"}, ToolContext())))
        self.assertIn("Go Links", run(REGISTRY.run("update_item", {"item": "PRX-558", "notes": "PR open"},
                                                   ToolContext())))
        ambiguous = run(REGISTRY.run("complete_item", {"item": "migration"}, ToolContext()))
        self.assertIn("several", ambiguous)
        self.assertIn("no open item", run(REGISTRY.run("complete_item", {"item": "zebra wrangling"}, ToolContext())))
        self.assertEqual(len(store.find_open("migration")), 2)  # nothing was completed by mistake

    def test_dates_are_labelled_relative_to_today(self):
        n = db.now()
        soon = store.add_item("Birthday party", "event", db.fmt(n + timedelta(days=1)), category="social")
        old = store.add_item("Team lunch", "event", db.fmt(n - timedelta(days=2)), category="work")
        self.assertIn("(tomorrow)", store.describe(soon))
        self.assertIn("(2 days ago)", store.describe(old))
        self.assertEqual(store.relative(db.fmt(n + timedelta(days=5))), "in 5 days")

    def test_recap_only_has_what_happened(self):
        n = db.now()
        store.add_item("Concert next week", "event", db.fmt(n + timedelta(days=1)), category="social")
        store.add_item("Standup yesterday", "event", db.fmt(n - timedelta(days=1)), category="work")
        store.add_item("Still open thing", "task", category="work")
        store.complete_item(store.add_item("Shipped the release", "task", category="work")["id"])
        BY_NAME = skills.SKILLS["checkins"].BY_NAME
        skills.SKILLS["checkins"].complete(BY_NAME["work"], "fixed the flaky test")
        out = run(REGISTRY.run("recap", {"days": 7}, ToolContext()))
        for want in ("Shipped the release", "Standup yesterday", "fixed the flaky test"):
            self.assertIn(want, out)
        for unwanted in ("Concert next week", "Still open thing"):
            self.assertNotIn(unwanted, out)
        self.assertNotIn("Shipped", run(REGISTRY.run("recap", {"category": "social"}, ToolContext())))


if __name__ == "__main__":
    unittest.main()

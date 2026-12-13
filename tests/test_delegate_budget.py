"""Delegate skill tests: the monthly agent budget and duplicate tickets.

    .venv/bin/python -m unittest tests.test_delegate_budget
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_delegate as base  # noqa: E402 - sets up the database, fake workers and settings

from core.tools import REGISTRY, ToolContext  # noqa: E402

config, run, drain, calls = base.config, base.run, base.drain, base.calls
runner, store, db = base.runner, base.store, base.db


class BudgetTest(unittest.TestCase):
    setUp = base.DelegateTest.setUp
    delegate = base.DelegateTest.delegate

    def budget(self, monthly: float, concurrent: int = 1) -> None:
        old = (config.AGENT_MONTHLY_BUDGET_USD, config.AGENT_MAX_CONCURRENT, config.AGENT_REVIEW_BUDGET_USD)
        self.addCleanup(lambda: setattr(config, "AGENT_MONTHLY_BUDGET_USD", old[0]))
        self.addCleanup(lambda: setattr(config, "AGENT_MAX_CONCURRENT", old[1]))
        self.addCleanup(lambda: setattr(config, "AGENT_REVIEW_BUDGET_USD", old[2]))
        config.AGENT_MONTHLY_BUDGET_USD, config.AGENT_MAX_CONCURRENT = monthly, concurrent
        config.AGENT_REVIEW_BUDGET_USD = 1.0

    def start_elsewhere(self) -> dict:
        """A ticket whose run is going (as if a worker were busy with it), without a real worker."""
        t = self.delegate(objective="Add a settings page with a dark mode toggle and tests for it.")
        (r,) = store.task_runs(t["id"])
        store.update_run(r["id"], status="running", started_at=store.ts())
        store.update_task(t["id"], status="running")
        return store.get_run(r["id"])

    def finished_run(self, status: str, cost: float | None, error: str | None = None, started: bool = True,
                     prompt: str = "work", turns: int | None = None, tools: int | None = None) -> None:
        t = store.list_tasks()[0] if store.list_tasks() else self.delegate()
        r = store.add_run(t["id"], prompt)
        store.update_run(r["id"], status=status, cost_usd=cost, error=error, finished_at=store.ts(),
                         started_at=store.ts() if started else None, turns=turns, tools=tools)

    # ---------- the monthly budget ----------
    def test_running_runs_reserve_their_budget(self):
        self.budget(monthly=8.0, concurrent=2)  # room for one $5 run, not two
        self.start_elsewhere()
        t = self.delegate()
        run(drain())
        self.assertEqual(store.get_task(t["id"])["status"], "failed")
        self.assertIn("budget", self.sent[-1].lower())
        self.assertEqual(calls(), [])

    def test_runs_start_while_the_budget_has_room_beside_running_ones(self):
        self.budget(monthly=10.0, concurrent=2)
        self.start_elsewhere()
        t = self.delegate()
        run(drain())
        self.assertEqual(store.get_task(t["id"])["status"], "awaiting_review")
        self.assertEqual(len(calls()), 1)

    def test_review_is_skipped_when_running_runs_hold_the_budget(self):
        self.budget(monthly=6.0)
        t = self.delegate()
        run(drain())  # $0.42
        self.assertEqual(store.get_task(t["id"])["status"], "awaiting_review")
        self.start_elsewhere()  # reserves $5: 0.42 + 5 + a $1 review is over $6

        async def no_gh(cwd, *args, timeout=30):
            raise AssertionError("the review should not have run")
        real_gh = runner._gh_run
        runner._gh_run = no_gh
        self.addCleanup(setattr, runner, "_gh_run", real_gh)
        self.assertIsNone(run(runner.review(t["id"], "opencode", "openai/gpt-6")))
        self.assertIn("skipped", self.sent[-1])
        self.assertEqual(base.oc_calls(), [])

    def test_runs_without_a_reported_cost_count_their_full_budget(self):
        self.budget(monthly=50.0)
        self.finished_run("completed", 0.42)
        self.finished_run("failed", 0.0, "timeout")                          # claude timed out: no result event
        self.finished_run("cancelled", None, "stopped")                      # stopped by the owner
        self.finished_run("failed", None, "interrupted by restart")
        self.finished_run("failed", 0.0, "timeout", prompt=f"{store.REVIEW_MARK}claude:opus] pr")  # a review
        self.finished_run("failed", 0.0, "auth", turns=0, tools=0)           # refused before any work
        self.finished_run("cancelled", None, started=False)                  # cancelled while queued
        self.finished_run("failed", 1.5, "timeout")                          # OpenCode reports as it goes
        self.assertAlmostEqual(store.month_spend(), 0.42 + 5 + 5 + 5 + 1 + 1.5)

    def test_run_that_failed_before_doing_any_work_costs_nothing(self):
        self.finished_run("failed", 0.0, "error", turns=0, tools=0)          # the CLI didn't start
        self.finished_run("failed", 0.0, "transient", turns=0, tools=0)      # the first request failed
        self.assertEqual(store.month_spend(), 0)

    def test_run_that_crashed_after_doing_work_counts_its_full_budget(self):
        self.finished_run("failed", 0.0, "error", turns=0, tools=4)          # claude: tools counted, no result
        self.finished_run("failed", 0.0, "transient", turns=2, tools=0)      # opencode: steps, no cost reported
        self.assertAlmostEqual(store.month_spend(), 2 * config.AGENT_MAX_BUDGET_USD)

    def test_launch_failure_end_to_end_costs_nothing(self):
        real_path = config.CLAUDE_PATH
        config.CLAUDE_PATH = os.path.join(base._tmp, "no-such-claude")
        self.addCleanup(setattr, config, "CLAUDE_PATH", real_path)
        t = self.delegate()
        run(drain())
        (r,) = store.task_runs(t["id"])
        self.assertEqual((r["status"], r["error"]), ("failed", "error"))
        self.assertEqual(store.month_spend(), 0)

    def test_cancelled_run_is_not_free(self):
        self.budget(monthly=50.0)
        os.environ["FAKE_CLAUDE"] = "sleep"
        t = self.delegate()

        async def go():
            await runner.tick()
            await base.asyncio.sleep(0.5)
            await runner.cancel(t["id"])
            await runner.wait_all()
        run(go())
        self.assertEqual(store.task_runs(t["id"])[0]["status"], "cancelled")
        self.assertAlmostEqual(store.month_spend(), config.AGENT_MAX_BUDGET_USD)

    # ---------- duplicate tickets ----------
    def test_one_message_can_open_tickets_with_different_objectives(self):
        ctx = lambda: ToolContext(extra={"message_id": 778})  # noqa: E731
        first = run(REGISTRY.run("open_ticket", {"objective": base.OBJECTIVE, "repository": "demo"}, ctx()))
        second = run(REGISTRY.run("open_ticket", {"objective": "Add a settings page with a dark mode toggle and "
                                                               "save the choice per user.", "repository": "demo"}, ctx()))
        self.assertIn("Queued ticket #", first)
        self.assertIn("Queued ticket #", second)
        self.assertEqual(len(store.list_tasks()), 2)

    def test_same_message_asking_again_in_other_words_is_a_duplicate(self):
        ctx = lambda: ToolContext(extra={"message_id": 779})  # noqa: E731
        run(REGISTRY.run("open_ticket", {"objective": base.OBJECTIVE, "repository": "demo"}, ctx()))
        store.update_task(store.list_tasks()[0]["id"], status="awaiting_review")  # no longer active
        again = run(REGISTRY.run("open_ticket", {
            "objective": "Fix the bot's pathfinding so it stops walking into walls near water, with a regression test.",
            "repository": "demo"}, ctx()))
        self.assertIn("already covers this", again)
        self.assertEqual(len(store.list_tasks()), 1)


if __name__ == "__main__":
    unittest.main()

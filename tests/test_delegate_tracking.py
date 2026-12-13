"""Delegate skill tests: which PR a ticket follows, failed follow-ups, closing with uncommitted work, auto-retries.

    .venv/bin/python -m unittest tests.test_delegate_tracking
"""
import asyncio
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_delegate as base  # noqa: E402 - sets up the temporary repository, database and fake workers

from core.app import app  # noqa: E402
from core.tools import ToolContext  # noqa: E402
from core import skills  # noqa: E402
from skills.delegate import claude_code, runner, store  # noqa: E402

config = base.config
run, drain, OBJECTIVE = base.run, base.drain, base.OBJECTIVE
OWN_PR = "https://github.com/MrBubsters/demo/pull/7"      # the PR the fake worker says it opened
OTHER_PR = "https://github.com/MrBubsters/demo/pull/99"   # a related PR a summary might quote
FOLLOW_UP = "Also cover the lava case."


class TrackingTest(unittest.TestCase):
    delegate = base.DelegateTest.delegate
    fresh_worktrees = base.DelegateTest.fresh_worktrees

    def setUp(self):
        base.DelegateTest.setUp(self)
        self.fresh_worktrees()
        self.posts = []

        async def notify(text, area="main", **opts):
            self.sent.append(text)
            self.posts.append({"text": text, **opts})
        app.attach("test", notify)
        self.pr_heads = {}  # url -> the branch GitHub says the PR was opened from (missing: gh can't tell)

        async def fake_head(url):
            return self.pr_heads.get(url)
        self.patch("_own_pr_in", base.DelegateTest.real_own_pr)
        self.patch("_pr_head_branch", fake_head)

    def patch(self, name, value):
        self.addCleanup(setattr, runner, name, getattr(runner, name))
        setattr(runner, name, value)

    def with_pr(self) -> dict:
        """A ticket whose first run opened its PR and is waiting for review."""
        t = self.delegate()
        self.pr_heads[OWN_PR] = store.branch_name(t)
        run(drain())
        t = store.get_task(t["id"])
        self.assertEqual((t["status"], t["pr_url"]), ("awaiting_review", OWN_PR))
        self.sent.clear()
        self.posts.clear()
        return t

    def follow_up(self, t: dict, scenario: str) -> dict:
        self.assertIn("Queued follow-up", runner.continue_task(t["id"], FOLLOW_UP))
        os.environ["FAKE_CLAUDE"] = scenario
        run(drain())
        return store.get_task(t["id"])

    def labels(self, t: dict) -> list[str]:
        return [a["label"] for a in runner.next_actions(store.get_task(t["id"]))]

    # ---------- which PR is the ticket's ----------
    def test_pr_of_another_branch_in_the_summary_is_not_attached(self):
        t = self.delegate()
        self.pr_heads[OWN_PR] = "agent/3-someone-elses-work"
        run(drain())
        t = store.get_task(t["id"])
        self.assertEqual((t["status"], t["pr_url"]), ("completed", None))
        self.assertEqual(self.pr_bodies, [])  # nobody's title or body was rewritten

    def test_pr_in_the_summary_is_not_attached_when_github_cannot_confirm_it(self):
        t = self.delegate()
        run(drain())
        self.assertIsNone(store.get_task(t["id"])["pr_url"])

    def test_pr_quoted_in_a_follow_up_does_not_replace_the_tickets_pr(self):
        t = self.with_pr()
        self.pr_heads[OTHER_PR] = store.branch_name(t)  # even one that looks like ours: the ticket has its PR
        follow_up = store.add_run(t["id"], FOLLOW_UP)
        outcome = claude_code.Outcome(ok=True, text=f"Same approach as {OTHER_PR}; pushed to {OWN_PR}.")
        run(runner._finish(t, follow_up, outcome, {}))
        self.assertEqual(store.get_task(t["id"])["pr_url"], OWN_PR)
        self.assertEqual(self.pr_bodies[-1], (t["id"], OWN_PR))

    def test_pr_github_has_for_the_branch_wins_over_the_summary(self):
        async def branch_pr(task):
            return "https://github.com/MrBubsters/demo/pull/12"
        self.patch("_pr_for_branch", branch_pr)
        t = self.delegate()
        self.pr_heads[OWN_PR] = store.branch_name(t)
        run(drain())
        self.assertEqual(store.get_task(t["id"])["pr_url"], "https://github.com/MrBubsters/demo/pull/12")

    def test_own_pr_is_found_among_several_links(self):
        t = self.delegate()
        self.pr_heads.update({OTHER_PR: "feat/dark-mode", OWN_PR: store.branch_name(t)})
        first = store.task_runs(t["id"])[0]
        store.update_task(t["id"], branch=store.branch_name(t))
        outcome = claude_code.Outcome(ok=True, text=f"Builds on {OTHER_PR}. Opened {OWN_PR}.")
        run(runner._finish(t, first, outcome, {}))
        self.assertEqual(store.get_task(t["id"])["pr_url"], OWN_PR)

    # ---------- a failed or stopped follow-up ----------
    def test_failed_follow_up_keeps_following_the_pr(self):
        t = self.with_pr()
        t = self.follow_up(t, "auth")
        self.assertEqual((t["status"], t["pr_url"]), ("awaiting_review", OWN_PR))
        failed = store.task_runs(t["id"])[-1]
        self.assertEqual((failed["status"], failed["error"]), ("failed", "auth"))
        self.assertIn("❌ Ticket #", self.sent[-1])
        self.assertIn("failed; its PR is unchanged", self.sent[-1])
        self.assertNotIn("PR ready for review", self.sent[-1])
        self.assertEqual([a["label"] for a in self.posts[-1]["actions"]], ["Merge PR", "Close PR", "Discard branch"])
        self.pr_states[OWN_PR] = "MERGED"
        run(runner.sync_prs())
        self.assertEqual(store.get_task(t["id"])["status"], "merged")

    def test_stopped_follow_up_keeps_following_the_pr(self):
        t = self.with_pr()
        runner.continue_task(t["id"], FOLLOW_UP)
        os.environ["FAKE_CLAUDE"] = "sleep"

        async def go():
            await runner.tick()
            await asyncio.sleep(0.5)
            await runner.cancel(t["id"])
            await runner.wait_all()
        run(go())
        self.assertEqual(store.get_task(t["id"])["status"], "awaiting_review")
        self.assertEqual(store.task_runs(t["id"])[-1]["status"], "cancelled")
        self.assertIn("🛑 Ticket #", self.sent[-1])
        self.assertIn("Merge PR", self.labels(t))

    def test_failed_follow_up_leaves_a_closed_pr_closed(self):
        t = self.with_pr()
        self.pr_states[OWN_PR] = "CLOSED"
        t = self.follow_up(t, "auth")
        self.assertEqual(t["status"], "pr_closed")
        self.assertNotIn("Merge PR", self.labels(t))

    def test_failed_follow_up_does_not_start_a_review(self):
        config.AGENT_REVIEWERS = [("opencode", "openai/gpt-6")]
        self.addCleanup(setattr, config, "AGENT_REVIEWERS", [])
        started = []
        self.patch("start_reviews", lambda task, *a, **k: started.append(task["id"]))
        t = self.with_pr()
        self.assertEqual(started, [t["id"]])
        self.follow_up(t, "auth")
        self.assertEqual(started, [t["id"]])

    def test_failed_run_without_a_pr_is_still_failed(self):
        os.environ["FAKE_CLAUDE"] = "auth"
        t = self.delegate()
        run(drain())
        self.assertEqual(store.get_task(t["id"])["status"], "failed")
        self.assertEqual(self.labels(t), ["Discard branch"])

    def test_ticket_left_failed_with_a_pr_gets_its_pr_followed_again(self):
        """Tickets an older version (or a restart, or a refused run) left failed or cancelled with an open PR."""
        for status in ("failed", "cancelled"):
            t = self.with_pr()
            store.update_task(t["id"], status=status)
            self.assertEqual(self.labels(t), ["Merge PR", "Close PR", "Discard branch"])
            self.pr_states[OWN_PR] = "OPEN"
            run(runner.sync_prs())
            self.assertEqual(store.get_task(t["id"])["status"], "awaiting_review")
            store.update_task(t["id"], status=status)
            self.pr_states[OWN_PR] = "MERGED"
            run(runner.sync_prs())
            self.assertEqual(store.get_task(t["id"])["status"], "merged")
            self.fresh_worktrees()

    # ---------- !close ----------
    def test_close_keeps_a_worktree_with_uncommitted_work(self):
        os.environ["FAKE_CLAUDE"] = "auth"
        t = self.delegate()
        run(drain())
        t = store.get_task(t["id"])
        with open(os.path.join(t["worktree"], "half-done.txt"), "w") as f:
            f.write("uncommitted")
        subprocess.run(["git", "add", "half-done.txt"], cwd=t["worktree"], check=True)
        with open(os.path.join(t["worktree"], "notes.txt"), "w") as f:
            f.write("untracked")
        out = run(skills.run_command(f"!close {t['id']}", ToolContext()))
        self.assertIn("uncommitted work in 2 file(s) (`half-done.txt`, `notes.txt`)", out)
        self.assertIn(f"`!close {t['id']} force`", out)
        self.assertTrue(os.path.isfile(os.path.join(t["worktree"], "half-done.txt")))
        self.assertEqual(store.get_task(t["id"])["status"], "failed")
        self.assertIn("Closed", run(skills.run_command(f"!close {t['id']} force", ToolContext())))
        self.assertFalse(os.path.exists(t["worktree"]))
        self.assertEqual(store.get_task(t["id"])["status"], "closed")

    def test_close_removes_a_clean_worktree_without_force(self):
        t = self.with_pr()
        self.assertIn("worktree removed", run(runner.close(t["id"])))
        self.assertFalse(os.path.exists(t["worktree"]))

    # ---------- automatic retries ----------
    def test_retry_continues_the_interrupted_follow_up(self):
        t = self.with_pr()
        t = self.follow_up(t, "transient")
        self.assertEqual(t["status"], "queued")
        retry = store.task_runs(t["id"])[-1]
        self.assertTrue(retry["prompt"].startswith("[auto-retry 1]"))
        self.assertIn(FOLLOW_UP, retry["prompt"])
        self.assertNotIn(OBJECTIVE, retry["prompt"])

    def test_retries_are_counted_per_instruction(self):
        os.environ["FAKE_CLAUDE"] = "transient"
        t = self.delegate()
        self.pr_heads[OWN_PR] = store.branch_name(t)
        run(drain())
        os.environ["FAKE_CLAUDE"] = "ok"
        run(drain())  # the first instruction used its one retry
        self.assertEqual(store.get_task(t["id"])["status"], "awaiting_review")
        t = self.follow_up(t, "transient")
        self.assertEqual(t["status"], "queued")
        self.assertIn("Retrying automatically (1/1)", self.sent[-1])
        self.assertIn(FOLLOW_UP, store.task_runs(t["id"])[-1]["prompt"])
        run(drain())  # the retry fails as well: no third attempt, and the PR is still followed
        t = store.get_task(t["id"])
        self.assertEqual((t["status"], t["pr_url"]), ("awaiting_review", OWN_PR))
        self.assertEqual([r["status"] for r in store.task_runs(t["id"])], ["failed", "completed", "failed", "failed"])
        self.assertIn("❌ Ticket #", self.sent[-1])

    def test_second_retry_still_quotes_the_instruction(self):
        config.AGENT_AUTO_RETRIES = 2  # setUp puts it back to 1
        os.environ["FAKE_CLAUDE"] = "transient"
        t = self.delegate()
        for _ in range(4):
            run(drain())
        prompts = [r["prompt"] for r in store.task_runs(t["id"])]
        self.assertEqual(len(prompts), 3)
        self.assertTrue(prompts[2].startswith("[auto-retry 2]"))
        self.assertTrue(prompts[2].endswith(OBJECTIVE))
        self.assertNotIn("[auto-retry 1]", prompts[2])
        self.assertEqual(store.get_task(t["id"])["status"], "failed")

    def test_a_review_between_runs_does_not_reset_or_join_the_retries(self):
        t = self.with_pr()
        t = self.follow_up(t, "transient")
        review = store.add_run(t["id"], f"{store.REVIEW_MARK}opencode:openai/gpt-6] {OWN_PR}")
        store.update_run(review["id"], status="completed")
        run(drain())  # the retry fails too
        self.assertEqual(store.get_task(t["id"])["status"], "awaiting_review")
        worker_runs = [r for r in store.task_runs(t["id"]) if not store.reviewer_of(r)]
        self.assertEqual(len(worker_runs), 3)


if __name__ == "__main__":
    unittest.main()

"""Delegate skill tests: re-reviews (a reviewer's later look at a PR), blocking / minor findings, and the
review budget that grows with the PR.

    .venv/bin/python -m unittest tests.test_delegate_reviews
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_delegate as base  # noqa: E402 - sets up the database, fake workers and settings

run, drain, oc_calls = base.run, base.drain, base.oc_calls
runner, store, config = base.runner, base.store, base.config
REVIEWER = ("opencode", "openai/gpt-6")


def git(worktree: str, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=T", *args], cwd=worktree,
                          check=True, capture_output=True, text=True).stdout.strip()


class ReviewTestCase(base.SpecTest):
    def reviewed_ticket(self, scenario: str = "review") -> dict:
        """A ticket whose PR the reviewer has looked at once."""
        self._reviewers_on()
        os.environ["FAKE_OPENCODE"] = scenario
        self._lines_in_diff({"src/nav.ts": {1, 2, 3, 4}})
        t = self.delegate()
        run(drain())
        return store.get_task(t["id"])

    def review_again(self, t: dict, asked: bool = False) -> dict:
        return run(runner.review(t["id"], *REVIEWER, asked=asked))


# The tests below come from SpecTest too; only the ones defined here should run in this module.
def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (ReReviewTest, SeverityTest, ReviewBudgetTest):
        for name in loader.getTestCaseNames(case):
            if name in vars(case):
                suite.addTest(case(name))
    return suite


class ReReviewTest(ReviewTestCase):
    def test_first_review_starts_from_nothing(self):
        self.reviewed_ticket()
        (call,) = oc_calls()
        self.assertNotIn("RE-REVIEW", call["prompt"])
        self.assertIn("BLOCKING", call["prompt"])
        self.assertIn("Finding nothing blocking is a normal result", call["prompt"])

    def test_later_look_gets_the_earlier_review_and_what_changed_since(self):
        t = self.reviewed_ticket()
        first = git(t["worktree"], "rev-parse", "HEAD")
        git(t["worktree"], "commit", "-q", "--allow-empty", "-m", "fix: mark water blocked")
        review = self.review_again(t)
        prompt = oc_calls()[-1]["prompt"]
        self.assertIn(f"RE-REVIEW: you reviewed this PR before, at commit {first[:12]}", prompt)
        self.assertIn(f"`git diff {first[:12]}..HEAD`", prompt)
        self.assertIn("water tiles are never marked blocked", prompt)  # its own earlier finding
        self.assertIn("only if it is blocking", " ".join(prompt.split()))
        self.assertEqual(json.loads(review["payload"])["previous_head"], first)
        self.assertIn("re-review by opencode:openai/gpt-6", self.posts[-1]["text"])

    def test_first_review_is_not_announced_as_a_re_review(self):
        t = self.reviewed_ticket()
        self.assertNotIn("re-review", self.posts[-1]["text"])
        self.assertNotIn("previous_head", json.loads(store.task_runs(t["id"])[-1]["payload"]))

    def test_another_look_at_the_same_commit_is_a_re_review_too(self):
        t = self.reviewed_ticket()
        self.assertIsNone(self.review_again(t))  # not asked for: the commit was already reviewed
        self.assertIsNotNone(self.review_again(t, asked=True))
        prompt = oc_calls()[-1]["prompt"]
        self.assertIn("RE-REVIEW", prompt)
        self.assertIn("The PR has not changed since then", prompt)
        self.assertNotIn("git diff " + git(t["worktree"], "rev-parse", "HEAD")[:12], prompt)

    def test_rewritten_branch_has_no_diff_to_point_at(self):
        t = self.reviewed_ticket()
        first = git(t["worktree"], "rev-parse", "HEAD")
        git(t["worktree"], "commit", "-q", "--amend", "--allow-empty", "-m", "rewritten")
        self.review_again(t)
        prompt = oc_calls()[-1]["prompt"]
        self.assertIn("RE-REVIEW", prompt)
        self.assertIn("rebased or rewritten", prompt)
        self.assertNotIn(f"git diff {first[:12]}", prompt)

    def test_another_reviewers_earlier_review_does_not_make_it_a_re_review(self):
        t = self.reviewed_ticket()
        git(t["worktree"], "commit", "-q", "--allow-empty", "-m", "more")
        run(runner.review(t["id"], "opencode", "google/gemini-3-pro"))
        self.assertNotIn("RE-REVIEW", oc_calls()[-1]["prompt"])

    def test_failed_earlier_review_is_not_built_on(self):
        t = self.reviewed_ticket()
        earlier = store.task_runs(t["id"])[-1]
        store.update_run(earlier["id"], status="failed")
        git(t["worktree"], "commit", "-q", "--allow-empty", "-m", "more")
        self.review_again(t)
        self.assertNotIn("RE-REVIEW", oc_calls()[-1]["prompt"])


class SeverityTest(ReviewTestCase):
    def test_blocking_findings_come_first_and_are_marked(self):
        t = self.reviewed_ticket("review_blocking")
        ((endpoint, data),) = self.reviews
        self.assertEqual([c["body"] for c in data["comments"]],
                         ["**Blocking:** Water is walkable.", "**Minor:** Name the constant."])
        review = store.task_runs(t["id"])[-1]
        payload = json.loads(review["payload"])
        self.assertEqual((payload["verdict"], payload["blocking"], payload["minor"]), ("changes", 1, 1))
        self.assertIn("`src/nav.ts:4`: **Blocking:** Water is walkable.", review["result"])
        last = self.posts[-1]
        self.assertIn("requests changes ✏️ (1 blocking, 1 minor)", last["text"])
        self.assertEqual(last["actions"][0]["tool"], "address_review")

    def test_review_with_only_minor_findings_approves(self):
        t = self.reviewed_ticket("review_minor")
        payload = json.loads(store.task_runs(t["id"])[-1]["payload"])
        self.assertEqual((payload["verdict"], payload["blocking"], payload["minor"]), ("approve", 0, 2))
        last = self.posts[-1]
        self.assertIn("approves ✅ (2 minor)", last["text"])
        self.assertNotIn("address_review", [a["tool"] for a in last["actions"]])

    def test_unlabelled_findings_are_left_as_written(self):
        t = self.reviewed_ticket("review_inline")
        ((endpoint, data),) = self.reviews
        self.assertEqual(data["comments"][0]["body"], "Water tiles are never marked blocked.")
        payload = json.loads(store.task_runs(t["id"])[-1]["payload"])
        self.assertEqual((payload["blocking"], payload["minor"]), (0, 0))
        self.assertTrue(self.posts[-1]["text"].split("\n")[0].endswith("requests changes ✏️"))

    def test_findings_are_counted_in_the_summary_and_on_the_code(self):
        summary = ("Verdict: changes requested\n\nNo blocking problems in the storage layer: it reads well.\n"
                   "Blocking: login codes survive account removal.\n- **Minor:** rename the helper.\n"
                   "2. Minor: add a test for the empty case.\n> _blocking_: the migration isn't locked.")
        comments = [{"path": "a.py", "line": 1, "body": "x", "severity": "minor"}, {"path": "a.py", "line": 2, "body": "y"}]
        self.assertEqual(runner.count_findings(summary, comments), (2, 3))

    def test_severity_labels_are_read_loosely(self):
        _, comments = runner.split_review(
            'Verdict: approve\n```json\n{"comments": [{"path": "a.py", "line": 1, "severity": "MINOR", "body": "m"},'
            ' {"path": "a.py", "line": 2, "severity": "blocker", "body": "b"},'
            ' {"path": "a.py", "line": 3, "severity": "nit", "body": "n"}, {"path": "a.py", "line": 4, "body": "u"}]}\n```')
        self.assertEqual([(c["line"], c.get("severity")) for c in comments],
                         [(2, "blocking"), (1, "minor"), (3, None), (4, None)])

    def test_worker_is_told_to_take_blocking_findings_first(self):
        t = self.reviewed_ticket("review_blocking")
        runner.address_review(t["id"])
        prompt = store.task_runs(t["id"])[-1]["prompt"]
        self.assertIn("Findings marked blocking come first", prompt)
        self.assertIn("**Blocking:** Water is walkable.", prompt)



class ReviewBudgetTest(ReviewTestCase):
    def budget_settings(self, base_usd: float = 1.0, per_1k_lines_usd: float = 2.0, max_usd: float = 8.0) -> None:
        names = ("AGENT_REVIEW_BUDGET_USD", "AGENT_REVIEW_BUDGET_PER_1K_LINES_USD", "AGENT_REVIEW_BUDGET_MAX_USD")
        for name, value in zip(names, (base_usd, per_1k_lines_usd, max_usd)):
            self.addCleanup(setattr, config, name, getattr(config, name))
            setattr(config, name, value)

    def pr_of_size(self, lines: int, files: int) -> None:
        async def fake_size(repo, base_branch, head):
            return lines, files
        real, runner._diff_size = runner._diff_size, fake_size
        self.addCleanup(setattr, runner, "_diff_size", real)

    def test_budget_grows_with_the_changed_lines_up_to_the_maximum(self):
        self.budget_settings()
        self.assertEqual(runner.review_budget(0), 1.0)
        self.assertEqual(runner.review_budget(200), 1.4)
        self.assertEqual(runner.review_budget(1569), 4.14)
        self.assertEqual(runner.review_budget(6028), 8.0)

    def test_budget_is_the_base_when_the_size_is_unknown_or_scaling_is_off(self):
        self.budget_settings()
        self.assertEqual(runner.review_budget(None), 1.0)
        self.budget_settings(per_1k_lines_usd=0)
        self.assertEqual(runner.review_budget(6028), 1.0)

    def test_maximum_below_the_base_never_lowers_the_budget(self):
        self.budget_settings(base_usd=3.0, max_usd=2.0)
        self.assertEqual(runner.review_budget(5000), 3.0)

    def test_diff_size_counts_added_and_removed_lines_against_the_base(self):
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q", "-b", "main")
            with open(os.path.join(repo, "a.txt"), "w") as f:
                f.write("one\ntwo\nthree\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "base")
            git(repo, "switch", "-q", "-c", "change")
            with open(os.path.join(repo, "a.txt"), "w") as f:
                f.write("one\n2\nthree\n")  # one line removed, one added
            with open(os.path.join(repo, "b.txt"), "w") as f:
                f.write("new\nfile\n")
            with open(os.path.join(repo, "image.bin"), "wb") as f:
                f.write(bytes(range(256)))  # binary: a file, no lines
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "change")
            head = git(repo, "rev-parse", "HEAD")
            self.assertEqual(run(runner._diff_size(repo, "main", head)), (4, 3))
            self.assertIsNone(run(runner._diff_size(repo, "no-such-branch", head)))

    def test_review_of_a_big_pr_runs_with_the_bigger_budget(self):
        self.budget_settings()
        self.pr_of_size(1500, 17)
        budgets = []
        real_run = runner.BACKENDS["opencode"].run

        async def recording_run(*args, **kwargs):
            budgets.append(kwargs["budget_usd"])
            return await real_run(*args, **kwargs)
        runner.BACKENDS["opencode"].run = recording_run
        self.addCleanup(setattr, runner.BACKENDS["opencode"], "run", real_run)
        t = self.reviewed_ticket()
        self.assertEqual(budgets, [4.0])
        review = store.task_runs(t["id"])[-1]
        payload = json.loads(review["payload"])
        self.assertEqual((payload["budget_usd"], payload["changed_lines"]), (4.0, 1500))
        (call,) = oc_calls()
        self.assertIn("This PR changes 1500 lines in 17 file(s)", call["prompt"])
        self.assertIn("of $4.00", self.posts[-1]["text"])

    def test_running_review_holds_back_its_own_budget(self):
        self.budget_settings()
        t = self.reviewed_ticket()
        review = store.add_run(t["id"], f"{store.REVIEW_MARK}opencode:openai/gpt-6] {t['pr_url']}")
        store.update_run(review["id"], status="running", started_at=store.ts(),
                         payload=json.dumps({"budget_usd": 4.0}))
        self.assertEqual(store.run_budget(store.get_run(review["id"])), 4.0)
        self.assertEqual(store.month_reserved(), 4.0)
        store.update_run(review["id"], payload=None)  # a review from before budgets were recorded
        self.assertEqual(store.run_budget(store.get_run(review["id"])), 1.0)

    def test_review_is_skipped_when_its_bigger_budget_does_not_fit_the_month(self):
        self.budget_settings()
        t = self.reviewed_ticket()
        git(t["worktree"], "commit", "-q", "--allow-empty", "-m", "fix: mark water blocked")
        self.pr_of_size(3000, 40)  # $7: more than is left of the month, though the $1 base would fit
        self.addCleanup(setattr, config, "AGENT_MONTHLY_BUDGET_USD", config.AGENT_MONTHLY_BUDGET_USD)
        config.AGENT_MONTHLY_BUDGET_USD = store.month_spend() + 2.0
        calls_before = len(oc_calls())
        self.assertIsNone(self.review_again(t))
        self.assertIn("may cost up to $7.00", self.sent[-1])
        self.assertEqual(len(oc_calls()), calls_before)


if __name__ == "__main__":
    unittest.main()

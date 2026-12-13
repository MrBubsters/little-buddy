"""Delegate skill tests: re-reviews (a reviewer's later look at a PR) and blocking / minor findings.

    .venv/bin/python -m unittest tests.test_delegate_reviews
"""
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_delegate as base  # noqa: E402 - sets up the database, fake workers and settings

run, drain, oc_calls = base.run, base.drain, base.oc_calls
runner, store = base.runner, base.store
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
    for case in (ReReviewTest, SeverityTest):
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


if __name__ == "__main__":
    unittest.main()

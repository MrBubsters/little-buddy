"""Worker launch and result tests: how a run is classified and which environment a worker gets.

    .venv/bin/python -m unittest tests.test_delegate_workers
"""
import asyncio
import json
import os
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from skills.delegate import claude_code  # noqa: E402

_tmp = tempfile.mkdtemp()


def _fake_claude(result: dict | None, stderr: str = "", exit_code: int = 0) -> str:
    """A stand-in `claude` that reports `result` (and whether it can see DISCORD_TOKEN) as its result event."""
    path = os.path.join(_tmp, f"fake-claude-{len(os.listdir(_tmp))}.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, os, sys
            sys.stdin.read()
            result = {result!r}
            if result is not None:
                result = dict(result, type="result", session_id="sess", has_discord_token="DISCORD_TOKEN" in os.environ)
                print(json.dumps(result), flush=True)
            sys.stderr.write({stderr!r})
            sys.exit({exit_code})
            """))
    os.chmod(path, 0o755)
    return path


def _run(path: str) -> claude_code.Outcome:
    with mock.patch.object(config, "CLAUDE_PATH", path):
        return asyncio.run(claude_code.run("Do it.", _tmp, model="sonnet", budget_usd=1, system_prompt=""))


class ClassifyTest(unittest.TestCase):
    def test_successful_run_is_not_failed_by_words_in_its_summary(self):
        for summary in ("Fixed the expired-session bug and added a rate limit.",
                        "Handled the invalid API key case and the 429 retry; usage limit reached is now shown.",
                        "Added a max budget check so the budget limit is respected.",
                        "Retries now survive ECONNRESET and a 502 bad gateway."):
            with self.subTest(summary=summary):
                self.assertIsNone(claude_code.classify(summary, "", False, 0))

    def test_failed_run_is_still_classified_by_its_message(self):
        cases = [("OAuth token has expired. Please run /login.", "", True, 0, "auth"),
                 ("", "Invalid API key · Please run /login", False, 1, "auth"),
                 ("Claude AI usage limit reached|1760000000", "", True, 0, "limit"),
                 ("", "429 Too Many Requests", False, 1, "limit"),
                 ("Reached maximum budget ($5.00)", "", True, 0, "budget"),
                 ("EPROTO: The TLS handshake failed.", "", True, 0, "transient"),
                 ("The tests fail for unrelated reasons.", "", True, 0, "error"),
                 ("", "", False, None, "error")]
        for text, stderr, is_error, exit_code, kind in cases:
            with self.subTest(text=text, stderr=stderr):
                self.assertEqual(claude_code.classify(text, stderr, is_error, exit_code), kind)

    def test_finished_worker_run_with_alarming_summary_is_ok(self):
        out = _run(_fake_claude({"is_error": False, "result": "Fixed the expired-session bug and added a rate limit.",
                                 "total_cost_usd": 0.1, "num_turns": 2}))
        self.assertTrue(out.ok)
        self.assertIsNone(out.error_kind)

    def test_worker_run_without_result_is_classified_from_stderr(self):
        out = _run(_fake_claude(None, stderr="Not logged in. Please run /login\n"))
        self.assertFalse(out.ok)
        self.assertEqual(out.error_kind, "auth")
        out = _run(_fake_claude(None, stderr="something broke\n"))
        self.assertEqual(out.error_kind, "error")


class EnvironmentTest(unittest.TestCase):
    def setUp(self):
        self.dotenv = os.path.join(_tmp, ".env")
        with open(self.dotenv, "w", encoding="utf-8") as f:
            f.write("DISCORD_TOKEN=discord-secret\nAPI_TOKEN=api-secret\nLLM_API_KEY=router-key\n"
                    "SOME_FUTURE_SECRET=future-secret\nAGENT_REPOS=demo=/tmp/demo\nOPENAI_API_KEY=sk-openai\n"
                    "GEMINI_API_KEY=gemini-key\nGH_TOKEN=gh-token\nUNSET_IN_PROCESS=x\n")
        process_env = {"DISCORD_TOKEN": "discord-secret", "API_TOKEN": "api-secret", "LLM_API_KEY": "router-key",
                       "SOME_FUTURE_SECRET": "future-secret", "AGENT_REPOS": "demo=/tmp/demo",
                       "OPENAI_API_KEY": "sk-openai", "GEMINI_API_KEY": "gemini-key", "GH_TOKEN": "gh-token",
                       "GITHUB_WEBHOOK_SECRET": "hook-secret", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-token",
                       "ANTHROPIC_API_KEY": "sk-ant", "HOME": "/home/worker", "PATH": "/usr/bin:/bin",
                       "CLAUDECODE": "1"}
        patches = [mock.patch.dict(os.environ, process_env),
                   mock.patch.object(claude_code, "find_dotenv", return_value=self.dotenv, create=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_environment_drops_the_assistants_settings_and_secrets(self):
        env = claude_code.environment()
        for name in ("DISCORD_TOKEN", "API_TOKEN", "LLM_API_KEY", "GITHUB_WEBHOOK_SECRET", "AGENT_REPOS", "CLAUDECODE"):
            self.assertNotIn(name, env)

    def test_environment_drops_a_new_env_setting_nobody_listed(self):
        self.assertNotIn("SOME_FUTURE_SECRET", claude_code.environment())

    def test_environment_keeps_worker_credentials_and_basics(self):
        env = claude_code.environment()
        for name, value in (("OPENAI_API_KEY", "sk-openai"), ("GEMINI_API_KEY", "gemini-key"), ("GH_TOKEN", "gh-token"),
                            ("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token"), ("ANTHROPIC_API_KEY", "sk-ant"),
                            ("HOME", "/home/worker")):
            self.assertEqual(env.get(name), value)
        self.assertTrue(env["PATH"].endswith("/usr/bin:/bin"))

    def test_environment_drops_secrets_set_outside_env_file(self):
        with mock.patch.object(claude_code, "find_dotenv", return_value="", create=True):
            env = claude_code.environment()
        for name in ("DISCORD_TOKEN", "API_TOKEN", "GITHUB_WEBHOOK_SECRET", "LLM_API_KEY"):
            self.assertNotIn(name, env)
        self.assertEqual(env.get("OPENAI_API_KEY"), "sk-openai")

    def test_environment_survives_unreadable_env_file(self):
        with mock.patch.object(claude_code, "dotenv_values", side_effect=PermissionError("denied"), create=True):
            env = claude_code.environment()
        self.assertNotIn("DISCORD_TOKEN", env)
        self.assertIn("HOME", env)

    def test_worker_process_does_not_receive_the_discord_token(self):
        path = _fake_claude({"is_error": False, "result": "Done."})
        log_dir = os.path.join(_tmp, "logs")
        with mock.patch.object(config, "CLAUDE_PATH", path):
            out = asyncio.run(claude_code.run("Do it.", _tmp, model="sonnet", budget_usd=1, system_prompt="",
                                              log_dir=log_dir))
        self.assertTrue(out.ok)
        with open(os.path.join(log_dir, "stream.jsonl"), encoding="utf-8") as f:
            event = json.loads(f.read().splitlines()[-1])
        self.assertIs(event["has_discord_token"], False)


if __name__ == "__main__":
    unittest.main()

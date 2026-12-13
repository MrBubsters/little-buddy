"""Delegate skill tests: agents acting on GitHub as their own GitHub App. GitHub itself is faked.

    .venv/bin/python -m unittest tests.test_delegate_identity
"""
import os
import sys
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_delegate as base  # noqa: E402 - sets up the database, fake workers and settings

config, run, drain = base.config, base.run, base.drain
runner, store = base.runner, base.store
identity, claude_code, opencode = runner.identity, runner.claude_code, runner.opencode


class FakeGitHub:
    """Answers identity._request like api.github.com does for one app, and records what was asked."""
    def __init__(self, slug="buddy-coder", user_id=4242, installed=True):
        self.slug, self.user_id, self.installed, self.requests, self.minted = slug, user_id, installed, [], 0

    def __call__(self, method, path, bearer, body=None):
        self.requests.append((method, path, body))
        if path == "/app":
            return {"slug": self.slug}
        if path.startswith("/users/"):
            return {"id": self.user_id}
        if path.endswith("/installation"):
            if not self.installed:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            return {"id": 77}
        if path.endswith("/access_tokens"):
            self.minted += 1
            expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
            return {"token": f"ghs_token{self.minted}", "expires_at": expires}
        raise AssertionError(f"unexpected request {method} {path}")


class IdentityTestCase(unittest.TestCase):
    def use_apps(self, *roles, github=None):
        """Give `roles` an app, with GitHub and the key signing faked."""
        saved = (config.AGENT_CODER_APP_ID, config.AGENT_CODER_APP_KEY,
                 config.AGENT_REVIEWER_APP_ID, config.AGENT_REVIEWER_APP_KEY)
        self.addCleanup(lambda: (setattr(config, "AGENT_CODER_APP_ID", saved[0]),
                                 setattr(config, "AGENT_CODER_APP_KEY", saved[1]),
                                 setattr(config, "AGENT_REVIEWER_APP_ID", saved[2]),
                                 setattr(config, "AGENT_REVIEWER_APP_KEY", saved[3])))
        config.AGENT_CODER_APP_ID, config.AGENT_CODER_APP_KEY = ("101", "/keys/coder.pem") if "coder" in roles else ("", "")
        config.AGENT_REVIEWER_APP_ID, config.AGENT_REVIEWER_APP_KEY = \
            ("202", "/keys/reviewer.pem") if "reviewer" in roles else ("", "")
        for cache in (identity._apps, identity._installations, identity._tokens, identity._warned):
            cache.clear()
            self.addCleanup(cache.clear)
        self.github = github or FakeGitHub()
        for name, fake in (("_request", self.github), ("_app_jwt", lambda app_id, key: f"jwt-for-{app_id}")):
            patcher = mock.patch.object(identity, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return self.github


class EnvironmentForTest(IdentityTestCase):
    def test_role_without_an_app_uses_the_owners_login(self):
        self.use_apps()
        self.assertEqual(run(identity.environment_for("coder", "o/demo")), {})
        self.assertEqual(self.github.requests, [])

    def test_role_with_an_app_gets_its_token_and_bot_name(self):
        self.use_apps("coder")
        env = run(identity.environment_for("coder", "o/demo"))
        self.assertEqual(env["GH_TOKEN"], "ghs_token1")
        self.assertEqual(env["GIT_AUTHOR_NAME"], "buddy-coder[bot]")
        self.assertEqual(env["GIT_COMMITTER_EMAIL"], "4242+buddy-coder[bot]@users.noreply.github.com")
        self.assertIn(("POST", "/app/installations/77/access_tokens", {"repositories": ["demo"]}), self.github.requests)

    def test_git_pushes_use_the_token_whatever_the_remote(self):
        self.use_apps("coder")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}):
            env = run(identity.environment_for("coder", "o/demo"))
        settings = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(1, int(env["GIT_CONFIG_COUNT"]))]
        self.assertNotIn("GIT_CONFIG_KEY_0", env)  # a setting already in the environment keeps its place
        self.assertEqual(settings[:2], [("credential.https://github.com.helper", ""),
                                        ("credential.https://github.com.helper", "!gh auth git-credential")])
        self.assertIn(("url.https://github.com/.insteadOf", "git@github.com:"), settings)

    def test_token_is_reused_while_it_lasts_long_enough(self):
        self.use_apps("coder")
        first = run(identity.environment_for("coder", "o/demo"))
        again = run(identity.environment_for("coder", "o/demo"))
        self.assertEqual((first["GH_TOKEN"], again["GH_TOKEN"], self.github.minted), ("ghs_token1", "ghs_token1", 1))
        for_a_run = run(identity.environment_for("coder", "o/demo", min_life_s=3600 + 60))  # must outlive a run
        self.assertEqual((for_a_run["GH_TOKEN"], self.github.minted), ("ghs_token2", 2))

    def test_each_role_and_repository_has_its_own_token(self):
        self.use_apps("coder", "reviewer")
        tokens = {run(identity.environment_for(role, repository))["GH_TOKEN"]
                  for role in ("coder", "reviewer") for repository in ("o/demo", "o/other")}
        self.assertEqual(len(tokens), 4)

    def test_app_not_installed_falls_back_to_the_owners_login(self):
        self.use_apps("coder", github=FakeGitHub(installed=False))
        with mock.patch("builtins.print") as said:
            self.assertEqual(run(identity.environment_for("coder", "o/demo")), {})
            self.assertEqual(run(identity.environment_for("coder", "o/demo")), {})
        self.assertEqual(said.call_count, 1)  # said once, not on every gh call
        self.assertIn("HTTP 404", said.call_args.args[0])

    def test_unreadable_key_falls_back_to_the_owners_login(self):
        self.use_apps("coder")
        with mock.patch.object(identity, "_app_jwt", side_effect=FileNotFoundError("/keys/coder.pem")), \
                mock.patch("builtins.print"):
            self.assertEqual(run(identity.environment_for("coder", "o/demo")), {})

    def test_repository_is_read_from_remotes_and_pr_links(self):
        for text, expected in (("https://github.com/o/demo.git", "o/demo"), ("git@github.com:o/demo.git\n", "o/demo"),
                               ("ssh://git@github.com/o/demo", "o/demo"), ("https://github.com/o/demo/pull/7", "o/demo"),
                               ("https://gitlab.com/o/demo.git", None), ("", None), (None, None)):
            self.assertEqual(identity.parse_repository(text), expected, text)

    def test_app_token_is_signed_with_the_apps_key(self):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from google.auth import jwt
        except ImportError:
            self.skipTest("needs google-auth and cryptography")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        path = os.path.join(base._tmp, "app.pem")
        with open(path, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                      serialization.NoEncryption()))
        public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        claims = jwt.decode(identity._app_jwt("101", path), certs=public, verify=True)
        self.assertEqual(claims["iss"], "101")
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)  # GitHub refuses anything longer than 10 minutes


class WorkerIdentityTest(IdentityTestCase):
    setUp = base.DelegateTest.setUp
    delegate = base.DelegateTest.delegate

    def given(self):
        """What identity each child process was started with: (kind, identity) per launch."""
        seen = []
        real_gh = runner._gh

        def recording(real_run):
            async def worker_run(*args, identity=None, **kw):
                seen.append(("reviewer" if kw.get("read_only") else "worker", identity))
                return await real_run(*args, identity=identity, **kw)
            return worker_run

        async def gh_run(cwd, *args, identity=None, **kw):
            seen.append((" ".join(args[:2]), identity))
            return True, ""

        async def gh(cwd, *args, identity=None, **kw):
            if args[:2] == ("pr", "edit"):
                seen.append(("pr edit", identity))
                return ""
            return await real_gh(cwd, *args, identity=identity, **kw)
        for target, name, fake in ((claude_code, "run", recording(claude_code.run)),
                                   (opencode, "run", recording(opencode.run)),
                                   (runner, "_gh_run", gh_run), (runner, "_gh", gh)):
            patcher = mock.patch.object(target, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return seen

    def remote(self, repository="o/demo"):
        async def repository_of(path):
            return repository
        patcher = mock.patch.object(identity, "repository_of", repository_of)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_coding_run_acts_as_the_coder_app(self):
        self.use_apps("coder")
        self.remote()
        seen = self.given()
        self.delegate()
        run(drain())
        (kind, who), = [x for x in seen if x[0] == "worker"]
        self.assertEqual((who["GH_TOKEN"], who["GIT_AUTHOR_NAME"]), ("ghs_token1", "buddy-coder[bot]"))

    def test_without_apps_nothing_changes(self):
        self.use_apps()
        self.remote()
        seen = self.given()
        self.delegate()
        run(drain())
        self.assertEqual([who for _, who in seen], [None] * len(seen))
        self.assertTrue(seen)

    def test_report_ticket_keeps_the_owners_login(self):
        self.use_apps("coder")
        self.remote()
        seen = self.given()
        self.delegate(kind="report", objective="Where is the pathfinding code and how does it treat water?")
        run(drain())
        self.assertEqual([who for kind, who in seen if kind in ("worker", "reviewer")], [None])

    def test_review_is_written_and_posted_as_the_reviewer_app(self):
        self.use_apps("reviewer", github=FakeGitHub(slug="buddy-reviewer", user_id=5151))
        self.remote()
        base.SpecTest._reviewers_on(self)  # an OpenCode model reviews the Claude worker's PR
        seen = self.given()
        self.delegate()
        run(drain())
        by_kind = {kind: who for kind, who in seen}
        self.assertIsNone(by_kind["worker"])  # only the reviewer has an app here
        self.assertEqual(by_kind["reviewer"]["GIT_AUTHOR_NAME"], "buddy-reviewer[bot]")
        posted = [who for kind, who in seen if kind in ("api --method", "pr comment")]
        self.assertTrue(posted)
        self.assertTrue(all(who and who["GH_TOKEN"].startswith("ghs_") for who in posted))

    def test_identity_reaches_the_child_and_the_owners_token_does_not(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "owner-token"}):
            self.assertEqual(claude_code.environment()["GH_TOKEN"], "owner-token")
            env = claude_code.environment({"GH_TOKEN": "ghs_app", "GIT_AUTHOR_NAME": "buddy-coder[bot]"})
        self.assertEqual((env["GH_TOKEN"], env["GIT_AUTHOR_NAME"]), ("ghs_app", "buddy-coder[bot]"))

    def test_app_keys_are_never_passed_to_a_child(self):
        with mock.patch.dict(os.environ, {"AGENT_CODER_APP_KEY": "/keys/coder.pem", "AGENT_REVIEWER_APP_KEY": "/k"}):
            env = claude_code.environment()
        self.assertNotIn("AGENT_CODER_APP_KEY", env)
        self.assertNotIn("AGENT_REVIEWER_APP_KEY", env)


if __name__ == "__main__":
    unittest.main()

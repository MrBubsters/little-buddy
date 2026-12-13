"""GitHub identities for agents: one GitHub App per role, so GitHub shows who did what.

Without this, every commit, PR and review is made with the owner's own `gh` login and looks like the owner
wrote it. With an app configured for a role (`coder`: the worker that writes code; `reviewer`: the second
opinion), that role's processes get a short-lived token of the app's installation on the repository plus the
app's bot name as git author, and its work appears on GitHub as `<app>[bot]`. The owner's own actions (merge,
close, discard) keep using the owner's login.

A role that isn't configured, or whose app isn't installed on the repository, falls back to the owner's login.
Setup: docs/delegation.md, "Separate GitHub identities".
"""
import asyncio
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime

import config

ROLES = ("coder", "reviewer")
API = "https://api.github.com"
TOKEN_LIFE_S = 3600  # GitHub's fixed lifetime of an installation token
_REMOTE = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")

_apps: dict[str, dict] = {}                         # role -> {"slug", "user_id"}
_installations: dict[tuple[str, str], int] = {}     # (role, "owner/repo") -> installation id
_tokens: dict[tuple[str, str], tuple[str, float]] = {}  # (role, "owner/repo") -> (token, expires at, epoch seconds)
_warned: set[tuple[str, str]] = set()


def app_settings(role: str) -> tuple[str, str]:
    """(app id, path of its private key) for a role; ("", "") when the role has no app."""
    return {"coder": (config.AGENT_CODER_APP_ID, config.AGENT_CODER_APP_KEY),
            "reviewer": (config.AGENT_REVIEWER_APP_ID, config.AGENT_REVIEWER_APP_KEY)}.get(role, ("", ""))


def is_configured(role: str) -> bool:
    return all(app_settings(role))


def parse_repository(remote_or_url: str | None) -> str | None:
    """"owner/repo" from a GitHub remote or PR URL (https or ssh, with or without .git); None for anything else."""
    text = (remote_or_url or "").strip()
    pull = re.search(r"github\.com/([^/\s]+)/([^/\s]+)/pull/\d+", text)
    found = pull or _REMOTE.search(text)
    return f"{found[1]}/{found[2]}" if found else None


async def repository_of(path: str | None) -> str | None:
    """"owner/repo" of a checkout's origin remote; None when it has none or it isn't on github.com."""
    if not path or not os.path.isdir(path):
        return None
    try:
        proc = await asyncio.create_subprocess_exec("git", "remote", "get-url", "origin", cwd=path,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 15)
    except (OSError, asyncio.TimeoutError):
        return None
    return parse_repository(out.decode(errors="replace")) if proc.returncode == 0 else None


def _app_jwt(app_id: str, key_path: str) -> str:
    """The short-lived token an app signs with its private key to ask GitHub for anything else."""
    from google.auth import crypt, jwt  # already a dependency (Google Calendar); signs RS256 from a PEM key
    with open(os.path.expanduser(key_path), encoding="utf-8") as f:
        signer = crypt.RSASigner.from_string(f.read())
    issued = int(time.time()) - 60  # allow for clock drift, as GitHub recommends
    return jwt.encode(signer, {"iat": issued, "exp": issued + 540, "iss": str(app_id)}).decode()


def _request(method: str, path: str, bearer: str, body: dict | None = None) -> dict:
    """One GitHub API call (blocking: run it in a thread)."""
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "little-buddy"})
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.loads(response.read() or b"{}")


def _mint(role: str, repository: str) -> tuple[str, float]:
    """A new installation token for the role's app, limited to one repository (blocking)."""
    app_id, key_path = app_settings(role)
    signed = _app_jwt(app_id, key_path)
    if role not in _apps:
        slug = _request("GET", "/app", signed)["slug"]
        _apps[role] = {"slug": slug, "user_id": _request("GET", f"/users/{slug}%5Bbot%5D", signed)["id"]}
    if (role, repository) not in _installations:
        _installations[role, repository] = _request("GET", f"/repos/{repository}/installation", signed)["id"]
    granted = _request("POST", f"/app/installations/{_installations[role, repository]}/access_tokens", signed,
                       {"repositories": [repository.split("/", 1)[1]]})
    try:
        expires = datetime.fromisoformat(granted["expires_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        expires = time.time() + TOKEN_LIFE_S
    return granted["token"], expires


def _git_settings(count_from: int) -> dict:
    """Git configuration passed through the environment: pushes to github.com go over https with the token gh
    holds (GH_TOKEN), whatever credential helper or ssh remote the checkout is set up with."""
    settings = [("credential.https://github.com.helper", ""),  # drop any stored login first
                ("credential.https://github.com.helper", "!gh auth git-credential"),
                ("url.https://github.com/.insteadOf", "git@github.com:"),
                ("url.https://github.com/.insteadOf", "ssh://git@github.com/")]
    env = {"GIT_CONFIG_COUNT": str(count_from + len(settings))}
    for i, (key, value) in enumerate(settings, start=count_from):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


async def environment_for(role: str, repository: str | None, min_life_s: float = 300) -> dict:
    """Environment variables that make a child process act on GitHub as the role's app in `repository`
    ("owner/repo"): its token for gh and git, and its bot name on commits. `min_life_s` is how long the token
    must still be valid (a worker run needs it for the whole run; a single gh call for a moment).

    {} when the role has no app, the repository is unknown, or GitHub refuses (app not installed there, bad
    key, offline): the process then uses the owner's login as before, and the reason is printed once."""
    if not is_configured(role) or not repository:
        return {}
    token, expires = _tokens.get((role, repository), ("", 0.0))
    if expires - time.time() < min_life_s:
        try:
            token, expires = await asyncio.to_thread(_mint, role, repository)
        except Exception as e:  # noqa: BLE001 - any failure here means "use the owner's login", never a crash
            if (role, repository) not in _warned:
                _warned.add((role, repository))
                detail = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else repr(e)
                print(f"[delegate] no {role} identity for {repository} ({detail}); using the owner's GitHub login. "
                      f"Is the app installed on that repository?")
            return {}
        _tokens[role, repository] = (token, expires)
        _warned.discard((role, repository))
    app = _apps[role]
    name = f"{app['slug']}[bot]"
    email = f"{app['user_id']}+{name}@users.noreply.github.com"
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        count = 0
    return {"GH_TOKEN": token, "GITHUB_TOKEN": token,
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
            **_git_settings(count)}


def describe() -> str:
    """One line for start-up: which roles act on GitHub as their own app."""
    own_app, owner_login = "its own app", "the owner's login"
    return "GitHub identities: " + ", ".join(f"{role} = {own_app if is_configured(role) else owner_login}"
                                             for role in ROLES)

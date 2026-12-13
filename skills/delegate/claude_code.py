"""Run one headless Claude Code session and read its result.

    outcome = await claude_code.run(prompt, cwd, model="sonnet", budget_usd=5, system_prompt="...")

Spawns `claude -p --output-format stream-json`, feeds the prompt on stdin and follows the event stream
(the same mechanism as claude-discord's daemon). The final `result` event carries the session id, the
summary text, the cost and whether it failed. `--resume <session id>` continues an earlier session.
"""
import asyncio
import glob
import json
import os
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from dotenv import dotenv_values, find_dotenv

import config

PROCESSES: dict[int, asyncio.subprocess.Process] = {}  # key -> live process, so a run can be stopped
# One stream-json event is one line; a tool call that writes a large file can be hundreds of KB, far past
# asyncio's default 64 KiB line limit ("Separator is found, but chunk is longer than limit").
STREAM_LIMIT = 64 * 1024 * 1024

DENIED = ["Bash(gh pr merge*)", "Bash(git push --force*)", "Bash(git push -f*)", "Bash(git reset --hard*)"]

_AUTH = re.compile(r"oauth token|not logged in|please run /login|authentication_error|invalid api key|expired", re.I)
_LIMIT = re.compile(r"rate limit|usage limit|limit reached|too many requests|\b429\b|overloaded|out of extra usage", re.I)
_BUDGET = re.compile(r"max(imum)? budget|budget (limit|exceeded|of \$)", re.I)
# A hiccup between the worker and its provider: worth resuming, the work in the worktree is intact.
TRANSIENT = re.compile(r"tls handshake|\bEPROTO\b|ECONNRESET|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN|ENOTFOUND|socket hang up|"
                       r"fetch failed|network error|connection (reset|closed|error|refused)|terminated unexpectedly|"
                       r"\b50[0234]\b|internal server error|bad gateway|service unavailable|gateway time-?out", re.I)


@dataclass
class Outcome:
    ok: bool = False
    text: str = ""
    session_id: str | None = None
    cost_usd: float = 0.0
    turns: int = 0
    tools: int = 0
    exit_code: int | None = None
    error_kind: str | None = None   # None | auth | limit | budget | timeout | stopped | error
    denials: int = 0
    stderr: str = ""
    events: list = field(default_factory=list)

    @property
    def error_hint(self) -> str:
        return {
            "auth": "The worker's credentials are missing or expired: log in to Claude Code on this machine, or check "
                    "the provider API key in .env.",
            "limit": "The provider's usage, rate or credit limit was hit. Wait for it to reset, add credits, or use "
                     "another tier (`!continue <n> <message>` retries once that's sorted).",
            "budget": f"The run hit its ${config.AGENT_MAX_BUDGET_USD:.2f} budget before finishing.",
            "transient": "A network or provider hiccup interrupted the run; the work so far is still in the worktree.",
            "timeout": f"The run exceeded {config.AGENT_TIMEOUT_MINUTES} minutes and was stopped.",
            "stopped": "The run was stopped.",
        }.get(self.error_kind or "", "")


# The assistant's own credentials (config.py, .env.example). Never passed to a child, wherever they were set.
SECRETS = ("DISCORD_TOKEN", "API_TOKEN", "BUDDY_TOKEN", "GITHUB_WEBHOOK_SECRET", "LLM_API_KEY", "GCAL_CREDENTIALS",
           "GCAL_TOKEN", "AGENT_CODER_APP_KEY", "AGENT_REVIEWER_APP_KEY")
# Of the settings in .env, only the credentials workers use are passed on: provider keys for OpenCode and Claude
# Code (OPENAI_API_KEY, ANTHROPIC_API_KEY, ...) and GitHub tokens for gh and git. Every other .env setting is the
# assistant's own, so one added later stays out of the child without being listed here.
_WORKER_KEY = re.compile(r"[A-Z0-9_]+_API_KEY|CLAUDE_CODE_OAUTH_TOKEN|GH_TOKEN|GITHUB_TOKEN|GH_ENTERPRISE_TOKEN|"
                         r"GITHUB_ENTERPRISE_TOKEN")


def _find_withheld_names() -> set[str]:
    """Variables a child must not get: the .env settings config.py loaded (found the same way, by walking up to
    the project folder), except worker credentials, and the assistant's secrets."""
    try:
        names = set(dotenv_values(find_dotenv()))
    except (OSError, ValueError) as e:
        print(f"[delegate] can't read .env to keep its settings from workers: {e!r}")
        names = set()
    return {name for name in names if not _WORKER_KEY.fullmatch(name)} | set(SECRETS)


def environment(identity: dict | None = None) -> dict:
    """The service's environment without the assistant's own settings and secrets, plus the tool paths a login
    shell would have (claude, node via nvm). Workers, reviews and the commands run in a worktree all use it.
    `identity` (from skills.delegate.identity) makes the child act on GitHub as an agent's own app."""
    env = dict(os.environ)
    for name in _find_withheld_names():
        env.pop(name, None)
    env.pop("CLAUDECODE", None)  # don't look like a nested session
    home = os.path.expanduser("~")
    extra = [os.path.join(home, ".local", "bin"), *sorted(glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin")), reverse=True)]
    env["PATH"] = os.pathsep.join([*extra, os.environ.get("PATH", "")])
    env.update(identity or {})
    return env


def open_logs(log_dir: str | None) -> dict:
    """Files the worker's complete stdout and stderr are copied to as they arrive ({} when not kept)."""
    if not log_dir:
        return {}
    try:
        os.makedirs(log_dir, exist_ok=True)
        return {"out": open(os.path.join(log_dir, "stream.jsonl"), "ab"),
                "err": open(os.path.join(log_dir, "stderr.log"), "ab")}
    except OSError as e:
        print(f"[delegate] can't keep run output in {log_dir}: {e!r}")
        return {}


def close_logs(logs: dict) -> None:
    for f in logs.values():
        try:
            f.close()
        except OSError:
            pass


def _log(logs: dict, which: str, data: bytes) -> None:
    f = logs.get(which)
    if f:
        try:
            f.write(data)
        except OSError:
            pass


# A report ticket only reads: these are refused by Claude Code itself, whatever the model decides.
READ_ONLY_DENIED = ["Edit", "Write", "NotebookEdit", "MultiEdit", "Bash(git commit*)", "Bash(git push*)",
                    "Bash(git add*)", "Bash(git checkout*)", "Bash(git switch*)", "Bash(git branch*)",
                    "Bash(git merge*)", "Bash(git rebase*)", "Bash(git stash*)", "Bash(git tag*)",
                    "Bash(gh pr create*)", "Bash(gh pr edit*)", "Bash(gh pr close*)", "Bash(gh pr comment*)",
                    "Bash(gh pr review*)", "Bash(gh issue create*)", "Bash(gh issue edit*)", "Bash(gh issue close*)",
                    "Bash(gh issue comment*)", "Bash(gh repo*)", "Bash(gh api*)", "Bash(rm *)", "Bash(mv *)"]


def command(*, model: str, budget_usd: float, system_prompt: str, resume: str | None,
            read_only: bool = False, add_dirs: list[str] | None = None) -> list[str]:
    args = [config.CLAUDE_PATH, "-p", "--output-format", "stream-json", "--verbose",
            "--permission-mode", config.AGENT_PERMISSION_MODE, "--max-budget-usd", f"{budget_usd:.2f}",
            "--model", model, "--append-system-prompt", system_prompt]
    if resume:
        args += ["--resume", resume]
    if add_dirs:
        args += ["--add-dir", *add_dirs]
    return args + ["--disallowedTools", *DENIED, *(READ_ONLY_DENIED if read_only else [])]  # variadic: keep last


def classify(text: str, stderr: str, is_error: bool, exit_code: int | None) -> str | None:
    if not is_error and exit_code == 0:
        return None  # a finished run: words in its summary ("expired session", "rate limit") are not its error
    blob = f"{text}\n{stderr}"
    if _AUTH.search(blob):
        return "auth"
    if _LIMIT.search(blob):
        return "limit"
    if _BUDGET.search(blob):
        return "budget"
    if TRANSIENT.search(blob):
        return "transient"
    return "error"


async def run(prompt: str, cwd: str, *, model: str, budget_usd: float, system_prompt: str,
              resume: str | None = None, key: int = 0, timeout_s: float | None = None,
              on_progress: Callable[[int, str], Awaitable[None] | None] | None = None,
              log_dir: str | None = None, read_only: bool = False, add_dirs: list[str] | None = None,
              identity: dict | None = None) -> Outcome:
    out = Outcome()
    logs = open_logs(log_dir)
    proc = await asyncio.create_subprocess_exec(
        *command(model=model, budget_usd=budget_usd, system_prompt=system_prompt, resume=resume,
                 read_only=read_only, add_dirs=add_dirs),
        cwd=cwd, env=environment(identity), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, limit=STREAM_LIMIT)
    PROCESSES[key] = proc
    proc.stdin.write(prompt.encode())
    await proc.stdin.drain()
    proc.stdin.close()

    result = None
    stderr_chunks: list[bytes] = []

    async def read_err():
        while chunk := await proc.stderr.read(4096):
            stderr_chunks.append(chunk)
            _log(logs, "err", chunk)

    async def read_out():
        nonlocal result
        async for raw in proc.stdout:
            _log(logs, "out", raw)
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("session_id"):
                out.session_id = ev["session_id"]
            if ev.get("type") == "assistant":
                for c in (ev.get("message") or {}).get("content") or []:
                    if c.get("type") == "tool_use":
                        out.tools += 1
                        if on_progress:
                            r = on_progress(out.tools, _describe(c))
                            if asyncio.iscoroutine(r):
                                await r
            elif ev.get("type") == "result":
                result = ev

    timed_out, reader_error = False, None
    try:
        await asyncio.wait_for(asyncio.gather(read_out(), read_err(), proc.wait()), timeout_s)
    except asyncio.TimeoutError:
        timed_out = True
        await stop(key)
        await proc.wait()
    except asyncio.CancelledError:  # the run was cancelled by the owner: don't leave claude running
        await stop(key)
        await proc.wait()
        raise
    except Exception as e:  # noqa: BLE001 - a reader failure must not leave the worker running unrecorded
        reader_error = f"{e.__class__.__name__}: {e}"
        await stop(key)
        await proc.wait()
    finally:
        if proc.returncode is None:
            await stop(key)
            await proc.wait()
        PROCESSES.pop(key, None)
        close_logs(logs)

    out.exit_code = proc.returncode
    out.stderr = b"".join(stderr_chunks).decode(errors="replace")[-4000:]
    if result:
        out.text = (result.get("result") or "").strip()
        out.cost_usd = float(result.get("total_cost_usd") or 0)
        out.turns = int(result.get("num_turns") or 0)
        out.denials = len(result.get("permission_denials") or [])
        out.session_id = result.get("session_id") or out.session_id
    is_error = not result or bool(result.get("is_error"))  # no result event: the run didn't finish
    if reader_error:
        out.error_kind = "error"
        out.text = f"The assistant lost the worker's output stream ({reader_error}); the worker was stopped."
    elif timed_out:
        out.error_kind = "timeout"
    elif getattr(proc, "_stopped", False):
        out.error_kind = "stopped"
    else:
        out.error_kind = classify(out.text, out.stderr, is_error, out.exit_code if not result else 0)
    out.ok = out.error_kind is None
    if not out.ok and not out.text:
        out.text = out.stderr.strip()[-1500:] or f"claude exited with code {out.exit_code} and no result"
    return out


async def stop(key: int) -> bool:
    proc = PROCESSES.get(key)
    if not proc or proc.returncode is not None:
        return False
    proc._stopped = True  # noqa: SLF001 (our own marker)
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), 5)
    except asyncio.TimeoutError:
        proc.kill()
    return True


def _describe(c: dict) -> str:
    inp = c.get("input") or {}
    detail = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
    return f"{c.get('name')} {str(detail)[:80]}".strip()

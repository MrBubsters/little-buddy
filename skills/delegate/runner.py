"""Queue worker for coding tickets: starts queued runs when there's room, each in its own git worktree,
records the outcome and tells the owner. Driven by the skill's on_tick (every ~30 s)."""
import asyncio
import json
import os
import re
import shlex
import tempfile
import time
from datetime import datetime

import config
from core import db
from core.app import app
from skills.delegate import claude_code, opencode, store

BACKENDS = {"claude": claude_code, "opencode": opencode}

ACTIVE: dict[int, asyncio.Task] = {}   # task id -> the asyncio task executing its run
LIVE: dict[int, dict] = {}             # task id -> {"started_at", "tools", "last"} for status displays
REVIEWS: dict[int, asyncio.Task] = {}  # task id -> the asyncio task running its second-opinion reviews

SYSTEM_PROMPT = """You were started unattended by {owner}'s personal assistant from a message they sent on Discord. \
They are away from the machine and will read your result on their phone.
You are in a dedicated git worktree of the repository "{repo}" on branch {branch}, based on {base}. Work only here.
When the work is done: run the project's tests if it has any, commit with a clear message, push the branch to origin \
and open a pull request against {base} with `gh pr create`. Follow the repository's CONTRIBUTING.md if it has one. \
Title: `<type>(<scope>): <summary>`, 72 characters or fewer: type is one of feat, fix, polish, docs, refactor, perf, \
test, style, build, ci, chore, revert; the optional scope is the part of the code changed; the summary is \
imperative and lowercase, describes the change, and has no ticket number or trailing period.{title_rule} \
Body: start with exactly this block, then the sections Summary, Changes and Verification:
{pr_header}
Never merge, never force-push, never touch other branches.
If the task is impossible, unsafe or too ambiguous, stop and say what you need instead of guessing. If a \
discord_ask tool is available you may use it for one essential question.
While working, if you find a clear bug unrelated to the assigned task, do not expand the code changes to fix it. \
Create an issue in the GitHub repository where the bug lives, with a concise title, evidence or reproduction steps, \
and impact. Identify the correct repository from its git remote and check for an existing issue first. If you cannot \
identify the repository or create the issue, report the bug and the blocker without claiming a ticket was filed. \
Include any created issue URL in your final summary. Bugs that are necessary to complete the assigned task remain in scope.
Your final message is sent to {owner} as-is: a short summary (Discord markdown, under 1500 characters) of what \
you found, what you changed, how you verified it, and the PR URL."""


NEW_PROJECT_PROMPT = """You were started unattended by {owner}'s personal assistant from a message they sent on Discord. \
They are away from the machine and will read your result on their phone.
You are starting a NEW project in {path}, a fresh git repository on branch main with no remote. Build it here: \
choose a sensible structure, implement, add tests where they make sense, write a README with how to run it, and \
commit on main with clear messages. Do not push and do not open a pull request: there is no remote yet. {owner} will \
create one later and ask you to push.
If the task is impossible, unsafe or too ambiguous, stop and say what you need instead of guessing. If a \
discord_ask tool is available you may use it for one essential question.
Your final message is sent to {owner} as-is: a short summary (Discord markdown, under 1500 characters) of what \
you built, how to run it, how you verified it, and what's still open."""


REPORT_PROMPT = """You were started unattended by {owner}'s personal assistant from a message they sent on Discord. \
They are away from the machine and will read your answer on their phone.
This is a QUESTION, not a change request: find the answer and report it. You are in a read-only checkout of \
"{repo}" ({path}).{others}
Read code, docs, git history and GitHub (gh pr list/view, gh issue list/view, gh run list) as needed, and run \
read-only commands. Do NOT edit or create files, commit, push, open or comment on pull requests or issues: \
those are blocked, and nothing you write to disk is kept. If answering properly would need a code change, \
say what change you recommend instead of making it; {owner} can then ask for it.
If the question is impossible or too ambiguous, say what you need instead of guessing.
Your final message IS the answer, sent to {owner} as-is: Discord markdown, lead with the direct answer, then the \
supporting detail (files, links, numbers). Keep it under 3000 characters; be concrete, no preamble."""


REVIEW_PROMPT = """You were started unattended by {owner}'s personal assistant to give a second opinion on a pull request \
that another AI coding agent ({author}) opened in "{repo}". The PR is {pr}.
You are in a read-only, detached checkout of the PR's head commit ({head}); the base branch is {base}. This is a \
REVIEW: do NOT edit or create files, commit, push, or comment on the PR yourself. {owner}'s assistant posts your \
review for you, and nothing you write to disk is kept.
Look at the change with `git diff origin/{base}...HEAD` (or `gh pr diff {pr}`), read the surrounding code, and run \
the tests or other read-only commands when that helps you judge it. It was made for this request:
> {objective}
Check that it does what was asked, look for bugs, unhandled edge cases, security problems and missing tests, and \
check it against the repository's CONTRIBUTING.md if there is one. Report only real problems, most severe first, \
each with file:line, what goes wrong and the fix you suggest. Leave out style nits the repository's rules don't ask for.
Your final message IS the review, posted as-is: GitHub markdown, under 4000 characters. Its first line is exactly \
`Verdict: approve` or `Verdict: changes requested`; then the findings, or one line saying you found none."""

REVIEW_FOLLOWUP = """A second-opinion review of your pull request came back. Address each finding you agree with: \
fix it, run the tests, commit and push to the same branch. For any finding you disagree with, say why in your \
final message instead of changing the code.

{reviews}"""

RETRY_MARK = "[auto-retry"
RETRY_PROMPT = """{mark} {n}] The previous attempt was interrupted by a transient error ({error}); nothing you did is \
lost. Check the worktree's current state (git status, git log, the files you changed), then continue from where it \
stopped until the original objective is complete and reported as usual. Original objective:

{objective}"""


async def _notify(task: dict, text: str, **opts):
    """Tell the owner about a ticket: in its thread when it has one, else in the main channel."""
    if task.get("thread_id") and store.get_task(task["id"]).get("thread_archived"):
        store.set_thread_archived(task["id"], False)  # posting reopens the thread (bot.target unarchives it)
    return await app.notify(text, "main", thread=task.get("thread_id"), **opts)


# ---------- tidying up ticket threads ----------
THREAD_DONE = ("merged", "closed")              # nothing more will happen: archive shortly after
THREAD_KEEP = (*store.TASK_ACTIVE, "awaiting_review")  # work in progress, or a PR waiting for the owner
THREAD_GRACE_S = 120                           # let the last messages and buttons land first
_last_sweep = 0.0


def _waiting_on_owner(task_id: int) -> bool:
    from core import confirm
    return any(int((a.get("args") or {}).get("ticket") or 0) == task_id for a in confirm.pending())


def thread_note(t: dict, why: str) -> str:
    reason = {"merged": "Its PR is merged", "closed": "The ticket is closed",
              "idle": f"No activity for {config.AGENT_THREAD_IDLE_HOURS:g}h", "asked": "Archived as asked"}[why]
    return (f"🗄️ {reason}, so this thread is archived (hidden from the channel, not deleted). Reply here any time "
            f"to reopen it; `!ticket {t['id']}` shows the ticket.")


async def archive_thread(t: dict, why: str, note: bool = True) -> str:
    """Archive a ticket's thread, optionally after a closing note in it. Returns what happened."""
    if not t.get("thread_id"):
        return f"Ticket #{t['id']} has no thread."
    if note:
        await app.notify(thread_note(t, why), "main", thread=t["thread_id"], mention=False)
    err = await app.archive_thread(t["thread_id"])
    if err:
        db.audit("ticket:thread-archive", {"ticket": t["id"], "thread": t["thread_id"], "why": why}, err, ok=False)
        return f"Error: couldn't archive ticket #{t['id']}'s thread: {err}."
    store.set_thread_archived(t["id"], True)
    db.audit("ticket:thread-archive", {"ticket": t["id"], "thread": t["thread_id"], "why": why}, "archived")
    return f"Archived ticket #{t['id']}'s thread <#{t['thread_id']}>. A reply there reopens it."


def archivable(t: dict, everything: bool = False) -> str | None:
    """Why a ticket's thread can be archived now ('merged' / 'closed' / 'idle'), or None to leave it open."""
    if not t.get("thread_id") or t.get("thread_archived") or t["status"] in THREAD_KEEP or _waiting_on_owner(t["id"]):
        return None
    quiet = (datetime.fromisoformat(store.ts()) - datetime.fromisoformat(t["updated_at"])).total_seconds()
    if t["status"] in THREAD_DONE:
        return t["status"] if quiet >= THREAD_GRACE_S or everything else None
    if everything or (config.AGENT_THREAD_IDLE_HOURS > 0 and quiet >= config.AGENT_THREAD_IDLE_HOURS * 3600):
        return "idle"
    return None


async def sweep_threads(everything: bool = False, limit: int = 10) -> list[str]:
    """Archive the threads of finished or idle tickets (`everything`: all that aren't still in use)."""
    done = []
    for t in store.open_threads():
        why = archivable(t, everything)
        if why and len(done) < limit:
            done.append(await archive_thread(t, why))
    return done


async def maybe_sweep_threads() -> None:
    global _last_sweep
    if time.monotonic() - _last_sweep < 300:
        return
    _last_sweep = time.monotonic()
    for line in await sweep_threads():
        print(f"[delegate] {line}")


async def ensure_thread(task: dict) -> dict:
    """Give a ticket its own thread (once), so its updates, result and follow-ups stay together."""
    if task.get("thread_id") or not config.AGENT_THREADS:
        return task
    where = task["repository"][len(store.NEW):] if store.is_new_project(task) else task["repository"]
    name = f"ticket-{task['id']} · {where} · {store.slug(task['objective'], 'work', words=5, skip_stopwords=True)}"
    if store.is_report(task):
        hint = ("-# A read-only question: the answer lands here, no code is changed. Reply in this thread with a "
                "follow-up, or say `status` or `cancel`.")
    else:
        hint = ("-# Updates and the result land here. Reply in this thread to follow up, or say `status`, `merge`, "
                "`close pr`, `discard` or `cancel`.")
    kind = "Question" if store.is_report(task) else "Ticket"
    first = (f"🧵 **{kind} #{task['id']}** · {where} · {task['tier']} ({task['model']})\n> "
             f"{' '.join(task['objective'].split())[:600]}\n{hint}")
    thread_id = await app.thread(name[:95], first, "main")
    if thread_id:
        store.update_task(task["id"], thread_id=int(thread_id))
        task = store.get_task(task["id"])
    return task


# ---------- queue ----------
async def tick() -> None:
    while len(ACTIVE) < config.AGENT_MAX_CONCURRENT:
        run = store.next_queued_run()
        if not run:
            return
        task = store.get_task(run["task_id"])
        spent = store.month_spend()
        if spent + config.AGENT_MAX_BUDGET_USD > config.AGENT_MONTHLY_BUDGET_USD:
            msg = (f"Monthly agent budget is used up (${spent:.2f} of ${config.AGENT_MONTHLY_BUDGET_USD:.2f}; a run "
                   f"may cost up to ${config.AGENT_MAX_BUDGET_USD:.2f}). Raise AGENT_MONTHLY_BUDGET_USD or wait.")
            store.update_run(run["id"], status="failed", finished_at=store.ts(), error=msg)
            store.update_task(task["id"], status="failed", summary=msg)
            db.audit("ticket:refused", {"ticket": task["id"]}, msg, ok=False)
            await _notify(task, f"❌ Ticket #{task['id']} ({task['repository']}) not started. {msg}")
            continue
        store.update_run(run["id"], status="running", started_at=store.ts())
        store.update_task(task["id"], status="running")
        LIVE[task["id"]] = {"started_at": store.ts(), "tools": 0, "last": ""}
        print(f"[delegate] ticket #{task['id']} run #{run['id']} starting: {task['repository']} "
              f"({task['tier']}: {task['backend']} {task['model']})")
        db.audit("ticket:running", {"ticket": task["id"], "run": run["id"], "repository": task["repository"],
                                    "tier": task["tier"], "model": task["model"]})
        task = await ensure_thread(task)
        if task.get("thread_id"):  # lifecycle updates stay in the thread; the channel only gets the result
            await _notify(task, f"🔧 Ticket #{task['id']} is **running** (run #{run['id']}, {task['tier']}: "
                                f"{task['model']}).", mention=False)
        ACTIVE[task["id"]] = asyncio.create_task(_execute(task, run))


async def wait_all() -> None:
    """Block until every active run and review has finished (tests, shutdown)."""
    while pending := [x for x in (*ACTIVE.values(), *REVIEWS.values()) if not x.done()]:
        await asyncio.gather(*pending, return_exceptions=True)


async def _execute(task: dict, run: dict) -> None:
    try:
        outcome = await _work(task, run)
    except asyncio.CancelledError:
        outcome = claude_code.Outcome(text="Stopped by the owner.", error_kind="stopped")
    except Exception as e:  # noqa: BLE001 - anything that breaks a run must be recorded, not raised
        outcome = claude_code.Outcome(text=f"{e.__class__.__name__}: {e}", error_kind="error")
    finally:
        ACTIVE.pop(task["id"], None)
        live = LIVE.pop(task["id"], {})
    await _finish(task, run, outcome, live)


async def _work(task: dict, run: dict) -> claude_code.Outcome:
    if not task["worktree"] or not os.path.isdir(task["worktree"]):
        path, branch, base = await (_new_project(task) if store.is_new_project(task) else _worktree(task))
        store.update_task(task["id"], worktree=path, branch=branch)
        task = store.get_task(task["id"])
    read_only, add_dirs = store.is_report(task), None
    if read_only:
        others = {n: p for n, p in config.AGENT_REPOS.items() if n != task["repository"] and os.path.isdir(p)}
        add_dirs = list(others.values()) or None
        listing = ("\nThe owner's other projects, readable at these paths: "
                   + ", ".join(f"{n} = {p}" for n, p in others.items()) + ".") if others else ""
        system = REPORT_PROMPT.format(owner=config.owner(), repo=task["repository"], path=task["worktree"],
                                      others=listing)
    elif store.is_new_project(task):
        system = NEW_PROJECT_PROMPT.format(owner=config.owner(), path=task["worktree"])
    else:
        base = await _default_branch(config.AGENT_REPOS[task["repository"]])
        polish = task.get("pr_type") == "polish"
        rule = " This request is a polish, so the type MUST be `polish`." if polish else ""
        system = SYSTEM_PROMPT.format(owner=config.owner(), repo=task["repository"], branch=task["branch"], base=base,
                                      pr_header=store.pr_header(task), title_rule=rule)

    def progress(n: int, last: str) -> None:
        LIVE.get(task["id"], {}).update(tools=n, last=last)

    backend = BACKENDS.get(task["backend"])
    if not backend:
        raise RuntimeError(f"unknown backend '{task['backend']}'")
    prompt = run["prompt"]
    if run["prompt"] == task["objective"]:  # the first run gets the brief's extras; follow-ups are the user's words
        prompt += await _brief_extras(task)
    return await backend.run(
        prompt, task["worktree"], model=task["model"], budget_usd=config.AGENT_MAX_BUDGET_USD,
        system_prompt=system, resume=task["session_id"], key=task["id"],
        timeout_s=config.AGENT_TIMEOUT_MINUTES * 60, on_progress=progress, log_dir=artifacts_dir(task, run),
        read_only=read_only, add_dirs=add_dirs)


def artifacts_dir(task: dict, run: dict) -> str | None:
    """Where one run's full output, diff and test log are kept (None = AGENT_ARTIFACTS is switched off)."""
    if not config.AGENT_ARTIFACTS:
        return None
    return os.path.join(config.AGENT_ARTIFACTS, f"ticket-{task['id']}", f"run-{run['id']}")


async def _brief_extras(task: dict) -> str:
    """Issue details and the verification command, appended to the objective for the worker."""
    out = ""
    if task.get("issue") and not store.is_new_project(task):
        raw = await _gh(config.AGENT_REPOS[task["repository"]], "issue", "view", str(task["issue"]),
                        "--json", "title,body,url")
        try:
            issue = json.loads(raw) if raw else None
        except ValueError:
            issue = None
        if issue:
            out += (f"\n\nGitHub issue #{task['issue']}: {issue.get('title', '')}\n{issue.get('url', '')}\n"
                    f"{(issue.get('body') or '').strip()[:6000]}\n"
                    f"Put \"Fixes #{task['issue']}\" in the pull request body.")
        else:
            out += f"\n\nThis is about GitHub issue #{task['issue']} (read it with `gh issue view {task['issue']}`)."
    if task.get("verify_cmd"):
        out += (f"\n\nVerification command: `{task['verify_cmd']}`. The work is done only when it passes: run it "
                f"before you finish and report its result.")
    return out


# Commands the assistant will re-run itself after the worker, to report a pass/fail it has seen with its own
# eyes. Anything else is left to the worker's own report: this text came through a language model.
_SAFE_VERIFY = re.compile(
    r"(?:python3?(?:\.\d+)? -m )?(?:pytest|unittest)(?: [\w./=:\[\],-]+)*"
    r"|(?:npm|pnpm|yarn|bun)(?: run)? (?:test|lint|typecheck|check|build)(?::[\w-]+)?(?: [\w./=:-]+)*"
    r"|(?:cargo|go) (?:test|build|vet|check|clippy)(?: [\w./=:-]+)*"
    r"|make (?:test|check|lint|build)|(?:ruff|mypy|tox|nox|eslint|tsc|pyright)(?: [\w./=:-]+)*")


async def _verify(task: dict, folder: str | None) -> dict | None:
    cmd = (task.get("verify_cmd") or "").strip()
    if not cmd or not task.get("worktree") or not os.path.isdir(task["worktree"]):
        return None
    if not _SAFE_VERIFY.fullmatch(cmd):
        return {"command": cmd, "ran": False, "note": "not re-run by the assistant; see the worker's own report"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *shlex.split(cmd), cwd=task["worktree"], env=claude_code.environment(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), config.AGENT_VERIFY_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"command": cmd, "ran": True, "passed": False, "exit_code": None,
                    "note": f"timed out after {config.AGENT_VERIFY_TIMEOUT}s"}
    except (OSError, ValueError) as e:
        return {"command": cmd, "ran": False, "note": f"couldn't start: {e}"}
    text = out.decode(errors="replace")
    if folder:
        _write(folder, "test.log", f"$ {cmd}\n{text}\n[exit {proc.returncode}]\n")
    tail = "\n".join(text.strip().splitlines()[-6:])[-600:]
    return {"command": cmd, "ran": True, "passed": proc.returncode == 0, "exit_code": proc.returncode, "tail": tail}


def _write(folder: str, name: str, text: str) -> None:
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
    except OSError as e:
        print(f"[delegate] couldn't write {name} to {folder}: {e!r}")


async def _collect(task: dict, run: dict, o: claude_code.Outcome, status: str, pr: str | None) -> dict:
    """The structured result of a run, also written to its artifacts folder with the diff and test log."""
    folder = artifacts_dir(task, run)
    payload = {"ticket": task["id"], "run": run["id"], "status": status, "summary": o.text[:4000], "pr_url": pr,
               "branch": task.get("branch"), "files_changed": [], "diff_stats": "", "test_results": None,
               "cost_usd": o.cost_usd, "turns": o.turns, "tools": o.tools, "exit_code": o.exit_code,
               "error": o.error_kind, "session_id": o.session_id, "artifacts": folder}
    wt = task.get("worktree")
    if wt and os.path.isdir(wt) and store.is_report(task):
        touched = [x[3:] for x in (await _git(wt, "status", "--porcelain")).splitlines() if x.strip()]
        payload["files_changed"], payload["diff_stats"] = touched[:50], "read-only report"
        if touched:  # it was told not to; say so rather than let the edits vanish unnoticed
            payload["diff_stats"] = f"read-only report, but {len(touched)} file(s) were changed and discarded"
            if folder:
                _write(folder, "diff.patch", await _git(wt, "diff"))
        wt = None
    if wt and os.path.isdir(wt):
        try:
            if store.is_new_project(task):
                files = (await _git(wt, "ls-files")).splitlines()
                payload["files_changed"] = files[:200]
                payload["diff_stats"] = f"{len(files)} file(s) in the project"
                patch = ""
            else:
                base = await _default_branch(config.AGENT_REPOS[task["repository"]])
                start = f"origin/{base}" if await _git_ok(wt, "rev-parse", "--verify", "--quiet", f"origin/{base}") else base
                fork = await _git(wt, "merge-base", "HEAD", start)
                # Against the fork point and including uncommitted work, so a run that stopped half-way still shows.
                payload["files_changed"] = [x for x in (await _git(wt, "diff", "--name-only", fork)).splitlines() if x][:200]
                payload["diff_stats"] = ((await _git(wt, "diff", "--shortstat", fork)).strip()
                                         or "no changes against " + base)
                patch = await _git(wt, "diff", fork)
                untracked = [x[3:] for x in (await _git(wt, "status", "--porcelain")).splitlines() if x.startswith("??")]
                if untracked:
                    payload["untracked"] = untracked[:50]
            if folder and patch:
                _write(folder, "diff.patch", patch[:5_000_000])
        except (RuntimeError, KeyError, OSError) as e:
            payload["diff_stats"] = f"(couldn't read the diff: {str(e)[:120]})"
        if o.ok:
            payload["test_results"] = await _verify(task, folder)
    if folder:
        _write(folder, "result.json", json.dumps(payload, indent=2, default=str))
    return payload


async def _finish(task: dict, run: dict, o: claude_code.Outcome, live: dict) -> None:
    task = store.get_task(task["id"])  # _work may have set the worktree and branch
    # A new local project has no remote, so any PR link in the summary would be invented; a report may well
    # mention PRs (it is often about them) without having opened one.
    if store.is_new_project(task) or store.is_report(task):
        pr = task["pr_url"]
    else:
        pr = store.pr_url(o.text) or task["pr_url"] or await _pr_for_branch(task)
    if not o.ok and o.error_kind == "error" and o.text and pr:
        # The worker did the job (a PR exists) but exited non-zero, e.g. after provider rate-limit retries.
        o.ok, o.error_kind = True, None
        o.text += "\n\n(The worker exited with an error code after opening the PR; check the PR is complete.)"
    run_status = "completed" if o.ok else ("cancelled" if o.error_kind == "stopped" else "failed")
    store.update_run(run["id"], status=run_status, finished_at=store.ts(), session_id=o.session_id,
                     cost_usd=o.cost_usd, turns=o.turns, tools=o.tools, exit_code=o.exit_code,
                     result=o.text, error=o.error_kind)
    if o.ok:
        status = "awaiting_review" if pr else "completed"
    else:
        status = "cancelled" if o.error_kind == "stopped" else "failed"
    store.update_task(task["id"], status=status, session_id=o.session_id or task["session_id"], pr_url=pr,
                      summary=o.text[:4000], cost_usd=(task["cost_usd"] or 0) + o.cost_usd)
    print(f"[delegate] ticket #{task['id']} run #{run['id']} {run_status}: {o.turns} turns, {o.tools} tools, "
          f"${o.cost_usd:.2f}, exit {o.exit_code}, error={o.error_kind}, pr={pr}")
    try:
        payload = await _collect(store.get_task(task["id"]), run, o, status, pr)
    except Exception as e:  # noqa: BLE001 - bookkeeping must never hide the result from the owner
        print(f"[delegate] couldn't collect artifacts for run #{run['id']}: {e!r}")
        payload = {}
    store.update_run(run["id"], artifacts=payload.get("artifacts"), payload=json.dumps(payload, default=str))
    db.audit(f"ticket:{status}", {"ticket": task["id"], "run": run["id"], "pr": pr, "cost_usd": o.cost_usd,
                                  "diff": payload.get("diff_stats"), "artifacts": payload.get("artifacts")},
             o.text[:500], ok=o.ok)
    if pr and o.ok:
        await _ensure_pr_body(store.get_task(task["id"]), pr)
    if status == "failed" and o.error_kind == "transient":  # not auth, budget or credits: those need a human
        used = sum(1 for r in store.task_runs(task["id"]) if r["prompt"].startswith(RETRY_MARK))
        if used < config.AGENT_AUTO_RETRIES:
            store.add_run(task["id"], RETRY_PROMPT.format(mark=RETRY_MARK, n=used + 1, error=o.text[:200].strip(),
                                                          objective=task["objective"]))
            store.update_task(task["id"], status="queued")
            await _notify(task, f"⚠️ Ticket #{task['id']} ({task['repository']}) was interrupted: {o.text[:300].strip()}\n"
                                f"Retrying automatically ({used + 1}/{config.AGENT_AUTO_RETRIES}) within 30 seconds.")
            return
    task = store.get_task(task["id"])
    if store.is_report(task) and status != "failed":
        await _drop_report_checkout(task)  # nothing in it is kept; a follow-up checks it out again
    await _notify(task, _report(task, o, live, payload), actions=next_actions(task))
    if task["status"] == "awaiting_review" and not store.is_report(task):
        start_reviews(task)


async def _drop_report_checkout(task: dict) -> None:
    repo = config.AGENT_REPOS.get(task["repository"])
    if repo and task.get("worktree") and os.path.isdir(task["worktree"]):
        await _git_ok(repo, "worktree", "remove", "--force", task["worktree"])


def next_actions(t: dict) -> list[dict]:
    """Buttons offered under a finished ticket. Each one still asks for confirmation before it acts."""
    if t["status"] == "awaiting_review" and t["pr_url"]:
        return [{"label": "Merge PR", "tool": "merge_pr", "args": {"ticket": t["id"]}, "style": "success"},
                {"label": "Close PR", "tool": "close_pr", "args": {"ticket": t["id"]}, "style": "secondary"},
                {"label": "Discard branch", "tool": "discard_ticket", "args": {"ticket": t["id"]}, "style": "danger"}]
    out = []
    if (t["status"] in ("completed", "failed", "cancelled", "pr_closed") and not store.is_new_project(t)
            and t["worktree"] and t.get("branch")):
        out.append({"label": "Discard branch", "tool": "discard_ticket", "args": {"ticket": t["id"]}, "style": "danger"})
    if t.get("thread_id") and t["status"] in ("completed", "failed", "cancelled", "pr_closed"):
        out.append({"label": "Archive thread", "tool": "archive_ticket_thread", "args": {"ticket": t["id"]},
                    "style": "secondary"})
    return out


def _report(t: dict, o: claude_code.Outcome, live: dict, payload: dict | None = None) -> str:
    report = store.is_report(t)
    if report:
        done_word = "answered"
    elif store.is_new_project(t):
        done_word = f"finished; the project is at `{t['worktree']}` (no remote yet)"
    else:
        done_word = f"finished without a PR. If it's asking something, answer with `!continue {t['id']} <answer>`"
    word = {"awaiting_review": "done, PR ready for review", "completed": done_word,
            "failed": "failed", "cancelled": "stopped"}[t["status"]]
    icon = "📋" if report and t["status"] == "completed" else store.ICONS[t["status"]]
    head = f"{icon} Ticket #{t['id']} ({t['repository']}, {t['tier']}: {t['model']}) {word}"
    limit = 3500 if report else 1500  # a report is the answer itself; the message is split for Discord
    body = o.text if len(o.text) <= limit else o.text[:limit] + "… (`!ticket {}` has the rest)".format(t["id"])
    lines = [head, body]
    if t["pr_url"] and t["pr_url"] not in body:
        lines.append(f"PR: {t['pr_url']}")
    if o.error_hint:
        lines.append(o.error_hint)
    payload = payload or {}
    facts = []
    if report and payload.get("files_changed"):
        facts.append(f"⚠ {payload['diff_stats']}")
    elif payload.get("diff_stats") and not store.is_new_project(t) and not report:
        facts.append(f"{len(payload.get('files_changed') or [])} file(s): {payload['diff_stats']}")
    tests = payload.get("test_results")
    if tests and tests.get("ran"):
        mark = "✅ passed" if tests.get("passed") else f"❌ FAILED ({tests.get('note') or 'exit ' + str(tests.get('exit_code'))})"
        facts.append(f"`{tests['command']}` re-run here: {mark}")
    elif tests:
        facts.append(f"`{tests['command']}`: {tests.get('note')}")
    if facts:
        lines.append("-# " + " · ".join(facts))
    mins = 0
    if live.get("started_at"):
        mins = int((datetime.fromisoformat(store.ts()) - datetime.fromisoformat(live["started_at"])).total_seconds() // 60)
    meta = f"-# {o.turns} turns · {o.tools} tools · ${o.cost_usd:.2f} · {mins}m"
    if o.denials:
        meta += f" · {o.denials} tool call(s) denied by permission mode {config.AGENT_PERMISSION_MODE}"
    lines.append(meta)
    if report:
        lines.append("-# Reply here with a follow-up question, or ask for a change (\"now fix it\") and the agent "
                     "will make it and open a PR.")
    else:
        tail = ("`!close {id}` when you're done with it (the folder stays)" if store.is_new_project(t)
                else "`!close {id}` when merged")
        lines.append(f"-# `!ticket {t['id']}` full result · `!continue {t['id']} <message>` follow up · "
                     + tail.format(id=t["id"]))
    return "\n".join(x for x in lines if x)


# ---------- actions ----------
def continue_task(task_id: int, message: str) -> str:
    t = store.get_task(task_id)
    if not t:
        return f"Error: no ticket #{task_id}."
    if t["status"] in store.TASK_ACTIVE:
        return f"Error: ticket #{task_id} is still {t['status']}; wait for it to finish (or `!cancel {task_id}`)."
    if t["status"] in ("closed", "merged"):
        return f"Error: ticket #{task_id} is {t['status']}; open a new ticket instead."
    if len(message.strip()) < 5:
        return "Error: say what the agent should do next."
    switch = store.is_report(t) and wants_change(message) and not store.is_new_project(t)
    if switch:  # "now fix it" after a report: same session and findings, now allowed to change code
        store.update_task(task_id, mode="change", pr_type=store.pr_type_for(message))
        message += ("\n\n(This is now a change request: you may edit files. When done, commit, push and open a pull "
                    "request as your instructions say.)")
    store.add_run(task_id, message)
    store.update_task(task_id, status="queued")
    how = "resuming its earlier session" if t["session_id"] else "starting fresh in its worktree"
    extra = " It will now make the change and open a PR." if switch else ""
    return f"Queued follow-up for ticket #{task_id} ({t['repository']}), {how}.{extra}"


# ---------- report or change ----------
# What decides between a read-only answer and a code change is what the user asked for, not what the
# router model guessed: clear wording on one side only wins; wording on both sides (or neither) leaves the
# model's choice.
_CHANGE = re.compile(
    r"\b(fix|fixes|fixing|add|adding|implement|build|create|make (?:it|a|the|them)|write (?:a |the )?(?:test|code|"
    r"function|script|feature|migration)|refactor|update|change|modify|remove|delete|rename|polish|clean ?up|"
    r"migrate|upgrade|bump|port|rewrite|patch|replace|open (?:a )?(?:pr|pull request)|commit|edit|tweak|improve|"
    r"optimi[sz]e|convert|move|split|merge (?:the|these)|set up|setup|configure|enable|disable|deploy)\b", re.I)
_QUESTION = re.compile(
    r"\b(report(?:s|ing)? (?:back|on|to me)|report\b(?! (?:generator|page|feature|endpoint|view|template))|tell me|"
    r"let me know|find out|figure out|check (?:whether|if|what|which|how|for)|look into|investigate|explain|"
    r"summari[sz]e|summary|overview|audit|assess|evaluate|compare|analy[sz]e|research|recommend|what (?:is|are|does|"
    r"do|would|should)|why (?:is|are|does|do|did)|how (?:does|do|is|are|many|much|would)|is there|are there|does it|"
    r"do we|which (?:files?|ones?|projects?|repos?)|list (?:the|all|every)|any (?:idea|thoughts))\b", re.I)


def wants_change(text: str) -> bool:
    return bool(_CHANGE.search(text or "")) and not _QUESTION.search(text or "")


def choose_mode(said: str, objective: str, model_choice: str | None) -> str:
    """'report' or 'change' for a new ticket."""
    for text in (said, objective):
        change, question = bool(_CHANGE.search(text or "")), bool(_QUESTION.search(text or ""))
        if change != question:
            return "change" if change else "report"
    return "report" if model_choice == "report" else "change"


async def cancel(task_id: int) -> str:
    t = store.get_task(task_id)
    if not t:
        return f"Error: no ticket #{task_id}."
    if t["status"] not in store.TASK_ACTIVE:
        return f"Error: ticket #{task_id} is {t['status']}, nothing to cancel."
    if task_id in ACTIVE:
        ACTIVE[task_id].cancel()  # _execute records it as stopped and notifies
        return f"Stopping ticket #{task_id}…"
    for r in store.task_runs(task_id):
        if r["status"] == "queued":
            store.update_run(r["id"], status="cancelled", finished_at=store.ts())
    store.update_task(task_id, status="cancelled")
    return f"Cancelled ticket #{task_id} before it started."


async def close(task_id: int) -> str:
    """Remove the worktree (the branch and PR stay on GitHub) and mark the task closed."""
    t = store.get_task(task_id)
    if not t:
        return f"Error: no ticket #{task_id}."
    if t["status"] in store.TASK_ACTIVE:
        return f"Error: ticket #{task_id} is still {t['status']}."
    if store.is_new_project(t):
        store.update_task(task_id, status="closed")
        return f"Closed ticket #{task_id}; the project folder {t['worktree']} is kept."
    if t["worktree"] and os.path.isdir(t["worktree"]):
        try:
            await _git(config.AGENT_REPOS[t["repository"]], "worktree", "remove", "--force", t["worktree"])
        except (RuntimeError, KeyError) as e:
            return f"Error: couldn't remove the worktree: {e}"
    store.update_task(task_id, status="closed")
    return f"Closed ticket #{task_id}; worktree removed."


async def merge(task_id: int) -> str:
    """Merge a ticket's PR on GitHub (only ever called after the owner confirmed)."""
    t = store.get_task(task_id)
    if not t:
        return f"Error: no ticket #{task_id}."
    if not t["pr_url"]:
        return f"Error: ticket #{task_id} has no pull request to merge."
    if t["status"] == "merged":
        return f"Ticket #{task_id}'s PR is already merged: {t['pr_url']}"
    if t["status"] in store.TASK_ACTIVE:
        return f"Error: ticket #{task_id} is still {t['status']}; wait for it to finish."
    ok, out = await _gh_run(os.path.expanduser("~"), "pr", "merge", t["pr_url"], f"--{config.AGENT_MERGE_METHOD}", timeout=90)
    if not ok and "already merged" not in out.lower():
        return f"Error: GitHub refused the merge of {t['pr_url']}: {out[-400:] or 'no details'}"
    await sync_prs(notify=False)
    t = store.get_task(task_id)
    if t["status"] != "merged":  # GitHub may take a moment to report it
        store.update_task(task_id, status="merged")
    return f"Merged {t['pr_url']} (ticket #{task_id}, {t['repository']})."


async def close_pr(task_id: int) -> str:
    """Close a ticket's PR without merging (the branch and worktree stay, so it can be reopened or continued)."""
    t = store.get_task(task_id)
    if not t:
        return f"Error: no ticket #{task_id}."
    if not t["pr_url"]:
        return f"Error: ticket #{task_id} has no pull request."
    if t["status"] == "merged":
        return f"Error: ticket #{task_id}'s PR is already merged."
    ok, out = await _gh_run(os.path.expanduser("~"), "pr", "close", t["pr_url"], timeout=60)
    if not ok and "already closed" not in out.lower():
        return f"Error: couldn't close {t['pr_url']}: {out[-400:] or 'no details'}"
    if t["status"] not in store.TASK_ACTIVE:
        store.update_task(task_id, status="pr_closed")
    return f"Closed {t['pr_url']} without merging (ticket #{task_id}). `!continue {task_id} <message>` picks it up again."


async def discard(task_id: int) -> str:
    """Throw a ticket's work away: close its PR, delete its branch and remove its worktree."""
    t = store.get_task(task_id)
    if not t:
        return f"Error: no ticket #{task_id}."
    if t["status"] in store.TASK_ACTIVE:
        return f"Error: ticket #{task_id} is still {t['status']}; `!cancel {task_id}` first."
    if t["status"] == "merged":
        return f"Error: ticket #{task_id} is merged; there's nothing to discard."
    if store.is_new_project(t):
        store.update_task(task_id, status="closed")
        return f"Closed ticket #{task_id}. Its folder {t['worktree']} was left alone; delete it yourself if you want it gone."
    notes = []
    if t["pr_url"] and (await pr_state(t["pr_url"]) or "").upper() == "OPEN":
        ok, out = await _gh_run(os.path.expanduser("~"), "pr", "close", t["pr_url"], "--delete-branch", timeout=60)
        notes.append("PR closed" if ok else f"PR NOT closed ({out[-150:]})")
    repo = config.AGENT_REPOS.get(t["repository"])
    if repo and t["worktree"] and os.path.isdir(t["worktree"]):
        notes.append("worktree removed" if await _git_ok(repo, "worktree", "remove", "--force", t["worktree"])
                     else "worktree NOT removed")
    if repo and t["branch"] and t["branch"].startswith("agent/"):
        if await _git_ok(repo, "branch", "-D", t["branch"]):
            notes.append(f"branch {t['branch']} deleted")
    store.update_task(task_id, status="closed")
    return f"Discarded ticket #{task_id} ({t['repository']}): {', '.join(notes) or 'nothing was left to remove'}."


async def _gh_run(cwd: str, *args: str, timeout: float = 30) -> tuple[bool, str]:
    """Run gh and return (succeeded, combined output), for actions whose failure reason matters."""
    try:
        proc = await asyncio.create_subprocess_exec("gh", *args, cwd=cwd, env=claude_code.environment(),
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (OSError, asyncio.TimeoutError) as e:
        return False, f"{e.__class__.__name__}: {e}"
    return proc.returncode == 0, out.decode(errors="replace").strip()


# ---------- second-opinion reviews ----------
_VERDICT = re.compile(r"verdict\W*\s*(approve|approved|changes requested|request changes)", re.I)


def reviewers_for(task: dict) -> list[tuple[str, str]]:
    """The configured reviewers, minus the model that wrote the PR (it would only agree with itself)."""
    return [r for r in config.AGENT_REVIEWERS if r != (task["backend"], task["model"])]


def start_reviews(task: dict) -> None:
    """Have every reviewer look at the ticket's PR in the background. A review asked for while an earlier one is
    still going waits for it, so reviews of one PR never overlap."""
    reviewers = reviewers_for(task)
    if not reviewers or not task.get("pr_url") or store.is_new_project(task):
        return
    REVIEWS[task["id"]] = asyncio.create_task(_review_all(task["id"], reviewers, REVIEWS.get(task["id"])))


async def _review_all(task_id: int, reviewers: list[tuple[str, str]], previous: asyncio.Task | None) -> None:
    try:
        if previous and not previous.done():
            await asyncio.gather(previous, return_exceptions=True)
        for backend, model in reviewers:
            try:
                await review(task_id, backend, model)
            except Exception as e:  # noqa: BLE001 - one failed review must not stop the others or the bot
                print(f"[delegate] review of ticket #{task_id} by {backend}:{model} failed: {e!r}")
    finally:
        if REVIEWS.get(task_id) is asyncio.current_task():
            REVIEWS.pop(task_id, None)


def verdict_of(text: str) -> str | None:
    """'approve' / 'changes' from the review's verdict line, None when it gave none."""
    m = _VERDICT.search("\n".join((text or "").splitlines()[:3]))
    if not m:
        return None
    return "approve" if m[1].lower().startswith("approve") else "changes"


async def review(task_id: int, backend: str, model: str) -> dict | None:
    """One reviewer's read-only pass over the ticket's PR, at the PR's current head commit, in a throwaway checkout.
    The review is recorded as a run (its cost counts toward the monthly budget), posted on the PR and in the thread.
    Returns the run, or None when there was nothing to review."""
    t = store.get_task(task_id)
    if not t or t["status"] != "awaiting_review" or not t.get("pr_url") or not t.get("worktree") \
            or not os.path.isdir(t["worktree"]) or t["repository"] not in config.AGENT_REPOS:
        return None
    who = f"{backend}:{model}"
    head = (await _git(t["worktree"], "rev-parse", "HEAD")).strip()
    for r in store.task_runs(task_id):  # this reviewer already saw this exact commit
        if store.reviewer_of(r) == who and r["status"] == "completed" \
                and json.loads(r.get("payload") or "{}").get("head") == head:
            return None
    spent = store.month_spend()
    if spent + config.AGENT_REVIEW_BUDGET_USD > config.AGENT_MONTHLY_BUDGET_USD:
        await _notify(t, f"-# Review of ticket #{task_id} by {who} skipped: the monthly agent budget is used up "
                         f"(${spent:.2f} of ${config.AGENT_MONTHLY_BUDGET_USD:.2f}).", mention=False)
        return None
    run = store.add_run(task_id, f"{store.REVIEW_MARK}{who}] {t['pr_url']}")
    store.update_run(run["id"], status="running", started_at=store.ts())  # never "queued": tick() must not pick it up
    repo = config.AGENT_REPOS[t["repository"]]
    base = await _default_branch(repo)
    checkout = os.path.join(config.AGENT_WORKTREES, f"review-{task_id}-{run['id']}")
    db.audit("ticket:review", {"ticket": task_id, "run": run["id"], "reviewer": who, "head": head})
    try:
        await _git(repo, "worktree", "add", "--detach", checkout, head)
        system = REVIEW_PROMPT.format(owner=config.owner(), author=f"{t['backend']}:{t['model']}", repo=t["repository"],
                                      pr=t["pr_url"], head=head[:12], base=base,
                                      objective=" ".join(t["objective"].split()))
        o = await BACKENDS[backend].run(
            "Review the pull request as your instructions say, then reply with the review.", checkout, model=model,
            budget_usd=config.AGENT_REVIEW_BUDGET_USD, system_prompt=system, key=-run["id"],
            timeout_s=config.AGENT_TIMEOUT_MINUTES * 60, log_dir=artifacts_dir(t, run), read_only=True)
    except Exception as e:  # noqa: BLE001 - a broken review is reported, never raised into the bot
        o = claude_code.Outcome(text=f"{e.__class__.__name__}: {e}", error_kind="error")
    finally:
        await _git_ok(repo, "worktree", "remove", "--force", checkout)
    verdict = verdict_of(o.text) if o.ok else None
    payload = {"reviewer": who, "head": head, "verdict": verdict, "posted": False}
    if o.ok and config.AGENT_REVIEW_COMMENT:
        footer = (f"\n\n<sub>Second opinion by {who} for little-buddy ticket #{task_id}, at {head[:12]}. "
                  f"On Discord, say \"address the review\" in the ticket's thread to have the worker act on it.</sub>")
        posted, note = await post_review_comment(t, f"### 🔍 Review by {who}\n\n{o.text.strip()}{footer}")
        payload["posted"] = posted
        if not posted:
            payload["post_error"] = note[:300]
    store.update_run(run["id"], status="completed" if o.ok else "failed", finished_at=store.ts(),
                     session_id=o.session_id, cost_usd=o.cost_usd, turns=o.turns, tools=o.tools,
                     exit_code=o.exit_code, result=o.text, error=o.error_kind,
                     artifacts=artifacts_dir(t, run), payload=json.dumps(payload))
    t = store.get_task(task_id)
    store.update_task(task_id, cost_usd=(t["cost_usd"] or 0) + o.cost_usd)
    if payload["posted"]:  # our own comment isn't news: don't let the next PR sync announce it again
        details = await pr_details(t["pr_url"])
        if details:
            store.update_task(task_id, pr_snapshot=json.dumps(details))
    print(f"[delegate] ticket #{task_id} review by {who}: {o.error_kind or verdict or 'no verdict'}, ${o.cost_usd:.2f}")
    await _notify(t, _review_message(t, who, o, payload), mention=False,
                  actions=([{"label": "Address review", "tool": "address_review", "args": {"ticket": task_id},
                             "style": "primary"}] if o.ok and verdict != "approve" else []) + next_actions(t))
    return store.get_run(run["id"])


def _review_message(t: dict, who: str, o: claude_code.Outcome, payload: dict) -> str:
    head = f"Ticket #{t['id']} ({t['repository']}): review by {who}"
    if not o.ok:
        hint = f"\n{o.error_hint}" if o.error_hint else ""
        return f"⚠️ {head} failed: {o.text[:300].strip()}{hint}"
    word = {"approve": "approves ✅", "changes": "requests changes ✏️"}.get(payload.get("verdict"), "is in")
    body = o.text.strip()
    body = body if len(body) <= 1500 else body[:1500] + f"… (full review on the PR and in `!ticket {t['id']}`)"
    lines = [f"🔍 {head} {word}", body]
    if payload.get("posted"):
        lines.append(f"-# Posted on {t['pr_url']}")
    elif payload.get("post_error"):
        lines.append(f"-# Couldn't post it on the PR: {payload['post_error'][:150]}")
    lines.append(f"-# ${o.cost_usd:.2f} · say \"address the review\" here (or `!continue {t['id']} …`) to have "
                 f"{t['model']} act on it")
    return "\n".join(lines)


async def post_review_comment(task: dict, body: str) -> tuple[bool, str]:
    """Post a review as a comment on the ticket's PR (as the gh user; a self-authored PR can't get a formal review)."""
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(body[:60000])
    try:
        return await _gh_run(task["worktree"], "pr", "comment", task["pr_url"], "--body-file", f.name)
    finally:
        os.unlink(f.name)


def address_review(task_id: int) -> str:
    """Send the latest reviews to the ticket's worker as a follow-up on its branch."""
    reviews = store.latest_reviews(task_id)
    if not reviews:
        return f"Error: ticket #{task_id} has no review since its last run."
    text = "\n\n".join(f"### Review by {store.reviewer_of(r)}\n{r['result'].strip()}" for r in reviews)
    return continue_task(task_id, REVIEW_FOLLOWUP.format(reviews=text))


# ---------- PR status ----------
PR_STATES = {"OPEN": "awaiting_review", "MERGED": "merged", "CLOSED": "pr_closed"}
_last_pr_sync = 0.0


async def pr_state(url: str) -> str | None:
    """OPEN, MERGED or CLOSED from GitHub; None when gh can't tell (offline, no access)."""
    out = await _gh(os.path.expanduser("~"), "pr", "view", url, "--json", "state", "--jq", ".state")
    return out.strip().upper() if out else None


_FAILED = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR", "STARTUP_FAILURE"}


async def pr_details(url: str) -> dict | None:
    """Review and CI state of a PR, boiled down to what's worth a notification. None when gh can't tell."""
    out = await _gh(os.path.expanduser("~"), "pr", "view", url, "--json",
                    "reviewDecision,statusCheckRollup,reviews,comments")
    try:
        data = json.loads(out) if out else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return None
    rollup = data.get("statusCheckRollup") or []
    states = [(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in rollup]
    checks = "none" if not states else "failing" if any(x in _FAILED for x in states) else \
        "pending" if any(x in ("", "PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "WAITING") for x in states) else "passing"
    failed = [c.get("name") or c.get("context") or "check" for c, x in zip(rollup, states) if x in _FAILED]

    def last(items: list) -> dict | None:
        items = [i for i in items if (i.get("body") or "").strip() or i.get("state")]
        if not items:
            return None
        i = items[-1]
        return {"author": (i.get("author") or {}).get("login") or "someone", "state": i.get("state") or "",
                "body": " ".join((i.get("body") or "").split())[:300]}
    reviews, comments = data.get("reviews") or [], data.get("comments") or []
    return {"review": data.get("reviewDecision") or "", "checks": checks, "failed": failed[:5],
            "reviews": len(reviews), "comments": len(comments), "last_review": last(reviews), "last_comment": last(comments)}


def pr_events(t: dict, old: dict | None, new: dict) -> list[str]:
    """What changed on a ticket's PR since it was last looked at (nothing on the first look)."""
    if not old:
        return []
    head, out = f"Ticket #{t['id']} ({t['repository']})", []
    if new["checks"] != old.get("checks") and new["checks"] in ("failing", "passing"):
        out.append(f"{'❌' if new['checks'] == 'failing' else '✅'} {head}: CI is {new['checks']}"
                   + (f" ({', '.join(new['failed'])})" if new.get("failed") else "") + f" — {t['pr_url']}")
    if new["reviews"] > old.get("reviews", 0) and new.get("last_review"):
        r = new["last_review"]
        word = {"APPROVED": "approved ✅", "CHANGES_REQUESTED": "requested changes ✏️", "COMMENTED": "commented"}.get(
            r["state"], r["state"].lower() or "reviewed")
        out.append(f"👀 {head}: {r['author']} {word}" + (f": “{r['body']}”" if r["body"] else "") + f" — {t['pr_url']}")
    elif new["review"] != old.get("review") and new["review"]:
        out.append(f"👀 {head}: review is now {new['review'].replace('_', ' ').lower()} — {t['pr_url']}")
    if new["comments"] > old.get("comments", 0) and new.get("last_comment"):
        c = new["last_comment"]
        out.append(f"💬 {head}: {c['author']} commented: “{c['body']}” — {t['pr_url']}")
    if out and (new["checks"] == "failing" or new["review"] == "CHANGES_REQUESTED" or new["comments"] > old.get("comments", 0)):
        out.append(f"-# Reply in the ticket's thread (or `!continue {t['id']} <what to do>`) to have the agent address it.")
    return out


async def sync_prs(notify: bool = True) -> list[str]:
    """Bring tickets waiting on a PR in line with GitHub: merged / closed / reopened, new reviews and comments,
    CI turning red or green. Returns one line per change."""
    tasks = [t for t in store.list_tasks(store.TASK_PR, limit=100) if t["pr_url"]]
    states = await asyncio.gather(*(pr_state(t["pr_url"]) for t in tasks))
    changes, per_ticket = [], []
    for t, state in zip(tasks, states):
        lines = []
        if store.get_task(t["id"])["status"] != t["status"]:
            continue  # a follow-up started meanwhile
        new = PR_STATES.get(state or "")
        if new and new != t["status"]:
            line = f"{store.ICONS[new]} Ticket #{t['id']} ({t['repository']}): PR {state.lower()} — {t['pr_url']}"
            if new == "merged":
                line += await _remove_merged_worktree(t)
            store.update_task(t["id"], status=new)
            db.audit(f"ticket:{new}", {"ticket": t["id"], "pr": t["pr_url"]})
            lines.append(line)
        if (state or "").upper() == "OPEN":
            details = await pr_details(t["pr_url"])
            if details:
                try:
                    old = json.loads(t.get("pr_snapshot") or "null")
                except ValueError:
                    old = None
                lines += pr_events(t, old, details)
                if details != old:
                    store.update_task(t["id"], pr_snapshot=json.dumps(details))
        if lines:
            changes += lines
            per_ticket.append((store.get_task(t["id"]), lines))
    if changes and notify:
        loose = [line for t, lines in per_ticket if not t.get("thread_id") for line in lines]
        for t, lines in per_ticket:
            if t.get("thread_id"):
                await _notify(t, "\n".join(lines), actions=next_actions(t))
        if loose:
            await app.notify("\n".join(loose), "main")
    return changes


async def maybe_sync_prs() -> None:
    """Every AGENT_PR_SYNC_MINUTES (and right after a start), check PRs in the background."""
    global _last_pr_sync
    if config.AGENT_PR_SYNC_MINUTES <= 0 or time.monotonic() - _last_pr_sync < config.AGENT_PR_SYNC_MINUTES * 60:
        return
    _last_pr_sync = time.monotonic()
    changes = await sync_prs()
    if changes:
        print(f"[delegate] PR sync: {len(changes)} ticket(s) updated")


async def _remove_merged_worktree(t: dict) -> str:
    """The work is in the base branch now, so the worktree can go, unless it holds uncommitted changes."""
    if store.is_new_project(t) or not t["worktree"] or not os.path.isdir(t["worktree"]):
        return ""
    try:
        await _git(config.AGENT_REPOS[t["repository"]], "worktree", "remove", t["worktree"])  # no --force: keeps dirty ones
        return " · worktree removed"
    except (RuntimeError, KeyError):
        return " · worktree kept (it has uncommitted changes)"


def recover() -> None:
    """After a restart: runs that were mid-flight are gone. Record that; queued ones start on the next tick."""
    for r in store.running_runs():
        store.update_run(r["id"], status="failed", finished_at=store.ts(), error="interrupted by restart")
        t = store.get_task(r["task_id"])
        if t and t["status"] == "running":
            store.update_task(t["id"], status="failed",
                              summary="The assistant restarted while this run was in progress. "
                                      f"Use `!continue {t['id']} <message>` to resume it.")


async def _gh(cwd: str, *args: str, timeout: float = 30) -> str | None:
    """Run gh in the worktree; None on failure (gh missing, offline, no PR)."""
    try:
        proc = await asyncio.create_subprocess_exec("gh", *args, cwd=cwd, env=claude_code.environment(),
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (OSError, asyncio.TimeoutError):
        return None
    return out.decode(errors="replace") if proc.returncode == 0 else None


def merged_pr_body(task: dict, body: str | None) -> str | None:
    """The body with the ticket header in front, or None when it's already there."""
    body = body or ""
    if f"little-buddy ticket #{task['id']}" in body:
        return None
    return store.pr_header(task) + ("\n\n---\n\n" + body.strip() if body.strip() else "")


async def _ensure_pr_body(task: dict, pr: str) -> None:
    """Every ticket PR starts with the same header, even when the agent wrote its own body, and has a title in
    the `<type>(<scope>): <summary>` form (a polish request always gets `polish`)."""
    if not task.get("worktree") or not os.path.isdir(task["worktree"]):
        return
    raw = await _gh(task["worktree"], "pr", "view", pr, "--json", "title,body")
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    if not data:
        return
    edits = []
    new = merged_pr_body(task, data.get("body"))
    if new is not None:
        edits += ["--body", new]
    title = store.conventional_title(data.get("title") or "", task.get("pr_type") or "feat",
                                     polish=task.get("pr_type") == "polish")
    if title != data.get("title"):
        edits += ["--title", title]
        db.audit("ticket:pr-title", {"ticket": task["id"], "pr": pr}, f"{data.get('title')} -> {title}")
    if edits:
        await _gh(task["worktree"], "pr", "edit", pr, *edits)


async def _pr_for_branch(task: dict) -> str | None:
    """The PR GitHub has for the task's branch, if any (workers sometimes forget to quote the URL)."""
    if store.is_new_project(task) or not task.get("branch") or not task.get("worktree") or not os.path.isdir(task["worktree"]):
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "pr", "list", "--head", task["branch"], "--state", "all", "--json", "url", "--jq", ".[0].url",
            cwd=task["worktree"], env=claude_code.environment(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
    except (OSError, asyncio.TimeoutError):
        return None
    url = out.decode(errors="replace").strip()
    return url if url.startswith("http") else None


async def _new_project(task: dict) -> tuple[str, str, str]:
    """A fresh local repository under AGENT_NEW_PROJECTS for a ticket with no repository."""
    if not config.AGENT_NEW_PROJECTS:
        raise RuntimeError("AGENT_NEW_PROJECTS isn't set, so tickets without a repository can't start")
    name = task["repository"][len(store.NEW):]
    path = os.path.join(config.AGENT_NEW_PROJECTS, name)
    if os.path.isdir(path) and not os.path.isdir(os.path.join(path, ".git")) and os.listdir(path):
        raise RuntimeError(f"{path} exists and isn't a git repository")
    os.makedirs(path, exist_ok=True)
    if not os.path.isdir(os.path.join(path, ".git")):
        await _git(path, "init", "-q", "-b", "main")
    return path, "main", "main"


# ---------- git ----------
async def _git(cwd: str, *args: str) -> str:
    proc = await asyncio.create_subprocess_exec("git", *args, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE, env=claude_code.environment())
    out, err = await proc.communicate()
    if proc.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {err.decode(errors='replace').strip()[-500:]}")
    return out.decode(errors="replace").strip()


async def _git_ok(cwd: str, *args: str) -> bool:
    try:
        await _git(cwd, *args)
        return True
    except RuntimeError:
        return False


async def _default_branch(repo: str) -> str:
    try:
        return (await _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")).split("/", 1)[1]
    except (RuntimeError, IndexError):
        pass
    for name in ("main", "master"):
        if await _git_ok(repo, "rev-parse", "--verify", "--quiet", f"origin/{name}") or \
           await _git_ok(repo, "rev-parse", "--verify", "--quiet", name):
            return name
    return await _git(repo, "rev-parse", "--abbrev-ref", "HEAD")


async def _worktree(task: dict) -> tuple[str, str, str]:
    repo = config.AGENT_REPOS.get(task["repository"])
    if not repo or not os.path.isdir(os.path.join(repo, ".git")):
        raise RuntimeError(f"repository '{task['repository']}' is not a git checkout at {repo}")
    base = await _default_branch(repo)
    path = os.path.join(config.AGENT_WORKTREES, task["repository"], f"task-{task['id']}")
    await _git_ok(repo, "fetch", "--quiet", "origin")  # best effort: offline or no remote still works
    start = f"origin/{base}" if await _git_ok(repo, "rev-parse", "--verify", "--quiet", f"origin/{base}") else base
    await _git_ok(repo, "worktree", "prune")
    if store.is_report(task):  # a detached checkout: no branch to push, delete or forget about later
        if not os.path.isdir(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            await _git(repo, "worktree", "add", "--detach", path, start)
        return path, "", base
    branch = store.branch_name(task)
    if not os.path.isdir(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        await _git(repo, "worktree", "add", "-B", branch, path, start)
    elif not task.get("branch"):  # a report ticket turned into a change: give its checkout a branch
        await _git(path, "checkout", "-B", branch)
    return path, branch, base

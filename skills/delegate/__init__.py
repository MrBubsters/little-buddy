"""Delegate skill: coding tickets handed to agents (Claude Code or OpenCode) running headless on this machine.

"Fix the pathfinding in the Minecraft bot and open a PR" -> the model writes a brief and calls
open_ticket -> a run is queued -> on the next tick a Claude Code session starts in its own git
worktree -> when it finishes, the owner gets the summary and PR link on Discord.

Off unless AGENT_REPOS names at least one repository (see docs/delegation.md). The same tasks are
reachable over the HTTP API (core/api.py) for buddyctl.py on another machine.
"""
import asyncio
import hashlib
import hmac
import os
import re
from typing import Annotated, Literal

from aiohttp import web

import config
from core import api, db
from core.skills import command
from core.tools import ToolContext, tool
from skills.delegate import runner, store

REPOS = tuple(config.AGENT_REPOS) or ("none",)
Repository = Literal[REPOS]  # type: ignore[valid-type]
TIERS = tuple(config.AGENT_TIERS)
Worker = Literal[TIERS]  # type: ignore[valid-type]
_TIER_LIST = ", ".join(f"{t}={m}" for t, (b, m) in config.AGENT_TIERS.items())

GUIDE = f"""Coding tickets (work for a coding agent; NOT planner items). Never code yourself or guess the outcome.
- open_ticket with a complete brief: what, where if known, constraints, what done looks like.
- kind: report = {{owner}} wants an answer (check, find out, investigate, what/why/how): the agent only reads and \
replies in Discord. change = code to change (fix, add, update, remove): the agent opens a PR.
- repository: one of {', '.join(REPOS)} only if {{owner}} named or clearly means it; else omit it and give a short \
project_name (a new local project). Never guess.
- worker: cheap = docs, summaries, small changes; standard = normal work; strong = only when asked. A named model \
means its tier ({_TIER_LIST}).
- "ticket 3" is a ticket; "task 30" is a planner item. Never change one because of the other.
- Follow-ups and answers to an agent's question: continue_ticket, not a new ticket.
- Reviewing a PR: review_pr, not open_ticket.
- issue / verify: only the issue number or test command {{owner}} named ("run pytest" -> 'pytest').
- merge_pr, close_pr, discard_ticket always ask {{owner}} first: say it's waiting for their OK, never that it's done.
- archive_ticket_thread hides a ticket's Discord thread (reversible); only when {{owner}} asks.
- Give the ticket number and `!cancel <n>`; don't promise how long it takes."""


def _enabled() -> bool:
    return bool(config.AGENT_REPOS)


# ---------- tools ----------
_GENERIC = {"openai", "claude", "anthropic", "google", "ollama", "local", "model", "gpt", "opencode", "latest"}


def worker_named(said: str) -> str | None:
    """The tier the user asked for by name ("a luna agent", "use opus", "the cheap worker"), if exactly one."""
    low = (said or "").lower()
    hits = set()
    for tier, (backend, model) in config.AGENT_TIERS.items():
        names = {n for n in re.split(r"[^a-z0-9.]+", model.lower()) if len(n) >= 4 and n not in _GENERIC}
        if any(re.search(rf"\b{re.escape(n)}\b", low) for n in names) or \
                re.search(rf"\b{re.escape(tier)}(?:est)?\s+(?:worker|agent|tier|model|one|session)\b", low) or \
                re.search(rf"\b(?:use|with|on|via)\s+(?:the\s+|a\s+)?{re.escape(tier)}\b", low):
            hits.add(tier)
    return next(iter(hits)) if len(hits) == 1 else None


def repo_named(said: str) -> str | None:
    """The configured repository a message names ("little-buddy's PR template", "the deck helper"), if exactly one."""
    flat = re.sub(r"[^a-z0-9]+", " ", (said or "").lower())
    squashed = flat.replace(" ", "")
    hits = [name for name in config.AGENT_REPOS
            if re.search(rf"\b{re.escape(re.sub(r'[^a-z0-9]+', ' ', name.lower()).strip())}\b", flat)
            or (len(name) >= 6 and re.sub(r"[^a-z0-9]", "", name.lower()) in squashed)]
    return hits[0] if len(hits) == 1 else None


def pick_worker(worker: str | None, said: str) -> str:
    """The tier a ticket runs on: what the user named, else the model's pick, and never "strong" unasked."""
    named = worker_named(said)
    if named:
        return named
    worker = worker if worker in config.AGENT_TIERS else config.AGENT_DEFAULT_TIER
    if said and worker == "strong" and worker != config.AGENT_DEFAULT_TIER:
        return config.AGENT_DEFAULT_TIER  # the expensive tier is only for when it was asked for
    return worker


_TICKET_ALIASES = {"repo": "repository", "project": "repository", "task": "objective", "brief": "objective",
                   "description": "objective", "prompt": "objective", "model": "worker", "tier": "worker",
                   "agent": "worker", "name": "project_name", "test": "verify", "tests": "verify",
                   "testcommand": "verify", "verification": "verify", "issuenumber": "issue", "id": "ticket",
                   "number": "ticket", "ticketid": "ticket", "text": "message", "instruction": "message"}


@tool(writes=True, owner_only=True, enabled=_enabled, aliases=_TICKET_ALIASES)
async def open_ticket(objective: Annotated[str, "Complete brief: goal or problem, where to look, constraints, what done looks like."],
                      repository: Repository = None, worker: Worker = None,
                      project_name: Annotated[str, "For a new project only: short kebab-case name."] = "",
                      issue: Annotated[int, "GitHub issue number, if the user named one."] = 0,
                      verify: Annotated[str, "Command that proves it works (e.g. 'pytest'), if the user named one."] = "",
                      kind: Annotated[Literal["change", "report"], "report = answer only, no PR"] = "change",
                      ctx: ToolContext = None) -> str:
    """Hand work to a background coding agent: code changes (a PR, or a new local project), or a read-only
    report that answers a question about the code in Discord."""
    said = str(ctx.extra.get("user_text") or "") if ctx and ctx.mode == "text" else ""
    if wants_review(said or objective):  # a review belongs on the PR, not in a report ticket's answer
        return await review_pr(objective if PR_LINK.search(objective) else said or objective, repository, worker, ctx)
    if len(objective.strip()) < 20:
        return "Error: the objective is too short to act on. Describe the problem or goal fully."
    if not repository and said:
        repository = repo_named(said)  # they named the project, the model just didn't pass it on
    target, err = resolve_target(repository, project_name, objective)
    if err:
        return err
    worker = pick_worker(worker, said)
    backend, model = config.AGENT_TIERS[worker]
    mode = runner.choose_mode(said, objective, kind)
    if mode == "report" and target.startswith(store.NEW):
        if len(config.AGENT_REPOS) == 1 or not config.AGENT_REPOS:
            target = next(iter(config.AGENT_REPOS), target)
        else:  # a question about "all my projects": answer it from one checkout, the others are readable too
            mentioned = [n for n in config.AGENT_REPOS if n.lower() in (said or objective).lower()]
            target = (mentioned or list(config.AGENT_REPOS))[0]
        if target.startswith(store.NEW):
            return "Error: a report needs an existing repository to look at; none is configured."
    if said:  # an issue number or test command the user never mentioned was made up
        if issue and not re.search(rf"(?:#|issue\s*#?\s*){int(issue)}\b", said, re.I):
            issue = 0
        if verify and verify.split()[0].lower() not in said.lower():
            verify = ""
    key = str(ctx.extra.get("message_id") or "") if ctx else ""
    twin = store.find_duplicate(target, objective, key or None)
    if twin:
        return (f"Ticket #{twin['id']} already covers this ({twin['status'].replace('_', ' ')}); no second one was "
                f"opened. `!ticket {twin['id']}` shows it.")
    if mode == "report":
        verify = ""  # nothing is changed, so there is nothing to verify
    t = store.create_task(objective, target, worker, backend, model, origin=ctx.frontend if ctx else "discord",
                          origin_key=key or None, verify_cmd=verify.strip() or None, issue=int(issue or 0) or None,
                          mode=mode, pr_type=store.pr_type_for(f"{said}\n{objective}" if said else objective))
    db.audit("ticket:queued", {"ticket": t["id"], "repository": target, "tier": worker, "model": model,
                               "issue": t["issue"], "verify": t["verify_cmd"]}, objective[:500],
             conversation=ctx.conversation if ctx else "", actor=ctx.speaker if ctx else "")
    t = await runner.ensure_thread(t)
    where = f"a new project '{target[len(store.NEW):]}'" if target.startswith(store.NEW) else target
    extra = (f" Issue #{t['issue']}." if t["issue"] else "") + (f" Verify with `{t['verify_cmd']}`." if t["verify_cmd"] else "")
    thread = f" Updates are in its thread <#{t['thread_id']}>." if t.get("thread_id") else ""
    if mode == "report":
        return (f"Queued ticket #{t['id']}, a read-only question about {where} ({worker}: {model}). The agent will "
                f"answer in Discord without changing any code or opening a PR. `!cancel {t['id']}` stops it.{thread}")
    return (f"Queued ticket #{t['id']} for {where} ({worker}: {model}).{extra} It starts within 30 seconds; "
            f"`!cancel {t['id']}` stops it. The result will be sent when it's done.{thread}")


PR_LINK = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
_PR_NUMBER = re.compile(r"\b(?:pr|pull request)\s*#?\s*(\d+)\b", re.I)
_REVIEW_ASK = re.compile(r"\b(?:review|reviewer|re-?review)\b", re.I)
_NOT_A_REVIEW = re.compile(r"\b(?:address|act on|apply|respond to|resolve|reply to)\b", re.I)
# "create a review agent", "spin up a gpt reviewer": setting up the review, not a change to make
_REVIEW_SETUP = re.compile(r"\b(?:create|start|spin up|spawn|make|set up|setup|launch|run|add|use)\s+"
                           r"(?:(?:a|an|the|another)\s+)?(?:[\w.-]+\s+){0,3}?(?:re-?)?review(?:er|ing)?s?\b", re.I)
_REVIEW_ALIASES = {"url": "pr", "pr_url": "pr", "link": "pr", "pull_request": "pr", "number": "pr", "id": "pr",
                   "repo": "repository", "project": "repository", "model": "worker", "tier": "worker",
                   "agent": "worker", "reviewer": "worker"}


def wants_review(text: str) -> bool:
    """True when a message asks for a pull request to be reviewed (not for a review to be acted on, nor a change)."""
    text = text or ""
    return bool(_REVIEW_ASK.search(text) and (PR_LINK.search(text) or _PR_NUMBER.search(text))
                and not _NOT_A_REVIEW.search(text)
                and not runner.wants_change(_REVIEW_ASK.sub("", _REVIEW_SETUP.sub("", text))))


async def _repository_for(owner: str, name: str) -> str | None:
    """The configured repository a GitHub owner/name is: by name, else by its origin remote."""
    for key in config.AGENT_REPOS:
        if key.lower() == name.lower():
            return key
    for key, path in config.AGENT_REPOS.items():
        if (await runner.github_slug(path) or "").lower() == f"{owner}/{name}".lower():
            return key
    return None


def _reviewer(worker: str | None, said: str) -> tuple[str, str, str]:
    """(tier label, backend, model) for a review: the tier the owner named, else the first configured reviewer,
    else the usual worker choice."""
    named = worker_named(said)
    if named:
        return named, *config.AGENT_TIERS[named]
    if config.AGENT_REVIEWERS:
        backend, model = config.AGENT_REVIEWERS[0]
        tier = next((n for n, v in config.AGENT_TIERS.items() if v == (backend, model)), "reviewer")
        return tier, backend, model
    tier = pick_worker(worker, said)
    return tier, *config.AGENT_TIERS[tier]


@tool(writes=True, owner_only=True, enabled=_enabled, aliases=_REVIEW_ALIASES)
async def review_pr(pr: Annotated[str, "PR link, or number plus repository."],
                    repository: Repository = None, worker: Worker = None, ctx: ToolContext = None) -> str:
    """Review a pull request; the findings go on the PR as comments on the code."""
    said = str(ctx.extra.get("user_text") or "") if ctx and ctx.mode == "text" else ""
    link = PR_LINK.search(str(pr or "")) or PR_LINK.search(said)
    if link:
        repository = await _repository_for(link[1], link[2])
        if not repository:
            return (f"Error: {link[0]} isn't in one of the configured repositories "
                    f"({', '.join(config.AGENT_REPOS)}), so it can't be checked out to review.")
        url = link[0]
    else:
        number = re.search(r"\d+", str(pr or "")) or _PR_NUMBER.search(said)
        repository = repository if repository in config.AGENT_REPOS else repo_named(said)
        if not number or not repository:
            return "Error: give the pull request's link, or its number and the repository."
        slug = await runner.github_slug(config.AGENT_REPOS[repository])
        if not slug:
            return f"Error: {repository} has no GitHub remote, so it has no pull requests to review."
        url = f"https://github.com/{slug}/pull/{number[1] if number.re is _PR_NUMBER else number[0]}"
    tier, backend, model = _reviewer(worker, said)
    t = store.task_for_pr(url)
    if t and t["status"] in store.TASK_ACTIVE:
        return f"Error: ticket #{t['id']} is still working on {url}; ask again when its run finishes."
    if not (t and (store.is_review(t) or (t.get("mode") == "change" and t["status"] == "awaiting_review"))):
        key = str(ctx.extra.get("message_id") or "") if ctx else ""
        t = store.create_task(f"Review {url}", repository, tier, backend, model, origin=ctx.frontend if ctx else "discord",
                              origin_key=key or None, mode="review", queued=False)
    elif store.is_review(t):
        if worker_named(said):  # another model this time
            store.update_task(t["id"], tier=tier, backend=backend, model=model)
        else:  # "review it again": the same reviewer
            tier, backend, model = t["tier"], t["backend"], t["model"]
    running = runner.REVIEWS.get(t["id"])
    if running and not running.done():
        return f"A review of {url} is already running (ticket #{t['id']}); its findings will be posted on the PR."
    if store.is_review(t):
        store.update_task(t["id"], status="awaiting_review", pr_url=url)
    t = await runner.ensure_thread(store.get_task(t["id"]))
    db.audit("ticket:review-asked", {"ticket": t["id"], "pr": url, "reviewer": f"{backend}:{model}"},
             conversation=ctx.conversation if ctx else "", actor=ctx.speaker if ctx else "")
    runner.start_reviews(t, [(backend, model)], asked=True)
    thread = f" A summary will be in its thread <#{t['thread_id']}>." if t.get("thread_id") else ""
    return (f"Started a review of {url} by {tier} ({backend}: {model}), ticket #{t['id']}. It reads the code without "
            f"changing anything, then posts its findings on the PR as comments on the code.{thread}")


def resolve_target(repository: str | None, project_name: str, objective: str) -> tuple[str, str | None]:
    """(repository value for the ticket, error). No repository -> a new project when AGENT_NEW_PROJECTS is set."""
    if repository in config.AGENT_REPOS:
        return repository, None
    if repository:
        return "", f"Error: unknown repository {repository!r}. Options: {', '.join(config.AGENT_REPOS)}, or omit it for a new project."
    if not config.AGENT_NEW_PROJECTS:
        return "", (f"Error: no repository given and new projects are off. Ask {config.owner()} which repository: "
                    f"{', '.join(config.AGENT_REPOS)}.")
    return store.NEW + store.slug(project_name or " ".join(objective.split()[:4])), None


@tool(owner_only=True, enabled=_enabled)
async def ticket_status(ticket: Annotated[int, "Ticket number; 0 = recent tickets."] = 0) -> str:
    """Status of coding tickets (PRs are checked on GitHub first, so merged or closed ones are current)."""
    changes = await runner.sync_prs(notify=False)
    head = ("Updated from GitHub:\n" + "\n".join(changes) + "\n\n") if changes else ""
    if ticket:
        t = store.get_task(ticket)
        return head + detail(t) if t else f"Error: no ticket #{ticket}."
    tasks = store.list_tasks(limit=6)
    return head + ("\n".join(store.describe(t, runner.LIVE.get(t["id"])) for t in tasks) or "No coding tickets yet.")


@tool(writes=True, owner_only=True, enabled=_enabled, aliases=_TICKET_ALIASES)
def continue_ticket(ticket: int, message: Annotated[str, "Next instruction or answers, complete in itself."]) -> str:
    """Follow up on a finished ticket; its agent resumes with its context."""
    return runner.continue_task(ticket, message)


@tool(writes=True, owner_only=True, enabled=_enabled, aliases=_TICKET_ALIASES)
def address_review(ticket: int) -> str:
    """Have a ticket's worker act on the second-opinion review(s) of its PR, on the same branch."""
    return runner.address_review(int(ticket))


def _pr_line(t: dict) -> str:
    import json
    try:
        snap = json.loads(t.get("pr_snapshot") or "null") or {}
    except ValueError:
        snap = {}
    bits = []
    if snap.get("checks") in ("failing", "pending"):
        bits.append(f"⚠ CI is {snap['checks']}")
    if snap.get("review") == "CHANGES_REQUESTED":
        bits.append("⚠ changes were requested in review")
    return (" " + "; ".join(bits) + ".") if bits else ""


def _asked_about(args: dict, ctx: ToolContext) -> dict | None:
    """The ticket a merge / close / discard names. In a typed or spoken request the user must have named it
    (ticket or PR number); writing in its thread or pressing its button (ctx.extra["ticket_chosen"]) also
    counts. A number the model picked on its own is refused."""
    n = int(args.get("ticket") or 0)
    t = store.get_task(n)
    said = str(ctx.extra.get("user_text") or "") if ctx else ""
    if said and ctx.extra.get("ticket_chosen") != n:
        pr = re.search(r"/pull/(\d+)", (t or {}).get("pr_url") or "")
        numbers = "|".join([str(n)] + ([pr[1]] if pr else []))
        if not re.search(rf"(?:\b(?:ticket|pr|pull request|merge|discard)\s*(?:number\s*)?#?|#)\s*(?:{numbers})\b", said, re.I):
            raise ValueError(f"{config.owner()} didn't name ticket #{n}. Nothing was done. If their message is about a "
                             f"coding ticket, ask which one; if it is about an event or task, this is the wrong tool.")
    return t


# These ask whenever the action behind them would do anything at all. Each returns None only where the call
# itself refuses: a status like "closed" can still have an open PR and a branch to lose.
def _confirm_merge(args: dict, ctx: ToolContext) -> str | None:
    t = _asked_about(args, ctx)
    if not t or not t["pr_url"] or t["status"] == "merged" or t["status"] in store.TASK_ACTIVE:
        return None
    return (f"Merge {t['pr_url']} (ticket #{t['id']}, {t['repository']}) with a {config.AGENT_MERGE_METHOD} "
            f"commit?{_pr_line(t)}")


def _confirm_close(args: dict, ctx: ToolContext) -> str | None:
    t = _asked_about(args, ctx)
    if not t or not t["pr_url"] or t["status"] == "merged":
        return None
    return f"Close {t['pr_url']} (ticket #{t['id']}, {t['repository']}) without merging?"


def _confirm_discard(args: dict, ctx: ToolContext) -> str | None:
    t = _asked_about(args, ctx)
    if not t or t["status"] in store.TASK_ACTIVE or t["status"] == "merged" or store.is_new_project(t):
        return None
    return (f"Discard ticket #{t['id']} ({t['repository']})? This closes its PR if open, deletes branch "
            f"`{t['branch']}` and removes its worktree. The work is gone for good.")


@tool(writes=True, owner_only=True, enabled=_enabled, confirm=_confirm_merge, aliases=_TICKET_ALIASES)
async def merge_pr(ticket: int) -> str:
    """Merge a ticket's pull request on GitHub (asks the owner to confirm first)."""
    return await runner.merge(int(ticket))


@tool(writes=True, owner_only=True, enabled=_enabled, confirm=_confirm_close, aliases=_TICKET_ALIASES)
async def close_pr(ticket: int) -> str:
    """Close a ticket's pull request without merging (asks the owner to confirm first)."""
    return await runner.close_pr(int(ticket))


@tool(writes=True, owner_only=True, enabled=_enabled, confirm=_confirm_discard, aliases=_TICKET_ALIASES)
async def discard_ticket(ticket: int) -> str:
    """Throw a ticket's work away: close its PR, delete its branch and worktree (asks the owner to confirm first)."""
    return await runner.discard(int(ticket))


def _archive_after_reply(t: dict, ctx: ToolContext) -> str:
    """Archive the thread this reply is going to, once the reply is posted (posting would reopen it)."""
    async def archive():
        await runner.archive_thread(store.get_task(t["id"]), "asked", note=False)
    ctx.extra.setdefault("after_reply", []).append(archive)
    busy = (f" Ticket #{t['id']} is still {t['status']}: its next update reopens the thread."
            if t["status"] in store.TASK_ACTIVE else "")
    return (f"🗄️ Archiving this thread (hidden from the channel, not deleted). Reply here any time to reopen it; "
            f"`!ticket {t['id']}` shows the ticket.{busy}")


@tool(writes=True, owner_only=True, enabled=_enabled, aliases=_TICKET_ALIASES)
async def archive_ticket_thread(ticket: int, ctx: ToolContext = None) -> str:
    """Archive (hide, not delete) a ticket's Discord thread. Any reply in it reopens it; the ticket is unchanged."""
    t = _asked_about({"ticket": ticket}, ctx)
    if not t:
        return f"Error: no ticket #{ticket}."
    if not t.get("thread_id"):
        return f"Ticket #{t['id']} has no thread."
    if t.get("thread_archived"):
        return f"Ticket #{t['id']}'s thread is already archived."
    if ctx and ctx.extra.get("thread_id") == t["thread_id"]:
        return _archive_after_reply(t, ctx)
    return await runner.archive_thread(t, "asked")


def detail(t: dict) -> str:
    lines = [store.describe(t, runner.LIVE.get(t["id"]))]
    live = runner.LIVE.get(t["id"])
    if live and live.get("last"):
        lines.append(f"  now: {live['last']}")
    for r in store.task_runs(t["id"]):
        when = (r["finished_at"] or r["started_at"] or r["created_at"])[5:16].replace("T", " ")
        extra = f" ${r['cost_usd']:.2f} · {r['turns']} turns" if r["cost_usd"] is not None else ""
        extra += f" · {r['error']}" if r["error"] else ""
        lines.append(f"  run #{r['id']} {r['status']} {when}{extra} — {r['prompt'][:60]}")
        if r.get("artifacts"):
            lines.append(f"    output, diff and test log: {r['artifacts']}")
    if t["summary"]:
        s = t["summary"]
        lines.append(s if len(s) <= 1500 else s[:1500] + "…")
    return "\n".join(lines)


# ---------- live context ----------
def context(ctx: ToolContext, query: str) -> str | None:
    if not _enabled():
        return None
    active = store.list_tasks(store.TASK_ACTIVE, 5)
    if not active:
        return None
    return "Coding tickets in progress (don't open a duplicate; these are not planner items):\n" + \
        "\n".join("  " + store.describe(t, runner.LIVE.get(t["id"])) for t in active)


# ---------- a ticket's own thread: every message there is about that ticket ----------
_THREAD_INTENTS = (
    (re.compile(r"(?:what'?s?\s+(?:the\s+)?)?(?:status|progress|update|how(?:'s| is) it going|any (?:news|update)|"
                r"where (?:are|is) (?:we|it|this)(?: at)?|is it done(?: yet)?|done yet)\W*", re.I), "status"),
    (re.compile(r"(?:please\s+)?(?:merge|merge it|merge (?:the |this )?pr|ship it|lgtm|looks good(?:,? merge(?: it)?)?|"
                r"approve(?:d)?(?: and merge)?)\W*", re.I), "merge"),
    (re.compile(r"(?:please\s+)?(?:close|reject|decline)(?: (?:the|this))?(?: pr| pull request)\W*", re.I), "close"),
    (re.compile(r"(?:please\s+)?(?:discard|scrap|throw (?:it|this) away|delete (?:the |this )?branch|bin it|"
                r"drop (?:it|this))(?: (?:it|this|the branch|everything))?\W*", re.I), "discard"),
    (re.compile(r"(?:please\s+)?(?:address|fix|handle|apply|act on)(?: (?:the|this|that|those|its))?(?: second[- ]opinion)?"
                r" (?:review|reviews|review comments|review findings|findings)\W*", re.I), "review"),
    (re.compile(r"(?:please\s+)?(?:re-?review|review|check)(?: (?:it|this|the pr|this pr|the pull request))?"
                r"(?: again| once more)?\W*", re.I), "rereview"),
    (re.compile(r"(?:please\s+)?(?:cancel|stop|abort|halt|kill)(?: (?:it|this|the run|the ticket))?\W*", re.I), "cancel"),
    (re.compile(r"(?:(?:ok|okay|great|thanks|thank you|cool|perfect)[\s,.!]+)*(?:please\s+)?"
                r"(?:(?:archive|close|hide|tidy up|clean up|put away)(?: (?:the|this|this ticket'?s?))? thread|"
                r"archive(?: (?:it|this))?|(?:we'?re |i'?m |all )?done here|that'?s all(?: for (?:now|this))?)\W*", re.I),
     "archive"),
)


async def thread_message(thread_id: int, text: str, ctx: ToolContext) -> str | None:
    """Handle a message sent in a ticket's thread (None = not a ticket thread: treat it as normal chat).

    Short commands ("status", "merge", "close pr", "discard", "cancel") act on the ticket; anything else is a
    follow-up for the agent, which resumes on the same branch with its earlier context."""
    if not _enabled():
        return None
    t = store.task_for_thread(thread_id)
    if not t:
        return None
    if not ctx.is_owner:
        return "Only the owner can direct a ticket."
    n, text = t["id"], text.strip()
    ctx.extra["ticket_chosen"] = n  # "merge it" here means this ticket
    if t.get("thread_archived"):
        store.set_thread_archived(n, False)  # writing in it reopened it
    intent = next((name for rx, name in _THREAD_INTENTS if rx.fullmatch(text)), None)
    ctx.extra.setdefault("user_text", text)
    if intent == "status":
        return await ticket_status(n)
    if intent == "cancel":
        return await runner.cancel(n)
    if intent == "archive":
        return _archive_after_reply(t, ctx)
    if intent in ("merge", "close", "discard"):
        from core.tools import REGISTRY
        name = {"merge": "merge_pr", "close": "close_pr", "discard": "discard_ticket"}[intent]
        return await REGISTRY.run(name, {"ticket": n}, ctx)
    if intent == "review" and store.latest_reviews(n) and t["status"] not in store.TASK_ACTIVE:
        out = runner.address_review(n)
        return out if out.startswith("Error") else f"▶️ {out} I'll report back here."
    if intent == "rereview" and t.get("pr_url") and (store.is_review(t) or t["status"] == "awaiting_review"):
        return await review_pr(t["pr_url"], t["repository"], None, ctx)
    if t["status"] in store.TASK_ACTIVE:
        return (f"⏳ Ticket #{n} is still {t['status']}, so I can't pass that on yet. Send it again when the run "
                f"finishes, or say `cancel` to stop it.")
    out = runner.continue_task(n, text)
    db.audit("ticket:follow-up", {"ticket": n}, text[:500], ok=not out.startswith("Error"),
             conversation=ctx.conversation, actor=ctx.speaker)
    return out if out.startswith("Error") else f"▶️ {out} I'll report back here."


_STATUS_ASK = re.compile(
    r"(?:(?:hey|so|ok|okay|and)[\s,]+)*(?:how(?:'s| is| are)|what(?:'s| is)(?:\s+the)?(?:\s+(?:status|state|progress)\s+"
    r"(?:of|on|with))?|(?:status|progress|update|news)(?:\s+(?:of|on|for))?|check(?:\s+on)?|any\s+(?:news|update|progress)"
    r"\s+on|is)\s+(?:the\s+|my\s+)?(?:coding\s+)?ticket\s*#?(\d+)"
    r"(?:\s+(?:doing|going|looking|coming along|done|finished|ready|status|yet|so far|at))*[\s?.!]*", re.I)
_LIST_ASK = re.compile(r"(?:(?:show|list|what(?:'s| are))\s+)?(?:me\s+)?(?:all\s+)?(?:the\s+|my\s+)?(?:open\s+|recent\s+|coding\s+)*"
                       r"tickets(?:\s+status)?[\s?.!]*", re.I)


async def shortcut(text: str, ctx: ToolContext) -> str | None:
    """"how's ticket 16 doing?" and "tickets?" are answered from the ledger, checked against GitHub first."""
    if not _enabled() or not ctx.is_owner:
        return None
    m = _STATUS_ASK.fullmatch(text)
    if m:
        return await ticket_status(int(m[1]))
    if _LIST_ASK.fullmatch(text):
        return await ticket_status(0)
    return None


def _own_repository() -> str | None:
    """The configured repository this assistant runs from, if it is one: questions about it are the likeliest."""
    here = os.path.dirname(os.path.abspath(config.__file__))
    return next((name for name, path in config.AGENT_REPOS.items()
                 if os.path.isdir(path) and os.path.samefile(path, here)), None)


def unsure(text: str, ctx: ToolContext) -> dict | None:
    """The router model gave up on a request to look something up: hand it to the fallback tier (the cheapest
    cloud model) as a read-only report ticket. Its answer is posted back when it's done."""
    tier = config.AGENT_FALLBACK_TIER
    if not (_enabled() and tier and ctx.is_owner) or not runner.asks_question(text):
        return None
    if runner.choose_mode(text, text, "report") != "report":
        return None  # only asks for a change: that needs the owner's say on what to change, not a guess
    earlier = [m for m in db.recent_messages(2, ctx.conversation) if m["role"] == "user"]
    background = (f"\n\nTheir previous message, which may give context: \"{earlier[-1]['content'][:500]}\""
                  if earlier else "")
    objective = (f"{config.owner()} asked: \"{text.strip()[:1500]}\"{background}\n\nThe assistant's local model "
                 f"couldn't answer this. Find the answer from the code, docs and configuration, then reply with a "
                 f"direct, concise answer that names the files and settings involved.")
    args = {"objective": objective, "kind": "report", "worker": tier}
    repository = repo_named(text) or _own_repository()
    if repository:
        args["repository"] = repository
    return {"name": "open_ticket", "arguments": args}


# ---------- commands ----------
@command("!tickets", "coding tickets handed to agents")
async def _tickets_cmd(args: str, ctx) -> str:
    return await ticket_status(0)


@command("!ticket", "details of one coding ticket: `!ticket <n>`")
async def _ticket_cmd(args: str, ctx) -> str:
    return await ticket_status(_num(args)) if _num(args) else "Usage: `!ticket <number>`"


@command("!prs", "check ticket PRs on GitHub now (merged / closed / reopened)")
async def _prs_cmd(args: str, ctx) -> str:
    changes = await runner.sync_prs(notify=False)
    waiting = store.list_tasks(store.TASK_PR, limit=20)
    lines = changes or ["No changes: every ticket PR is as GitHub says."]
    if waiting:
        lines += ["", "Still waiting on a PR:"] + ["  " + store.describe(t) for t in waiting]
    return "\n".join(lines)


@command("!cancel", "stop a coding ticket: `!cancel <n>`")
async def _cancel_cmd(args: str, ctx) -> str:
    return await runner.cancel(_num(args)) if _num(args) else "Usage: `!cancel <number>`"


@command("!continue", "follow up on a coding ticket: `!continue <n> <what to do next>`")
def _continue_cmd(args: str, ctx) -> str:
    n, rest = (args.split(None, 1) + ["", ""])[:2]
    return runner.continue_task(_num(n), rest) if _num(n) and rest.strip() else "Usage: `!continue <number> <message>`"


@command("!close", "remove a finished ticket's worktree: `!close <n>` (`!close <n> force` if it has uncommitted work)")
async def _close_cmd(args: str, ctx) -> str:
    n, _, rest = args.strip().partition(" ")
    return await runner.close(_num(n), force=rest.strip().lower() == "force") if _num(n) else "Usage: `!close <number>`"


async def _gated(name: str, command: str, args: str, ctx) -> str:
    from core.tools import REGISTRY
    if not _num(args):
        return f"Usage: `{command} <ticket number>`"
    ctx.extra["ticket_chosen"] = _num(args)  # the command itself names the ticket
    return await REGISTRY.run(name, {"ticket": _num(args)}, ctx)


@command("!merge", "merge a ticket's PR (asks you to confirm): `!merge <n>`")
async def _merge_cmd(args: str, ctx) -> str:
    return await _gated("merge_pr", "!merge", args, ctx)


@command("!closepr", "close a ticket's PR without merging (asks you to confirm): `!closepr <n>`")
async def _closepr_cmd(args: str, ctx) -> str:
    return await _gated("close_pr", "!closepr", args, ctx)


@command("!discard", "throw a ticket's branch and PR away (asks you to confirm): `!discard <n>`")
async def _discard_cmd(args: str, ctx) -> str:
    return await _gated("discard_ticket", "!discard", args, ctx)


@command("!archive", "archive ticket threads: `!archive <n>`, or `!archive all` for every finished or idle one")
async def _archive_cmd(args: str, ctx) -> str:
    if args.strip().lower() in ("all", "done", "finished", "old"):
        done = await runner.sweep_threads(everything=True, limit=50)
        kept = [t for t in store.open_threads() if not runner.archivable(t, everything=True)]
        tail = (f"\n-# Left open ({len(kept)}): " + ", ".join(f"#{t['id']} {t['status'].replace('_', ' ')}" for t in kept)
                + " (still running, waiting for review, or waiting for your OK)") if kept else ""
        return ("\n".join(done) or "No ticket thread needed archiving.") + tail
    n = _num(args)
    if not n:
        return "Usage: `!archive <ticket number>` or `!archive all`"
    ctx.extra["ticket_chosen"] = n
    return await archive_ticket_thread(n, ctx)


@command("!artifacts", "where a ticket's full output, diff and test log are kept: `!artifacts <n>`")
def _artifacts_cmd(args: str, ctx) -> str:
    if not _num(args):
        return "Usage: `!artifacts <ticket number>`"
    runs = [r for r in store.task_runs(_num(args)) if r.get("artifacts")]
    return "\n".join(f"run #{r['id']} ({r['status']}): `{r['artifacts']}`" for r in runs) or \
        f"No saved output for ticket #{_num(args)}."


def _num(s: str) -> int:
    try:
        return int(s.strip().lstrip("#").split()[0])
    except (ValueError, IndexError):
        return 0


# ---------- HTTP API (core/api.py adds these when API_TOKEN is set) ----------
def _json_task(t: dict, runs: bool = False) -> dict:
    out = dict(t)
    if runs:
        out["runs"] = store.task_runs(t["id"])
    return out


async def _api_create(request: web.Request) -> web.Response:
    data = await request.json()
    objective = (data.get("objective") or "").strip()
    worker = data.get("worker") or config.AGENT_DEFAULT_TIER
    if len(objective) < 20:
        return web.json_response({"error": "objective too short"}, status=400)
    repository, err = resolve_target(data.get("repository") or None, data.get("project_name") or "", objective)
    if err:
        return web.json_response({"error": err[7:]}, status=400)
    if worker not in config.AGENT_TIERS:
        return web.json_response({"error": f"unknown worker; options: {', '.join(config.AGENT_TIERS)}"}, status=400)
    backend, model = config.AGENT_TIERS[worker]
    key = (request.headers.get("Idempotency-Key") or data.get("idempotency_key") or "").strip() or None
    twin = store.find_duplicate(repository, objective, key)
    if twin:  # the same request sent twice: answer with the ticket that already exists
        return web.json_response(_json_task(twin), status=200)
    try:
        issue = int(data.get("issue") or 0) or None
    except (TypeError, ValueError):
        issue = None
    mode = "report" if str(data.get("kind") or data.get("mode") or "").lower() == "report" else "change"
    if mode == "report" and repository.startswith(store.NEW):
        return web.json_response({"error": "a report needs an existing repository"}, status=400)
    t = store.create_task(objective, repository, worker, backend, model, origin="api", origin_key=key,
                          verify_cmd=(data.get("verify") or "").strip() or None, issue=issue, mode=mode)
    db.audit("ticket:queued", {"ticket": t["id"], "repository": repository, "tier": worker, "model": model},
             objective[:500], actor="api")
    return web.json_response(_json_task(t), status=201)


async def _api_list(request: web.Request) -> web.Response:
    return web.json_response([_json_task(t) for t in store.list_tasks(limit=int(request.query.get("limit", 20)))])


async def _api_get(request: web.Request) -> web.Response:
    t = store.get_task(int(request.match_info["id"]))
    if not t:
        return web.json_response({"error": "no such ticket"}, status=404)
    out = _json_task(t, runs=True)
    out["live"] = runner.LIVE.get(t["id"])
    return web.json_response(out)


async def _api_continue(request: web.Request) -> web.Response:
    data = await request.json()
    msg = runner.continue_task(int(request.match_info["id"]), data.get("message") or "")
    return web.json_response({"message": msg}, status=400 if msg.startswith("Error") else 200)


async def _api_cancel(request: web.Request) -> web.Response:
    msg = await runner.cancel(int(request.match_info["id"]))
    return web.json_response({"message": msg}, status=400 if msg.startswith("Error") else 200)


_HOOK_EVENTS = {"pull_request", "pull_request_review", "pull_request_review_comment", "issue_comment",
                "check_suite", "check_run", "status", "workflow_run"}


async def _api_github_webhook(request: web.Request) -> web.Response:
    """GitHub webhook: a PR review, comment, CI result or merge updates its ticket straight away
    (instead of at the next poll). Authenticated by GitHub's HMAC signature, not the API token."""
    secret = config.GITHUB_WEBHOOK_SECRET
    if not secret:
        return web.json_response({"error": "webhooks are off (set GITHUB_WEBHOOK_SECRET)"}, status=404)
    body = await request.read()
    want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, request.headers.get("X-Hub-Signature-256", "")):
        return web.json_response({"error": "bad signature"}, status=401)
    event = request.headers.get("X-GitHub-Event", "")
    if event == "ping":
        return web.json_response({"ok": True, "pong": True})
    if event not in _HOOK_EVENTS:
        return web.json_response({"ok": True, "ignored": event})
    db.audit("webhook:github", {"event": event, "delivery": request.headers.get("X-GitHub-Delivery", "")})
    task = asyncio.create_task(runner.sync_prs())  # answer GitHub now; the check runs in the background
    _background.add(task)
    task.add_done_callback(_background.discard)
    return web.json_response({"ok": True, "event": event}, status=202)


_background: set = set()
ROUTES = [web.post("/tickets", _api_create), web.get("/tickets", _api_list), web.get("/tickets/{id}", _api_get),
          web.post("/tickets/{id}/continue", _api_continue), web.post("/tickets/{id}/cancel", _api_cancel),
          web.post("/webhooks/github", _api_github_webhook)]


# ---------- hooks ----------
def health() -> dict:
    if not _enabled():
        return {"ok": True, "summary": "off (no AGENT_REPOS)"}
    depth = store.queue_depth()
    spent = store.month_spend()
    return {"ok": True, **depth, "month_spend_usd": round(spent, 2),
            "summary": f"{depth['queued']} queued, {depth['running']} running, ${spent:.2f} of "
                       f"${config.AGENT_MONTHLY_BUDGET_USD:.0f} spent this month"}


async def on_start() -> None:
    runner.recover()
    api.add_routes(ROUTES)
    api.PUBLIC.add("/webhooks/github")  # it checks GitHub's signature itself


async def on_tick() -> None:
    if _enabled():
        await runner.tick()
        await runner.maybe_sync_prs()
        await runner.maybe_sweep_threads()

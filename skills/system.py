"""System skill: help, status and housekeeping commands. Built-in, but just a skill like the others."""
import asyncio
import os
import shutil
import socket
import time

from core import agent, confirm, db, health, llm, skills
from core.skills import command
from core.tools import REGISTRY, tool

import config


GUIDE = """This machine: for questions about the server the assistant runs on (its IP address, hostname, uptime, load, \
memory, disk, GPU or VRAM), call server_info and answer from its result."""


@command("!help", "this message", owner_only=False)
def _help_cmd(args: str, ctx) -> str:
    cmds = "\n".join(f"`{c.name}` {c.help}" for c in sorted(skills.COMMANDS.values(), key=lambda c: c.name)
                     if ctx.is_owner or not c.owner_only)
    return (f"**{config.BOT_NAME}**: just talk to me normally. Ask questions, think out loud, have me remember "
            f"things, plan your week or check back on something later.\n"
            f"e.g. \"dentist next tuesday at 3pm\", \"what's 18% of 64?\", \"every friday at 5 ask me how the week "
            f"went\", \"remember my sister Ana's birthday is March 4\"\n\n{cmds}\n📆 = synced with Google Calendar")


@command("!reset", "clear this chat's history (items, memories and jobs are kept)", owner_only=False)
def _reset_cmd(args: str, ctx) -> str:
    db.clear_messages(ctx.conversation)
    return "Chat history cleared (items, memories and jobs kept)."


@command("!status", "model, skills and how the context window is used")
async def _status_cmd(args: str, ctx) -> str:
    lines = [await llm.status(),
             f"provider {config.LLM_PROVIDER} @ {config.LLM_BASE_URL}; fast model '{config.LLM_FAST_MODEL}'; "
             f"embeddings: {config.EMBED_MODEL or 'off (keyword search)'}; concurrency {config.LLM_CONCURRENCY}",
             agent.describe_budget(ctx)]
    if llm.STATS["last_prompt_tokens"]:
        lines.append(f"last prompt used {llm.STATS['last_prompt_tokens']} tokens")
    if llm.STATS["retries"] or llm.STATS["errors"]:
        lines.append(f"model requests: {llm.STATS['requests']} ok, {llm.STATS['retries']} retried, "
                     f"{llm.STATS['errors']} failed" + (f" (last: {llm.STATS['last_error']})" if llm.STATS["last_error"] else ""))
    lines.append(_skills_text())
    return "\n".join(lines)


def _skills_text() -> str:
    by_skill: dict[str, list[str]] = {}
    for t in REGISTRY.tools.values():
        by_skill.setdefault(t.skill, []).append(t.name + ("" if t.is_enabled() else " (off)"))
    lines = ["**Skills**"]
    for name in skills.SKILLS:
        lines.append(f"• {name}: {', '.join(by_skill.get(name, [])) or 'no tools'}")
    lines += [f"• ✗ {name}: {err}" for name, err in skills.FAILED.items()]
    if config.SKILLS_DISABLED:
        lines.append(f"_disabled: {', '.join(config.SKILLS_DISABLED)}_")
    return "\n".join(lines)


@command("!skills", "loaded skills and their tools")
def _skills_cmd(args: str, ctx) -> str:
    return _skills_text()


@command("!health", "is everything up? Discord, the model, the database, the ticket queue, the GPU")
async def _health_cmd(args: str, ctx) -> str:
    return health.render(await health.check())


def _action_id(args: str, conversation: str) -> int | None:
    digits = "".join(ch for ch in args if ch.isdigit())
    if digits:
        return int(digits)
    waiting = confirm.pending(conversation) or confirm.pending()
    return waiting[-1]["id"] if len(waiting) == 1 else None  # "!confirm" alone is fine when only one is waiting


@command("!confirm", "go ahead with an action that's waiting for your OK: `!confirm <n>`")
async def _confirm_cmd(args: str, ctx) -> str:
    n = _action_id(args, ctx.conversation)
    if n is None:
        return _pending_cmd("", ctx) if confirm.pending() else "Nothing is waiting for confirmation."
    return await confirm.resolve(n, True, ctx.speaker)


@command("!deny", "cancel an action that's waiting for your OK: `!deny <n>`")
async def _deny_cmd(args: str, ctx) -> str:
    n = _action_id(args, ctx.conversation)
    if n is None:
        return _pending_cmd("", ctx) if confirm.pending() else "Nothing is waiting for confirmation."
    return await confirm.resolve(n, False, ctx.speaker)


@command("!pending", "actions waiting for your OK")
def _pending_cmd(args: str, ctx) -> str:
    return "\n".join(confirm.prompt_text(a) for a in confirm.pending()) or "Nothing is waiting for confirmation."


@command("!audit", "the last things that were changed, and by which request (`!audit 30` for more)")
def _audit_cmd(args: str, ctx) -> str:
    try:
        n = min(max(int(args.strip() or 12), 1), 40)
    except ValueError:
        n = 12
    rows = db.audit_recent(n)
    return "\n".join(f"`{r['ts'][5:16].replace('T', ' ')}` {'✔' if r['ok'] else '✖'} **{r['action']}** "
                     f"{r['detail'][:90]} → {r['result'][:110]}" for r in rows) or "Nothing recorded yet."


@tool
async def server_info() -> str:
    """Look up this server: its IP address, hostname, uptime, load, memory, disk and GPU / VRAM use."""
    lines = [f"hostname: {socket.gethostname()}"]
    ips = set()
    try:  # the address used to reach the outside world, without sending anything
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    try:
        ips.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    lines.append("local IP address(es): " + (", ".join(sorted(i for i in ips if not i.startswith("127."))) or "unknown"))
    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        lines.append(f"uptime: {int(up // 86400)}d {int(up % 86400 // 3600)}h")
        load = os.getloadavg()
        lines.append(f"load: {load[0]:.2f} {load[1]:.2f} {load[2]:.2f} on {os.cpu_count()} CPU threads")
        mem = {}
        with open("/proc/meminfo") as f:
            for row in f:
                k, v = row.split(":", 1)
                mem[k] = int(v.split()[0])
        lines.append(f"memory: {(mem['MemTotal'] - mem['MemAvailable']) / 1048576:.1f} of {mem['MemTotal'] / 1048576:.1f} GB used")
    except (OSError, KeyError, ValueError):
        pass
    try:
        d = shutil.disk_usage(os.path.expanduser("~"))
        lines.append(f"disk: {d.used / 1e9:.0f} of {d.total / 1e9:.0f} GB used")
    except OSError:
        pass
    gpu = await health._gpu()  # noqa: SLF001
    for g in (gpu or {}).get("gpus", []):
        lines.append(f"GPU: {g['name']}, {g['vram_used_mb'] / 1024:.1f} of {g['vram_total_mb'] / 1024:.1f} GB VRAM used, {g['temp_c']}°C")
    lines.append(f"assistant up since {time.strftime('%Y-%m-%d %H:%M', time.localtime(health.STARTED))}")
    return "\n".join(lines)


async def on_start() -> None:
    db.prune()            # old audit lines
    confirm.expire()      # questions nobody answered

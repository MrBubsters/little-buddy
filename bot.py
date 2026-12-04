"""Discord front-end: routes your messages to commands or the agent, and delivers notifications.

All abilities live in skills/ and the engine in core/; this file only knows about Discord:
who may talk to the bot and where, threads for coding tickets, and the Confirm / Cancel buttons
that gate high-impact actions.
"""
import asyncio
import contextlib
import math
import sys

import discord

import config
from core import agent, api, areas, confirm, db, router, scheduler, skills
from core.app import app
from core.tools import REGISTRY, ToolContext

# Windows consoles default to cp1252 and crash on emoji in log lines.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

intents = discord.Intents.default()
intents.message_content = True
bot = discord.Client(intents=intents)
_started = False
LIMIT = 1900  # Discord's cap is 2000 characters per message


# ---------- sending ----------
async def target(area: str = "main", thread: int | None = None) -> discord.abc.Messageable:
    """Where an area's messages go: the given thread, else its channel, else the main channel, else your DMs."""
    if thread:
        try:
            found = bot.get_channel(int(thread)) or await bot.fetch_channel(int(thread))
            if isinstance(found, discord.Thread) and found.archived and not found.locked:
                with contextlib.suppress(discord.HTTPException):  # news for an archived ticket reopens its thread
                    await found.edit(archived=False)
            return found
        except discord.HTTPException as e:  # deleted, or the bot lost access: the channel still gets the news
            print(f"[discord] thread {thread} unavailable ({e.__class__.__name__}); using the channel")
    channel_id = areas.channel(areas.resolve(area))
    if channel_id:
        return bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    user = bot.get_user(config.OWNER_ID) or await bot.fetch_user(config.OWNER_ID)
    return user.dm_channel or await user.create_dm()


def chunks(text: str, limit: int = LIMIT) -> list[str]:
    """Split a long message at line breaks (then spaces), never in the middle of a word."""
    out, rest = [], text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        out.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    return [c for c in out + [rest] if c.strip()]


async def send(dest: discord.abc.Messageable, text: str, view: discord.ui.View | None = None) -> discord.Message | None:
    last, parts = None, chunks(text)
    for i, part in enumerate(parts):
        kwargs = {"view": view} if view is not None and i == len(parts) - 1 else {}
        for attempt in range(3):
            try:
                last = await dest.send(part, **kwargs)
                break
            except (discord.DiscordServerError, OSError, asyncio.TimeoutError) as e:  # Discord hiccup: try again
                if attempt == 2:
                    raise
                print(f"[discord] send failed ({e.__class__.__name__}), retrying")
                await asyncio.sleep(2 * (attempt + 1))
    return last


# ---------- buttons ----------
_STYLES = {"success": discord.ButtonStyle.success, "danger": discord.ButtonStyle.danger,
           "secondary": discord.ButtonStyle.secondary, "primary": discord.ButtonStyle.primary}


def confirm_view(action_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success, custom_id=f"lb:confirm:{action_id}:yes"))
    view.add_item(discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, custom_id=f"lb:confirm:{action_id}:no"))
    return view


def actions_view(actions: list[dict] | None) -> discord.ui.View | None:
    """Next-step buttons under a result (e.g. Merge PR / Close PR / Discard branch for a finished ticket)."""
    if not actions:
        return None
    view = discord.ui.View(timeout=None)
    for a in actions[:5]:
        ref = a.get("args", {}).get("ticket", 0)
        view.add_item(discord.ui.Button(label=a["label"], style=_STYLES.get(a.get("style"), discord.ButtonStyle.secondary),
                                        custom_id=f"lb:act:{a['tool']}:{ref}"))
    return view


async def ask_confirmation(dest: discord.abc.Messageable, action: dict) -> None:
    await send(dest, f"🔐 **Confirm #{action['id']}:** {action['summary']}\n"
                     f"-# Nothing happens until you press Confirm (or type `!confirm {action['id']}`).",
               view=confirm_view(action["id"]))


@bot.event
async def on_interaction(interaction: discord.Interaction):
    """Button presses. Handled by custom id, so buttons keep working after a restart."""
    if interaction.type != discord.InteractionType.component:
        return
    cid = str((interaction.data or {}).get("custom_id", ""))
    if not cid.startswith("lb:"):
        return
    if interaction.user.id != config.OWNER_ID:
        return await interaction.response.send_message("Only the owner can do that.", ephemeral=True)
    parts = cid.split(":")
    try:
        await interaction.response.defer()
        actor = interaction.user.display_name
        if parts[1] == "confirm":
            result = await confirm.resolve(int(parts[2]), parts[3] == "yes", actor)
            content = (interaction.message.content or "").split("\n-# Nothing happens until")[0]
            await interaction.message.edit(content=f"{content}\n{result}"[:2000], view=None)
        elif parts[1] == "act":
            tool, ref = parts[2], int(parts[3])
            # The owner pressed this ticket's own button: they chose it (the confirmation still follows).
            ctx = ToolContext(conversation="main", area="main", speaker=actor, is_owner=True, frontend="discord",
                              extra={"ticket_chosen": ref, "thread_id": interaction.channel_id
                                     if isinstance(interaction.channel, discord.Thread) else None})
            result = await REGISTRY.run(tool, {"ticket": ref}, ctx)
            asked = ctx.extra.get("pending", [])
            if not asked:
                await send(interaction.channel, result)
            for a in asked:
                await ask_confirmation(interaction.channel, a)
            await after_reply(ctx)
    except Exception as e:  # noqa: BLE001
        print(f"[discord] button {cid} failed: {e!r}")
        with contextlib.suppress(discord.HTTPException):
            await interaction.followup.send(f"⚠️ That didn't work: {e.__class__.__name__}: {e}", ephemeral=True)


# ---------- hooks the engine calls ----------
async def notify(text: str, area: str = "main", *, thread: int | None = None, mention: bool = True,
                 actions: list[dict] | None = None, confirmations: list[dict] | None = None) -> int | None:
    """Unprompted message: @mention the owner so Discord sends a notification. Returns the message id."""
    dest = await target(area, thread)
    msg = await send(dest, (f"<@{config.OWNER_ID}> " if mention else "") + text, view=actions_view(actions))
    for a in confirmations or []:
        await ask_confirmation(dest, a)
    return msg.id if msg else None


async def open_thread(name: str, text: str, area: str = "main") -> int | None:
    """A thread in the area's channel for one piece of work. None in DMs, or when the bot may not create threads."""
    channel = await target(area)
    if not isinstance(channel, discord.TextChannel):
        return None
    starter = await channel.send(text[:LIMIT])
    thread = await starter.create_thread(name=name[:95], auto_archive_duration=10080)
    return thread.id


async def archive_thread(thread_id: int) -> str | None:
    """Archive one of the bot's threads: hidden from the channel, kept, reopened by any reply. Never locked."""
    try:
        thread = bot.get_channel(thread_id) or await bot.fetch_channel(thread_id)
    except discord.NotFound:
        return None  # already gone: nothing left to tidy
    if not isinstance(thread, discord.Thread):
        return "that is not a thread"
    if thread.owner_id and bot.user and thread.owner_id != bot.user.id:
        return "the bot didn't open that thread, so it leaves it alone"
    if thread.archived:
        return None
    try:
        await thread.edit(archived=True)
    except discord.Forbidden:
        return "Discord refused (the bot needs the Manage Threads permission for this thread)"
    return None


async def after_reply(ctx: ToolContext) -> None:
    """Actions that must wait until the reply is posted (archiving the thread the reply went to)."""
    for action in ctx.extra.pop("after_reply", []):
        try:
            await action()
        except Exception as e:  # noqa: BLE001
            print(f"[discord] after-reply action failed: {e!r}")


def health() -> dict:
    latency = bot.latency
    ok = bot.is_ready() and not bot.is_closed()
    return {"frontend": "discord", "ok": ok, "connected": ok,
            "latency_ms": round(latency * 1000) if ok and math.isfinite(latency) else None,
            **({} if ok else {"error": "the Discord gateway is not connected"})}


# ---------- events ----------
@bot.event
async def on_ready():
    global _started
    print(f"Logged in as {bot.user} — model {config.LLM_MODEL} via {config.LLM_PROVIDER} @ {config.LLM_BASE_URL}")
    for a in areas.AREAS:
        if areas.channel(a) or a == "main":
            off = ", ".join(sorted(config.AREA_SKILLS_OFF[a])) or "none"
            print(f"[areas] {a}: channel {areas.channel(a) or 'DMs'}, skills off: {off}")
    if _started:
        return  # on_ready fires again after reconnects
    _started = True
    print("[llm] loading model…")
    try:
        print("[llm]", await agent.warm_up())
    except Exception as e:
        print(f"[llm] warm-up failed: {e!r}")
    await skills.run_hooks("on_start")
    try:
        url = await api.start()
        if url:
            print(f"[api] listening on {url}")
    except Exception as e:
        print(f"[api] failed to start: {e!r}")
    asyncio.create_task(scheduler.run_forever())


def _where(message: discord.Message) -> tuple[str | None, int | None]:
    """(area, thread id) for a message, or (None, None) if the bot doesn't listen there."""
    channel = message.channel
    if isinstance(channel, discord.DMChannel):
        return "main", None
    if isinstance(channel, discord.Thread):  # a thread belongs to its parent channel's area
        return areas.for_channel(channel.parent_id), channel.id
    return areas.for_channel(channel.id), None


@bot.event
async def on_message(message: discord.Message):
    # Allowlist first: nothing below (commands, the model, tools) runs for anyone or anywhere else.
    if message.author.bot:
        return
    is_owner = message.author.id == config.OWNER_ID
    if not is_owner and message.author.id not in config.ALLOWED_USER_IDS:
        return
    if config.ALLOWED_GUILD_ID and message.guild and message.guild.id != config.ALLOWED_GUILD_ID:
        return
    area, thread_id = _where(message)
    if not area:
        return
    text = message.content.strip()
    if not text or router.duplicate(message.id):
        return
    # Each area has its own history and skills, so one channel's chat never fills another's prompt.
    # A guest gets a conversation of their own: they never see (or steer) the owner's.
    ctx = ToolContext(conversation=area if is_owner else f"guest-{message.author.id}",
                      speaker=message.author.display_name, is_owner=is_owner, mode="text", frontend="discord",
                      area=area)
    ctx.extra["thread_id"] = thread_id  # the thread the reply goes to (None in a channel)
    meta = {"reply_to": message.reference.message_id if message.reference else None,
            "thread_id": thread_id, "message_id": message.id}
    async with contextlib.AsyncExitStack() as stack:
        with contextlib.suppress(discord.HTTPException, OSError):
            await stack.enter_async_context(message.channel.typing())
        try:
            reply = await router.handle(text, ctx, meta)
        except Exception as e:
            print(f"[discord] message failed: {e!r}")
            reply = (f"⚠️ Couldn't reach the model ({e.__class__.__name__}: {str(e)[:200]}). "
                     f"Is {'Ollama' if config.LLM_PROVIDER == 'ollama' else 'the LLM server'} running? `!health` checks.")
    try:
        if reply:
            await send(message.channel, reply)
        for action in ctx.extra.get("pending", []):
            await ask_confirmation(message.channel, action)
        await after_reply(ctx)
    except discord.HTTPException as e:
        print(f"[discord] couldn't send the reply: {e!r}")
        db.audit("discord:send-failed", text[:200], repr(e)[:300], ok=False, conversation=ctx.conversation)


if __name__ == "__main__":
    if not config.DISCORD_TOKEN or not config.OWNER_ID:
        raise SystemExit("Set DISCORD_TOKEN and OWNER_ID in .env (see .env.example).")
    skills.load()
    print(f"[skills] loaded: {', '.join(skills.SKILLS)}")
    app.attach("discord", notify, thread=open_thread, health=health, archive=archive_thread)
    bot.run(config.DISCORD_TOKEN)

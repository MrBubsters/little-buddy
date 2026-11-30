"""Discord front-end: routes your messages to commands or the agent, and delivers notifications.

All abilities live in skills/ and the engine in core/; this file only knows about Discord.
"""
import asyncio
import sys

import discord

import config
from core import agent, api, areas, scheduler, skills
from core.app import app
from core.skills import Forward
from core.tools import ToolContext

# Windows consoles default to cp1252 and crash on emoji in log lines.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

intents = discord.Intents.default()
intents.message_content = True
bot = discord.Client(intents=intents)
_started = False


async def target(area: str = "main") -> discord.abc.Messageable:
    """Where an area's messages go: its channel, else the main channel, else your DMs."""
    channel_id = areas.channel(areas.resolve(area))
    if channel_id:
        return bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    user = bot.get_user(config.OWNER_ID) or await bot.fetch_user(config.OWNER_ID)
    return user.dm_channel or await user.create_dm()


async def send(dest: discord.abc.Messageable, text: str) -> discord.Message | None:
    last = None
    for i in range(0, len(text), 1900):
        last = await dest.send(text[i:i + 1900])
    return last


async def notify(text: str, area: str = "main") -> int | None:
    """Unprompted message: @mention the owner so Discord sends a notification. Returns the message id."""
    msg = await send(await target(area), f"<@{config.OWNER_ID}> {text}")
    return msg.id if msg else None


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


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.author.id != config.OWNER_ID:
        return
    is_dm = isinstance(message.channel, discord.DMChannel)
    area = "main" if is_dm else areas.for_channel(message.channel.id)
    if not area:
        return
    text = message.content.strip()
    if not text:
        return
    # Each area has its own history and skills, so one channel's chat never fills another's prompt.
    ctx = ToolContext(conversation=area, speaker=message.author.display_name, is_owner=True,
                      mode="text", frontend="discord", area=area)

    try:
        result = await skills.run_command(text, ctx)
    except Exception as e:
        return await send(message.channel, f"⚠️ Command failed: {e.__class__.__name__}: {e}")
    if isinstance(result, str):
        return await send(message.channel, result)
    if isinstance(result, Forward):
        text = result.text
    elif text.startswith("!") and result is None and text.split()[0].lower() in skills.COMMANDS:
        return  # a command that chose not to reply

    meta = {"reply_to": message.reference.message_id if message.reference else None}
    for name, fn in skills.hooks("preprocess"):
        try:
            text = fn(text, ctx, meta)
        except Exception as e:
            print(f"[skills] {name}.preprocess failed: {e!r}")

    async with message.channel.typing():
        try:
            reply = await agent.chat(text, ctx)
        except Exception as e:
            reply = (f"⚠️ Couldn't reach the model ({e.__class__.__name__}: {e}). "
                     f"Is {'Ollama' if config.LLM_PROVIDER == 'ollama' else 'the LLM server'} running?")
            if text.startswith("[") and " logged]" in text:
                reply = f"✅ Logged. (Model unavailable: {e.__class__.__name__})"
    await send(message.channel, reply)


if __name__ == "__main__":
    if not config.DISCORD_TOKEN or not config.OWNER_ID:
        raise SystemExit("Set DISCORD_TOKEN and OWNER_ID in .env (see .env.example).")
    skills.load()
    print(f"[skills] loaded: {', '.join(skills.SKILLS)}")
    app.attach("discord", notify)
    bot.run(config.DISCORD_TOKEN)

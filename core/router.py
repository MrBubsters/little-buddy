"""One path for every incoming message, whichever front-end it came from (Discord, the HTTP API, the terminal).

    reply = await router.handle(text, ctx, {"reply_to": ..., "thread_id": ..., "message_id": ...})

In order: the rate limit, a "yes"/"no" answering a pending confirmation, `!commands`, a skill that owns
the thread the message was sent in (a coding ticket's thread), skills' `preprocess` hooks, then the agent.
Anything that now waits for the owner's OK is left in `ctx.extra["pending"]` for the front-end to show
(buttons on Discord; `pending_text(ctx)` gives the plain-text version).
"""
import time
from collections import deque

import config
from core import agent, confirm, db, skills
from core.skills import Forward
from core.tools import ToolContext

_recent: dict[str, deque] = {}
_seen: deque = deque(maxlen=500)   # ids of messages already handled (Discord can deliver one twice)


def duplicate(message_id) -> bool:
    """True if this message id was already handled. Remembers it otherwise."""
    if not message_id:
        return False
    if message_id in _seen:
        return True
    _seen.append(message_id)
    return False


def rate_limited(actor: str) -> float:
    """0 if `actor` may send another message now, else the seconds until they can."""
    limit = config.RATE_LIMIT_PER_MINUTE
    if limit <= 0:
        return 0.0
    now, window = time.monotonic(), _recent.setdefault(actor, deque())
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= limit:
        return round(60 - (now - window[0]), 1)
    window.append(now)
    return 0.0


def pending_text(ctx: ToolContext) -> str:
    """The confirmation questions raised this turn, as text (for front-ends without buttons)."""
    return "\n".join(confirm.prompt_text(a) for a in ctx.extra.get("pending", []))


def _moved(ctx: ToolContext) -> str:
    return f"\n-# ↪ handled as part of your {ctx.area} list" if ctx.extra.get("rerouted_from") else ""


def _plain(result: str) -> str:
    """A command's output for the user: a tool's note-to-the-model about a pending confirmation is dropped,
    because the question itself is shown right after."""
    return "" if result.startswith(confirm.PREFIX) else result


async def handle(text: str, ctx: ToolContext, meta: dict | None = None) -> str | None:
    """Answer one message. Returns the reply ('' / None = nothing to say beyond any pending confirmations)."""
    meta = meta or {}
    text = (text or "").strip()
    if not text:
        return None
    actor = f"{ctx.frontend}:{ctx.speaker or 'owner'}"
    wait = rate_limited(actor)
    if wait:
        db.audit("rate-limited", text[:200], f"{wait}s", ok=False, conversation=ctx.conversation, actor=ctx.speaker)
        return f"⏳ That's a lot of messages at once. Give me {wait:.0f} seconds and send it again."
    if meta.get("message_id"):
        ctx.extra["message_id"] = meta["message_id"]
    ctx.extra["user_text"] = text

    if ctx.is_owner:
        answered = await confirm.try_text_reply(text, ctx.conversation, ctx.speaker)
        if answered is not None:
            return answered

    try:
        result = await skills.run_command(text, ctx)
    except Exception as e:  # noqa: BLE001
        db.audit("command:error", text[:200], repr(e), ok=False, conversation=ctx.conversation, actor=ctx.speaker)
        return f"⚠️ Command failed: {e.__class__.__name__}: {e}"
    if isinstance(result, str):
        return _plain(result)
    if isinstance(result, Forward):
        text = result.text
    elif text.startswith("!"):
        name = text.split()[0].lower()
        if result is None and name in skills.COMMANDS:
            return None  # a command that chose not to reply
        if name not in skills.COMMANDS and len(name) > 1 and name[1:].isalpha():
            close = skills.closest_command(name)
            if close:  # "!tikets", "!stauts": run nothing, but say what was probably meant
                return f"I don't know `{name}`. Did you mean `{close}`? (`!help` lists them all.)"

    # A request that belongs to another channel's area ("add a task" typed in the agents channel) is handled
    # there instead of being refused: same tools, history and notifications as if it had been sent there.
    if ctx.is_owner and not meta.get("thread_id") and ctx.area:
        for name, fn in skills.hooks("reroute"):
            try:
                area = fn(text, ctx)
            except Exception as e:  # noqa: BLE001
                print(f"[skills] {name}.reroute failed: {e!r}")
                area = None
            if area and area != ctx.area:
                ctx.extra["rerouted_from"], ctx.area, ctx.conversation = ctx.area, area, area
                break

    # Shortcuts: a skill may answer a message whose meaning is beyond doubt ("close 14 and 15", "list my tasks")
    # itself: instant and exact, no model involved. Anything it isn't sure about falls through to the agent.
    if not meta.get("thread_id") and ctx.is_owner:
        for name, fn in skills.hooks("shortcut"):
            from core import areas
            if not areas.allows(ctx.area, name):
                continue
            try:
                done = await skills.call(fn, text, ctx)
            except Exception as e:  # noqa: BLE001
                print(f"[skills] {name}.shortcut failed: {e!r}")
                done = None
            if done is not None:
                db.add_message("user", text, ctx.conversation)
                db.add_message("assistant", done, ctx.conversation, tools=ctx.extra.pop("trace", None))
                return done + _moved(ctx)

    if meta.get("thread_id"):
        for name, fn in skills.hooks("thread_message"):
            try:
                handled = await skills.call(fn, meta["thread_id"], text, ctx)
            except Exception as e:  # noqa: BLE001
                print(f"[skills] {name}.thread_message failed: {e!r}")
                handled = f"⚠️ Couldn't handle that here: {e.__class__.__name__}: {e}"
            if handled is not None:
                return _plain(handled)

    for name, fn in skills.hooks("preprocess"):
        try:
            text = fn(text, ctx, meta)
        except Exception as e:  # noqa: BLE001
            print(f"[skills] {name}.preprocess failed: {e!r}")
    ctx.extra["user_text"] = text
    try:
        return await agent.chat(text, ctx) + _moved(ctx)
    except Exception as e:  # noqa: BLE001 - the model server is down or timed out
        db.audit("model:error", text[:200], f"{e.__class__.__name__}: {e}"[:300], ok=False,
                 conversation=ctx.conversation, actor=ctx.speaker)
        if text.startswith("[") and " logged]" in text:
            return f"✅ Logged. (The model is unavailable right now: {e.__class__.__name__})"
        raise

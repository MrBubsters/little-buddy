"""The agent: build a prompt that fits the context window, then let the model think and use tools.

    reply = await agent.chat("what's the capital of Peru, and remind me to call mom at 6", ctx)

Nothing here knows about calendars or check-ins. Abilities come from skills (tools, guides and
live context), the personality from data/persona.md, and everything is sized to LLM_CONTEXT, so a
bigger model or context window is used automatically.
"""
import asyncio
import inspect
import json
import os
import re
from datetime import timedelta

import config
from core import areas, db, llm, memory, skills, style
from core.tools import REGISTRY, ToolContext

DEFAULT_PERSONA = """You are {name}, {owner}'s personal AI assistant. You run privately on their own computer.

You're a capable generalist, not just an organizer. Answer questions, explain things, help think problems \
through, brainstorm, give honest opinions, write and edit, and keep track of their life: plans, reminders, \
notes, and what you've learned about them.

Think for yourself. Work out what they actually need, connect it with what you know about them, point out \
things they'd want to know (a clash, a forgotten deadline, a better idea) and say when you're unsure. Don't \
just repeat stored information back; use it. Be warm, direct and concise."""

RULES = """How to work:
- Use tools when they help: to save or change something, to look something up, or to do work you can't do \
reliably in your head. Answer directly when no tool is needed.
- Multi-step requests are fine: call several tools, check the results, then answer.
- Tool results are the truth. Never claim you did something unless a tool result says it happened. If a tool \
returns an error, fix the arguments and retry, or explain what went wrong.
- If something needs an ability you don't have, say so plainly instead of pretending.
- Never invent facts about {owner}, their plans or their past. Pass tools only details {owner} actually gave.
- A request can be loosely worded ("close it", "push that to Friday", "the nginx one"). Work out what they mean \
from the conversation and the context block and act on it; ask only when two readings are really different.
- A tool result starting "Needs confirmation" means the action is waiting for {owner}'s OK: say so, don't call it done.
- Asked what you can do: describe your abilities here (your tools; `!help` lists the commands), not their to-do list."""

CONTEXT_NOTE = """The newest message starts with a <context> block that the app adds: the current time, live \
information (like the schedule) and what you know about {owner}. Use it, but it's background, not something \
anyone said, so don't mention the block itself.""".replace("{owner}", config.owner())

TOOL_RESULT_SHARE = 0.25   # max share of the remaining budget one tool result may use
MEMORY_SHARE = 0.35        # share of the remaining budget for memories (the rest is chat history)


def persona() -> str:
    text = DEFAULT_PERSONA
    if config.PERSONA_FILE and os.path.exists(config.PERSONA_FILE):
        with open(config.PERSONA_FILE, encoding="utf-8") as f:
            text = re.sub(r"<!--.*?-->", "", f.read(), flags=re.S).strip() or DEFAULT_PERSONA
    return text.replace("{name}", config.BOT_NAME).replace("{owner}", config.owner())


def _guides(ctx: ToolContext, tool_skills: set[str]) -> list[str]:
    """How-to text from skills whose tools are available. Static, so it lives in the cached system prompt."""
    out = []
    for name, mod in skills.SKILLS.items():
        if not areas.allows(ctx.area, name):
            continue
        guide = getattr(mod, "GUIDE", None)
        has_tools = any(t.skill == name for t in REGISTRY.tools.values())
        if guide and (name in tool_skills or not has_tools):
            text = guide(ctx) if callable(guide) else guide
            if text:
                out.append(text.replace("{owner}", config.owner()).strip())
    return out


async def _live_context(ctx: ToolContext, query: str) -> list[str]:
    """Each skill's `context` hook: information that changes from message to message."""
    out = []
    for name, fn in skills.hooks("context"):
        if not areas.allows(ctx.area, name):
            continue
        try:
            text = fn(ctx, query)
            text = await text if inspect.isawaitable(text) else text
        except Exception as e:
            print(f"[agent] {name}.context failed: {e!r}")
            text = None
        if text:
            out.append(text.strip())
    return out


def _memory_section(facts: list[dict], notes: list[dict], complete: bool) -> str:
    owner = config.owner()
    lines = [f"What you know about {owner} (background: use it when it's relevant, don't recite it):"]
    lines += [f"  [#{f['id']}] {f['content']}" for f in facts] or ["  (nothing yet)"]
    if not complete:
        lines.append("  (Only the most relevant are shown. Use recall to search for more.)")
    if notes:
        lines.append("Saved notes that may be relevant to this message:")
        lines += [f"  [note #{n['id']}] {n['content']}" for n in notes]
    return "\n".join(lines)


def _speaker_section(ctx: ToolContext) -> str:
    if ctx.is_owner:
        return ""
    return (f"Who's talking: {ctx.speaker or 'someone'}, NOT {config.owner()}. What you know is about "
            f"{config.owner()}, not about them. Be friendly, but don't share {config.owner()}'s private "
            f"details unless {config.owner()} is clearly happy for you to.")


def system_prompt(ctx: ToolContext, tool_skills: set[str]) -> str:
    """Everything that stays the same from message to message.

    Keep anything that changes (the time, the agenda, memories) OUT of here: the model server reuses
    the unchanged start of a prompt from its cache, and on slower GPUs re-reading a few thousand
    tokens on every message costs seconds. Changing parts go in the <context> block instead.
    """
    parts = [persona(), areas.note(ctx.area), style.for_mode(ctx.mode), *_guides(ctx, tool_skills),
             RULES.replace("{owner}", config.owner()), CONTEXT_NOTE]
    return "\n\n".join(p for p in parts if p)


async def build_messages(text: str, ctx: ToolContext) -> tuple[list[dict], list[dict]]:
    """(messages, tool schemas) for one turn, sized to fit the context window.

    Layout, from most to least stable: [system: persona, style, guides, rules] [tool schemas]
    [earlier chat] [newest message: <context>time, live skill context, memories</context> + text].
    Everything before the newest message is usually identical to the previous request, so it's
    served from the model server's cache.
    """
    tools = REGISTRY.available(ctx)
    schemas = [t.schema() for t in tools]
    system = system_prompt(ctx, {t.skill for t in tools})
    n = db.now()
    live = [f"Now: {n.strftime('%A %Y-%m-%d %H:%M')} ({config.TZ.key}). "
            f"Tomorrow is {(n + timedelta(days=1)).strftime('%A %Y-%m-%d')}.",
            _speaker_section(ctx), *await _live_context(ctx, text)]

    budget = config.LLM_CONTEXT - config.LLM_REPLY_TOKENS
    budget -= (llm.tokens(json.dumps(schemas)) + llm.tokens(system) + llm.tokens("\n\n".join(live))
               + llm.tokens(text) + 60)
    if budget < 200:
        print(f"[agent] context is tight ({budget} tokens left for memory/history). "
              f"Raise LLM_CONTEXT or turn off skills with SKILLS_DISABLED.")
    mem_budget = max(100, int(budget * MEMORY_SHARE))
    facts, notes, complete = await memory.for_prompt(text, mem_budget)
    live.append(_memory_section(facts, notes, complete))
    budget -= llm.tokens(live[-1])

    # Recent conversation, newest first, until the budget runs out. An earlier reply that used tools is
    # replayed with its tool calls: shown only the prose ("I've added it"), a small model imitates the
    # prose and stops calling tools.
    history, used = [], 0
    for m in reversed(db.recent_messages(config.HISTORY_MESSAGES, ctx.conversation, with_tools=True)):
        group = [{"role": m["role"], "content": m["content"]}]
        if m["role"] == "assistant":
            group[0]["content"] = _for_history(m["content"])
            calls = [c for c in (m.get("tools") or []) if isinstance(c, dict) and c.get("name")][:6]
            if calls:
                ids = [f"h{m['id']}_{i}" for i in range(len(calls))]
                group = [{"role": "assistant", "content": "", "tool_calls": [
                            {"id": i, "name": c["name"], "arguments": c.get("arguments") or {}} for i, c in zip(ids, calls)]},
                         *({"role": "tool", "content": str(c.get("result") or "")[:240], "tool_call_id": i,
                            "name": c["name"]} for i, c in zip(ids, calls)),
                         group[0]]
        cost = sum(llm.tokens(x["content"]) + 4 + (llm.tokens(json.dumps(x["tool_calls"])) if x.get("tool_calls") else 0)
                   for x in group)
        if used + cost > budget:
            break
        history[0:0] = group
        used += cost
    while history and history[0]["role"] != "user":
        history.pop(0)  # don't start mid-exchange

    said = text if ctx.is_owner else f"({ctx.speaker or 'someone'} says) {text}"
    block = "\n\n".join(x for x in live if x)
    user = f"<context>\n{block}\n</context>\n\n{said}"
    return [{"role": "system", "content": system}, *history, {"role": "user", "content": user}], schemas


_PROMISE = re.compile(r"\bI(?:'ll| will)\s+(?:\w+\s+)?(?:check|remind|ping|follow[- ]up|ask|message|text|"
                      r"get back|let you know|nudge|circle back)\b", re.I)
_NUDGE = ("[System check: your reply promises to do something later, but nothing was scheduled this turn, so it "
          "won't happen. If they asked for it, call the right tool now (schedule_job or add_item). Otherwise, "
          "rewrite your reply without that promise.]")


_CLAIM = re.compile(r"\bI(?:'ve| have)\s+(?:\w+\s+)?(?:updated|logged|saved|marked|noted|added|recorded|removed|"
                    r"deleted|completed|created|moved|cleared|changed|checked off|closed|finished|scheduled|"
                    r"queued|started|cancell?ed|renamed|rescheduled)\b", re.I)
_CLAIM_NUDGE = ("[System check: your reply says you saved or changed something, but no tool changed anything this "
                "turn, so nothing was saved. Call the right tool now (e.g. complete_item, update_item, add_item, "
                "remember, update_memory), or rewrite your reply without claiming it.]")
_UNSAVED = "-# ⚠ Nothing was changed this turn."
# Receipt lines ("-# ✔ Done: ...") are written by the code, never by the model. They're kept out of the
# history the model sees, because small models copy them and "confirm" changes they never made.
_RECEIPT = re.compile(r"^-# .*$\n?", re.M)
_PRELOGGED = re.compile(r"\[[^\]]+ logged\]")  # a check-in answer the app already saved before the model ran
_ECHO = re.compile(r"^\s*\[[^\]\n]{0,40} logged\]\s*")  # the model parroting that marker back
# What an earlier reply that claimed a change without making one is replaced by in the model's history:
# left as it was, the model copies its own false "I've added the task" on the next request.
_RETRACTED = "(I answered without calling a tool, so nothing was saved or changed that time.)"
# Claims that don't start with "I've": "Closed task: X", "The reminder has been set", "#6 is now marked done".
_CLAIM_WEAK = re.compile(
    r"(?:^|[.!?]\s+|\n)\W{0,4}(?:Closed|Added|Deleted|Removed|Marked|Updated|Created|Scheduled|Saved|Logged|Completed|"
    r"Cancell?ed|Queued|Started|Rescheduled|Moved|Renamed)\b"
    r"|\b(?:has|have|had) been (?:added|removed|deleted|marked|updated|created|scheduled|saved|logged|completed|"
    r"cancell?ed|queued|closed|set|moved|rescheduled|renamed|started)\b"
    r"|\b(?:is|are) now (?:marked|set|scheduled|closed|complete|done|queued|saved)\b"
    r"|\b(?:reminder|task|event|deadline|ticket) (?:is|was) (?:set|added|created|saved|scheduled|queued|closed)\b", re.I)
# A message that asks for something to be done (as opposed to a question or small talk).
_COMMAND = re.compile(
    r"^\W*(?:(?:hey|ok|okay|please|pls|can you|could you|would you|will you|i need you to|i want you to|go ahead and|"
    r"let'?s|now)\W+)*(?:add|create|make|set(?: up)?|schedule|remind|close|complete|finish|check off|tick off|mark|"
    r"delete|remove|cancel|move|push|bump|reschedule|postpone|rename|update|change|log|save|remember|note|start|"
    r"open|spin up|kick off|launch|merge|forget|restore|resolve|put|book|plan|done with)\b", re.I)
_DECIDE = ("[System check: your draft reply was discarded because no tool was called, so nothing was saved or changed. "
           "Decide again from {owner}'s last message. Answer in JSON: \"intent\" is \"act\" if the message asks to "
           "save, change, finish, delete, schedule or start something (then \"calls\" lists the tool call(s) that do "
           "it, with only details {owner} gave), or \"answer\" if it only needs a reply. \"reply\" is what to tell "
           "them when there are no calls; it must not claim anything was saved or changed.]")


def _strip_receipts(text: str) -> str:
    return _RECEIPT.sub("", text or "").rstrip()


def _for_history(text: str) -> str:
    """An earlier assistant message as the model should see it: no receipts, no false claims, no echoes."""
    if _UNSAVED in (text or ""):
        return _RETRACTED
    return _ECHO.sub("", _strip_receipts(text))


def wants_action(text: str) -> bool:
    """True when a message reads as an instruction to do something ("close 6", "remind me to...")."""
    t = (text or "").strip()
    return bool(_COMMAND.match(t) or re.search(r"\bremind me\b", t, re.I)) and not t.endswith("?")


def _claims(reply: str) -> bool:
    return bool(_CLAIM.search(reply) or _CLAIM_WEAK.search(reply))


def _can_schedule(schemas: list[dict]) -> bool:
    return any(s["function"]["name"] in ("schedule_job", "add_item") for s in schemas)


def _unbacked(reply: str, text: str, schemas: list[dict], called: bool = False) -> str | None:
    """A nudge if the reply promises or claims a change that no tool made this turn, or if the message
    asked for something to be done and the model answered without touching a tool."""
    if _PROMISE.search(reply) and _can_schedule(schemas):
        return _NUDGE
    if not schemas or _PRELOGGED.match(text):
        return None
    if _CLAIM.search(reply):
        return _CLAIM_NUDGE
    if wants_action(text) and _CLAIM_WEAK.search(reply):
        return _CLAIM_NUDGE  # "Closed task: X" with nothing closed. A question or a redirect back is left alone.
    return None


def _route_schema(schemas: list[dict]) -> dict:
    """JSON schema for a forced decision: which of the available tools to call, with exactly their arguments."""
    variants = []
    for t in schemas:
        f = t["function"]
        variants.append({"type": "object", "additionalProperties": False, "required": ["tool", "arguments"],
                         "properties": {"tool": {"const": f["name"]},
                                        "arguments": {**f["parameters"], "additionalProperties": False}}})
    return {"type": "object", "required": ["intent", "calls", "reply"],
            "properties": {"intent": {"enum": ["act", "answer"]},
                           "calls": {"type": "array", "items": {"anyOf": variants}, "maxItems": 5},
                           "reply": {"type": "string"}}}


async def _decide(messages: list[dict], schemas: list[dict]) -> tuple[list[dict], str, dict]:
    """Ask once more, with the output constrained to JSON: (tool calls, reply if none, the question asked).

    Small models that "confirm" a change in prose usually do pick the right tool when the grammar leaves
    them no other way to answer. A backend that ignores the schema just answers in text: that's the reply."""
    ask = {"role": "user", "content": _DECIDE.replace("{owner}", config.owner())}
    resp = await llm.chat(messages + [ask], schemas, schema=_route_schema(schemas), temperature=0)
    if resp.tool_calls:
        return resp.tool_calls, "", ask
    try:
        data = json.loads(resp.content)
        if not isinstance(data, dict) or "calls" not in data:
            raise ValueError
    except ValueError:
        return [], resp.content or "", ask
    known = {s["function"]["name"] for s in schemas}
    calls = [{"id": f"forced_{i}", "name": c["tool"], "arguments": c.get("arguments") or {}}
             for i, c in enumerate(data.get("calls") or []) if isinstance(c, dict) and c.get("tool") in known]
    return calls, str(data.get("reply") or ""), ask


def _cap(result: str, messages: list[dict], schemas: list[dict]) -> str:
    used = sum(llm.tokens(m.get("content") or "") for m in messages) + llm.tokens(json.dumps(schemas))
    room = int((config.LLM_CONTEXT - config.LLM_REPLY_TOKENS - used) * TOOL_RESULT_SHARE * 3)  # chars
    room = max(room, 600)
    return result if len(result) <= room else result[:room] + f"\n… (cut off: {len(result) - room} more characters)"


_locks: dict[str, asyncio.Lock] = {}


async def chat(text: str, ctx: ToolContext | None = None) -> str:
    """Answer one message. Saves the exchange to the conversation's history.

    One message at a time per conversation: two arriving together would otherwise each build their
    prompt from the same history and save their exchanges interleaved."""
    ctx = ctx or ToolContext()
    lock = _locks.setdefault(ctx.conversation, asyncio.Lock())
    async with lock:
        return await _chat(text, ctx)


async def _run_calls(calls: list[dict], messages: list[dict], schemas: list[dict], ctx: ToolContext,
                     receipts: list[str], waiting: list[str]) -> None:
    from core import confirm
    for call in calls:
        result = await REGISTRY.run(call["name"], call["arguments"], ctx)
        print(f"[tool] {call['name']}({json.dumps(call['arguments'], default=str)}) -> {result[:300]}")
        ctx.extra.setdefault("trace", []).append(
            {"name": call["name"], "arguments": call["arguments"], "result": result[:240]})
        messages.append({"role": "tool", "content": _cap(result, messages, schemas),
                         "tool_call_id": call["id"], "name": call["name"]})
        t = REGISTRY.resolve(call["name"], ctx)
        if result.startswith(confirm.PREFIX):
            waiting.append(result.split(" NOT done yet", 1)[0])
        elif t and t.writes and not result.startswith("Error"):
            receipts.append(result.splitlines()[0])


async def _chat(text: str, ctx: ToolContext) -> str:
    ctx.extra.setdefault("user_text", text)  # tools check what was actually asked against what the model passes
    messages, schemas = await build_messages(text, ctx)
    reply, receipts, waiting, nudged, called, truncated = "", [], [], False, False, False
    for step in range(config.LLM_MAX_STEPS):
        last = step == config.LLM_MAX_STEPS - 1
        if last:
            messages.append({"role": "user", "content": "[You've used many steps. Answer now with what you have.]"})
        resp = await llm.chat(messages, None if last else schemas, max_tokens=config.LLM_REPLY_TOKENS)
        if not resp.tool_calls:
            faked = _strip_receipts(resp.content) != (resp.content or "").rstrip()
            reply, truncated = _ECHO.sub("", _strip_receipts(resp.content)), resp.truncated
            done = bool(receipts or waiting)
            nudge = None if last or nudged or done else _unbacked(reply, text, schemas, called)
            if faked and not done and not nudge and not last and not nudged and schemas:
                nudge = _CLAIM_NUDGE  # it wrote its own receipt lines instead of calling a tool
            if not nudge:
                break
            # Small models often promise to do something later, or say they saved something, without a tool call.
            nudged = True
            if not config.LLM_STRUCTURED_FALLBACK:
                messages += [{"role": "assistant", "content": reply}, {"role": "user", "content": nudge}]
                continue
            calls, answer, ask = await _decide(messages, schemas)
            if not calls:
                reply = _ECHO.sub("", _strip_receipts(answer)) or reply
                break
            print(f"[agent] no tool was called for {text[:60]!r}; the forced decision picked "
                  f"{', '.join(c['name'] for c in calls)}")
            called = True
            messages += [ask, {"role": "assistant", "content": "", "tool_calls": calls}]
            await _run_calls(calls, messages, schemas, ctx, receipts, waiting)
            continue
        called = True
        messages.append({"role": "assistant", "content": resp.content, "tool_calls": resp.tool_calls})
        await _run_calls(resp.tool_calls, messages, schemas, ctx, receipts, waiting)
    if truncated and reply:
        reply += " … (cut off: ask me to continue)"
    fallback = "Done." if receipts else "That's waiting for your OK." if waiting else \
        "Hmm, I didn't get an answer together. Could you try again?"
    reply = await style.finish(ctx.mode, reply or fallback)
    # Ground truth from the code, not the model: what was actually changed this turn.
    # "-# " renders as small grey subtext in Discord.
    if receipts or waiting:
        reply += "\n" + "\n".join([f"-# ✔ {r}" for r in receipts] + [f"-# ⏳ {w}" for w in waiting])
    elif schemas and not _PRELOGGED.match(text) and (_CLAIM.search(reply) or (wants_action(text) and _CLAIM_WEAK.search(reply))):
        reply += "\n" + _UNSAVED  # it still claims a change no tool made: say so rather than let it stand
    db.add_message("user", text if ctx.is_owner else f"({ctx.speaker or 'someone'} says) {text}", ctx.conversation)
    db.add_message("assistant", reply, ctx.conversation, tools=ctx.extra.pop("trace", None))
    return reply


async def warm_up() -> str:
    """Check the model backend and load the model. Returns a status line."""
    return await llm.status()


def describe_budget(ctx: ToolContext | None = None) -> str:
    """Where the context window goes (for !status)."""
    ctx = ctx or ToolContext()
    tools = REGISTRY.available(ctx)
    t = llm.tokens(json.dumps([x.schema() for x in tools]))
    return (f"context {config.LLM_CONTEXT} tokens: ~{t} for {len(tools)} tools, "
            f"{config.LLM_REPLY_TOKENS} reserved for the reply, the rest for instructions, memory and history")

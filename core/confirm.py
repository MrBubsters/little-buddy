"""Human-in-the-loop gate: high-impact tool calls wait for the owner's explicit yes.

A tool declares when it needs confirming:

    @tool(writes=True, confirm=lambda args, ctx: f"Merge PR {args['ticket']}" if ... else None)

When the model calls it, nothing happens yet: the call is stored here as a pending action and the
front-end asks the owner (Discord: Confirm / Cancel buttons; anywhere: `!confirm <n>` / `!deny <n>`,
or just answering "yes" / "no" right after). Only `resolve(id, True)` runs the real tool. Pending
actions live in the database, so a restart doesn't lose them, and they expire after CONFIRM_TTL_MINUTES.
"""
import json
import re
from datetime import datetime, timedelta

import config
from core import db

db.ensure_schema("""
CREATE TABLE IF NOT EXISTS pending_actions(
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    conversation TEXT NOT NULL DEFAULT 'main',
    area TEXT NOT NULL DEFAULT '',
    frontend TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    args TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT
);
""")

PREFIX = "Needs confirmation"
_YES = {"yes", "y", "yep", "yeah", "yup", "confirm", "confirmed", "do it", "go ahead", "go for it", "ok", "okay",
        "approve", "approved", "sure", "please do", "yes please", "proceed", "👍", "✅"}
_NO = {"no", "n", "nope", "nah", "cancel", "deny", "denied", "don't", "dont", "stop", "never mind", "nevermind",
       "abort", "no thanks", "👎", "❌"}


def _ts(dt: datetime | None = None) -> str:
    return (dt or datetime.now(config.TZ).replace(tzinfo=None)).isoformat(timespec="seconds")


def _row(r) -> dict | None:
    if not r:
        return None
    d = dict(r)
    d["args"] = json.loads(d["args"] or "{}")
    return d


def request(tool: str, args: dict, ctx, summary: str) -> dict:
    """Store a pending action (re-using an identical one that's still waiting) and return it."""
    expire()
    blob = json.dumps(args, sort_keys=True, default=str)
    conversation = getattr(ctx, "conversation", "main")
    same = db.conn.execute("SELECT * FROM pending_actions WHERE status='pending' AND tool=? AND args=? AND conversation=?",
                           (tool, blob, conversation)).fetchone()
    if same:
        action = _row(same)
    else:
        now = datetime.now(config.TZ).replace(tzinfo=None)
        cur = db.conn.execute(
            "INSERT INTO pending_actions(created_at,expires_at,conversation,area,frontend,tool,args,summary)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (_ts(now), _ts(now + timedelta(minutes=config.CONFIRM_TTL_MINUTES)), conversation,
             getattr(ctx, "area", "") or "", getattr(ctx, "frontend", "") or "", tool, blob, summary))
        db.conn.commit()
        action = get(cur.lastrowid)
        db.audit("confirm:requested", {"id": action["id"], "tool": tool, "args": args}, summary,
                 conversation=conversation, actor=getattr(ctx, "speaker", ""))
    extra = getattr(ctx, "extra", None)
    if isinstance(extra, dict):
        asked = extra.setdefault("pending", [])
        if all(a["id"] != action["id"] for a in asked):
            asked.append(action)
    return action


def get(action_id: int) -> dict | None:
    return _row(db.conn.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone())


def pending(conversation: str | None = None) -> list[dict]:
    expire()
    sql, args = "SELECT * FROM pending_actions WHERE status='pending'", []
    if conversation is not None:
        sql, args = sql + " AND conversation=?", [conversation]
    return [_row(r) for r in db.conn.execute(sql + " ORDER BY id", args)]


def expire() -> None:
    db.conn.execute("UPDATE pending_actions SET status='expired' WHERE status='pending' AND expires_at < ?", (_ts(),))
    db.conn.commit()


def prompt_text(action: dict) -> str:
    """The question as plain text (front-ends without buttons show this)."""
    return (f"🔐 **Confirm #{action['id']}:** {action['summary']}\n"
            f"-# `!confirm {action['id']}` to go ahead · `!deny {action['id']}` to cancel · nothing happens until you do")


async def resolve(action_id: int, approve: bool, actor: str = "") -> str:
    """Run (or drop) a pending action. Returns the text to show the owner."""
    from core.tools import REGISTRY, ToolContext
    expire()
    a = get(action_id)
    if not a:
        return f"Error: no pending action #{action_id}."
    if a["status"] != "pending":
        return f"Action #{action_id} was already {a['status']}."
    # Claim it first, so a double click (or a button plus `!confirm`) can never run it twice.
    cur = db.conn.execute("UPDATE pending_actions SET status=? WHERE id=? AND status='pending'",
                          ("running" if approve else "cancelled", action_id))
    db.conn.commit()
    if not cur.rowcount:
        return f"Action #{action_id} was already handled."
    if not approve:
        db.audit("confirm:denied", {"id": action_id, "tool": a["tool"]}, a["summary"], conversation=a["conversation"],
                 actor=actor)
        return f"🚫 Cancelled: {a['summary']}"
    ctx = ToolContext(conversation=a["conversation"], area=a["area"], frontend=a["frontend"] or "discord",
                      speaker=actor, is_owner=True, extra={"confirmed": True})
    result = await REGISTRY.run(a["tool"], a["args"], ctx)
    ok = not result.startswith("Error")
    db.conn.execute("UPDATE pending_actions SET status=?, result=? WHERE id=?",
                    ("confirmed" if ok else "failed", result[:2000], action_id))
    db.conn.commit()
    db.audit("confirm:approved", {"id": action_id, "tool": a["tool"], "args": a["args"]}, result, ok,
             conversation=a["conversation"], actor=actor)
    return ("✅ " if ok else "⚠️ ") + result


async def try_text_reply(text: str, conversation: str, actor: str = "") -> str | None:
    """"yes" / "no" right after a question answers it. None when the message isn't such an answer.

    Only when exactly one action is waiting in this conversation and it was asked in the last 15 minutes,
    so a stray "ok" hours later never triggers something."""
    word = re.sub(r"[.!\s]+$", "", text.strip().lower())
    if word not in _YES and word not in _NO:
        return None
    waiting = pending(conversation)
    if len(waiting) != 1:
        return None
    a = waiting[0]
    age = datetime.now(config.TZ).replace(tzinfo=None) - datetime.fromisoformat(a["created_at"])
    if age > timedelta(minutes=15):
        return None
    return await resolve(a["id"], word in _YES, actor)

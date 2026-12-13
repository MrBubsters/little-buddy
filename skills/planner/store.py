"""Planner storage: items (events, deadlines, tasks, reminders) and the Google Calendar mirror."""
import difflib
import re
from datetime import datetime, timedelta

import config
from core import db
from core.db import conn, fmt, now, parse, pretty

KINDS = ("event", "deadline", "task", "reminder")
CATEGORIES = ("work", "social", "personal")
RECURRENCES = tuple(r for r in db.RECURRENCES if r != "hourly")
CATEGORY_ICONS = {"work": "💼", "social": "🎉", "personal": "🏠"}

db.ensure_schema("""
CREATE TABLE IF NOT EXISTS items(
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'task',
    title TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'personal',
    due_at TEXT,
    remind_at TEXT,
    recurrence TEXT NOT NULL DEFAULT 'none',
    done INTEGER NOT NULL DEFAULT 0,
    reminded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
""")
db.add_column("items", "deleted_at", "TEXT")  # soft delete: deleted items can be restored
db.add_column("items", "gcal_id", "TEXT")
db.add_column("items", "all_day", "INTEGER NOT NULL DEFAULT 0")
db.add_column("items", "done_at", "TEXT")
db.add_column("items", "end_at", "TEXT")  # when a synced event ends; NULL = treated as ending at due_at
conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_items_gcal ON items(gcal_id)")
conn.commit()
# A reminder held back to a later time (work items on a day off). remind_at stays the item's own reminder
# time, which is what the next occurrence of a recurring item is worked out from.
db.add_column("items", "postponed_until", "TEXT")
db.add_column("items", "anchor_day", "INTEGER")  # day of month a monthly/yearly item was set for (see db.shift)

WORK_DAYS = set(db.parse_days(config.WORK_DAYS))


def is_work_day(dt: datetime | None = None) -> bool:
    return (dt or now()).weekday() in WORK_DAYS


def next_work_start(dt: datetime | None = None) -> datetime:
    """Next work day at DIGEST_TIME (where postponed work reminders land)."""
    dt = dt or now()
    h, m = map(int, config.DIGEST_TIME.split(":"))
    d = dt + timedelta(days=1)
    while d.weekday() not in WORK_DAYS:
        d += timedelta(days=1)
    return d.replace(hour=h, minute=m, second=0, microsecond=0)


def _default_remind(due: datetime | None, kind: str) -> datetime | None:
    if not due:
        return None
    lead = 0 if kind == "reminder" else config.REMIND_LEAD_MINUTES
    return due - timedelta(minutes=lead)


def add_item(title, kind="task", due_at=None, remind_at=None, recurrence="none",
             category="personal", notes="", all_day=False) -> dict:
    kind = kind if kind in KINDS else "task"
    recurrence = recurrence if recurrence in RECURRENCES else "none"
    due = parse(due_at)
    if all_day and due:
        due = due.replace(hour=23, minute=59)  # all-day: not overdue until the day ends
    remind = parse(remind_at) or (None if all_day else _default_remind(due, kind))
    cur = conn.execute(
        "INSERT INTO items(kind,title,notes,category,due_at,remind_at,recurrence,all_day,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (kind, title, notes or "", category or "personal", fmt(due), fmt(remind), recurrence,
         int(bool(all_day and due)), fmt(now())),
    )
    conn.commit()
    return get_item(cur.lastrowid)


def get_item(item_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    return dict(row) if row else None


def update_item(item_id: int, **fields) -> dict | None:
    item = get_item(item_id)
    if not item:
        return None
    allowed = {"title", "kind", "notes", "category", "due_at", "remind_at", "recurrence"}
    changes = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "due_at" in changes:
        raw = str(changes["due_at"]).strip()
        due = parse(raw)
        kind = changes.get("kind", item["kind"])
        if len(raw) == 10 and kind == "event":
            due, default_remind, changes["all_day"] = due.replace(hour=23, minute=59), None, 1
        else:
            default_remind, changes["all_day"] = _default_remind(due, kind), 0
        changes["due_at"] = fmt(due)
        changes["end_at"] = None  # the old end no longer fits; the next calendar sync reads the new one
        if "remind_at" not in changes:
            changes["remind_at"] = fmt(default_remind)
    if "remind_at" in changes:
        changes["remind_at"] = fmt(parse(changes["remind_at"]))
        changes["reminded"] = 0
    if not changes:
        return item
    cols = ", ".join(f"{k}=?" for k in changes)
    conn.execute(f"UPDATE items SET {cols} WHERE id=?", (*changes.values(), item_id))
    conn.commit()
    return get_item(item_id)


def _next_occurrence(item: dict, due: datetime | None, remind: datetime | None,
                     anchor: int) -> tuple[datetime | None, datetime | None]:
    """(due, remind) one occurrence later. The reminder keeps its lead before the due time (one set for
    after the due time was for that occurrence only: the next gets the default); an item with only a
    reminder recurs on the reminder itself."""
    if not due:
        return None, db.shift(remind, item["recurrence"], anchor)
    later = db.shift(due, item["recurrence"], anchor)
    if not remind:
        return later, None
    return later, later - (due - remind) if remind <= due else _default_remind(later, item["kind"])


def _is_superseded(item: dict, due: datetime | None, remind: datetime | None, anchor: int, cur: datetime) -> bool:
    """Has this occurrence of a recurring item given way to the next one? An event does once it has started.
    Anything else stays current (and shows as overdue) until the day of its next occurrence begins, or that
    occurrence's reminder comes up, whichever is first."""
    if not (due or remind) or (remind and remind > cur):
        return False
    if due and item["kind"] == "event":
        return due < cur
    next_due, next_remind = _next_occurrence(item, due, remind, anchor)
    starts = [next_due.replace(hour=0, minute=0)] if next_due else []
    return min(starts + ([next_remind] if next_remind else [])) <= cur


def roll_forward(item: dict, is_finished: bool = True) -> dict:
    """Move a recurring item on to the occurrence that is current now: the one after this one when
    `is_finished` (it was completed, or its reminder was all there is to it), and past every occurrence
    that has already given way to a later one (see _is_superseded)."""
    due, remind = parse(item["due_at"]), parse(item["remind_at"])
    if not (due or remind) or item["recurrence"] not in RECURRENCES[1:]:
        return item
    cur = now()
    anchor = db.resolve_anchor_day(due or remind, item.get("anchor_day"))
    is_moved = False
    while is_finished or _is_superseded(item, due, remind, anchor, cur):
        due, remind = _next_occurrence(item, due, remind, anchor)
        is_finished, is_moved = False, True
    if not is_moved:
        return item
    conn.execute("UPDATE items SET due_at=?, remind_at=?, reminded=0, postponed_until=NULL, anchor_day=? WHERE id=?",
                 (fmt(due), fmt(remind), anchor, item["id"]))
    conn.commit()
    return get_item(item["id"])


def roll_passed() -> None:
    """Move every open recurring item whose occurrence has passed on to its current one (run every tick)."""
    for row in conn.execute("SELECT * FROM items WHERE done=0 AND deleted_at IS NULL AND recurrence<>'none'").fetchall():
        roll_forward(dict(row), is_finished=False)


def complete_item(item_id: int) -> dict | None:
    item = get_item(item_id)
    if not item:
        return None
    if item["recurrence"] != "none" and item["due_at"]:
        return roll_forward(item)
    conn.execute("UPDATE items SET done=1, done_at=? WHERE id=?", (fmt(now()), item_id))
    conn.commit()
    return get_item(item_id)


def done_since(since: datetime) -> list[dict]:
    """Items completed at or after `since`, oldest first."""
    rows = conn.execute("SELECT * FROM items WHERE done=1 AND deleted_at IS NULL AND done_at >= ? ORDER BY done_at", (fmt(since),))
    return [dict(r) for r in rows]


def events_between(start: datetime, end: datetime) -> list[dict]:
    """Events that overlap [start, end): a trip that began before `start` and is still going counts."""
    rows = conn.execute("SELECT * FROM items WHERE kind='event' AND deleted_at IS NULL AND COALESCE(end_at, due_at) >= ?"
                        " AND due_at < ? ORDER BY due_at",
                        (fmt(start), fmt(end)))
    return [dict(r) for r in rows]


_FILLER = set("""the a an and or of to for on in at with my our is was it this that be done did finished
completed complete finish wrapped up off ticket task item""".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _FILLER and (len(w) > 2 or w.isdigit())}


def _same(a: str, b: str) -> bool:
    """Two words that mean the same to a person: 'dev'/'development', 'link'/'links', 'edgecase'/'edgecases',
    a one-letter typo in a longer word."""
    if a == b:
        return True
    if a.isdigit() or b.isdigit():
        return False
    short, long = sorted((a, b), key=len)
    if len(short) >= 3 and long.startswith(short):
        return True
    return len(short) >= 5 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.84


def _overlap(want: set[str], have: set[str]) -> int:
    return sum(1 for w in want if any(_same(w, h) for h in have))


def find_open(ref) -> list[dict]:
    """Items matching `ref`: an id ('#12', '12', 12) or words from an open item's title or notes
    ('the demo', 'go links', 'PRX-558', 'setup linux desktop for dev'). Wording doesn't have to be exact.
    One entry = a match; several = ambiguous, best first."""
    ref = str(ref).strip().strip("\"'“”‘’")
    m = re.fullmatch(r"(?:(?:item|task|reminder|event|deadline|number|no\.?|id)\s*)?#?\s*(\d+)", ref, re.I)
    if m:
        item = get_item(int(m[1]))
        return [item] if item and not item.get("deleted_at") else []
    m = re.match(r"#(\d+)\b", ref)  # "#12 Buy stamps": the id wins over the words after it
    if m:
        item = get_item(int(m[1]))
        if item and not item.get("deleted_at"):
            return [item]
    want = _words(ref)
    if not want:
        return []
    squashed = re.sub(r"[^a-z0-9]", "", ref.lower())
    scored = []
    for r in conn.execute("SELECT * FROM items WHERE done=0 AND deleted_at IS NULL"):
        title, notes = _words(r["title"]), _words(r["notes"] or "")
        score = _overlap(want, title) + 0.5 * _overlap(want - title, notes - title)
        flat_title = re.sub(r"[^a-z0-9]", "", r["title"].lower())
        if ref.lower() in r["title"].lower() or (len(squashed) >= 4 and squashed in flat_title):
            score += len(want)  # the whole phrase appears in the title ("setup" matches "Set up")
        if score >= max(1.0, len(want) / 2):
            scored.append((score, dict(r)))
    scored.sort(key=lambda s: -s[0])
    if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return [scored[0][1]]  # a clear winner
    return [item for score, item in scored if score == scored[0][0]]


def find_done(ref) -> dict | None:
    """A finished item an id or title points at (so "close 14" twice says "already done" instead of "not found")."""
    ref = str(ref).strip()
    m = re.fullmatch(r"#?\s*(\d+)", ref)
    if m:
        item = get_item(int(m[1]))
        return item if item and item["done"] and not item.get("deleted_at") else None
    want = _words(ref)
    if not want:
        return None
    for r in conn.execute("SELECT * FROM items WHERE done=1 AND deleted_at IS NULL ORDER BY done_at DESC LIMIT 200"):
        if _overlap(want, _words(r["title"])) >= max(1, len(want) * 0.75):
            return dict(r)
    return None


def find_duplicate(title: str, kind: str, due_at: str | None) -> dict | None:
    """An open item that is the same thing (same title, kind and time), so a repeated request doesn't add it twice."""
    flat = lambda x: re.sub(r"[^a-z0-9]", "", (x or "").lower())  # noqa: E731
    for r in conn.execute("SELECT * FROM items WHERE done=0 AND deleted_at IS NULL AND kind=?", (kind,)):
        if flat(r["title"]) == flat(title) and (r["due_at"] or None) == (due_at or None):
            return dict(r)
    return None


def relative(ts: str | None) -> str:
    """'today', 'tomorrow', 'in 3 days', '2 days ago': so the model never has to work out past vs future."""
    if not ts:
        return ""
    days = (parse(ts).date() - now().date()).days
    return {0: "today", 1: "tomorrow", -1: "yesterday"}.get(
        days, f"in {days} days" if days > 0 else f"{-days} days ago")


def delete_item(item_id: int) -> bool:
    """Move an item to the trash (restore_item brings it back)."""
    cur = conn.execute("UPDATE items SET deleted_at=? WHERE id=? AND deleted_at IS NULL", (fmt(now()), item_id))
    conn.commit()
    return cur.rowcount > 0


def restore_item(item_id: int) -> dict | None:
    conn.execute("UPDATE items SET deleted_at=NULL WHERE id=?", (item_id,))
    conn.commit()
    return get_item(item_id)


def list_deleted(limit: int = 10) -> list[dict]:
    rows = conn.execute("SELECT * FROM items WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


def list_items(days_ahead: int = 7, category: str | None = None, include_done=False,
               exclude_category: str | None = None) -> list[dict]:
    """Open items that are overdue, due within `days_ahead`, or have no date."""
    end = fmt(now() + timedelta(days=days_ahead))
    # Events that have ended are simply over (one with no end is over once it starts); only
    # tasks/deadlines/reminders can be overdue.
    sql = ("SELECT * FROM items WHERE deleted_at IS NULL AND (due_at IS NULL OR due_at <= ?)"
           " AND NOT (kind='event' AND COALESCE(end_at, due_at) < ?)")
    args: list = [end, fmt(now())]
    if not include_done:
        sql += " AND done=0"
    if category:
        sql += " AND category=?"
        args.append(category)
    if exclude_category:
        sql += " AND category<>?"
        args.append(exclude_category)
    sql += " ORDER BY due_at IS NULL, due_at"
    return [dict(r) for r in conn.execute(sql, args)]


def due_reminders() -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM items WHERE done=0 AND deleted_at IS NULL AND reminded=0 AND remind_at IS NOT NULL AND remind_at <= ?"
        " AND (postponed_until IS NULL OR postponed_until <= ?)",
        (fmt(now()), fmt(now())),
    )
    return [dict(r) for r in rows]


def postpone_reminder(item: dict, until: datetime) -> None:
    """Hold an item's reminder back until `until`. remind_at is left alone: for a recurring item it is what
    the next occurrence's reminder is worked out from."""
    conn.execute("UPDATE items SET postponed_until=? WHERE id=?", (fmt(until), item["id"]))
    conn.commit()


def mark_reminded(item: dict) -> None:
    """Record that the current occurrence's reminder went out. A dated recurring item keeps its due date
    until it is completed or passes (see roll_forward); one that is only a reminder moves on to its next ping."""
    if item["recurrence"] != "none" and not item["due_at"]:
        roll_forward(item)
    else:
        conn.execute("UPDATE items SET reminded=1, postponed_until=NULL WHERE id=?", (item["id"],))
        conn.commit()


def describe(item: dict) -> str:
    when = pretty(item["due_at"])
    if item.get("all_day") and item["due_at"]:
        when = when[:10] + " (all day)"
    if item["due_at"]:
        when += f" ({relative(item['due_at'])})"
    if item.get("end_at") and item["due_at"] and item["end_at"][:10] > item["due_at"][:10]:
        when += " until " + (pretty(item["end_at"])[:10] if item.get("all_day") else pretty(item["end_at"]))
    icon = CATEGORY_ICONS.get(item["category"], "")
    s = f"{icon} #{item['id']} [{item['kind']}/{item['category']}] {item['title']} — {when}"
    if item.get("gcal_id"):
        s += " 📆"
    # Show the ping time when it isn't simply the default lead before the due time.
    due = parse(item["due_at"])
    ping = max(item["remind_at"], item.get("postponed_until") or "") if item.get("remind_at") else None
    if ping and not item.get("reminded") and fmt(_default_remind(due, item["kind"])) != ping:
        s += f" ⏰ {pretty(ping)}"
    if item["recurrence"] != "none":
        s += f" (repeats {item['recurrence']})"
    if item["done"]:
        s += " ✅" + (f" done {pretty(item['done_at'])[:10]} ({relative(item['done_at'])})" if item.get("done_at") else "")
    if item["notes"]:
        s += f" — {item['notes']}"
    return s


# ---------- Google Calendar mirror ----------
def upsert_gcal(ev: dict) -> None:
    """Insert/update a synced event. ev: gcal_id, title, due_at, end_at|None, all_day, notes, category|None.
    Keeps local-only state (done, custom remind_at) unless the event time changed. Caller commits."""
    row = conn.execute("SELECT * FROM items WHERE gcal_id=?", (ev["gcal_id"],)).fetchone()
    due = parse(ev["due_at"])
    remind = None if ev["all_day"] else _default_remind(due, "event")
    past = int(due < now())
    if row is None:
        conn.execute(
            "INSERT INTO items(kind,title,notes,category,due_at,end_at,remind_at,all_day,reminded,gcal_id,created_at)"
            " VALUES('event',?,?,?,?,?,?,?,?,?,?)",
            (ev["title"], ev["notes"], ev["category"] or "personal", fmt(due), ev.get("end_at"), fmt(remind),
             int(ev["all_day"]), past, ev["gcal_id"], fmt(now())),
        )
        return
    # Google owns title/notes/end/recurrence for synced events (each occurrence is its own row).
    conn.execute("UPDATE items SET title=?, notes=?, end_at=?, category=COALESCE(?,category), recurrence='none'"
                 " WHERE id=?", (ev["title"], ev["notes"], ev.get("end_at"), ev["category"], row["id"]))
    if row["due_at"] != fmt(due) or row["all_day"] != int(ev["all_day"]):
        conn.execute("UPDATE items SET due_at=?, remind_at=?, all_day=?, reminded=? WHERE id=?",
                     (fmt(due), fmt(remind), int(ev["all_day"]), past, row["id"]))


def prune_gcal(seen: set[str], start: str, end: str) -> int:
    """Delete synced items overlapping (start, end) that no longer exist in Google Calendar. Both bounds are strict,
    like Google's own window (an event is listed only if it ends after timeMin and starts before timeMax), so an
    event on the edge that Google left out is not mistaken for a deleted one."""
    rows = conn.execute("SELECT id, gcal_id FROM items WHERE gcal_id IS NOT NULL AND COALESCE(end_at, due_at) > ?"
                        " AND due_at < ?", (start, end)).fetchall()
    gone = [(r["id"],) for r in rows if r["gcal_id"] not in seen]
    conn.executemany("DELETE FROM items WHERE id=?", gone)
    conn.commit()
    return len(gone)


def unsynced_events() -> list[dict]:
    """Open, dated, upcoming local events that never made it to Google Calendar."""
    rows = conn.execute(
        "SELECT * FROM items WHERE kind='event' AND gcal_id IS NULL AND done=0 AND deleted_at IS NULL AND due_at >= ?",
        (fmt(now()),),
    )
    return [dict(r) for r in rows]


def set_gcal_id(item_id: int, event_id: str) -> None:
    conn.execute("UPDATE items SET gcal_id=? WHERE id=?", (event_id, item_id))
    conn.commit()


def find_gcal(event_id: str) -> dict | None:
    """Find a synced item by event id, or the first instance of a recurring event."""
    row = conn.execute(
        "SELECT * FROM items WHERE gcal_id=? OR substr(gcal_id,1,?)=? ORDER BY due_at LIMIT 1",
        (event_id, len(event_id) + 1, event_id + "_"),
    ).fetchone()
    return dict(row) if row else None

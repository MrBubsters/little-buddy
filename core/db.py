"""Shared SQLite connection, time helpers, chat history and key/value meta.

Skills own their own tables: call `ensure_schema()` with CREATE statements and
`add_column()` for migrations, at import time.
"""
import calendar
import json
import os
import re
import sqlite3
from datetime import datetime, time, timedelta

import config

FMT = "%Y-%m-%dT%H:%M"
RECURRENCES = ("none", "hourly", "daily", "weekdays", "weekly", "monthly", "yearly")

os.makedirs(os.path.dirname(os.path.abspath(config.DB_PATH)), exist_ok=True)
conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, timeout=10)
conn.row_factory = sqlite3.Row
# WAL keeps readers (dashboards, backups, a second process) from blocking the bot's writes, and
# survives a crash mid-write. If another process holds the file right now the switch is skipped
# and happens on the next start.
try:
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
except sqlite3.Error as e:  # pragma: no cover - depends on the filesystem
    print(f"[db] could not switch to WAL mode: {e!r}")


def ensure_schema(sql: str) -> None:
    conn.executescript(sql)
    conn.commit()


def columns(table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def add_column(table: str, name: str, decl: str) -> None:
    if name not in columns(table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        conn.commit()


ensure_schema("""
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, role TEXT NOT NULL, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
""")
ensure_schema("""
CREATE TABLE IF NOT EXISTS audit_log(
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    conversation TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
""")
add_column("messages", "conversation", "TEXT NOT NULL DEFAULT 'main'")
add_column("messages", "created_at", "TEXT")
add_column("messages", "tools", "TEXT")  # JSON: the tool calls behind an assistant reply (see agent.build_messages)
conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation, id)")
conn.commit()


# ---------- time helpers ----------
def now() -> datetime:
    return datetime.now(config.TZ).replace(tzinfo=None, second=0, microsecond=0)


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_UNITS = {"m": "minutes", "min": "minutes", "mins": "minutes", "minute": "minutes", "minutes": "minutes",
          "h": "hours", "hr": "hours", "hrs": "hours", "hour": "hours", "hours": "hours",
          "d": "days", "day": "days", "days": "days", "w": "weeks", "wk": "weeks", "wks": "weeks",
          "week": "weeks", "weeks": "weeks", "month": "months", "months": "months"}
_NUMS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
         "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30,
         "forty-five": 45, "sixty": 60, "ninety": 90, "a couple": 2, "a couple of": 2, "couple": 2,
         "couple of": 2, "a few": 3, "few": 3, "half a": 0.5, "half an": 0.5}
_QTY = r"(\d+(?:\.\d+)?|half an?|a couple(?: of)?|couple(?: of)?|a few|few|an?|one|two|three|four|five|six|seven|" \
       r"eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty-five|sixty|ninety)"
_UNIT = r"(minutes?|mins?|hours?|hrs?|days?|weeks?|wks?|months?|m|h|d|w)"
_REL = re.compile(rf"\b(?:in|after)\s+(?:about\s+|another\s+)?{_QTY}\s*{_UNIT}\b(\s+and\s+a\s+half)?"
                  rf"|\b{_QTY}\s*{_UNIT}\s+from\s+now\b")
_MONTH = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|" \
         r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
_WDAY = r"(monday|mon|tuesday|tues|tue|wednesday|weds|wed|thursday|thurs|thur|thu|friday|fri|saturday|sat|sunday|sun)"
# Parts of the day people say instead of a clock time, and the hour they usually mean.
_DAYPARTS = {"noon": (12, 0), "midday": (12, 0), "lunchtime": (12, 0), "lunch": (12, 0), "midnight": (0, 0),
             "morning": (9, 0), "afternoon": (14, 0), "evening": (18, 0), "tonight": (20, 0), "night": (20, 0),
             "end of the day": (17, 0), "end of day": (17, 0), "eod": (17, 0), "cob": (17, 0)}
_DAYPART = re.compile(r"\b(" + "|".join(re.escape(k) for k in _DAYPARTS) + r")\b")
_FILLER = {"on", "at", "the", "of", "this", "in", "for", "a", "to", "day", "time", "local", "by", "due", "until",
           "before", "around", "about", "sharp", "coming", "every", "each", "starting", "from", "and", "is", "it",
           "date", "week", "s"}
WHEN_HELP = "'YYYY-MM-DD HH:MM', 'YYYY-MM-DD', or words like 'friday 17:00', 'tomorrow 9am', 'dec 18 7pm', 'in 2 hours'"


def _add_months(d, months: int):
    y, m = d.year + (d.month - 1 + months) // 12, (d.month - 1 + months) % 12 + 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def normalize(ts: str) -> str:
    """Turn a time the model or user wrote into 'YYYY-MM-DD HH:MM' (or 'YYYY-MM-DD' if no time was given).

    Small models are unreliable at calendar arithmetic and at sticking to one format, so tools accept
    whatever they pass on: "friday 5pm", "next monday", "tomorrow at 9", "in 2 hours", "Thu Dec 03 18:00",
    "Friday 2026-12-04 3:00 PM", "December 18 at 7", "12/18 7pm", "end of month", "tomorrow morning".
    The date math happens here. Anything that can't be read with confidence raises ValueError (the
    model sees the message and retries) rather than being guessed.
    """
    s = str(ts).strip()
    try:
        dt = datetime.fromisoformat(s.replace(" ", "T").replace("Z", "+00:00"))
        if dt.tzinfo:
            dt = dt.astimezone(config.TZ).replace(tzinfo=None)
        if len(s) <= 10 and ":" not in s:
            return dt.date().isoformat()
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        pass
    n = now()
    low = re.sub(r"[,@()\[\]]+|\bo'?clock\b", " ", s.lower())
    low = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", low)             # 3rd -> 3
    low = re.sub(r"\b([ap])\.\s?m\.?", r"\1m", low)                # p.m. -> pm
    low = re.sub(r"\s+", " ", low).strip()

    def take(m) -> None:
        nonlocal low
        low = (low[:m.start()] + " " + low[m.end():]).strip()

    # --- "in 2 hours", "in a couple of days", "90 minutes from now", "in an hour and a half" ---
    day = hour = minute = None
    m = _REL.search(low)
    if m:
        qty_s, unit_s = (m[1], m[2]) if m[1] else (m[4], m[5])
        qty = _NUMS[qty_s] if qty_s in _NUMS else float(qty_s)
        if m[3]:
            qty += 0.5
        unit = _UNITS[unit_s]
        take(m)
        if unit == "months":
            when = datetime.combine(_add_months(n.date(), int(qty)), n.time())
        else:
            when = n + timedelta(**{unit: qty})
        day = when.date()
        if unit in ("minutes", "hours") or not low:
            hour, minute = when.hour, when.minute   # an exact moment; "in 3 days" keeps the time of day too
        if unit in ("minutes", "hours"):
            low = " ".join(w for w in low.split() if w not in _FILLER)
            if low:
                raise ValueError(f"Couldn't understand the time '{ts}'. Use {WHEN_HELP}.")
            return when.strftime("%Y-%m-%d %H:%M")

    # --- clock time: "3pm", "3:30 pm", "15:00", "at 5", plus "morning", "noon", "tonight", "eod" ---
    explicit = False
    m = re.search(r"\b(?:at\s+)?(\d{1,2})(?:[:.](\d{2}))?\s*([ap])m?\b", low)
    if m:
        h, mi = int(m[1]), int(m[2] or 0)
        if not (1 <= h <= 12 and mi < 60):
            raise ValueError(f"'{ts}' isn't a valid time of day.")
        hour, minute, explicit = h % 12 + (12 if m[3] == "p" else 0), mi, True
        take(m)
    else:
        m = re.search(r"\b(?:at\s+)?(\d{1,2}):(\d{2})(?::\d{2})?\b", low)
        if m:
            hour, minute, explicit = int(m[1]), int(m[2]), True
            if not (hour < 24 and minute < 60):
                raise ValueError(f"'{ts}' isn't a valid time of day.")
            take(m)
    bare = None
    if not explicit:
        m = re.search(r"\bat\s+(\d{1,2})\b(?!\s*[/-])", low)
        if m:
            bare = int(m[1])
            if not 0 <= bare < 24:
                raise ValueError(f"'{ts}' isn't a valid time of day.")
            take(m)
    part = None
    m = _DAYPART.search(low)
    if m:
        part = m[1]
        take(m)
    if bare is not None:
        late = part in ("afternoon", "evening", "tonight", "night")
        # "at 5": people mean 5 pm for 1-7 (and for anything before 12 when they said evening/tonight).
        hour = bare + (12 if (1 <= bare <= 7 and part != "morning") or (late and bare < 12) else 0)
        minute = 0
    elif part and hour is None:
        hour, minute = _DAYPARTS[part]
    elif part in ("afternoon", "evening", "tonight", "night") and explicit and hour < 12 and \
            not re.search(r"\d\s*am?\b", s.lower()):
        hour += 12  # "tonight 8:30"
    if part == "tonight" and day is None:
        day = n.date()

    # --- the date ---
    weekday = prefix = None
    m = re.search(rf"\b(?:(this|next|on)\s+)?{_WDAY}\b", low)
    if m:
        prefix, weekday = m[1], next(i for i, w in enumerate(_WEEKDAYS) if w.startswith(m[2][:3]))
        take(m)
    explicit_date = None
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", low)
    if m:
        explicit_date = (int(m[1]), int(m[2]), int(m[3]))
        take(m)
    if not explicit_date:
        m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\b", low)
        if m:
            year = int(m[3]) if m[3] else None
            explicit_date = (year + 2000 if year is not None and year < 100 else year, int(m[1]), int(m[2]))
            take(m)
    if not explicit_date:
        m = re.search(rf"\b{_MONTH}\s+(\d{{1,2}})(?:\s+(\d{{4}}))?\b", low)
        if m:
            explicit_date = (int(m[3]) if m[3] else None, _MONTHS.index(m[1][:3]) + 1, int(m[2]))
            take(m)
        else:
            m = re.search(rf"\b(\d{{1,2}})\s+(?:of\s+)?{_MONTH}(?:\s+(\d{{4}}))?(?=\s|$)", low)
            if m:
                explicit_date = (int(m[3]) if m[3] else None, _MONTHS.index(m[2][:3]) + 1, int(m[1]))
                take(m)
    if explicit_date:
        y, mo, d = explicit_date
        try:
            if y:
                day = datetime(y, mo, d).date()
            else:
                # No year: the one where the weekday (if given) matches, else the next time it comes around.
                options = [datetime(yy, mo, d).date() for yy in (n.year, n.year + 1, n.year - 1)
                           if not (mo == 2 and d == 29 and not calendar.isleap(yy))]
                if weekday is not None:
                    options = [o for o in options if o.weekday() == weekday] or options[:1]
                    day = min(options, key=lambda o: abs((o - n.date()).days))
                else:
                    day = next((o for o in options[:2] if o >= n.date()), options[0])
        except (ValueError, IndexError):
            raise ValueError(f"'{ts}' isn't a real date.") from None
        if weekday is not None and day.weekday() != weekday:
            raise ValueError(f"'{ts}' doesn't add up: {day.isoformat()} is a {_WEEKDAYS[day.weekday()].capitalize()}, "
                             f"not a {_WEEKDAYS[weekday].capitalize()}. Check the calendar and pass the right date.")
    else:
        m = re.search(r"\b(day after tomorrow|tomorrow|tmrw|tmr|tomm?orow|today|now|next week|next month|"
                      r"this weekend|next weekend|weekend|end of (?:the )?week|eow|end of (?:the )?month|eom)\b", low)
        word = m[1] if m else None
        if m:
            take(m)
        today = n.date()
        passed = hour is not None and (hour, minute) <= (n.hour, n.minute)
        if weekday is not None:
            ahead = (weekday - n.weekday()) % 7
            if word == "next week":  # "monday next week"
                ahead = 7 - n.weekday() + weekday
            elif ahead == 0 and (prefix == "next" or passed):
                ahead = 7
            day = today + timedelta(days=ahead)
        elif word in ("today", "now"):
            day = today
            if word == "now" and hour is None:
                hour, minute = n.hour, n.minute
        elif word in ("tomorrow", "tmrw", "tmr", "tommorow", "tomorow", "tommorrow"):
            day = today + timedelta(days=1)
        elif word == "day after tomorrow":
            day = today + timedelta(days=2)
        elif word == "next week":
            day = today + timedelta(days=7)
        elif word == "next month":
            day = _add_months(today, 1)
        elif word in ("this weekend", "weekend"):
            day = today + timedelta(days=(5 - n.weekday()) % 7)
        elif word == "next weekend":
            day = today + timedelta(days=(5 - n.weekday()) % 7 + 7)
        elif word in ("end of week", "end of the week", "eow"):
            day = today + timedelta(days=(4 - n.weekday()) % 7)
        elif word in ("end of month", "end of the month", "eom"):
            day = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        elif day is None:
            m = re.search(r"\bthe\s+(\d{1,2})\b", low)   # "the 15th"
            if m and 1 <= int(m[1]) <= 31:
                take(m)
                dom, cand = int(m[1]), today
                for _ in range(3):
                    if dom <= calendar.monthrange(cand.year, cand.month)[1] and cand.replace(day=dom) >= today:
                        day = cand.replace(day=dom)
                        break
                    cand = _add_months(cand.replace(day=1), 1)
            elif hour is not None:
                day = today + timedelta(days=1 if passed else 0)  # "5pm" when it's already 6pm means tomorrow

    left = [w for w in re.findall(r"[a-z0-9']+", low) if w not in _FILLER]
    if day is not None and hour is None and len(left) == 1 and left[0].isdigit() and int(left[0]) < 24:
        bare, left = int(left[0]), []                       # "tomorrow 9", "friday 15"
        hour, minute = bare + (12 if 1 <= bare <= 7 else 0), 0
    if day is None or left:
        raise ValueError(f"Couldn't understand the time '{ts}'. Use {WHEN_HELP}.")
    return day.isoformat() + ("" if hour is None else f" {hour:02d}:{minute:02d}")


def parse(ts: str | None) -> datetime | None:
    """Accept 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM', ISO with tz, or a phrase (see normalize). Date-only -> 09:00."""
    if not ts:
        return None
    ts = normalize(ts).replace(" ", "T")
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo:
        dt = dt.astimezone(config.TZ).replace(tzinfo=None)
    if len(ts) == 10:
        dt = dt.replace(hour=9)
    return dt.replace(second=0, microsecond=0)


def fmt(dt: datetime | None) -> str | None:
    return dt.strftime(FMT) if dt else None


def pretty(ts: str | None) -> str:
    if not ts:
        return "no date"
    return datetime.strptime(ts, FMT).strftime("%a %b %d %H:%M")


DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def parse_days(spec: str) -> tuple[int, ...]:
    return tuple(DAY_NAMES.index(d.strip()[:3].lower()) for d in spec.split(",") if d.strip())


def time_of_day(spec: str) -> time:
    """'HH:MM' (or 'H:MM') as a time, so times of day are compared as times and not as text."""
    hour, minute = spec.split(":")
    return time(int(hour), int(minute))


def resolve_anchor_day(dt: datetime, stored: int | None = None) -> int:
    """The day of month a monthly or yearly series is set for. `stored` is kept while `dt` is still that day
    (or the month's last day standing in for it); once the date has been moved elsewhere, `dt`'s own day counts."""
    if stored and dt.day == min(stored, calendar.monthrange(dt.year, dt.month)[1]):
        return stored
    return dt.day


def shift(dt: datetime, rec: str, anchor_day: int | None = None) -> datetime | None:
    """Next occurrence of `dt` for a recurrence rule (see RECURRENCES).

    Monthly and yearly rules land on `anchor_day` (the day of month the series was set for; `dt`'s own when
    omitted), or on the month's last day when it is shorter: Jan 31 -> Feb 28 -> Mar 31."""
    if rec == "hourly":
        return dt + timedelta(hours=1)
    if rec == "daily":
        return dt + timedelta(days=1)
    if rec == "weekly":
        return dt + timedelta(weeks=1)
    if rec == "weekdays":
        dt += timedelta(days=1)
        while dt.weekday() >= 5:
            dt += timedelta(days=1)
        return dt
    if rec in ("monthly", "yearly"):
        y, m = (dt.year + dt.month // 12, dt.month % 12 + 1) if rec == "monthly" else (dt.year + 1, dt.month)
        return dt.replace(year=y, month=m, day=min(anchor_day or dt.day, calendar.monthrange(y, m)[1]))
    return None


# ---------- chat history (one thread per conversation id: "main", or any id a front-end picks) ----------
def add_message(role: str, content: str, conversation: str = "main", tools: list | None = None) -> None:
    conn.execute("INSERT INTO messages(role,content,conversation,created_at,tools) VALUES(?,?,?,?,?)",
                 (role, content, conversation, fmt(now()), json.dumps(tools, default=str) if tools else None))
    conn.commit()


def recent_messages(n: int, conversation: str = "main", with_tools: bool = False, floor: bool = True) -> list[dict]:
    """The last n messages, oldest first. with_tools adds each assistant reply's tool calls (a list, or None).

    Messages at or before the meta value `history_floor` are skipped (floor=False shows them): after the
    assistant's abilities change, old transcripts of it failing ("I can't check that") would be imitated."""
    after = int(get_meta("history_floor") or 0) if floor else 0
    rows = conn.execute("SELECT id, role, content, tools FROM messages WHERE conversation=? AND id>? "
                        "ORDER BY id DESC LIMIT ?", (conversation, after, n)).fetchall()
    out = []
    for r in reversed(rows):
        m = {"role": r["role"], "content": r["content"]}
        if with_tools:
            try:
                m["tools"], m["id"] = (json.loads(r["tools"]) if r["tools"] else None), r["id"]
            except ValueError:
                m["tools"], m["id"] = None, r["id"]
        out.append(m)
    return out


def clear_messages(conversation: str | None = "main") -> None:
    if conversation is None:
        conn.execute("DELETE FROM messages")
    else:
        conn.execute("DELETE FROM messages WHERE conversation=?", (conversation,))
    conn.commit()


# ---------- meta ----------
def get_meta(key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))
    conn.commit()


def get_json(key: str, default=None):
    raw = get_meta(key)
    return default if raw is None else json.loads(raw)


def set_json(key: str, value) -> None:
    set_meta(key, json.dumps(value))


# ---------- audit log (who asked for what, and what happened) ----------
def audit(action: str, detail="", result: str = "", ok: bool = True, conversation: str = "", actor: str = "") -> None:
    """Append one line to the audit log. Never raises: a logging hiccup must not break the action it records."""
    try:
        if not isinstance(detail, str):
            detail = json.dumps(detail, default=str, ensure_ascii=False)
        conn.execute("INSERT INTO audit_log(ts,conversation,actor,action,detail,result,ok) VALUES(?,?,?,?,?,?,?)",
                     (datetime.now(config.TZ).replace(tzinfo=None).isoformat(timespec="seconds"), conversation or "",
                      actor or "", action, detail[:4000], (result or "")[:2000], int(bool(ok))))
        conn.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[audit] failed to record {action}: {e!r}")


def audit_recent(limit: int = 20, action_prefix: str = "") -> list[dict]:
    rows = conn.execute("SELECT * FROM audit_log WHERE action LIKE ? ORDER BY id DESC LIMIT ?",
                        (action_prefix + "%", limit)).fetchall()
    return [dict(r) for r in rows]


def prune(days: int = 180) -> None:
    """Drop audit lines older than `days` (called at start-up, so the file doesn't grow for ever)."""
    cutoff = (datetime.now(config.TZ).replace(tzinfo=None) - timedelta(days=days)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM audit_log WHERE ts < ?", (cutoff,))
    conn.commit()

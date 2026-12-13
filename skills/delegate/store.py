"""Tables for delegated work: a *ticket* (table agent_tasks) is the durable objective, a *run* is one agent attempt at it.

    task: queued -> running -> awaiting_review (a PR exists) | completed | failed | cancelled -> closed
          awaiting_review <-> pr_closed (closed without merging), -> merged (follows the PR on GitHub)
    run:  queued -> running -> completed | failed | cancelled
"""
import json
import re
from datetime import datetime

import config
from core import db

TASK_ACTIVE = ("queued", "running")
TASK_OPEN = ("queued", "running", "awaiting_review", "pr_closed", "completed", "failed")  # not closed/merged/cancelled
TASK_PR = ("awaiting_review", "pr_closed")  # their PR's state on GitHub can still change

db.ensure_schema("""
CREATE TABLE IF NOT EXISTS agent_tasks(
    id INTEGER PRIMARY KEY,
    objective TEXT NOT NULL,
    repository TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    origin TEXT NOT NULL DEFAULT 'discord',
    branch TEXT,
    worktree TEXT,
    session_id TEXT,
    pr_url TEXT,
    summary TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_runs(
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    session_id TEXT,
    cost_usd REAL,
    turns INTEGER,
    tools INTEGER,
    exit_code INTEGER,
    result TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_task ON agent_runs(task_id, id);
""")
db.add_column("agent_tasks", "backend", "TEXT NOT NULL DEFAULT 'claude'")
db.add_column("agent_tasks", "tier", "TEXT NOT NULL DEFAULT 'standard'")
db.add_column("agent_tasks", "thread_id", "INTEGER")   # the Discord thread this ticket reports in
db.add_column("agent_tasks", "origin_key", "TEXT")     # idempotency: the message that asked for it
db.add_column("agent_tasks", "verify_cmd", "TEXT")     # e.g. "pytest": proof the work is done
db.add_column("agent_tasks", "issue", "INTEGER")       # GitHub issue the ticket is about
db.add_column("agent_tasks", "pr_snapshot", "TEXT")    # last seen review / CI state of the PR (JSON)
db.add_column("agent_tasks", "mode", "TEXT NOT NULL DEFAULT 'change'")  # change = code + PR · report = answer only
db.add_column("agent_tasks", "pr_type", "TEXT")      # feat / fix / polish ...: the PR title's type when unsure
db.add_column("agent_tasks", "thread_archived", "TEXT")  # when its thread was archived (NULL = open)
db.add_column("agent_runs", "artifacts", "TEXT")       # folder with the full output, diff and test log
db.add_column("agent_runs", "payload", "TEXT")         # structured result (JSON)

_PR = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
NEW = "new:"  # repository prefix for tickets that start a new local project


def is_new_project(t: dict) -> bool:
    return str(t.get("repository", "")).startswith(NEW)


def is_report(t: dict) -> bool:
    """A read-only ticket: the agent looks things up and answers in Discord; no edits, commits or PR."""
    return t.get("mode") == "report"


def is_review(t: dict) -> bool:
    """A ticket that only reviews a PR it didn't open: no worker, no worktree, and the branch isn't ours."""
    return t.get("mode") == "review"


_STOPWORDS = {"a", "an", "the", "to", "for", "of", "in", "on", "and", "or", "with", "this", "that", "it", "is",
              "be", "should", "please", "so", "into", "from", "by", "as", "at", "its", "our", "my", "your", "we", "i"}


def slug(text: str, fallback: str = "project", words: int = 0, skip_stopwords: bool = False) -> str:
    """'Server Perf Dashboard!' -> 'server-perf-dashboard' (max 40 chars)."""
    found = re.findall(r"[a-z0-9]+", text.lower())
    if skip_stopwords:
        found = [w for w in found if w not in _STOPWORDS] or found
    if words:
        found = found[:words]
    out = "-".join(found)[:40].rstrip("-")
    return out or fallback


def branch_name(t: dict) -> str:
    """agent/11-escalate-unrelated-bugs-issues: the ticket number plus the gist of its objective."""
    return f"agent/{t['id']}-{slug(t['objective'], 'ticket', words=5, skip_stopwords=True)}"


def pr_header(t: dict) -> str:
    """The block every ticket PR body starts with, so a PR can always be traced to its ticket. The number has no
    "#": on GitHub that would link to the repository's issue or PR of the same number."""
    return (f"## little-buddy ticket {t['id']} · {t['repository']} · {t['tier']} ({t['model']})\n"
            f"> {' '.join(t['objective'].split())}\n\n"
            f"_Opened by little-buddy. Follow up on Discord with `!continue {t['id']} <message>`._")


def ts() -> str:
    return datetime.now(config.TZ).replace(tzinfo=None).isoformat(timespec="seconds")


def _row(cur) -> dict | None:
    r = cur.fetchone()
    return dict(r) if r else None


# ---------- PR titles: <type>(<scope>): <summary>, as each repository's CONTRIBUTING.md says ----------
PR_TYPES = ("feat", "fix", "polish", "docs", "refactor", "perf", "test", "style", "build", "ci", "chore", "revert")
TITLE = re.compile(rf"^\s*({'|'.join(PR_TYPES)})(\([a-z0-9_./-]+\))?(!)?\s*:\s*(\S.*)$", re.I)
POLISH = re.compile(r"\bpolish(?:es|ed|ing)?\b", re.I)
# Checked in this order; the first that matches wins. Only a fallback: the agent, which has seen the diff,
# picks the type, except that a request saying "polish" is always `polish`.
_TYPE_HINTS = (
    ("polish", POLISH),
    ("fix", re.compile(r"\b(fix|fixes|fixing|bug|bugs|broken|crash\w*|error|errors|regression|fails?|failing|"
                       r"doesn'?t work|not working|wrong)\b", re.I)),
    ("perf", re.compile(r"\b(faster|speed up|performance|slow|latency|memory use|optimi[sz]e)\b", re.I)),
    ("refactor", re.compile(r"\b(refactor\w*|restructure|reorgani[sz]e|split (?:up|into)|extract|rename)\b", re.I)),
    ("docs", re.compile(r"\b(readme|docs|documentation|document|docstrings?|changelog|guide)\b", re.I)),
    ("test", re.compile(r"\b(?:add|write|improve|increase)\s+(?:more\s+|missing\s+|unit\s+)*(?:tests?|test coverage)\b",
                        re.I)),
    ("build", re.compile(r"\b(dependenc(?:y|ies)|bump|upgrade|package\.json|requirements\.txt|lockfile)\b", re.I)),
    ("ci", re.compile(r"\b(ci|github actions?|workflow file|pipeline)\b", re.I)),
)


def pr_type_for(text: str) -> str:
    """The most likely PR type for a request ('feat' when nothing more specific fits)."""
    return next((name for name, rx in _TYPE_HINTS if rx.search(text or "")), "feat")


def conventional_title(title: str, fallback: str, polish: bool = False) -> str:
    """A PR title in the `<type>(<scope>): <summary>` form. A title already in that form keeps the agent's type
    (only its case is fixed), unless the request said polish; anything else gets `fallback` as its type."""
    title = " ".join((title or "").split())
    m = TITLE.match(title)
    if m:
        kind = "polish" if polish else m[1].lower()
        return f"{kind}{(m[2] or '').lower()}{m[3] or ''}: {m[4]}"
    summary = re.sub(r"^(?:\[[^\]]*\]|ticket\s*#?\d+\s*[:\-–]|#\d+\s*[:\-–])\s*", "", title, flags=re.I).rstrip(".")
    if len(summary) > 1 and summary[0].isupper() and not summary[1].isupper():
        summary = summary[0].lower() + summary[1:]  # "Add x" -> "add x"; "README ..." / "API ..." stay
    return f"{'polish' if polish else fallback}: {summary or 'update'}"


# ---------- tasks ----------
def create_task(objective: str, repository: str, tier: str, backend: str, model: str, origin: str = "discord",
                origin_key: str | None = None, verify_cmd: str | None = None, issue: int | None = None,
                mode: str = "change", pr_type: str | None = None, queued: bool = True) -> dict:
    """A new ticket, with its first run queued for a worker (queued=False: no run, for review-only tickets)."""
    now = ts()
    cur = db.conn.execute(
        "INSERT INTO agent_tasks(objective,repository,tier,backend,model,origin,origin_key,verify_cmd,issue,mode,"
        "pr_type,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (objective.strip(), repository, tier, backend, model, origin, origin_key, verify_cmd or None, issue or None,
         mode if mode in ("report", "review") else "change", pr_type or pr_type_for(objective), now, now))
    task_id = cur.lastrowid
    if queued:
        db.conn.execute("INSERT INTO agent_runs(task_id,prompt,created_at) VALUES(?,?,?)", (task_id, objective.strip(), now))
    db.conn.commit()
    return get_task(task_id)


def _gist(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _same_ask(a: str, b: str) -> bool:
    """Two wordings of one objective: the words they share are at least half of all the distinct meaningful
    words in both."""
    words_a, words_b = (set(_gist(x).split()) - _STOPWORDS for x in (a, b))
    if not words_a or not words_b:
        return _gist(a) == _gist(b)
    return len(words_a & words_b) / len(words_a | words_b) >= 0.5


def find_duplicate(repository: str, objective: str, origin_key: str | None = None) -> dict | None:
    """A ticket that is already queued or running for the same request: the same message delivered twice,
    or the model calling open_ticket twice for one ask. One message may ask for several different tickets."""
    if origin_key:
        for row in db.conn.execute("SELECT * FROM agent_tasks WHERE origin_key=? AND repository=? ORDER BY id DESC",
                                   (origin_key, repository)):
            if _same_ask(row["objective"], objective):
                return dict(row)
    for t in list_tasks(TASK_ACTIVE, 20):
        if t["repository"] == repository and _gist(t["objective"]) == _gist(objective):
            return t
    return None


def task_for_thread(thread_id: int | None) -> dict | None:
    if not thread_id:
        return None
    return _row(db.conn.execute("SELECT * FROM agent_tasks WHERE thread_id=? ORDER BY id DESC", (int(thread_id),)))


def set_thread_archived(task_id: int, archived: bool) -> None:
    """Without touching updated_at: archiving is not activity."""
    db.conn.execute("UPDATE agent_tasks SET thread_archived=? WHERE id=?", (ts() if archived else None, task_id))
    db.conn.commit()


def open_threads() -> list[dict]:
    return [dict(r) for r in db.conn.execute(
        "SELECT * FROM agent_tasks WHERE thread_id IS NOT NULL AND thread_archived IS NULL ORDER BY id")]


def queue_depth() -> dict:
    """How much work is waiting or in progress (for /health)."""
    rows = db.conn.execute("SELECT status, COUNT(*) AS n FROM agent_tasks WHERE status IN ('queued','running') "
                           "GROUP BY status").fetchall()
    out = {"queued": 0, "running": 0}
    out.update({r["status"]: r["n"] for r in rows})
    return out


def get_task(task_id: int) -> dict | None:
    return _row(db.conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)))


def update_task(task_id: int, **fields) -> None:
    fields["updated_at"] = ts()
    sets = ", ".join(f"{k}=?" for k in fields)
    db.conn.execute(f"UPDATE agent_tasks SET {sets} WHERE id=?", (*fields.values(), task_id))
    db.conn.commit()


def list_tasks(statuses: tuple[str, ...] | None = None, limit: int = 10) -> list[dict]:
    if statuses:
        marks = ",".join("?" * len(statuses))
        rows = db.conn.execute(f"SELECT * FROM agent_tasks WHERE status IN ({marks}) ORDER BY id DESC LIMIT ?",
                               (*statuses, limit))
    else:
        rows = db.conn.execute("SELECT * FROM agent_tasks ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


# ---------- runs ----------
def add_run(task_id: int, prompt: str) -> dict:
    cur = db.conn.execute("INSERT INTO agent_runs(task_id,prompt,created_at) VALUES(?,?,?)",
                          (task_id, prompt.strip(), ts()))
    db.conn.commit()
    return get_run(cur.lastrowid)


REVIEW_MARK = "[review by "  # prompt of a second-opinion review run: "[review by opencode:openai/gpt-6] <pr url>"


def reviewer_of(run: dict) -> str | None:
    """'opencode:openai/gpt-6' for a review run, None for a worker run."""
    prompt = run.get("prompt") or ""
    return prompt[len(REVIEW_MARK):].split("]", 1)[0] if prompt.startswith(REVIEW_MARK) else None


def latest_reviews(task_id: int) -> list[dict]:
    """The finished reviews since the worker's last run, oldest first: what "address the review" acts on."""
    out = []
    for r in reversed(task_runs(task_id)):
        if not reviewer_of(r):
            break
        if r["status"] == "completed" and (r["result"] or "").strip():
            out.append(r)
    return out[::-1]


def task_for_pr(pr_url: str) -> dict | None:
    """The newest ticket attached to this PR (its own PR, or one it reviews)."""
    return _row(db.conn.execute("SELECT * FROM agent_tasks WHERE pr_url=? ORDER BY id DESC", (pr_url,)))


def get_run(run_id: int) -> dict | None:
    return _row(db.conn.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)))


def update_run(run_id: int, **fields) -> None:
    sets = ", ".join(f"{k}=?" for k in fields)
    db.conn.execute(f"UPDATE agent_runs SET {sets} WHERE id=?", (*fields.values(), run_id))
    db.conn.commit()


def task_runs(task_id: int) -> list[dict]:
    return [dict(r) for r in db.conn.execute("SELECT * FROM agent_runs WHERE task_id=? ORDER BY id", (task_id,))]


def next_queued_run() -> dict | None:
    """Oldest queued run whose task is still live."""
    return _row(db.conn.execute(
        "SELECT r.* FROM agent_runs r JOIN agent_tasks t ON t.id=r.task_id "
        "WHERE r.status='queued' AND t.status IN ('queued','running') ORDER BY r.id LIMIT 1"))


def running_runs() -> list[dict]:
    return [dict(r) for r in db.conn.execute("SELECT * FROM agent_runs WHERE status='running' ORDER BY id")]


def run_budget(run: dict) -> float:
    """The most one run may cost: a worker run's cap, or the cap a review was given for its PR's size (recorded
    in its payload when it starts; reviews from before that have the base cap)."""
    if not reviewer_of(run):
        return config.AGENT_MAX_BUDGET_USD
    try:
        return float(json.loads(run.get("payload") or "{}")["budget_usd"])
    except (ValueError, TypeError, KeyError):
        return config.AGENT_REVIEW_BUDGET_USD


# Errors of runs cut off mid-way: their row may not show the work done (a stopped run's counts are lost).
_CUT_OFF = ("timeout", "stopped", "interrupted by restart")


def _cost_unknown(run: dict) -> bool:
    """A run that started, did work or was cut off, and ended without reporting what it cost. One that failed
    before doing anything (the CLI didn't start, the first request failed) cost nothing."""
    if not run["started_at"] or run["status"] == "completed":
        return False
    return run["error"] in _CUT_OFF or bool(run["turns"] or run["tools"])


def month_spend() -> float:
    """What this month's finished runs cost. A run whose cost is unknown (timed out, stopped, interrupted by a
    restart, or failed after doing some work) is charged its full budget."""
    rows = db.conn.execute("SELECT * FROM agent_runs WHERE finished_at LIKE ?", (ts()[:7] + "%",))
    total = 0.0
    for r in map(dict, rows):
        if r["cost_usd"]:
            total += r["cost_usd"]
        elif _cost_unknown(r):
            total += run_budget(r)
    return total


def month_reserved() -> float:
    """The budgets of the runs and reviews still running: they may spend that much before they finish."""
    return sum(run_budget(r) for r in running_runs())


def pr_url(text: str | None) -> str | None:
    m = _PR.search(text or "")
    return m.group(0) if m else None


# ---------- display ----------
ICONS = {"queued": "⏳", "running": "🔧", "awaiting_review": "👀", "completed": "✅", "failed": "❌",
         "cancelled": "🛑", "closed": "📦", "merged": "🟣", "pr_closed": "🚫"}


def _age(ts_str: str | None) -> str:
    if not ts_str:
        return ""
    secs = (datetime.fromisoformat(ts()) - datetime.fromisoformat(ts_str)).total_seconds()
    return f"{int(secs // 60)}m" if secs < 36000 else f"{int(secs // 3600)}h"


def describe(t: dict, live: dict | None = None) -> str:
    """One line: 🔧 ticket #3 minecraft-ai (standard: sonnet) running 4m · 12 tools — Fix pathfinding..."""
    icon = ICONS.get(t["status"], "•")
    bits = [t["status"].replace("_", " ")]
    if t["status"] == "running" and live:
        bits.append(f"{_age(live.get('started_at'))} · {live.get('tools', 0)} tools")
    if t["pr_url"]:
        bits.append(t["pr_url"])
    if t["cost_usd"]:
        bits.append(f"${t['cost_usd']:.2f}")
    kind = " report" if is_report(t) else " review" if is_review(t) else ""
    return (f"{icon} ticket #{t['id']}{kind} {t['repository']} ({t['tier']}: {t['model']}) {' · '.join(bits)} — "
            f"{t['objective'][:70]}")

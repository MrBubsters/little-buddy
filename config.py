"""All settings, read from `.env`. Every option is documented in `.env.example`."""
import os
import re
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip().lower() for x in os.getenv(name, default).split(",") if x.strip()]


def _time(name: str, default: str) -> str:
    """A time-of-day setting as zero-padded 24h 'HH:MM' ('8:00' is read as '08:00'). Anything else stops
    start-up: a time that can't be read would otherwise switch its feature off without a word."""
    raw = (os.getenv(name) or default).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ValueError(f"{name} must be a 24h time of day like 08:00 or 14:30, not {raw!r}")
    return f"{int(m[1]):02d}:{m[2]}"


_ROOT = os.path.dirname(os.path.abspath(__file__))
_DATA = os.path.join(_ROOT, "data")

BOT_NAME = os.getenv("BOT_NAME", "Buddy")  # what the assistant calls itself
OWNER_NAME = os.getenv("OWNER_NAME", "")   # how it refers to you; empty = "the user"
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID") or 0)
# Optional server channel for chatting + reminders. 0 = DMs only.
CHANNEL_ID = int(os.getenv("CHANNEL_ID") or 0)
# Optional channels that split the assistant by area. Each channel has its own chat history and
# only the skills it needs, so the prompt stays small: work = work items and the work check-in,
# personal = everything else in the planner; CHANNEL_ID (or DMs) = agents and general chat.
WORK_CHANNEL_ID = int(os.getenv("WORK_CHANNEL_ID") or 0)
PERSONAL_CHANNEL_ID = int(os.getenv("PERSONAL_CHANNEL_ID") or 0)

# --- Language model -------------------------------------------------------------------------
# Provider: "ollama" (default), or "openai" for any OpenAI-compatible server
# (llama.cpp server, LM Studio, vLLM, a cloud API, ...). The OLLAMA_* names keep working.
# Model profiles. Each has its own endpoint and model name, so moving one to a second GPU (or another
# machine) is a change of URL in .env and nothing else:
#   router     the low-latency model that answers on Discord and picks tools   ROUTER_LLM_URL / ROUTER_LLM_MODEL
#   summarizer side jobs (summaries, rewrites); empty = the router              SUMMARIZER_LLM_URL / SUMMARIZER_MODEL
#   harness    a local coding model for delegated work; empty = the cloud tiers HARNESS_LLM_URL / HARNESS_MODEL
# The older LLM_* and OLLAMA_* names keep working.
ROUTER_LLM_URL = os.getenv("ROUTER_LLM_URL", "").strip()
_provider_default = "openai" if ROUTER_LLM_URL.rstrip("/").endswith("/v1") else "ollama"
LLM_PROVIDER = os.getenv("LLM_PROVIDER", _provider_default).strip().lower()
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
LLM_BASE_URL = ROUTER_LLM_URL or os.getenv("LLM_BASE_URL", OLLAMA_HOST if LLM_PROVIDER == "ollama" else "http://localhost:8080/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = (os.getenv("ROUTER_LLM_MODEL") or os.getenv("ROUTER_MODEL") or os.getenv("LLM_MODEL")
             or os.getenv("OLLAMA_MODEL", "qwen3:8b"))
# Smaller/faster model for side jobs (rewriting replies for speech, summaries). Empty = LLM_MODEL.
LLM_FAST_MODEL = os.getenv("SUMMARIZER_MODEL") or os.getenv("LLM_FAST_MODEL", "") or LLM_MODEL
# Where the summarizer runs. Empty = the router's endpoint.
SUMMARIZER_LLM_URL = os.getenv("SUMMARIZER_LLM_URL", "").strip()
# A local coding model for the harness (an OpenCode provider/model id, e.g. "ollama/qwen3-coder:30b").
# When set it becomes the worker tier "local"; its endpoint is configured in OpenCode (docs/delegation.md).
HARNESS_MODEL = os.getenv("HARNESS_MODEL", "").strip()
HARNESS_LLM_URL = os.getenv("HARNESS_LLM_URL", "").strip()
# Context window in tokens. Everything the agent sees (tools, memories, history) is budgeted to fit,
# so raising this on bigger hardware automatically gives it more memory and history.
LLM_CONTEXT = int(os.getenv("MAX_CONTEXT_TOKENS") or os.getenv("LLM_CONTEXT") or os.getenv("OLLAMA_NUM_CTX", "6144"))
# Tokens kept free for the model's answer.
LLM_REPLY_TOKENS = int(os.getenv("LLM_REPLY_TOKENS", "1024"))
# How many model requests may run at once. 1 keeps VRAM flat; raise it if your server can batch.
LLM_CONCURRENCY = int(os.getenv("LLM_CONCURRENCY", "1"))
# How many tool-use rounds one message may take (multi-step tasks need more).
LLM_MAX_STEPS = int(os.getenv("LLM_MAX_STEPS", "8"))
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.4"))
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "180"))
# A request that fails on a dropped connection, a server error or a tool call the model garbled is
# sent again this many times before the user sees an error.
LLM_RETRIES = int(os.getenv("LLM_RETRIES", "2"))
# When the model says it did something but called no tool, it is asked once more for a strict JSON
# decision (grammar-constrained on Ollama / llama.cpp), which small models follow far more reliably.
LLM_STRUCTURED_FALLBACK = _bool("LLM_STRUCTURED_FALLBACK", "true")
# How long Ollama keeps the model loaded in VRAM after a request ("-1" = forever).
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "30m")
_think = os.getenv("LLM_THINK", os.getenv("OLLAMA_THINK", "")).strip().lower()
# None = don't send the flag (use for models without a thinking mode).
LLM_THINK = None if _think == "" else _think in ("1", "true", "yes")
# OpenAI reasoning models (o1, o3, o4-mini, gpt-5 and later) on LLM_PROVIDER=openai. They are recognised by name;
# LLM_REASONING_MODEL=true/false overrides that (e.g. for a reasoning model behind another name).
_reasoning = os.getenv("LLM_REASONING_MODEL", "").strip().lower()
LLM_REASONING_MODEL = None if _reasoning in ("", "auto") else _reasoning in ("1", "true", "yes", "on")
# How hard such a model thinks: minimal | low | medium | high (what the model supports). Empty = "low" when
# LLM_THINK=false, else the model's default.
LLM_REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "").strip().lower()
# Extra completion tokens allowed for the hidden reasoning, on top of LLM_REPLY_TOKENS.
LLM_REASONING_TOKENS = int(os.getenv("LLM_REASONING_TOKENS", "4096"))
# Optional embedding model (e.g. "nomic-embed-text") for meaning-based memory search.
# Empty = keyword search only.
EMBED_MODEL = os.getenv("EMBED_MODEL", "")

# --- Agent ----------------------------------------------------------------------------------
# Personality/instructions file. Edit it to change who the assistant is, no code needed.
PERSONA_FILE = os.getenv("PERSONA_FILE", os.path.join(_DATA, "persona.md"))
# Skills (folders/modules in skills/) to turn off, comma-separated, e.g. "web,checkins".
SKILLS_DISABLED = _list("SKILLS_DISABLED")
# Extra folders to load skills from (your own plug-ins), separated by ";" on Windows or ":" elsewhere.
# Skills hidden in each area's channel (comma-separated). Empty = the defaults below.
_AREA_SKILLS_OFF_DEFAULT = {
    "work": "delegate,web",
    "personal": "delegate,checkins",
    # The main channel hands plans and check-ins to the area channels, but only once they exist.
    "main": ",".join((["planner"] if WORK_CHANNEL_ID and PERSONAL_CHANNEL_ID else [])
                     + (["checkins"] if WORK_CHANNEL_ID else [])),
}
AREA_SKILLS_OFF = {a: set(_list(f"{a.upper()}_CHANNEL_SKILLS_OFF", d)) for a, d in _AREA_SKILLS_OFF_DEFAULT.items()}
SKILL_PATHS = [p for p in os.getenv("SKILL_PATHS", "").split(os.pathsep) if p.strip()]
# Upper bound on chat messages the model sees; the context budget usually trims earlier.
HISTORY_MESSAGES = int(os.getenv("HISTORY_MESSAGES", "40"))
DB_PATH = os.getenv("DB_PATH", os.path.join(_DATA, "jarofass.db"))

# --- Guardrails ------------------------------------------------------------------------------
# Messages per minute the assistant accepts before it tells you to slow down (0 = no limit).
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "20"))
# How long a question like "merge this PR?" waits for your answer before it lapses.
CONFIRM_TTL_MINUTES = int(os.getenv("CONFIRM_TTL_MINUTES", "1440"))
# Extra Discord user ids allowed to talk to the bot as guests (comma-separated). They never get
# owner-only tools. Empty = only OWNER_ID. ALLOWED_GUILD_ID, when set, drops messages from any other server.
ALLOWED_USER_IDS = {int(x) for x in _list("ALLOWED_USER_IDS") if x.isdigit()}
ALLOWED_GUILD_ID = int(os.getenv("ALLOWED_GUILD_ID") or 0)

# --- Schedule / planner ---------------------------------------------------------------------
TZ = ZoneInfo(os.getenv("TIMEZONE", "UTC"))
DIGEST_TIME = _time("DIGEST_TIME", "08:00")  # HH:MM local time
REMIND_LEAD_MINUTES = int(os.getenv("REMIND_LEAD_MINUTES", "30"))
# Days work items are shown. On other days work is hidden from digests/agenda and
# work reminders are postponed to the next work day at DIGEST_TIME.
WORK_DAYS = os.getenv("WORK_DAYS", "mon,tue,wed,thu,fri")
# Google events whose title contains any of these (comma-separated, case-insensitive) are tagged work.
GCAL_WORK_KEYWORDS = _list("GCAL_WORK_KEYWORDS")

# Work check-in: asks what you got done, nags until you answer.
WORK_CHECKIN_TIME = _time("WORK_CHECKIN_TIME", "14:30")
WORK_CHECKIN_UNTIL = _time("WORK_CHECKIN_UNTIL", "18:00")
WORK_CHECKIN_NAG_MINUTES = int(os.getenv("WORK_CHECKIN_NAG_MINUTES", "30"))
WORK_CHECKIN_DAYS = os.getenv("WORK_CHECKIN_DAYS", "mon,tue,wed,thu,fri")

# --- Web access (optional, off by default: it sends search queries to the internet) ----------
WEB_ENABLED = _bool("WEB_ENABLED")
WEB_MAX_CHARS = int(os.getenv("WEB_MAX_CHARS", "4000"))  # page text returned to the model

# --- Google Calendar (optional) ---
GCAL_ENABLED = _bool("GCAL_ENABLED")
GCAL_CREDENTIALS = os.getenv("GCAL_CREDENTIALS", os.path.join(_DATA, "credentials.json"))
GCAL_TOKEN = os.getenv("GCAL_TOKEN", os.path.join(_DATA, "token.json"))
GCAL_CALENDAR_ID = os.getenv("GCAL_CALENDAR_ID", "primary")
GCAL_SYNC_DAYS = int(os.getenv("GCAL_SYNC_DAYS", "30"))
GCAL_SYNC_MINUTES = int(os.getenv("GCAL_SYNC_MINUTES", "5"))
GCAL_EVENT_MINUTES = int(os.getenv("GCAL_EVENT_MINUTES", "60"))  # default length of new events


def owner() -> str:
    return OWNER_NAME or "the user"


# --- Delegation to coding agents (skills/delegate) ------------------------------------------
def _repos(spec: str) -> dict[str, str]:
    """"name=/path,other=/path2" -> {name: absolute path}. Only these repositories can be worked on."""
    out = {}
    for part in spec.split(","):
        name, _, path = part.strip().partition("=")
        if name and path:
            out[name.strip()] = os.path.abspath(os.path.expanduser(path.strip()))
    return out


def _find(name: str) -> str:
    """A CLI the service can't find through PATH (systemd services don't load your shell profile)."""
    import glob
    home = os.path.expanduser("~")
    candidates = [os.path.join(home, ".local", "bin", name), os.path.join("/usr/local/bin", name),
                  os.path.join(home, ".opencode", "bin", name),
                  *sorted(glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin", name)), reverse=True)]
    return next((c for c in candidates if os.path.exists(c)), name)


def _tiers(spec: str) -> dict[str, tuple[str, str]]:
    """"cheap=opencode:openai/gpt-6-luna,standard=claude:sonnet" -> {tier: (backend, model)}."""
    out = {}
    for part in spec.split(","):
        tier, _, rest = part.strip().partition("=")
        backend, _, model = rest.strip().partition(":")
        if tier and backend in ("claude", "opencode") and model:
            out[tier.strip()] = (backend, model.strip())
    return out


# Repositories a Claude Code agent may work in, as name=path pairs. Empty = delegation off.
AGENT_REPOS = _repos(os.getenv("AGENT_REPOS", ""))
# Folder where tickets without a repository start a NEW local git project (empty = such tickets are refused).
AGENT_NEW_PROJECTS = os.path.expanduser(os.getenv("AGENT_NEW_PROJECTS", ""))
# Path to the Claude Code CLI (services don't get your shell's PATH).
CLAUDE_PATH = os.getenv("CLAUDE_PATH", "") or _find("claude")
# Path to the OpenCode CLI (used by tiers with the "opencode" backend).
OPENCODE_PATH = os.getenv("OPENCODE_PATH", "") or _find("opencode")
# Worker tiers the model may pick, as tier=backend:model. Backends: "claude" (Claude Code; model sonnet|opus)
# or "opencode" (OpenCode; model as provider/model, e.g. openai/gpt-6-luna).
AGENT_TIERS = _tiers(os.getenv("AGENT_TIERS", "standard=claude:sonnet,strong=claude:opus")) \
    or {"standard": ("claude", "sonnet")}
if HARNESS_MODEL:
    AGENT_TIERS.setdefault("local", ("opencode", HARNESS_MODEL))
AGENT_DEFAULT_TIER = os.getenv("AGENT_DEFAULT_TIER", "") or ("standard" if "standard" in AGENT_TIERS else next(iter(AGENT_TIERS)))


def _reviewers(spec: str) -> list[tuple[str, str]]:
    """"cheap,opencode:openai/gpt-6" -> [(backend, model), ...]: tier names or backend:model, duplicates dropped."""
    out = []
    for part in spec.split(","):
        part = part.strip()
        backend, _, model = part.partition(":")
        pick = AGENT_TIERS.get(part) or ((backend, model.strip()) if backend in ("claude", "opencode") and model.strip()
                                         else None)
        if pick and pick not in out:
            out.append(pick)
    return out


# Second-opinion reviewers: after a worker opens or updates a ticket PR, each of these models reviews it read-only
# and the review is posted on the PR and in the ticket's thread. Tier names or backend:model (e.g.
# "opencode:openai/gpt-6,opencode:google/gemini-3-pro"). A reviewer never reviews a PR its own model wrote.
# Empty = no reviews.
AGENT_REVIEWERS = _reviewers(os.getenv("AGENT_REVIEWERS", ""))
AGENT_REVIEW_BUDGET_USD = float(os.getenv("AGENT_REVIEW_BUDGET_USD", "1"))  # per review
AGENT_REVIEW_COMMENT = _bool("AGENT_REVIEW_COMMENT", "true")  # also post each review as a PR comment
AGENT_MAX_BUDGET_USD = float(os.getenv("AGENT_MAX_BUDGET_USD", "5"))        # per run (--max-budget-usd)
AGENT_MONTHLY_BUDGET_USD = float(os.getenv("AGENT_MONTHLY_BUDGET_USD", "50"))  # sum of recorded run costs
AGENT_MAX_CONCURRENT = int(os.getenv("AGENT_MAX_CONCURRENT", "1"))
AGENT_PERMISSION_MODE = os.getenv("AGENT_PERMISSION_MODE", "auto")
AGENT_TIMEOUT_MINUTES = int(os.getenv("AGENT_TIMEOUT_MINUTES", "45"))
# How many times a run interrupted by a transient error (network, TLS, provider 5xx, rate limit) is resumed on its own.
AGENT_AUTO_RETRIES = int(os.getenv("AGENT_AUTO_RETRIES", "1"))
# How often (minutes) ticket PRs are checked on GitHub, so merged or closed PRs update their ticket. 0 = off.
AGENT_PR_SYNC_MINUTES = float(os.getenv("AGENT_PR_SYNC_MINUTES", "10"))
# How `merge` (after you confirm) merges a ticket's PR: merge | squash | rebase.
AGENT_MERGE_METHOD = os.getenv("AGENT_MERGE_METHOD", "merge").strip().lower()
if AGENT_MERGE_METHOD not in ("merge", "squash", "rebase"):
    AGENT_MERGE_METHOD = "merge"
# Separate GitHub identities: a GitHub App per role, so commits and PRs come from "<coder app>[bot]" and reviews
# from "<reviewer app>[bot]" instead of everything coming from the owner's gh login. ID is the app's App ID (or
# Client ID), KEY the path of its private key (.pem). Empty = that role uses the owner's login.
AGENT_CODER_APP_ID = os.getenv("AGENT_CODER_APP_ID", "").strip()
AGENT_CODER_APP_KEY = os.path.expanduser(os.getenv("AGENT_CODER_APP_KEY", "").strip())
AGENT_REVIEWER_APP_ID = os.getenv("AGENT_REVIEWER_APP_ID", "").strip()
AGENT_REVIEWER_APP_KEY = os.path.expanduser(os.getenv("AGENT_REVIEWER_APP_KEY", "").strip())
# Coding tickets get their own Discord thread (status updates, the result, follow-ups by replying there).
AGENT_THREADS = _bool("AGENT_THREADS", "true")
# Ticket threads are archived (hidden from the channel list, never deleted or locked: any reply reopens them)
# a few minutes after their ticket is merged or closed, and after this many hours without activity once
# nothing is waiting on you. A ticket whose PR is waiting for review stays open. 0 = only merged/closed.
AGENT_THREAD_IDLE_HOURS = float(os.getenv("AGENT_THREAD_IDLE_HOURS", "24"))
# Full worker output, diffs and test logs for every run are kept here, one folder per ticket and run.
AGENT_ARTIFACTS = os.path.expanduser(os.getenv("AGENT_ARTIFACTS", os.path.join(_DATA, "artifacts")))
# Seconds a ticket's verification command (e.g. pytest) may run when the assistant re-runs it after the worker.
AGENT_VERIFY_TIMEOUT = int(os.getenv("AGENT_VERIFY_TIMEOUT", "900"))
# Secret for GitHub webhooks (POST /webhooks/github on the HTTP API). Empty = webhooks off; PRs are polled instead.
GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")
# Where per-task git worktrees are created (outside the repositories themselves).
AGENT_WORKTREES = os.path.expanduser(os.getenv("AGENT_WORKTREES", "~/.cache/little-buddy/worktrees"))

# --- HTTP API for a remote CLI (buddyctl.py). Off unless API_TOKEN is set. -------------------
API_HOST = os.getenv("API_HOST", "127.0.0.1")
API_PORT = int(os.getenv("API_PORT", "8765"))
API_TOKEN = os.getenv("API_TOKEN", "")

# little-buddy

**A private, general-purpose AI assistant that lives in your Discord DMs and runs on your own computer.**

Talk to it like a capable friend: ask questions, think a problem through, get help writing, do quick
math, save notes and ideas, and let it keep track of your life ("dentist next Tuesday at 3", "my
sister's birthday is March 4", "every Friday at 5 ask me how the week went", "what's 18% of 64?").
It sends reminders and a morning agenda, checks in on your workday, follows up on things by itself,
and can sync with Google Calendar.

By default the AI model runs **locally** through [Ollama](https://ollama.com), and any
OpenAI-compatible server also works. A local model needs no AI account, API key or per-message fee,
and your conversations stay on your machine, apart from Discord delivering the messages and any
optional online features you turn on (see [Privacy](#privacy)).

It's built to grow: abilities are **skills** that you can add as plain Python files, and a larger
model or context window is a configuration change away.

---

## Features
- **General conversation:** questions, explanations, brainstorming, writing and editing, honest opinions.
- **Memory:** remembers lasting facts about you and keeps longer notes (recipes, ideas, meeting notes), with search. Only what's relevant to the current message goes into the prompt, so it scales.
- **Self-scheduled follow-ups:** "in an hour, check whether I finished the report", "every Monday at 9 ask what my top priority is". The assistant schedules its own jobs and carries them out later.
- **Exact math:** a calculator tool for bills, budgets, conversions and percentages.
- **Planner:** events, deadlines, tasks and reminders in plain language ("next Friday", "every weekday at 7"), with repeats, a morning digest and work/life separation (work items stay out of your days off).
- **Daily work check-in:** asks what you got done and keeps asking until you answer.
- **Google Calendar sync (optional):** two-way, with your own free Google API credentials.
- **Web search (optional, off by default):** looks things up and reads pages.
- **Coding delegation (optional):** "fix the pathfinding in the Minecraft bot and open a PR" hands the job to a coding agent ([Claude Code](https://code.claude.com) on your subscription, or any model through [OpenCode](https://opencode.ai)) working in its own git worktree, with tiers, budgets and an allowlist of repositories. Other models (GPT, Gemini, Claude, ...) can review each PR before you merge it. See [docs/delegation.md](docs/delegation.md).
- **Remote CLI (optional):** `buddyctl.py` talks to the bot from another computer over a token-protected HTTP API.
- **Skills:** drop a Python file in `skills/` to add tools, commands, live context or scheduled behaviour. See [docs/writing-skills.md](docs/writing-skills.md).
- **Cross-platform:** Windows, Linux (including headless servers, as a service) and macOS. A GPU is recommended, but CPU works.

## How it works
```
 You (Discord DM) ──► bot.py ─┐        (also cli.py in a terminal, or the HTTP API)
                              ▼
          core/router.py    rate limit, confirmations, !commands and shortcuts;
                            everything else goes to the agent
          core/agent.py     builds a prompt that fits the context window
                            (persona, skill context, relevant memories, recent chat),
                            then lets the model think and call tools, step by step

          core/llm.py       Ollama or any OpenAI-compatible server
          core/tools.py     tools from skills/ (planner, memory, jobs, check-ins, web, delegate, ...)
          core/api.py       HTTP API for buddyctl.py on another machine (optional)
          core/memory.py    facts and notes, with full-text (and optional embedding) search
          core/scheduler.py every 30 s: skill hooks (reminders, digest, check-ins, calendar sync)
                            and the jobs the assistant scheduled for itself
          core/db.py        SQLite database (data/jarofass.db)
```

---

## Quick start
Allow about 30 minutes for the first setup.

| Step | Guide |
|---|---|
| 1. Create your Discord bot and get its token and your user ID | [Discord setup](docs/discord-setup.md) |
| 2. Install Ollama, the code and its dependencies, then configure `.env` | [Windows](docs/install-windows.md) or [Linux / macOS](docs/install-linux.md) |
| 3. *(Optional)* Connect Google Calendar | [Google Calendar setup](docs/google-calendar-setup.md) |
| 4. Start the bot and DM it `!help` | Covered in the install guides |

Further guides:
- [Moving machines](docs/moving-machines.md): switch an existing setup to another computer.
- [Channels](docs/channels.md): give work, personal and coding agents their own channels, so each keeps a small prompt. Especially useful with small models.
- [Model providers](docs/model-providers.md): supported model APIs, including setup steps for Grok and Gemini.

### Requirements
- Python **3.10+**
- [Ollama](https://ollama.com) (or another OpenAI-compatible model server)
- A Discord account
- About 3–10 GB of disk space for the model
- Recommended: an NVIDIA GPU with 6 GB+ of VRAM, or an Apple Silicon Mac

## Choosing a model
The model must support **tool calling**. Pick one based on your GPU memory (VRAM), set `OLLAMA_MODEL`
in `.env`, and download it with `ollama pull`. The context size (`OLLAMA_NUM_CTX`) matters as much as
the model: tool definitions, memories and chat history are all budgeted to fit it, so a bigger context
means more memory and longer conversations. `!status` shows how it is being used. When it is too small
for everything, the assistant still gets the previous exchange of the chat: the skills' how-to guides are
shortened to make room (`!status` says so), so a tight context costs some accuracy with tools.

| Your hardware | `OLLAMA_MODEL` | `OLLAMA_NUM_CTX` | Notes |
|---|---|---|---|
| No GPU (CPU only, 16 GB+ RAM) | `qwen3:4b` | `4096` | Works; replies take 10–60 s |
| 6 GB GPU | `qwen3:4b` | `6144` | Fast, decent accuracy |
| **8 GB GPU** | **`qwen3:8b`** (default) | `6144` | Good balance; uses about 6.5 GB. See [the 8 GB profile](#8-gb-gpu-eg-rtx-2070-super-3070-4060) |
| 12 GB GPU | `qwen3:14b` | `8192` | Noticeably better than 8b at multi-step requests. Alternatively, `qwen3:8b` with a 16k context |
| 16 GB+ GPU or Apple Silicon 16 GB+ | `qwen3:14b` | `8192` | Best accuracy of these |

**Check that it fits:** while the bot is replying, run `ollama ps`. The *PROCESSOR* column should say
**100% GPU**. A CPU/GPU split means the model is too big: lower `OLLAMA_NUM_CTX` or pick a smaller model.

Reminders, the digest and check-ins don't use the model, so they're instant on any hardware.

### Hardware profiles
On a local GPU, writing speed depends mostly on the card's memory speed, and what fits depends on its
memory size. Before each reply the model also reads the whole prompt (about 3–7k tokens here), which
is slower on older cards. The prompt is laid out so that Ollama can reuse its cache for the unchanged
part (instructions, tool definitions, earlier chat) and only read the newest message and its context
block.

#### 8 GB GPU (e.g. RTX 2070 Super, 3070, 4060)
```
OLLAMA_MODEL=qwen3:8b
OLLAMA_NUM_CTX=6144
SKILLS_DISABLED=web          # unless you use web search; every skill's tools take up context
LLM_CONCURRENCY=1
```
Also turn on two **Ollama server** settings. These are environment variables for Ollama itself, not
lines in `.env`. Together they roughly halve the memory the context uses.

| Setting | Windows (PowerShell, then quit and restart the Ollama app from the tray) | Linux (`sudo systemctl edit ollama`, then restart it) |
|---|---|---|
| Flash attention | `setx OLLAMA_FLASH_ATTENTION 1` | `Environment="OLLAMA_FLASH_ATTENTION=1"` |
| Smaller context cache | `setx OLLAMA_KV_CACHE_TYPE q8_0` | `Environment="OLLAMA_KV_CACHE_TYPE=q8_0"` |

After that, try `OLLAMA_NUM_CTX=10240` and check that `ollama ps` still says **100% GPU** while replying.
Avoid 14b models on this hardware: they don't fit in 8 GB and slow down a lot when they spill to the CPU.

#### 12 GB GPU (e.g. RTX 4070, 3060 12 GB)
Use `OLLAMA_MODEL=qwen3:14b` with `OLLAMA_NUM_CTX=8192`, plus the same two Ollama settings. If you
develop on this machine but deploy to an 8 GB one, test with the 8 GB settings so that you test what
you ship.

#### Measuring
`tools/bench.py` replays a fixed conversation (on a throwaway copy of your database) and reports the
prompt-reading, writing and total time per message. Run it on the machine you deploy to whenever you
change the model, the context size or the skills:
```
.venv\Scripts\python tools\bench.py --runs 3     # Windows
.venv/bin/python tools/bench.py --runs 3         # Linux / macOS
```

### Scaling up
Nothing is tied to one model or one machine:

| To get... | Set |
|---|---|
| A smarter model | `OLLAMA_MODEL` (a bigger model) and `OLLAMA_NUM_CTX` (more memory and history per message) |
| A model on another computer or server | `OLLAMA_HOST=http://that-machine:11434`. On that machine, set the environment variable `OLLAMA_HOST=0.0.0.0` so Ollama accepts network connections |
| llama.cpp, LM Studio, vLLM or a cloud API instead of Ollama | `LLM_PROVIDER=openai`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` |
| An OpenAI model (gpt-4o, o3, gpt-5, ...) | the above with `LLM_BASE_URL=https://api.openai.com/v1`; reasoning models are handled automatically ([docs/model-providers.md](docs/model-providers.md#configure-openai)) |
| Faster side jobs | `LLM_FAST_MODEL` (a small model for rewrites and summaries) |
| Memory search by meaning, not just keywords | `EMBED_MODEL=nomic-embed-text` (then `ollama pull nomic-embed-text`) |
| Parallel requests on a server that can batch | `LLM_CONCURRENCY` |
| Longer multi-step tasks | `LLM_MAX_STEPS` |

---

## Using it
DM the bot as you would text a person. For example:

- "how do I explain recursion to a 10 year old?"
- "we're splitting a $187.40 bill 3 ways plus 20% tip, what do we each owe?"
- "every friday at 5pm ask me how my week went"
- "in 2 hours check whether I finished the demo slides"
- "save a note: pasta sauce recipe, ..."
- "dentist next tuesday at 3pm"
- "project report due friday 5pm, remind me thursday evening"
- "gym every weekday at 7am"
- "remember my manager's name is Priya"
- "move the dentist to wednesday"
- "what's on this week?"
- "what did I get done at work this week?"

The bot confirms what it saved with a line such as
`#12 [event/personal] Dentist — Tue Nov 10 15:00 (in 4 days)`. The `#12` is the item's ID, so you can
say "delete #12" or "mark #12 done". You can also just describe it: "I finished the dentist forms" or
"the demo went well" finds the matching item. Ongoing work (projects, tickets) is kept as tasks with a
status, so "what's left?" and "what did I get done this week?" stay accurate.

### Commands
Commands answer instantly without using the AI. The most common ones are listed below; `!help` shows
them all, including those added by skills.

| Command | What it does |
|---|---|
| `!agenda` | Overdue items and the next 3 days (`!agenda all` includes work on days off) |
| `!week` | The same for 7 days (`!week all`) |
| `!digest` | The morning digest, on demand |
| `!trash` / `!restore <id>` | List recently deleted items, or bring one back |
| `!facts` | What the bot remembers about you (`!facts notes` for saved notes) |
| `!jobs` | Follow-ups and recurring jobs the assistant scheduled for itself |
| `!update <text>` | Log today's work update |
| `!skip` | Skip today's check-ins (vacation, sick day) |
| `!worklog` | Your work updates from the last 7 days |
| `!sync` | Sync Google Calendar now |
| `!status` | Model, backend, loaded skills and context window usage |
| `!skills` | Loaded skills and their tools |
| `!reset` | Clear chat history (your items, memories and jobs are kept) |
| `!health` | Discord connection, model latency, database, ticket queue and GPU memory |
| `!pending` / `!confirm <n>` / `!deny <n>` | List actions waiting for your approval, and answer them without the buttons |
| `!audit` | Recent changes the assistant made, and what failed |
| `!help` | Show help |

Coding tickets have their own commands, such as `!tickets` and `!continue`. See
[docs/delegation.md](docs/delegation.md).

### Scheduled messages
All of these @mention you, so Discord sends a notification.

| Message | When | Settings |
|---|---|---|
| Morning digest | Daily | `DIGEST_TIME` |
| Reminder | Before each item (30 minutes by default) | `REMIND_LEAD_MINUTES`, or say "remind me at ..." |
| Jobs | Whenever you asked ("every Friday at 5...", "in an hour...") | `!jobs` lists them; ask the assistant to cancel one |
| Work check-in | Work days; repeats until answered | `WORK_CHECKIN_TIME`, `WORK_CHECKIN_UNTIL`, `WORK_CHECKIN_NAG_MINUTES`, `WORK_CHECKIN_DAYS` |

Answer a check-in by **replying** to it in Discord, with `!update <text>`, or just by telling the bot.

**Days off:** outside `WORK_DAYS`, work items are hidden from the digest and agenda, and work
reminders wait until the next work morning.

### Categories
Every item belongs to a category. In the bot's messages, each category has its own icon.

| Category | Examples |
|---|---|
| work | meetings, projects, deadlines, coworkers |
| social | friends, family, parties, dinners |
| personal | errands, health, bills, chores |

Items synced with Google Calendar carry an additional calendar icon.

---

## Guardrails
Small local models make mistakes, so the code around the model checks its work:

- **Confirmation first** for anything hard to undo or visible to others, such as merging or closing a PR,
  discarding a ticket's branch, or deleting, moving or adding notes to an event that lives in Google
  Calendar. You get **Confirm / Cancel** buttons (they keep working after a restart); a plain "yes" / "no"
  or `!confirm <n>` / `!deny <n>` also works.
- **Nothing is claimed that didn't happen.** Every change appears as a receipt line under the reply,
  written by the code, not the model. If the model says "added!" without calling a tool, it is asked again
  with a strict JSON schema; if it still does nothing, the reply says so.
- **Forgiving input.** Times like "next friday at 7", "12/18 7pm", "tomorrow morning" or "Fri Dec 04 15:00"
  all work, and misspelled tool names, argument names and values from the model are tolerated. "close 3"
  means the third line of the list you were just shown (or item #3 when that's what is open); when it could
  mean either, the bot asks.
- **Nothing invented.** A date, note, issue number or test command you didn't mention is dropped before saving.
- **Exact shortcuts.** "list all tasks", "close 14 and 15", "tasks 3 and 5 are done", "delete that" and
  "how's ticket 16?" are answered directly and instantly, without the model.
- **Wrong channel is fine.** "add a task..." typed in the agents channel is filed in your personal (or work) list.
- **Audit log.** Every change, confirmation and failure is recorded (`!audit`). The database runs in WAL mode.
- **Rate limit and duplicates.** A flood of messages is slowed down, a message that Discord delivers twice
  is handled once, and repeating the same request doesn't create a second item or ticket.

## Configuration
All settings live in `.env`. Copy `.env.example` to create it; every option is explained there. The essentials:

| Setting | Required | Value |
|---|---|---|
| `DISCORD_TOKEN` | Yes | From [Discord setup](docs/discord-setup.md) |
| `OWNER_ID` | Yes | Your Discord user ID |
| `TIMEZONE` | Recommended | For example, `America/Chicago` ([list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones)) |
| `BOT_NAME` | No | What the assistant calls itself (default `Buddy`) |
| `OLLAMA_MODEL` | No | See [Choosing a model](#choosing-a-model) |
| `OWNER_NAME` | No | Your first name, so it doesn't call you "the user" |
| `WEB_ENABLED` | No | `true` to allow web search |
| `GCAL_ENABLED` | No | `true` after [Google setup](docs/google-calendar-setup.md) |

Restart the bot after editing `.env`.

### Customizing
- **Personality and standing instructions:** copy [docs/persona.example.md](docs/persona.example.md) to `data/persona.md` and edit it. No code changes or restart needed.
- **New abilities:** add a skill (see [docs/writing-skills.md](docs/writing-skills.md)). Turn skills off with `SKILLS_DISABLED`.
- **More check-ins** (evening journal, Friday review, and so on): add an entry to `CHECKINS` in `skills/checkins.py`, or just ask the assistant ("every evening at 9 ask me what I'm grateful for").

## Project layout
| Path | Purpose |
|---|---|
| `bot.py` | Discord front-end: handles who may talk to the bot, threads, buttons and notifications |
| `cli.py` | Terminal front-end for trying things without Discord (`python cli.py "hello"`) |
| `buddyctl.py` | Remote command-line client for the HTTP API |
| `config.py` | Reads `.env` |
| `core/router.py` | The single path every incoming message takes, from any front-end |
| `core/agent.py` | The agent loop and prompt builder (persona, skill context, memory, history, budgets) |
| `core/llm.py` | Model backends (Ollama, OpenAI-compatible) |
| `core/tools.py` | Tool registry: turns Python functions into tools |
| `core/skills.py` | Skill loader and hooks |
| `core/app.py` | Bridge that lets skills send messages through the running front-end |
| `core/areas.py` | Splits the assistant across channels |
| `core/confirm.py` | Confirmation gate for high-impact actions |
| `core/memory.py` | Facts and notes with search |
| `core/scheduler.py` | 30-second heartbeat and self-scheduled jobs |
| `core/style.py` | Reply style per mode (text, scheduled, or modes a front-end registers) |
| `core/db.py` | SQLite connection, time parsing, chat history |
| `core/api.py` | HTTP API |
| `core/health.py` | Health checks behind `!health` and `GET /health` |
| `skills/` | Abilities: `planner/` (items, digest, Google Calendar), `delegate/` (coding tickets), `checkins`, `memory`, `jobs`, `utilities`, `web`, `system` |
| `tests/` | Tests with a fake model: `python -m unittest discover tests` (use the virtual environment's Python) |
| `tools/bench.py` | Reply-speed benchmark for the machine it runs on |
| `start.bat` / `start.sh` | Launchers (create the virtual environment on first run) |
| `deploy/little-buddy.service` | systemd service for Linux |
| `data/` | Your database, persona and Google credentials. **Private and git-ignored** |

---

## Troubleshooting
| Symptom | Fix |
|---|---|
| `No time zone found with key …` | You ran the system Python. Use `.venv\Scripts\python` (Windows) or `.venv/bin/python` (Linux/macOS) |
| `ModuleNotFoundError` | Same cause: use the virtual environment's Python, or rerun `pip install -r requirements.txt` in it |
| Bot is online but never replies | Enable **Message Content Intent** and check that `OWNER_ID` is *your* ID ([Discord setup](docs/discord-setup.md#test-it)) |
| "Couldn't reach the local model" | Ollama isn't running. Windows: start the Ollama app. Linux: `sudo systemctl start ollama` |
| `model "…" not found` | Run `ollama pull <OLLAMA_MODEL>` |
| Replies are very slow | The model doesn't fit your GPU. See [Choosing a model](#choosing-a-model) and [Hardware profiles](#hardware-profiles), and measure with `tools/bench.py` |
| "context is tight" in the console | Too many tools for the context size: raise `OLLAMA_NUM_CTX`, or turn skills off with `SKILLS_DISABLED` |
| A skill doesn't show up | `!skills` lists load errors; set `SKILLS_DEBUG=1` for the full traceback |
| Wrong dates or times | Set `TIMEZONE` correctly. If mistakes persist, try a larger model |
| Bot saved something wrong | Tell it ("that should be 4pm, not 3") or say "delete #ID" |
| Double reminders | Two copies of the bot are running (for example, on the old and new computer). Stop one |
| `database is locked` | The database is in a cloud-synced folder. Set `DB_PATH` to a local path |
| Google problems | See [Google troubleshooting](docs/google-calendar-setup.md#troubleshooting) |
| A new setting has no effect | Restart the bot and check that the line exists in `.env` (compare with `.env.example` after updating) |

## Privacy
- With a local model, the AI runs on your machine and conversations aren't sent to any AI company. If you point `LLM_PROVIDER` at a cloud API, that provider receives them.
- Coding delegation, if enabled, runs a coding agent that sends the task and repository content to its model provider.
- Web search is off by default. With `WEB_ENABLED=true`, search queries go to DuckDuckGo and pages are fetched from their sites.
- Messages pass through **Discord** (it's the chat app), and calendar events pass through **Google** if sync is enabled.
- The bot's database is `data/jarofass.db` on your computer. Delete it to start fresh.
- Keep `.env` and `data/` private. They're git-ignored by default.

## Limitations
- Each item has only one reminder time.
- Small local models sometimes misjudge when to use a tool. Bigger models (see [Scaling up](#scaling-up)) are noticeably better at multi-step requests.
- Small local models occasionally misread dates. The bot always confirms what it saved, so glance at its reply.
- Only one Google calendar is synced, and editing a recurring Google event through the bot changes only that occurrence.

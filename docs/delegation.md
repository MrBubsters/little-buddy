# Delegating coding work to Claude Code

little-buddy can hand coding tasks to coding agents running headless on the same machine:
[Claude Code](https://code.claude.com) on your subscription, and [OpenCode](https://opencode.ai) for
any other provider's model (OpenAI, Google, OpenRouter, a local Ollama model, ...) billed per request. You say "fix the pathfinding in the Minecraft bot and open a PR" on Discord (or from
another computer with `buddyctl.py`); the local model writes a brief and queues a **ticket**; a Claude
Code session works on it in its own git worktree; when it finishes you get the summary and the pull
request link. The local model never runs code or chooses where to work: the repositories, budgets
and permissions are fixed in `.env`.

```
 you (Discord / buddyctl) ──► Qwen writes a brief ──► delegate_task ──► agent_tasks (SQLite)
                                                                             │ every 30 s
                                                      worktree  ◄── runner ──┘
                                                      claude -p --output-format stream-json …
                                                             │ result event: summary, cost, session id
                                                      Discord: "👀 Task #3 done, PR ready" + link
```

## Setup (once, on the machine that runs the bot)

1. **Install Claude Code** for the user the service runs as, and log in: run `claude`, then `/login`.
   For a server without a browser, generate a token on your desktop with `claude setup-token` and set
   `CLAUDE_CODE_OAUTH_TOKEN` in the service's environment (not in `.env`). Pro, Max and Team plans work.
2. **GitHub**: `gh auth login`, then `gh auth setup-git` so pushes over https use the same login.
3. **Clone the repositories** the agent may work on, e.g. `git clone … ~/minecraft-ai`. If their tests need
   Node, install it for that user (nvm works without root; the bot adds `~/.nvm/versions/node/*/bin` to PATH).
4. **OpenCode (optional, for non-Claude tiers)**: `npm install -g opencode-ai`, put the provider key in
   `.env` (e.g. `OPENAI_API_KEY=...`; OpenCode reads the environment the bot passes it). Of the settings in
   `.env`, workers and their commands only get keys named `*_API_KEY` (not `LLM_API_KEY`),
   `CLAUDE_CODE_OAUTH_TOKEN` and GitHub tokens (`GH_TOKEN`, `GITHUB_TOKEN`); the bot's own settings and secrets
   are left out. Then create
   `~/.config/opencode/opencode.json` with the permissions an unattended run needs. The bot does not
   auto-approve anything; this file is the policy:
   ```json
   {
     "$schema": "https://opencode.ai/config.json",
     "permission": {
       "edit": "allow",
       "webfetch": "allow",
       "bash": {
         "*": "allow",
         "gh pr merge*": "deny", "git push --force*": "deny", "git push -f*": "deny",
         "git reset --hard*": "deny", "git checkout main*": "deny", "git checkout master*": "deny"
       }
     }
   }
   ```
   `opencode models <provider>` lists model ids once the key is set.
5. In `.env`:
   ```
   AGENT_REPOS=minecraft-ai=~/minecraft-ai,little-buddy=~/little-buddy
   AGENT_TIERS=cheap=opencode:openai/gpt-6-luna,standard=claude:sonnet,strong=claude:opus
   AGENT_DEFAULT_TIER=standard
   AGENT_MAX_BUDGET_USD=5
   AGENT_MONTHLY_BUDGET_USD=50
   AGENT_MAX_CONCURRENT=1
   ```
   Add `AGENT_NEW_PROJECTS=~/new-projects` to let tickets that name no repository start a new local project there.
   A tier is `name=backend:model`. Backend `claude` takes `sonnet` or `opus`; backend `opencode` takes
   OpenCode's `provider/model`. Add a tier or swap a model here; nothing else changes.
6. Restart the bot. `!skills` should list `delegate`, and `!status` shows the three extra tools.

Verify the login works for the service user without a terminal:
```
cd ~/minecraft-ai && echo "say hi" | ~/.local/bin/claude -p --output-format json | head -c 400
```

## Using it

| You say / type | What happens |
|---|---|
| "Investigate why the minecraft bot walks into walls near water, fix it and open a PR" | The model calls `open_ticket`; you get "Queued ticket #3 … `!cancel 3` stops it". |
| "Build me a server dashboard" (no repository named) | A **new local project**: a fresh git repo under `AGENT_NEW_PROJECTS`, no remote, no PR. The agent builds and commits there and reports the path. Later: `!continue <n> the remote is github.com/you/name; add it as origin and push`. |
| `!tickets` | Recent tickets with status, cost and PR links. |
| `!ticket 3` | One ticket in detail: its runs and the agent's full summary. |
| "how's the pathfinding fix going?" | The model answers from `ticket_status`. |
| `!continue 3 also add a test for the lava case` | A follow-up run that resumes the same Claude session. |
| `!cancel 3` | Stops a queued or running ticket. |
| `!close 3` | Removes the worktree (merged PRs do this on their own; the branch stays on GitHub). A worktree with uncommitted work is left alone unless you say `!close 3 force`. |
| `!prs` | Checks ticket PRs on GitHub now: merged, closed or reopened ones update their ticket. |
| "have GPT write the docs for..." / "use opus for this one" | `worker=cheap` / `worker=strong`. Otherwise the assistant picks: cheap for docs, summaries and small changes, standard for ordinary fixes and features. |

Statuses: `queued → running → awaiting_review` (a PR exists) or `completed` (no PR), `failed`,
`cancelled`, `closed`.

**PRs are followed on GitHub.** Every `AGENT_PR_SYNC_MINUTES` (default 10), and whenever you ask about
tickets, the bot checks each ticket PR with `gh` and posts what changed:
- merged → `merged` 🟣, and the worktree is removed (kept if it has uncommitted changes);
- closed without merging → `pr_closed` 🚫 (the worktree stays, so `!continue` still works);
- reopened → back to `awaiting_review`.

A ticket that has a PR keeps following it when a later run fails or is stopped: the message says the run
failed, the ticket stays `awaiting_review` (or `pr_closed`) and Merge / Close PR stay on offer.

`!prs` checks right away and lists the tickets still waiting on a PR.

**Branches and PRs.** Each ticket works on `agent/<ticket>-<gist-of-the-objective>` (for example
`agent/11-escalate-unrelated-bugs-issues`). Every PR body starts with the same header, which the bot adds if
the agent left it out: the ticket number, repository, tier and model, the request as you phrased it, and
how to follow up. The agent writes the title (short, imperative) and the Summary / Changes / Verification
sections below the header.

**Interruptions.** A run cut short by a network, TLS or provider error is resumed on its own
up to `AGENT_AUTO_RETRIES` times (default 1) per instruction: the agent is told to check the worktree and
continue what it was doing (a follow-up continues the follow-up), with its session resumed. You see one
"interrupted, retrying" message and then the normal result.

Tickets are deliberately not called tasks: planner to-dos are "tasks"/"items" (#30), coding tickets are
"tickets" (#3), and scheduled jobs are "jobs". The model is told to ask when a number is ambiguous.

Each ticket gets its own worktree under `AGENT_WORKTREES` on branch `agent/<ticket>-<gist-of-the-objective>`, based on the
repository's default branch (fetched first). The agent is told to commit, push and open a PR, and is
blocked from `gh pr merge`, force pushes and `git reset --hard`: for Claude Code via `--disallowedTools`,
for OpenCode via the permission file above. The per-run cap is passed to Claude Code as
`--max-budget-usd`; for OpenCode the bot adds up the cost it reports per step and stops the run when it
passes the cap. The monthly cap is checked against recorded run costs before each start.

If an agent finds a clear bug unrelated to its assigned task, it leaves that bug's code unchanged and
creates an issue in the GitHub repository where the bug lives. The issue should include concise evidence
or reproduction steps and impact; the agent checks for duplicates first and reports any repository or
permission blocker instead of claiming an issue was created. The final summary includes links to created issues.

If the bot restarts mid-run, the run is recorded as `interrupted by restart`; `!continue <n> …`
resumes the session.

## From another computer: `buddyctl.py`

Set `API_TOKEN` in `.env` (any long random string) and `API_HOST` to the server's LAN IP or `0.0.0.0`,
restart, then copy `buddyctl.py` anywhere with Python 3:

```
export BUDDY_URL=http://10.0.0.48:8765 BUDDY_TOKEN=<the token>     # or ~/.config/buddy.json
python3 buddyctl.py health
python3 buddyctl.py ask "what's on today"
python3 buddyctl.py run --repo minecraft-ai --watch "Fix the pathfinding near water and add a regression test"
python3 buddyctl.py tickets
python3 buddyctl.py continue 3 "Also handle lava"
```

`ask` goes through the local model like a Discord message (same conversation history). `run` skips the
model and queues the ticket directly. Results are still announced on Discord. The API is plain HTTP with a
bearer token: keep it on your LAN or behind an SSH tunnel.

## Second-opinion reviews

Another model can review every ticket PR before you merge it, for example GPT or Gemini checking what Claude
Code wrote. List the reviewers in `.env`:

```
AGENT_REVIEWERS=opencode:openai/gpt-6.3-astra,opencode:google/gemini-3-pro
```

Each entry is a tier name from `AGENT_TIERS` or `backend:model`. With the `opencode` backend any provider OpenCode
supports works (`openai/…`, `anthropic/…`, `google/…`, `openrouter/…`, a local Ollama model); put the provider's
key in `.env` as for worker tiers. `claude:opus` works too, for PRs that an OpenCode tier wrote. Use a model id
exactly as `opencode models <provider>` lists it: an id it doesn't know fails when the review starts.

When a run opens or updates a PR, each reviewer in turn:
- gets a throwaway, detached checkout of the PR's head commit (never the worker's worktree) and runs read-only:
  Claude Code refuses editing and PR tools, and for OpenCode it rests on the instructions; the checkout is
  deleted afterwards;
- finds the checkout ready to test: the assistant first installs its dependencies and runs the repository's
  checks (see below), and tells the reviewer what it saw;
- reads the diff and surrounding code, may run the tests, and answers with `Verdict: approve` or
  `Verdict: changes requested`, a summary, and its findings about particular lines of code. Each finding is
  marked **blocking** (the change doesn't do what was asked, or has a bug, security problem or data loss someone
  would run into) or **minor** (an unlikely edge case, hardening, a test that would be good to have). It requests
  changes only when something is blocking, and otherwise approves with its minor notes;
- has its review posted on the PR as a GitHub review (`AGENT_REVIEW_COMMENT`, as your `gh` user), with each of those
  findings as a comment on the line it is about, and summarised in the ticket's thread.

A fresh checkout has only the tracked files, so before each review the assistant gets it ready
(`AGENT_REVIEW_SETUP`, on by default):
- **Dependencies**: `npm ci` for a `package-lock.json` (`pnpm install --frozen-lockfile` / `yarn install
  --frozen-lockfile` for their lockfiles), and for a `requirements.txt` a `.venv` in the checkout with
  `pip install -r requirements.txt`.
- **Checks**: the commands in the fenced block under a "Checks" heading in the repository's `CONTRIBUTING.md`,
  else the `test` and `typecheck` scripts of its `package.json`. Only well-known test commands are run (the same
  list as for a ticket's test command); each may take `AGENT_VERIFY_TIMEOUT` seconds.

The reviewer is given each command's result, with the last lines of any that failed, and can run the tests
itself. The results are also listed under the review in the ticket's thread, and the complete output is kept as
`checks.log` in the run's artifacts. If the install fails, the checks are skipped and the reviewer is told. For a
PR from a fork the assistant runs none of this itself: installing and testing executes the PR's code.

GitHub only takes comments on lines the PR's diff shows, so a finding about any other line goes in the review's
summary instead. If GitHub refuses the review, it is posted as one ordinary PR comment with every finding listed.
Reviews are always plain comments, never an approval or a change request: GitHub doesn't let you approve your own PR.

A model never reviews a PR it wrote, and a reviewer doesn't review the same commit twice. Reviews are recorded as
runs of the ticket (`!ticket <n>`): their cost counts toward the ticket and the monthly budget. They run alongside
the queue, not in an `AGENT_MAX_CONCURRENT` slot.

**A review's spend cap grows with the PR**, so that one look at a big PR can cover all of it instead of a
different part each time. The cap is `AGENT_REVIEW_BUDGET_USD` (default $1), plus
`AGENT_REVIEW_BUDGET_PER_1K_LINES_USD` (default $2) for every 1,000 lines the PR adds or removes against its base
branch, up to `AGENT_REVIEW_BUDGET_MAX_USD` (default $8): a 200-line PR gets $1.40, 1,500 lines $4, and 3,500 lines
or more $8. A re-review gets the same cap as a first review. The reviewer is told how big the PR is and to go
through every changed file. It is a cap, not a target: the summary in the thread shows what the review cost next
to it (`$0.62 of $4.00`). While a review runs, its whole cap is held back from the monthly budget, and a review
whose cap no longer fits there is skipped. Set `AGENT_REVIEW_BUDGET_PER_1K_LINES_USD=0` for the same cap on every PR.

To act on a review, press **Address review** under it or say "address the review" in the ticket's thread: the
worker resumes on the same branch with the review's text, fixes what it agrees with and pushes, and the new commit
is reviewed again. For any finding it disagrees with, it explains why instead of changing the code. It takes the
blocking findings first and fixes a minor one only when that is small and safe.

**Later looks are re-reviews.** A reviewer that has already reviewed the PR is given its earlier review and told
to check which of those findings are still open, review what changed since that commit (`git diff <then>..HEAD`),
and raise something new in code it has already reviewed only if it is blocking. Without this, every look would
start from nothing, cover a different part of a large PR and come back with a new list. The thread says
"re-review", and how many findings are blocking and minor. A first review of a very large PR can still miss
things: past `AGENT_REVIEW_BUDGET_MAX_USD` the cap stops growing with the PR.

### Reviewing any PR on request

Ask for a review of any PR in one of your repositories, including ones no ticket opened:

> review https://github.com/you/deck-helper/pull/43 with the gpt model
> have opus review PR 12 in little-buddy

The model you name reviews it the same way and posts its findings on the PR as comments on the code; with none
named, the first of `AGENT_REVIEWERS` does, else the default tier. This works whether or not `AGENT_REVIEWERS` is
set, and is posted even with `AGENT_REVIEW_COMMENT=false`, because you asked. A PR opened by a ticket is reviewed
as part of that ticket. Any other PR gets a review ticket of its own, with a thread for the summary: say
`review it again` there after the PR changes, or name another model to get a different reviewer. A review ticket
never merges, closes or deletes the PR, and it has no worker to address the review: open a ticket for that.

## Questions vs. changes

A ticket is one of two kinds, decided by what you asked:

- **Report** ("check whether…", "find out…", "investigate why…", "what does… do?", "report back"): the agent works
  in a read-only checkout, may read your other configured repositories and GitHub, and its answer is posted in
  the ticket's thread. Editing files, committing, pushing and opening PRs or issues are blocked (Claude Code
  refuses those tools; for OpenCode it rests on the instructions, and any file it changed is reported and
  discarded). No branch is created.
- **Change** ("fix…", "add…", "update…", "remove…", "polish…"): the usual branch, commits and pull request.

A reply like "now fix it" in a report's thread turns it into a change on the same session, which then opens a PR.
Over the HTTP API, pass `"kind": "report"` to `POST /tickets`.

## Threads, results and PR actions

- **A thread per ticket.** Opening a ticket starts a Discord thread named after it. `queued`, `running`, the
  result, PR reviews, comments and CI changes all land there. Anything you write in that thread is about that
  ticket: `status`, `merge`, `close pr`, `discard`, `cancel`, and any other text is a follow-up the agent
  picks up on the same branch with its earlier context (e.g. "address the review comment about naming").
- **Issue and test command.** "fix the retry bug in issue #18 and run pytest" passes the issue's text to the
  agent and makes `pytest` the acceptance check. Well-known test commands (pytest, npm test, cargo test,
  make test, …) are re-run by the assistant itself in the worktree, so the pass/fail in the report is observed,
  not claimed. Anything else is left to the agent's own report.
- **Tidy threads.** A ticket's thread is archived (hidden from the channel list, never deleted or locked) a few
  minutes after its PR is merged or the ticket is closed, and after `AGENT_THREAD_IDLE_HOURS` (24) without
  activity once nothing waits on you. Threads of running tickets, PRs waiting for review and actions waiting for
  your confirmation stay open. A closing note says why. Any reply in the thread, or news about its ticket,
  reopens it. To archive by hand: say "archive this thread" in it, press **Archive thread** under a finished
  result, `!archive <n>`, or `!archive all` for every finished or idle one.
- **Structured result.** Each run stores `status`, `summary`, `files_changed`, `diff_stats`, `test_results`
  and `pr_url` (also in `GET /tickets/<n>`), and keeps its full output (`stream.jsonl`, `stderr.log`),
  `diff.patch`, `test.log` and `result.json` under `data/artifacts/ticket-<n>/run-<m>/` (`!artifacts <n>`).
- **Buttons under a result:** *Merge PR*, *Close PR*, *Discard branch*. Each asks for confirmation first, as do
  `!merge <n>`, `!closepr <n>`, `!discard <n>` and asking in words. Nothing is merged, closed or deleted
  without your yes.
- **GitHub webhook (optional).** PRs are checked every `AGENT_PR_SYNC_MINUTES`. For instant updates, set
  `GITHUB_WEBHOOK_SECRET` and point a repository webhook (content type JSON; events: pull requests, reviews,
  issue comments, check suites) at `https://<your-host>/webhooks/github`. Requests are verified with
  GitHub's HMAC signature. The API listens on `API_HOST:API_PORT`, so this needs a reverse proxy or tunnel.
- **Isolation.** Each ticket works in its own git worktree with a wall-clock timeout, a per-run and a monthly
  budget and the worker's permission mode. There is no container: the worker runs as the bot's user.

## Settings

| Setting | Meaning |
|---|---|
| `AGENT_THREADS` | A Discord thread per ticket (default on). |
| `AGENT_THREAD_IDLE_HOURS` | Hours without activity before a finished ticket's thread is archived (0 = only merged/closed). |
| `AGENT_ARTIFACTS` | Where run output, diffs and test logs are kept (default `data/artifacts`; empty = off). |
| `AGENT_MERGE_METHOD` | `merge`, `squash` or `rebase` for a confirmed merge. |
| `AGENT_VERIFY_TIMEOUT` | Seconds the assistant's own re-run of the test command may take. |
| `GITHUB_WEBHOOK_SECRET` | Enables `POST /webhooks/github`. |
| `HARNESS_MODEL` / `HARNESS_LLM_URL` | A local coding model as worker tier `local` (through OpenCode). |
| `AGENT_REPOS` | `name=path,…`. Only these; the model picks a name, never a path. Empty = skill off. |
| `AGENT_NEW_PROJECTS` | Folder where tickets without a repository start a new local git project. Empty = such tickets are refused. |
| `CLAUDE_PATH` | The CLI binary. Default: `~/.local/bin/claude` if present. |
| `AGENT_TIERS` / `AGENT_DEFAULT_TIER` | Worker tiers as `name=backend:model`, and the one used when unspecified. |
| `AGENT_REVIEWERS` | Second-opinion reviewers for ticket PRs: tier names or `backend:model`. Empty = off. |
| `AGENT_REVIEW_BUDGET_USD` / `AGENT_REVIEW_COMMENT` | Spend cap of a review of the smallest PR (default 1) / post automatic reviews on the PR, with comments on the code (default on). |
| `AGENT_REVIEW_BUDGET_PER_1K_LINES_USD` / `AGENT_REVIEW_BUDGET_MAX_USD` | Added to a review's cap per 1,000 lines the PR adds or removes (default 2; 0 = flat) / the most one review may cost (default 8). |
| `AGENT_REVIEW_SETUP` | Install dependencies and run the repository's checks in a review's checkout before the reviewer starts (default on). |
| `OPENCODE_PATH` | The OpenCode CLI. Default: found under `~/.nvm`, `~/.opencode/bin` or `~/.local/bin`. |
| `AGENT_MAX_BUDGET_USD` / `AGENT_MONTHLY_BUDGET_USD` | Per run (enforced by Claude Code) / per month (checked before each run and review; runs still going count with their full budget, and so do runs that ended without reporting a cost after doing some work or being cut off, e.g. timed out or stopped). |
| `AGENT_MAX_CONCURRENT` | Parallel runs. Keep 1 on a Pro plan. |
| `AGENT_TIMEOUT_MINUTES` | A run is stopped after this long. |
| `AGENT_AUTO_RETRIES` | Automatic resumes after a transient error (network, TLS, provider 5xx). Auth, budget and credit problems are never retried. |
| `AGENT_PERMISSION_MODE` | Claude Code permission mode for unattended runs (`auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`). Denied tool calls are counted in the result. |
| `AGENT_WORKTREES` | Where worktrees live (default `~/.cache/little-buddy/worktrees`). |
| `API_TOKEN`, `API_HOST`, `API_PORT` | The HTTP API for `buddyctl.py`. Off unless the token is set. |

## Troubleshooting

- **"❌ … credentials are missing or expired"**: for a Claude tier, run `claude` as the service user and `/login`
  (or refresh `CLAUDE_CODE_OAUTH_TOKEN`); for an OpenCode tier, check the provider key in `.env`.
- **OpenCode run ends with "tool call(s) were blocked"**: the permission file denied something it needed.
  Check `!ticket <n>` for which command, and adjust `~/.config/opencode/opencode.json`.
- **"usage limit was hit"**: the plan's window is exhausted; the task is marked failed. `!continue` it later.
- **Run finished with denied tool calls**: the permission mode blocked something. Check `!ticket <n>` and
  consider `AGENT_PERMISSION_MODE=acceptEdits` or `bypassPermissions` (the worktree limits the blast radius).
- **Nothing starts**: `!tickets` shows `queued` forever → check the bot log for `[jobs]`/`[skills] delegate` errors,
  and that `AGENT_REPOS` paths exist and are git checkouts.

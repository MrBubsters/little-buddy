# Development guidelines

These rules apply to every change in this repository, whether a person or a coding agent makes it.
They are the same in every repository on this machine; only the "This repository" section differs.

## Pull request titles

Every PR title has this form:

```
<type>(<scope>): <summary>
```

- **type** is required, lowercase, from the table below.
- **scope** is optional, lowercase, and names the part of the code the change is in (see "Scopes" below).
  Leave it out when the change spans the whole project.
- **summary**: imperative mood ("add", not "added" or "adds"), starts lowercase, no period at the end.
  Describe what the change does, not who asked for it: no ticket numbers, bot names or "as requested".
- The whole title is **72 characters or fewer**.
- A change that breaks existing usage (removed command, renamed setting, changed file format) adds `!`
  after the type or scope (`feat(api)!: ...`) and explains the migration in the PR body under
  "Breaking change".

### Types

| Type | Use it for |
|---|---|
| `feat` | A new capability: a command, tool, option, screen or endpoint that did not exist. |
| `fix` | Something that was broken now works as intended. |
| `polish` | Refining something that already works: wording, layout, styling, messages, small UX touch-ups, removing clutter. **Always used when the request says "polish"**, whatever the files touched. |
| `docs` | Documentation only (README, docs/, comments, this file). |
| `refactor` | Restructuring code without changing what it does. |
| `perf` | Faster or lighter, same behaviour. |
| `test` | Adding or fixing tests only. |
| `style` | Formatting only: whitespace, import order, lint autofixes. No change in output. |
| `build` | Dependencies, packaging, build scripts. |
| `ci` | CI and automation configuration. |
| `chore` | Maintenance that fits nothing above (config, ignore files, housekeeping). |
| `revert` | Undoing an earlier change: `revert: <title of the reverted PR>`. |

Choosing a type:

1. The request says **polish** -> `polish`. This rule wins over all others.
2. Otherwise pick the type of the change a user of the project would notice first: `fix` before `feat`,
   `feat` before `polish`, `polish` before `perf`, `perf` before `refactor`, and so on down the table.
3. One PR has one type. If a change needs two (a fix and an unrelated feature), make two PRs.

### Examples

| Request | PR title |
|---|---|
| "fix the webhook retry bug" | `fix(webhooks): retry deliveries after a 5xx response` |
| "add a dark mode toggle" | `feat(web): add a dark mode toggle` |
| "polish the readme and remove the emojis" | `polish(readme): remove emojis and tighten wording` |
| "polish the settings page" | `polish(web): align settings labels and spacing` |
| "document the deploy steps" | `docs: describe deploying with systemd` |
| "split the giant module up" | `refactor(core): split service.ts by domain` |
| "bump discord.js" | `build: update discord.js to 14.19` |

## Branch names

```
<type>/<short-kebab-description>
```

Same types as PR titles, lowercase words joined by `-`, no ticket numbers unless an agent made it:
`fix/webhook-retry`, `feat/dark-mode`, `polish/readme`. Branches made by little-buddy's coding agents
are named `agent/<ticket>-<description>` and keep that prefix.

## Commit messages

The first line follows the PR title format (`fix(api): handle empty bodies`), 72 characters or fewer.
After a blank line, the body says *why* the change was made when that isn't obvious. GitHub's merge
commits ("Merge pull request #12 ...") are fine as they are.

## Pull request body

Use these sections (the PR template provides them):

- **Summary**: what changed and why, in two or three sentences.
- **Changes**: the notable changes, one bullet each.
- **Verification**: what was run (the commands in "Checks" below) and what was tested by hand.
- **Breaking change**: only when the title has `!`; how to migrate.

Link the issue it resolves with `Fixes #<n>`. Keep unrelated changes out: if you find a separate bug,
open an issue for it instead of fixing it in the same PR.

## Naming in code

- Names say what something is or does. No abbreviations beyond the common ones (`id`, `url`, `db`,
  `api`, `config`); no single letters outside short loops and math.
- Booleans read as yes/no questions (`is_ready` / `isReady`, `has_pr` / `hasPr`).
- Functions start with a verb (`load_config`, `fetchDeck`); classes and types are nouns.
- Constants and environment variables are `UPPER_SNAKE_CASE`. Related settings share a prefix (`GCAL_`, `AGENT_`).
- Match the conventions already used in the file you are editing; the rules for this repository's
  language are below.

## This repository: little-buddy

Python 3 Discord assistant (`bot.py`, `core/`, `skills/`, `tests/`).

### Scopes

`agent`, `router`, `llm`, `tools`, `db`, `api`, `discord`, `cli`, `config`, `deploy`, and one per skill:
`planner`, `delegate`, `checkins`, `jobs`, `memory`, `system`, `utilities`, `web`.

### Naming (Python)

- Modules, packages, functions, methods and variables: `snake_case` (`gcal.py`, `open_ticket`).
- Classes: `PascalCase`. Constants: `UPPER_SNAKE_CASE`. Internal helpers: leading underscore (`_parse_due`).
- Tests: files `test_<module>.py`, methods `test_<behaviour>` describing what must hold
  (`test_close_means_complete_not_delete`).
- Tools the model can call: `verb_noun` in `snake_case` (`add_item`, `open_ticket`, `merge_pr`).
- Chat commands: `!` plus one lowercase word (`!agenda`, `!confirm`).
- Settings: `UPPER_SNAKE_CASE` with the skill's prefix (`AGENT_`, `GCAL_`, `LLM_`), documented in `.env.example`.

### Checks

```
.venv/bin/python -m unittest discover tests
```

## Before you open the PR

- [ ] The title follows the format above, with the right type (`polish` for polish requests).
- [ ] The checks above pass.
- [ ] No secrets, `.env` files, local paths or personal data are committed.
- [ ] The README or docs are updated when behaviour, commands or settings changed.

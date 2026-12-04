# PR guidelines audit

Snapshot taken 2026-12-04 from each repository's default branch. This file covers public projects only,
because this repository is public.

"PR guidelines" here means a `CONTRIBUTING` file, a pull request template, `CLAUDE.md` / `AGENTS.md`,
`CODEOWNERS`, or PR instructions in the README or `docs/`.

## Summary

| Project | Written PR guidelines for contributors | PR rules for delegated agents |
|---|---|---|
| little-buddy | None | Yes, from the delegation prompt |
| minecraft-ai | None | Only what the delegation prompt supplies |

Neither project has a `CONTRIBUTING` file, PR template, `CLAUDE.md`, `AGENTS.md` or `CODEOWNERS`.

## little-buddy

There is no contributor-facing PR policy. The rules that exist apply to delegated tickets.

From the system prompt in [`skills/delegate/runner.py`](../skills/delegate/runner.py):

- Run the project's tests if it has any, commit with a clear message, push and open a PR against the base branch.
- Title: short and imperative, under 70 characters, describing the change rather than the ticket number.
- Body: the ticket header, then Summary, Changes and Verification sections.
- Never merge, force-push or touch other branches.
- Report unrelated bugs as GitHub issues instead of fixing them in the same change.

[`docs/delegation.md`](delegation.md) describes the branch naming, the PR header the bot adds when it is
missing, the blocked git commands, and the confirmation needed before a merge. It explains how the bot
behaves and is not written as a guide for contributors.

Recent PRs do not all follow one body format: ticket PRs may use the layout above, while others use
different headings or none.

## minecraft-ai

No PR guidance was found in the README or `docs/`. There is no `test` script in `package.json`; a
`typecheck` script exists, but nothing says to run it before opening a PR. A delegated ticket therefore
gets the generic rules above and no project-specific ones.

## Possible next step

A short `.github/pull_request_template.md` (Summary, Changes, Verification) plus a `CONTRIBUTING.md` or
`CLAUDE.md` naming the check commands would cover both people and agents. For little-buddy the test command is
`python -m unittest discover tests`.

---
name: bstack:ship
description: 'Ship prep — sync, diff review, tests, commit (on approval), PR body draft. The user pushes and opens the PR.'
argument-hint: '[optional: PR title hint]'
model: sonnet
---

# /bstack:ship

> **TASK TRACKING:** Create one task per numbered step. Mark each complete as you go.

Land-prep flow: confirms tests are green, commits **only after explicit user approval**, and drafts the PR body. **This repo's CLAUDE.md git rules win:** never `git push`, never `gh pr create`; pushing and opening the PR are left to the user.

## MCP usage

| MCP | When | What for |
|---|---|---|
| GitHub | After the user opened the PR | `get_pull_request_status` for CI checks (read-only) |

## Steps

1. **Base branch sync** — base is `main`. `git fetch`, then merge or rebase onto `origin/main`. Stop on conflicts.
2. **Diff review** — `git diff origin/main...HEAD`. Sanity check: no debug logs, no secrets, no `.env` changes, no commented-out blocks.
3. **Tests** — `uv run pytest`. Block on failure.
4. **Commit (approval gate)** — show file list, message and branch, then wait for an explicit "yes". Message format: `<type>(T0xx): <one-line>` (ticket ID from the branch name, e.g. `feat/T005-search-providers`). No `Co-authored-by: Claude` or any Claude attribution.
5. **PR body draft** — fill `.github/pull_request_template.md` (Ticket · What changes · Why changed · Conclusion with the pasted `uv run pytest` output) and print it for the user.
6. **Hand off** — tell the user to run `git push -u origin <branch>` and open the PR themselves. Stop here.

## Hard rules

- Never `--no-verify`, `--force` to main, or amend a pushed commit (use a new commit instead).
- Never include unrelated files in the PR — if `git status` shows extras, ask before staging.
- If CI fails on first run, surface it — don't auto-retry silently.

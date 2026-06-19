# Claude Code Usage Tracker

A lightweight macOS **menu bar** app that tracks [Claude Code](https://claude.com/claude-code)
token usage — per chat session, with optional debug analytics showing which prompts, tools,
and skills cost the most tokens.

Built with [`rumps`](https://github.com/jaredks/rumps) (no Xcode / Swift build required) and
managed with [`uv`](https://docs.astral.sh/uv/).

## How it works

Claude Code writes one JSONL transcript per session under
`~/.claude/projects/<project>/<session>.jsonl`. This app reads those files
(incrementally — it only re-reads new bytes), and aggregates the `usage` blocks on each
assistant message into:

- **per session** — total tokens, output tokens, and estimated cost
- **per prompt** — tokens attributed to each user prompt
- **per tool** — call count and estimated *result tokens* (how much each tool dumped back
  into context — the usual culprit for token bloat)
- **per skill** — `Skill` invocations by name

Nothing is sent anywhere; it only reads local files.

## Run

```sh
uv run claude-usage
```

`uv` creates the virtualenv and installs `rumps` on first run. The app appears as
`⚡ <tokens> $<cost>` in the menu bar (today's totals across all sessions).

To launch without the entry point:

```sh
uv run python -m claude_usage.app
```

## The menu

- **Today** — total tokens, cost, and session count for today
- **Active** — the most recently updated session (project, current prompt, branch)
- **Recent sessions** — submenu per session with totals and its top prompts
- **Debug mode** — checkable toggle (persisted to `~/.claude-usage-tracker.json`)
- **🔍 Debug analytics** (shown when debug is on):
  - **Heaviest prompts** — which prompts drove the most tokens
  - **Heaviest tools** — tools ranked by estimated result tokens fed back into context
  - **Skills used** — skill invocation counts

## Cost accuracy

Pricing lives in `claude_usage/tracker.py` (`PRICING`). Costs use list per-MTok rates with
cache reads at ~0.10×, 5-minute cache writes at 1.25×, and 1-hour writes at 2×. **Verify the
rates against current pricing** at <https://platform.claude.com/docs/pricing> and edit the
table if needed — token counts are exact; dollar figures are estimates.

> Tool "result tokens" are estimated from the serialized result size (~4 chars/token), so they
> are an approximation of context cost, not a billed figure.

## Develop

```sh
uv run ruff check .
```

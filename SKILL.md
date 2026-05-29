---
name: selfreflect
description: Analyzes the just-ended coding session for friction patterns and proposes actionable improvements (new skills, slash commands, CLAUDE.md edits). Triggers automatically via session-end hooks on both Claude Code and Cursor. Can also be invoked on demand. Use this skill when the user says "review my session", "what should I do differently", "selfreflect", "what patterns are in my recent work", or asks about friction analysis on their agent traces.
---

# selfreflect

Analyzes coding-agent sessions (Claude Code + Cursor, WSL + Windows host) for
friction patterns and surfaces:

- Per-session retrospectives (outcome verdict, approach review, recommendations)
- Cross-session pattern detection
- Drafted skill / slash-command / CLAUDE.md additions for recurring patterns,
  for the user to review and approve

## When you're invoked

The user is asking about session analysis or wants to review what patterns
have emerged from their recent work.

Available subcommands of the `selfreflect` CLI:

| Command | Purpose |
|---|---|
| `selfreflect hook --transcript <path>` | Process one just-ended session (signals → synthesis → per-session report). Usually called by hooks automatically. |
| `selfreflect recommendations [--window day\|week\|month\|all]` | Regenerate the curated two-track recommendation digests (one for AI, one for user prompt-skills) |
| `selfreflect review` | (Phase 2) List pending proposal drafts and let the user approve / edit / reject each |
| `selfreflect report` | Render all artifacts: per-session reports, daily summary, weekly trends, curated docs |
| `selfreflect config` | Show which trace sources are configured |
| `selfreflect install` | Re-register hooks on Claude Code + Cursor for both WSL-native and Windows-host installs |

Reports live under `~/.selfreflect/reports/`:

- `README.md` — overview / index
- `recommendations-for-ai.md` — agent-side: CLAUDE.md additions, MCP config, behavior rules
- `recommendations-personal.md` — user-side: prompt-skills, how to work with AI more effectively
- `sessions/<trace-date>/<session-id>.md` — per-session retrospectives
- `trends.md` — weekly rolling per-source breakdown

## Notes

- All four trace sources are supported: `claude-wsl`, `claude-win`, `cursor-wsl`, `cursor-win`.
  The hook script auto-detects which one by inspecting the transcript path.
- Per-session synthesis runs in the background after a session ends (~30-60s) so
  the user's next prompt isn't blocked.
- Cross-session pattern proposals (phase 2) emit drafted skill/command files
  to `~/.selfreflect/pending-proposals/`; the user reviews each with
  `selfreflect review`. Approved drafts install directly into the matching
  skills/commands directory for the platform+host pair where the pattern
  was observed (Claude Code WSL/Win, Cursor WSL/Win).

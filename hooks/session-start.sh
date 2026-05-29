#!/usr/bin/env bash
# selfreflect SessionStart hook — surfaces pending proposals and recent-session
# warnings to the agent by printing a JSON envelope to stdout.
#
# Claude Code: `hookSpecificOutput.additionalContext` gets injected into the
# session's initial context.
# Cursor:      `additional_context` does the equivalent.
#
# Must return quickly (< ~200ms) — this is synchronous. The notify command
# just hits SQLite and the filesystem; no LLM calls, no network.

set -u

SELFREFLECT_BIN="${SELFREFLECT_BIN:-selfreflect}"

# Detect platform from the env vars each surface sets.
if [ -n "${CURSOR_TRANSCRIPT_PATH:-}" ] || [ -n "${CURSOR_PROJECT_DIR:-}" ] \
    || [ -n "${CURSOR_VERSION:-}" ]; then
  FORMAT=cursor
else
  FORMAT=claude-code
fi

"$SELFREFLECT_BIN" notify --format "$FORMAT" 2>/dev/null || true
exit 0

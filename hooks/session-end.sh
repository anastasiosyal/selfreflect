#!/usr/bin/env bash
# selfreflect session-end hook — wired up by `selfreflect install`.
#
# Both Claude Code (Stop/SessionEnd) and Cursor (sessionEnd) pass a JSON
# envelope over stdin with at minimum a `transcript_path` (Cursor) or
# `session_file` (Claude Code) field.
#
# We need to (a) consume stdin synchronously so the JSON isn't lost when we
# detach, then (b) hand it to the background `selfreflect hook` invocation via
# an env var. The hook script returns quickly so the agent's next response
# isn't blocked while LLM calls complete.

set -u

SELFREFLECT_BIN="${SELFREFLECT_BIN:-selfreflect}"
LOG="${SELFREFLECT_LOG:-$HOME/.selfreflect/hook.log}"
mkdir -p "$(dirname "$LOG")"

# Step 1: drain stdin while we still have it. The parent shell will close stdin
# on exit, so the backgrounded child wouldn't be able to read it.
INPUT_JSON=""
if [ ! -t 0 ]; then
  INPUT_JSON=$(cat 2>/dev/null || true)
fi

# Step 2: background the actual work. Pass the JSON via env var to dodge stdin
# inheritance issues across the fork.
(
  SELFREFLECT_HOOK_INPUT="$INPUT_JSON" \
    "$SELFREFLECT_BIN" hook >>"$LOG" 2>&1 </dev/null
) &
disown $! 2>/dev/null || true

# Hooks expect quick return — exit 0 immediately so the agent isn't blocked.
exit 0

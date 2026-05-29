"""Hook entry point — called by Claude Code's Stop/SessionEnd hook or Cursor's sessionEnd.

The hook script reads ``$TRANSCRIPT_PATH`` (or equivalent) from its environment / stdin
and invokes this module via the ``selfreflect hook`` subcommand. We then:

1. Detect platform + host from the path.
2. Ingest just this session into SQLite (incremental).
3. Run signal detectors over this session's events.
4. Synthesize the per-session retrospective.
5. Trigger the proposer if any pattern crosses the conservative threshold.

The work runs synchronously in a detached subprocess (started by the shell hook),
so the user's next prompt isn't blocked while LLM calls complete.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from .adapters.platform import PlatformInfo, detect_from_transcript
from .config import REPORTS_DIR, load_config
from .db import connect, init_db


def _ingest_one(conn: sqlite3.Connection, transcript_path: Path,
                info: PlatformInfo) -> int:
    """Dispatch to the right per-source ingester. Returns events inserted."""
    if info.platform == "claude-code":
        from .adapters.claude_code import ingest_file
        return ingest_file(conn, transcript_path, info.source_tag)
    if info.platform == "cursor":
        # Cursor CLI: transcript_path is a store.db (per-session SQLite).
        # Cursor IDE: transcript_path is the shared globalStorage state.vscdb.
        p = str(transcript_path)
        if p.endswith("store.db") or "/.cursor/chats/" in p:
            from .adapters.cursor import ingest_wsl_session
            return ingest_wsl_session(conn, transcript_path)
        # Win IDE store — ingest the whole shared db; sessions are reconstructed
        # from composerData entries (incremental gates handle re-runs).
        from .adapters.cursor import ingest_win
        stats = ingest_win(conn, transcript_path)
        return stats.get("events_inserted", 0)
    return 0


def _resolve_session_id_for_transcript(
    conn: sqlite3.Connection, transcript_path: Path, info: PlatformInfo,
) -> str | None:
    """Resolve the session_id by reading the transcript file directly.

    The sessions table can't be reverse-keyed from file_path because subagent
    JSONL files share their parent's sessionId — only the first-seen file wins
    the sessions row, so a later lookup by exact file_path misses.
    """
    p = transcript_path
    # Claude Code JSONL — first record with a sessionId field.
    if info.platform == "claude-code" and str(p).endswith(".jsonl"):
        try:
            with p.open(errors="replace") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    sid = rec.get("sessionId")
                    if sid:
                        return sid
        except OSError:
            pass
    # Cursor CLI store.db — agentId from the meta blob.
    if info.platform == "cursor" and str(p).endswith("store.db"):
        from .adapters.cursor import _wsl_session_metadata
        meta = _wsl_session_metadata(p)
        if meta.get("agent_id"):
            return meta["agent_id"]
    # Last resort: file_path lookup in the DB (matches v1 behavior).
    row = conn.execute(
        "SELECT id FROM sessions WHERE file_path = ? ORDER BY last_seen_at DESC LIMIT 1",
        (str(p),),
    ).fetchone()
    return row["id"] if row else None


def _run_signals_for_session(conn: sqlite3.Connection, session_id: str) -> int:
    """Run all tier-1/tier-2 detectors against one session. Returns signals inserted."""
    from .signals.base import insert_signal, load_session_events
    from .signals.detectors import DETECTORS

    # Clear prior signals for this session (idempotent re-run on the same transcript).
    conn.execute("""
        DELETE FROM enrichments WHERE signal_id IN (
            SELECT id FROM signals WHERE session_id = ?
        )
    """, (session_id,))
    conn.execute("DELETE FROM signals WHERE session_id = ?", (session_id,))

    events = load_session_events(conn, session_id)
    if not events:
        return 0
    inserted = 0
    for _name, detect_fn in DETECTORS:
        for sig in detect_fn(events):
            sig.session_id = session_id
            insert_signal(conn, sig)
            inserted += 1
    conn.commit()
    return inserted


def _synthesize_session(conn: sqlite3.Connection, session_id: str, model: str,
                         redaction_enabled: bool) -> bool:
    """Synthesize one session via claude -p. Returns True on success."""
    from .enrich import ClaudeCliClient
    from .synthesize import (
        build_synthesis_prompt, parse_synthesis_response,
    )
    prompt = build_synthesis_prompt(conn, session_id, redaction_enabled)
    client = ClaudeCliClient()
    raw = client.complete(prompt, model)
    parsed = parse_synthesis_response(raw)
    conn.execute(
        "INSERT OR REPLACE INTO session_synthesis(session_id, takeaway, "
        "recommendations_json, model, tokens_in, tokens_out, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            session_id, parsed["takeaway"],
            json.dumps({
                "session_outcome": parsed["session_outcome"],
                "approach_review": parsed["approach_review"],
                "agent_recommendations": parsed["agent_recommendations"],
                "user_recommendations": parsed["user_recommendations"],
            }, default=str),
            model, len(prompt) // 4, len(raw) // 4,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    return True


def _write_per_session_report(conn: sqlite3.Connection, session_id: str) -> Path | None:
    from .report.session import render_session_report
    rep = render_session_report(conn, session_id)
    return rep.output_path if rep else None


def run_hook(transcript_path: str, *, skip_llm: bool = False,
             verbose: bool = False) -> int:
    """Entry point. Returns 0 on success, non-zero on routed error.

    Designed to be called from a hook script in a detached subprocess so the
    user's next prompt isn't blocked.
    """
    p = Path(transcript_path).expanduser()
    if not p.exists():
        print(f"selfreflect: transcript not found: {p}", file=sys.stderr)
        return 1

    info = detect_from_transcript(p)
    if info.platform == "unknown":
        print(f"selfreflect: could not identify platform for {p}", file=sys.stderr)
        return 1

    cfg = load_config()
    init_db()

    with connect() as conn:
        n_events = _ingest_one(conn, p, info)
        session_id = _resolve_session_id_for_transcript(conn, p, info)
        if not session_id:
            print(f"selfreflect: ingested {n_events} events but couldn't resolve "
                  f"session_id for {p}", file=sys.stderr)
            return 2

        n_signals = _run_signals_for_session(conn, session_id)

        synthesized = False
        if not skip_llm and n_signals > 0:
            try:
                synthesized = _synthesize_session(
                    conn, session_id, cfg.enrichment_model, cfg.redaction_enabled,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"selfreflect: synthesis skipped — {exc}", file=sys.stderr)

        report_path = _write_per_session_report(conn, session_id)

    msg = (f"selfreflect: {info.source_tag} session — "
           f"{n_events} new events, {n_signals} signals"
           + (", synthesized" if synthesized else "")
           + (f", report at {report_path}" if report_path else ""))
    if verbose:
        print(msg)
    else:
        # Single brief line — what the user sees if the hook's output is surfaced.
        print(msg.split(",")[0])
    return 0

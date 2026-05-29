"""Claude Code JSONL adapter — reads ~/.claude/projects/**/*.jsonl, emits normalized events.

Source tags: claude-wsl | claude-win.
Incremental via sessions.processed_offset (byte offset). Subagent files (under
.../<parent_uuid>/subagents/) are linked to their parent session id.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .event_schema import (
    EVENT_ASSISTANT_MSG,
    EVENT_INTERRUPT,
    EVENT_SYSTEM,
    EVENT_THINKING,
    EVENT_TOOL_CALL,
    EVENT_TOOL_RESULT,
    EVENT_USAGE,
    EVENT_USER_MSG,
    MAX_TEXT,
    MAX_TOOL_INPUT,
    MAX_TOOL_OUTPUT,
    NormalizedEvent,
    hash_tool_input,
    looks_like_interrupt,
    truncate,
)

# Top-level record types we skip for v0.1 (not friction-relevant).
SKIPPED_TYPES = frozenset({
    "permission-mode", "attachment", "file-history-snapshot",
    "ai-title", "last-prompt",
})


def discover_session_files(root: Path) -> list[Path]:
    """Find all *.jsonl files recursively (includes subagent traces)."""
    if not root.is_dir():
        return []
    return sorted(root.rglob("*.jsonl"))


def parent_session_id_for(path: Path) -> str | None:
    """If path is under <parent_uuid>/subagents/, return the parent UUID; else None."""
    parts = path.parts
    if "subagents" not in parts:
        return None
    idx = parts.index("subagents")
    if idx == 0:
        return None
    return parts[idx - 1]


def parse_jsonl(path: Path, start_offset: int = 0) -> Iterable[tuple[int, dict]]:
    """Yield (post_line_offset, record) tuples; skip malformed lines silently.

    post_line_offset is the byte position AFTER the line was consumed, suitable
    for resuming with seek(offset).
    """
    with path.open("rb") as f:
        if start_offset:
            f.seek(start_offset)
        while True:
            raw = f.readline()
            if not raw:
                break
            offset = f.tell()
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                yield offset, json.loads(line)
            except json.JSONDecodeError:
                continue


def _payload_for_user(rec: dict) -> tuple[list[NormalizedEvent], bool]:
    """Return (events, bumps_turn). bumps_turn=True for real user prompts."""
    msg = rec.get("message", {})
    content = msg.get("content", "") if isinstance(msg, dict) else ""
    session_id = rec.get("sessionId", "")
    ts = rec.get("timestamp")
    events: list[NormalizedEvent] = []

    if isinstance(content, str):
        text = content
        events.append(NormalizedEvent(
            session_id=session_id, ts=ts, turn_index=-1,
            event_type=EVENT_USER_MSG,
            payload={"text": truncate(text, MAX_TEXT), "len": len(text)},
        ))
        if looks_like_interrupt(text):
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=-1,
                event_type=EVENT_INTERRUPT,
                payload={"text": truncate(text, 512)},
            ))
        return events, bool(text and not looks_like_interrupt(text))

    if isinstance(content, list):
        # User-side content blocks: tool_result (continuation) OR text
        # (interrupt notices and post-tool user replies are encoded this way).
        bumps = False
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_result":
                output = block.get("content", "")
                output_str = output if isinstance(output, str) else json.dumps(output, default=str)
                events.append(NormalizedEvent(
                    session_id=session_id, ts=ts, turn_index=-1,
                    event_type=EVENT_TOOL_RESULT,
                    payload={
                        "tool_use_id": block.get("tool_use_id", ""),
                        "is_error": bool(block.get("is_error", False)),
                        "output_preview": truncate(output_str, MAX_TOOL_OUTPUT),
                        "output_len": len(output_str),
                    },
                ))
            elif btype == "text":
                text = block.get("text", "")
                if not text:
                    continue
                events.append(NormalizedEvent(
                    session_id=session_id, ts=ts, turn_index=-1,
                    event_type=EVENT_USER_MSG,
                    payload={"text": truncate(text, MAX_TEXT), "len": len(text)},
                ))
                if looks_like_interrupt(text):
                    events.append(NormalizedEvent(
                        session_id=session_id, ts=ts, turn_index=-1,
                        event_type=EVENT_INTERRUPT,
                        payload={"text": truncate(text, 512)},
                    ))
                else:
                    # Non-interrupt user text in list form (post-tool input)
                    # genuinely starts a new turn, like a string user_msg would.
                    bumps = True
        return events, bumps

    return events, False


def _payload_for_assistant(rec: dict) -> list[NormalizedEvent]:
    msg = rec.get("message", {})
    if not isinstance(msg, dict):
        return []
    session_id = rec.get("sessionId", "")
    ts = rec.get("timestamp")
    events: list[NormalizedEvent] = []

    usage = msg.get("usage")
    if isinstance(usage, dict):
        events.append(NormalizedEvent(
            session_id=session_id, ts=ts, turn_index=-1,
            event_type=EVENT_USAGE,
            payload={
                "request_id": rec.get("requestId", ""),
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
                "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
                "model": msg.get("model", ""),
                "service_tier": usage.get("service_tier", ""),
            },
        ))

    content = msg.get("content", [])
    if not isinstance(content, list):
        return events

    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text", "")
            if text:
                events.append(NormalizedEvent(
                    session_id=session_id, ts=ts, turn_index=-1,
                    event_type=EVENT_ASSISTANT_MSG,
                    payload={"text": truncate(text, MAX_TEXT), "len": len(text)},
                ))
        elif btype == "thinking":
            thinking_text = block.get("thinking", "")
            sig = block.get("signature", "")
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=-1,
                event_type=EVENT_THINKING,
                payload={
                    "thinking_len": len(thinking_text) if thinking_text else 0,
                    "signature_len": len(sig) if sig else 0,
                    "redacted": (not thinking_text),
                },
            ))
        elif btype == "tool_use":
            name = block.get("name", "unknown")
            tinput = block.get("input", {})
            input_str = json.dumps(tinput, default=str) if not isinstance(tinput, str) else tinput
            # Extract file_path-ish keys for cheaper signal access.
            file_path = None
            if isinstance(tinput, dict):
                file_path = tinput.get("file_path") or tinput.get("path") or tinput.get("file")
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=-1,
                event_type=EVENT_TOOL_CALL,
                payload={
                    "tool_use_id": block.get("id", ""),
                    "name": name,
                    "input_preview": truncate(input_str, MAX_TOOL_INPUT),
                    "input_hash": hash_tool_input(tinput),
                    "file_path": file_path,
                },
            ))
    return events


def _payload_for_system(rec: dict) -> list[NormalizedEvent]:
    session_id = rec.get("sessionId", "")
    ts = rec.get("timestamp")
    subtype = rec.get("subtype", "")
    # Keep payload small; carry subtype + a few useful fields.
    payload: dict = {"subtype": subtype}
    for k in ("durationMs", "messageCount", "stopReason", "hookCount", "content"):
        if k in rec:
            v = rec[k]
            if isinstance(v, str):
                v = truncate(v, 1024)
            payload[k] = v
    return [NormalizedEvent(
        session_id=session_id, ts=ts, turn_index=-1,
        event_type=EVENT_SYSTEM, payload=payload,
    )]


def normalize_record(rec: dict, turn_index: int) -> tuple[list[NormalizedEvent], bool]:
    """Convert a single JSONL record into normalized events. Returns (events, bumps_turn)."""
    rtype = rec.get("type", "")
    if rtype in SKIPPED_TYPES:
        return [], False
    if rtype == "user":
        evts, bumps = _payload_for_user(rec)
        ti = turn_index + 1 if bumps else turn_index
        for e in evts:
            e.turn_index = ti
        return evts, bumps
    if rtype == "assistant":
        evts = _payload_for_assistant(rec)
        for e in evts:
            e.turn_index = turn_index
        return evts, False
    if rtype == "system":
        evts = _payload_for_system(rec)
        for e in evts:
            e.turn_index = turn_index
        return evts, False
    return [], False


def _first_session_metadata(path: Path) -> dict:
    """Read the first few records to extract session metadata."""
    meta: dict = {"session_id": None, "cwd": None, "started_at": None}
    for _offset, rec in parse_jsonl(path):
        if "sessionId" in rec and not meta["session_id"]:
            meta["session_id"] = rec["sessionId"]
        if "cwd" in rec and not meta["cwd"]:
            meta["cwd"] = rec["cwd"]
        if "timestamp" in rec and not meta["started_at"]:
            meta["started_at"] = rec["timestamp"]
        if all(meta.values()):
            break
    if not meta["session_id"]:
        meta["session_id"] = path.stem
    return meta


def ingest_file(conn: sqlite3.Connection, file_path: Path, source_tag: str) -> int:
    """Ingest one JSONL file incrementally. Returns count of events inserted this run."""
    stat = file_path.stat()
    cur = conn.execute(
        "SELECT id, processed_offset, file_size, file_mtime FROM sessions WHERE file_path = ?",
        (str(file_path),),
    )
    row = cur.fetchone()

    if row and row["file_size"] == stat.st_size and abs(row["file_mtime"] - stat.st_mtime) < 1e-3:
        return 0  # nothing changed

    if row:
        session_id = row["id"]
        start_offset = row["processed_offset"]
        # Determine highest existing turn_index for this session to continue numbering.
        prev = conn.execute(
            "SELECT MAX(turn_index) AS m FROM events WHERE session_id = ?", (session_id,),
        ).fetchone()
        turn_index = prev["m"] if prev and prev["m"] is not None else -1
    else:
        meta = _first_session_metadata(file_path)
        session_id = meta["session_id"]
        parent_id = parent_session_id_for(file_path)
        # Suppress self-referential parent (subagent files often reuse the parent's sessionId).
        if parent_id == session_id:
            parent_id = None
        conn.execute(
            "INSERT OR IGNORE INTO sessions(id, source, file_path, cwd, started_at, last_seen_at, "
            "parent_session_id, processed_offset, file_size, file_mtime) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0)",
            (session_id, source_tag, str(file_path), meta["cwd"],
             meta["started_at"], meta["started_at"], parent_id),
        )
        start_offset = 0
        turn_index = -1

    inserted = 0
    last_offset = start_offset
    last_ts: str | None = None
    for offset, rec in parse_jsonl(file_path, start_offset):
        events, bumps = normalize_record(rec, turn_index)
        if bumps:
            turn_index += 1
        for ev in events:
            conn.execute(
                "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (ev.session_id or session_id, ev.ts, ev.turn_index, ev.event_type,
                 json.dumps(ev.payload, default=str)),
            )
            inserted += 1
            if ev.ts:
                last_ts = ev.ts
        last_offset = offset

    conn.execute(
        "UPDATE sessions SET processed_offset = ?, file_size = ?, file_mtime = ?, last_seen_at = COALESCE(?, last_seen_at) "
        "WHERE id = ?",
        (last_offset, stat.st_size, stat.st_mtime, last_ts, session_id),
    )
    conn.commit()
    return inserted


def ingest_source(conn: sqlite3.Connection, root: Path, source_tag: str) -> dict:
    """Ingest all *.jsonl under root. Returns stats dict."""
    files = discover_session_files(root)
    stats = {"files": len(files), "events_inserted": 0, "files_processed": 0, "errors": 0}
    for f in files:
        try:
            n = ingest_file(conn, f, source_tag)
            stats["events_inserted"] += n
            stats["files_processed"] += 1
        except Exception as e:  # noqa: BLE001 — log and continue
            stats["errors"] += 1
            print(f"  ingest error on {f}: {e}")
    return stats

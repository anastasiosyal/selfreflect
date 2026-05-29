"""Cursor adapter — both WSL CLI sessions and Windows IDE conversations.

Two distinct schemas feed the same normalized event stream:

- **cursor-wsl** (Cursor CLI on Linux): one SQLite per session at
  ``~/.cursor/chats/<chatId>/<agentId>/store.db``.
  - ``meta(key, value)``: single row; value is hex-encoded JSON
    ``{agentId, latestRootBlobId, name, mode, createdAt}``.
  - ``blobs(id, data)``: content-addressed; ``data`` is a JSON string
    ``{role, content, id, providerOptions}``. Order by ROWID = chronological.

- **cursor-win** (Cursor IDE on Windows): single shared DB at
  ``Cursor/User/globalStorage/state.vscdb``.
  - ``cursorDiskKV(key, value)``:
    - ``agentKv:bubbleCheckpoint:<conversationId>:<bubbleId>`` → 64-char hex SHA-256
      pointing to the content blob.
    - ``agentKv:blob:<hash>`` → hex-encoded JSON content (matches WSL blob format),
      OR protobuf binary (77% of blobs; skipped with a counter — partial coverage).
  - Conversations reconstructed by grouping bubbleCheckpoints by conversationId,
    ordering by ROWID.

Both feed ``NormalizedEvent`` instances tagged with the appropriate source.
"""
from __future__ import annotations

import binascii
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .event_schema import (
    EVENT_ASSISTANT_MSG,
    EVENT_SYSTEM,
    EVENT_THINKING,
    EVENT_TOOL_CALL,
    EVENT_TOOL_RESULT,
    EVENT_USER_MSG,
    MAX_TEXT,
    MAX_TOOL_INPUT,
    MAX_TOOL_OUTPUT,
    NormalizedEvent,
    hash_tool_input,
    truncate,
)


# --------------------------------------------------------------------------- #
# Shared blob → events conversion (Cursor uses both `tool-call`/`tool-result`/
# `reasoning` content-block types; map to our normalized types).
# --------------------------------------------------------------------------- #
def blob_to_events(blob: dict, session_id: str, ts: str | None, turn_index: int
                   ) -> tuple[list[NormalizedEvent], bool]:
    """Convert one decoded Cursor blob (JSON dict) to events. Returns (events, bumps_turn).

    bumps_turn=True only for genuine user prompts (role=user with string content).
    """
    role = blob.get("role")
    content = blob.get("content")
    events: list[NormalizedEvent] = []

    if role == "user":
        if isinstance(content, str):
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=turn_index,
                event_type=EVENT_USER_MSG,
                payload={"text": truncate(content, MAX_TEXT), "len": len(content)},
            ))
            return events, True
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text", "")
                    if text:
                        events.append(NormalizedEvent(
                            session_id=session_id, ts=ts, turn_index=turn_index,
                            event_type=EVENT_USER_MSG,
                            payload={"text": truncate(text, MAX_TEXT), "len": len(text)},
                        ))
            return events, bool(events)

    if role == "assistant" and isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = block.get("text", "")
                if text:
                    events.append(NormalizedEvent(
                        session_id=session_id, ts=ts, turn_index=turn_index,
                        event_type=EVENT_ASSISTANT_MSG,
                        payload={"text": truncate(text, MAX_TEXT), "len": len(text)},
                    ))
            elif btype == "reasoning":
                rtext = block.get("text") or block.get("reasoning", "")
                events.append(NormalizedEvent(
                    session_id=session_id, ts=ts, turn_index=turn_index,
                    event_type=EVENT_THINKING,
                    payload={
                        "thinking_len": len(rtext) if isinstance(rtext, str) else 0,
                        "signature_len": 0,
                        "redacted": not rtext,
                    },
                ))
            elif btype == "tool-call":
                name = block.get("toolName") or block.get("name", "unknown")
                tinput = block.get("input") or block.get("args", {})
                input_str = (json.dumps(tinput, default=str)
                             if not isinstance(tinput, str) else tinput)
                file_path = None
                if isinstance(tinput, dict):
                    file_path = (tinput.get("file_path") or tinput.get("path")
                                 or tinput.get("file") or tinput.get("target_file"))
                events.append(NormalizedEvent(
                    session_id=session_id, ts=ts, turn_index=turn_index,
                    event_type=EVENT_TOOL_CALL,
                    payload={
                        "tool_use_id": block.get("toolCallId") or block.get("id", ""),
                        "name": name,
                        "input_preview": truncate(input_str, MAX_TOOL_INPUT),
                        "input_hash": hash_tool_input(tinput),
                        "file_path": file_path,
                    },
                ))
        return events, False

    if role == "tool" and isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool-result":
                continue
            output = block.get("result") or block.get("output", "")
            output_str = (output if isinstance(output, str)
                          else json.dumps(output, default=str))
            is_err = bool(block.get("isError") or block.get("is_error", False))
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=turn_index,
                event_type=EVENT_TOOL_RESULT,
                payload={
                    "tool_use_id": block.get("toolCallId") or block.get("tool_use_id", ""),
                    "is_error": is_err,
                    "output_preview": truncate(output_str, MAX_TOOL_OUTPUT),
                    "output_len": len(output_str),
                },
            ))
        return events, False

    if role == "system":
        # System prompt — track that it exists but don't fill the event stream.
        if isinstance(content, str):
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=turn_index,
                event_type=EVENT_SYSTEM,
                payload={"subtype": "system_prompt", "len": len(content)},
            ))
        return events, False

    return events, False


def _read_only_conn(path: Path) -> sqlite3.Connection:
    """Open SQLite in read-only URI mode to coexist with a running Cursor process."""
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# --------------------------------------------------------------------------- #
# WSL Cursor CLI                                                               #
# --------------------------------------------------------------------------- #
def _wsl_session_metadata(db_path: Path) -> dict:
    """Read meta value, hex-decode JSON, return {agentId, createdAt_iso, name}."""
    meta: dict = {"agent_id": None, "created_at": None, "name": None}
    try:
        with _read_only_conn(db_path) as src:
            row = src.execute("SELECT value FROM meta LIMIT 1").fetchone()
        if not row:
            return meta
        raw = row[0]
        if isinstance(raw, str):
            try:
                decoded = binascii.unhexlify(raw).decode("utf-8")
                obj = json.loads(decoded)
            except (binascii.Error, ValueError, UnicodeDecodeError):
                return meta
            meta["agent_id"] = obj.get("agentId")
            meta["name"] = obj.get("name")
            ts_ms = obj.get("createdAt")
            if isinstance(ts_ms, (int, float)):
                meta["created_at"] = datetime.fromtimestamp(
                    ts_ms / 1000, tz=timezone.utc).isoformat()
    except sqlite3.DatabaseError:
        pass
    return meta


def discover_wsl_sessions(chats_root: Path) -> list[Path]:
    """Return list of WSL Cursor CLI store.db paths."""
    if not chats_root.is_dir():
        return []
    return sorted(chats_root.rglob("store.db"))


def ingest_wsl_session(conn: sqlite3.Connection, db_path: Path) -> int:
    """Ingest one WSL CLI session (one store.db). Returns events inserted."""
    stat = db_path.stat()
    # Use file_path as identity (handles file changes); session_id = agentId from meta.
    cur = conn.execute(
        "SELECT id, processed_offset, file_size, file_mtime FROM sessions WHERE file_path = ?",
        (str(db_path),),
    )
    row = cur.fetchone()

    if row and row["file_size"] == stat.st_size and abs(row["file_mtime"] - stat.st_mtime) < 1e-3:
        return 0

    if row:
        session_id = row["id"]
        start_rowid = row["processed_offset"]  # repurposed: max blob ROWID processed
        prev = conn.execute(
            "SELECT MAX(turn_index) AS m FROM events WHERE session_id = ?", (session_id,),
        ).fetchone()
        turn_index = prev["m"] if prev and prev["m"] is not None else -1
    else:
        meta = _wsl_session_metadata(db_path)
        session_id = meta["agent_id"] or db_path.parent.name
        # parent dir = chatId, useful identifier
        cwd = str(db_path.parent.parent.name) + "/" + db_path.parent.name
        conn.execute(
            "INSERT OR IGNORE INTO sessions(id, source, file_path, cwd, started_at, last_seen_at, "
            "parent_session_id, processed_offset, file_size, file_mtime) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, 0, 0, 0)",
            (session_id, "cursor-wsl", str(db_path), cwd,
             meta["created_at"], meta["created_at"]),
        )
        start_rowid = 0
        turn_index = -1

    inserted = 0
    last_rowid = start_rowid
    last_ts = None
    try:
        with _read_only_conn(db_path) as src:
            for r in src.execute(
                "SELECT rowid, data FROM blobs WHERE rowid > ? ORDER BY rowid",
                (start_rowid,),
            ):
                rowid = r[0]
                data = r[1]
                if isinstance(data, bytes):
                    try:
                        data = data.decode("utf-8")
                    except UnicodeDecodeError:
                        last_rowid = rowid
                        continue
                try:
                    blob = json.loads(data)
                except (TypeError, json.JSONDecodeError):
                    last_rowid = rowid
                    continue

                # No per-message timestamp inside WSL blobs; use session start.
                events, bumps = blob_to_events(blob, session_id, None, turn_index + 1 if False else turn_index)
                if bumps:
                    turn_index += 1
                    for ev in events:
                        ev.turn_index = turn_index
                for ev in events:
                    conn.execute(
                        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (session_id, ev.ts, ev.turn_index, ev.event_type,
                         json.dumps(ev.payload, default=str)),
                    )
                    inserted += 1
                last_rowid = rowid
    except sqlite3.DatabaseError as e:
        print(f"  cursor-wsl read error on {db_path}: {e}")

    conn.execute(
        "UPDATE sessions SET processed_offset = ?, file_size = ?, file_mtime = ?, "
        "last_seen_at = COALESCE(?, last_seen_at) WHERE id = ?",
        (last_rowid, stat.st_size, stat.st_mtime, last_ts, session_id),
    )
    conn.commit()
    return inserted


def ingest_wsl(conn: sqlite3.Connection, chats_root: Path) -> dict:
    files = discover_wsl_sessions(chats_root)
    stats = {"files": len(files), "files_processed": 0, "events_inserted": 0, "errors": 0}
    for f in files:
        try:
            n = ingest_wsl_session(conn, f)
            stats["events_inserted"] += n
            stats["files_processed"] += 1
        except Exception as e:  # noqa: BLE001
            stats["errors"] += 1
            print(f"  cursor-wsl error on {f}: {e}")
    return stats


# --------------------------------------------------------------------------- #
# Windows Cursor IDE                                                           #
# --------------------------------------------------------------------------- #
#
# Schema (revised after probing real data — the earlier `agentKv:bubbleCheckpoint`
# path was a dead-end pointing to stub blobs). The real layout:
#
#   composerData:<conversationId>              → raw JSON metadata containing
#       composerId, name, createdAt, lastUpdatedAt,
#       fullConversationHeadersOnly: [{bubbleId, type, serverBubbleId?}, ...]   ← ordered list
#
#   bubbleId:<conversationId>:<bubbleId>       → raw JSON message body:
#       type: 1 (user) | 2 (assistant),
#       text: plain message text,
#       richText: lexical-format JSON (ignored — text is sufficient),
#       toolResults: list (often empty for older sessions)
#
# We treat each conversationId as one selfreflect session.
# --------------------------------------------------------------------------- #

# Skip conversations with fewer than this many bubbles — they are drafts.
MIN_BUBBLES_PER_CONV = 2

# Bubble type → role.
BUBBLE_TYPE_USER = 1
BUBBLE_TYPE_ASSISTANT = 2


def _ms_to_iso(ts_ms) -> str | None:
    if not isinstance(ts_ms, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).isoformat()
    except (OverflowError, ValueError, OSError):
        return None


def _parse_json(val) -> dict | None:
    """Parse a cursorDiskKV value as raw JSON (Cursor IDE stores message data uncompressed)."""
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray)):
        try:
            val = val.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(val, str):
        return None
    try:
        return json.loads(val)
    except json.JSONDecodeError:
        return None


def _bubble_to_events(body: dict, session_id: str, ts: str | None,
                      turn_index: int) -> tuple[list[NormalizedEvent], bool]:
    """Convert one Cursor IDE bubble (parsed JSON) to normalized events.

    Returns (events, bumps_turn). bumps_turn=True for type=1 (user) bubbles with text.
    """
    btype = body.get("type")
    text = (body.get("text") or "").strip()
    events: list[NormalizedEvent] = []

    if btype == BUBBLE_TYPE_USER:
        if text:
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=turn_index,
                event_type=EVENT_USER_MSG,
                payload={"text": truncate(text, MAX_TEXT), "len": len(text)},
            ))
            return events, True
        return events, False

    if btype == BUBBLE_TYPE_ASSISTANT:
        if text:
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=turn_index,
                event_type=EVENT_ASSISTANT_MSG,
                payload={"text": truncate(text, MAX_TEXT), "len": len(text)},
            ))
        # Tool interactions — `toolResults` may carry tool_call+result pairs in newer schemas.
        for tr in (body.get("toolResults") or []):
            if not isinstance(tr, dict):
                continue
            name = tr.get("toolName") or tr.get("name") or "unknown"
            tinput = tr.get("rawArgs") or tr.get("args") or tr.get("input") or {}
            input_str = (json.dumps(tinput, default=str)
                         if not isinstance(tinput, str) else tinput)
            file_path = None
            if isinstance(tinput, dict):
                file_path = (tinput.get("file_path") or tinput.get("path")
                             or tinput.get("file") or tinput.get("target_file"))
            tcall_id = tr.get("toolCallId") or tr.get("id") or ""
            events.append(NormalizedEvent(
                session_id=session_id, ts=ts, turn_index=turn_index,
                event_type=EVENT_TOOL_CALL,
                payload={
                    "tool_use_id": tcall_id,
                    "name": name,
                    "input_preview": truncate(input_str, MAX_TOOL_INPUT),
                    "input_hash": hash_tool_input(tinput),
                    "file_path": file_path,
                },
            ))
            result = tr.get("result") or tr.get("output")
            if result is not None:
                output_str = (result if isinstance(result, str)
                              else json.dumps(result, default=str))
                events.append(NormalizedEvent(
                    session_id=session_id, ts=ts, turn_index=turn_index,
                    event_type=EVENT_TOOL_RESULT,
                    payload={
                        "tool_use_id": tcall_id,
                        "is_error": bool(tr.get("isError") or tr.get("is_error", False)),
                        "output_preview": truncate(output_str, MAX_TOOL_OUTPUT),
                        "output_len": len(output_str),
                    },
                ))
        return events, False

    # Unknown / non-message bubble (e.g. system/scaffolding).
    return events, False


def ingest_win(conn: sqlite3.Connection, db_path: Path) -> dict:
    """Ingest Cursor IDE conversations from globalStorage/state.vscdb."""
    stats = {"files": 1, "files_processed": 0, "events_inserted": 0, "errors": 0,
             "conversations": 0, "bubbles_processed": 0, "bubbles_missing": 0}
    if not db_path.is_file():
        stats["files"] = 0
        return stats
    file_stat = db_path.stat()

    try:
        src = _read_only_conn(db_path)
    except sqlite3.DatabaseError as e:
        print(f"  cursor-win open error on {db_path}: {e}")
        stats["errors"] += 1
        return stats

    try:
        # Enumerate composerData entries — each is one conversation.
        for cdr in src.execute(
            "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'composerData:%'"
        ):
            meta = _parse_json(cdr[1])
            if not meta:
                continue
            composer_id = meta.get("composerId")
            if not composer_id:
                continue
            bubble_headers = meta.get("fullConversationHeadersOnly") or []
            if len(bubble_headers) < MIN_BUBBLES_PER_CONV:
                continue
            stats["conversations"] += 1

            # Per-conversation state.
            row = conn.execute(
                "SELECT processed_offset FROM sessions WHERE id = ? AND source = 'cursor-win'",
                (composer_id,),
            ).fetchone()
            start_idx = row["processed_offset"] if row else 0
            if not row:
                conn.execute(
                    "INSERT OR IGNORE INTO sessions(id, source, file_path, cwd, started_at, "
                    "last_seen_at, parent_session_id, processed_offset, file_size, file_mtime) "
                    "VALUES (?, 'cursor-win', ?, ?, ?, ?, NULL, 0, 0, 0)",
                    (
                        composer_id, str(db_path),
                        meta.get("name") or None,
                        _ms_to_iso(meta.get("createdAt")),
                        _ms_to_iso(meta.get("lastUpdatedAt") or meta.get("createdAt")),
                    ),
                )

            prev_turn = conn.execute(
                "SELECT MAX(turn_index) AS m FROM events WHERE session_id = ?",
                (composer_id,),
            ).fetchone()
            turn_index = prev_turn["m"] if prev_turn and prev_turn["m"] is not None else -1

            for i, header in enumerate(bubble_headers):
                if i < start_idx:
                    continue
                if not isinstance(header, dict):
                    continue
                bid = header.get("bubbleId")
                if not bid:
                    continue
                bubble_row = src.execute(
                    "SELECT value FROM cursorDiskKV WHERE key = ?",
                    (f"bubbleId:{composer_id}:{bid}",),
                ).fetchone()
                if not bubble_row:
                    stats["bubbles_missing"] += 1
                    continue
                body = _parse_json(bubble_row[0])
                if not body:
                    stats["bubbles_missing"] += 1
                    continue

                events, bumps = _bubble_to_events(body, composer_id, None, turn_index)
                if bumps:
                    turn_index += 1
                    for ev in events:
                        ev.turn_index = turn_index
                for ev in events:
                    conn.execute(
                        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (composer_id, ev.ts, ev.turn_index, ev.event_type,
                         json.dumps(ev.payload, default=str)),
                    )
                    stats["events_inserted"] += 1
                stats["bubbles_processed"] += 1

            conn.execute(
                "UPDATE sessions SET processed_offset = ?, file_size = ?, file_mtime = ?, "
                "last_seen_at = COALESCE(?, last_seen_at) WHERE id = ?",
                (len(bubble_headers), file_stat.st_size, file_stat.st_mtime,
                 _ms_to_iso(meta.get("lastUpdatedAt")), composer_id),
            )
        conn.commit()
        stats["files_processed"] = 1
    finally:
        src.close()
    return stats


# --------------------------------------------------------------------------- #
# Dispatcher                                                                   #
# --------------------------------------------------------------------------- #
def ingest_source(conn: sqlite3.Connection, root: Path, source_tag: str) -> dict:
    """Dispatch to the WSL or Win adapter based on source_tag."""
    if source_tag == "cursor-wsl":
        return ingest_wsl(conn, root)
    if source_tag == "cursor-win":
        return ingest_win(conn, root)
    raise ValueError(f"unknown cursor source tag: {source_tag}")

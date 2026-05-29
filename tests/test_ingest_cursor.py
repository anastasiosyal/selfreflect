"""Cursor adapter tests — fixtures for both WSL and Win SQLite schemas."""
from __future__ import annotations

import binascii
import json
import sqlite3
from pathlib import Path

import pytest

from selfreflect.db import init_db
from selfreflect.adapters.cursor import (
    _bubble_to_events,
    _parse_json,
    blob_to_events,
    discover_wsl_sessions,
    ingest_source,
    ingest_wsl,
    ingest_win,
)
from selfreflect.adapters.event_schema import (
    EVENT_ASSISTANT_MSG,
    EVENT_SYSTEM,
    EVENT_THINKING,
    EVENT_TOOL_CALL,
    EVENT_TOOL_RESULT,
    EVENT_USER_MSG,
)


# --------------------------------------------------------------------------- #
# blob_to_events                                                               #
# --------------------------------------------------------------------------- #
def test_blob_to_events_user_string_bumps_turn():
    blob = {"role": "user", "content": "Please help with X"}
    evs, bumps = blob_to_events(blob, "s1", "t", turn_index=0)
    assert bumps is True
    assert len(evs) == 1
    assert evs[0].event_type == EVENT_USER_MSG


def test_blob_to_events_assistant_emits_all_block_types():
    blob = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Sure"},
            {"type": "reasoning", "text": "thinking..."},
            {"type": "tool-call", "toolCallId": "tc1", "toolName": "Read",
             "input": {"file_path": "/x.py"}},
        ],
    }
    evs, bumps = blob_to_events(blob, "s1", None, turn_index=2)
    assert bumps is False
    types = [e.event_type for e in evs]
    assert EVENT_ASSISTANT_MSG in types
    assert EVENT_THINKING in types
    assert EVENT_TOOL_CALL in types
    tc = next(e for e in evs if e.event_type == EVENT_TOOL_CALL)
    assert tc.payload["name"] == "Read"
    assert tc.payload["file_path"] == "/x.py"
    assert tc.payload["input_hash"]


def test_blob_to_events_tool_result_with_error():
    blob = {"role": "tool", "content": [
        {"type": "tool-result", "toolCallId": "tc1", "result": "failed", "isError": True}
    ]}
    evs, _ = blob_to_events(blob, "s1", None, turn_index=0)
    assert len(evs) == 1
    assert evs[0].event_type == EVENT_TOOL_RESULT
    assert evs[0].payload["is_error"] is True
    assert evs[0].payload["tool_use_id"] == "tc1"


def test_blob_to_events_system_emits_system_msg():
    blob = {"role": "system", "content": "You are an assistant..."}
    evs, _ = blob_to_events(blob, "s1", None, turn_index=0)
    assert len(evs) == 1
    assert evs[0].event_type == EVENT_SYSTEM


def test_blob_to_events_unknown_role_returns_empty():
    evs, bumps = blob_to_events({"role": "weird"}, "s1", None, 0)
    assert evs == []
    assert bumps is False


# --------------------------------------------------------------------------- #
# _parse_json + _bubble_to_events (Cursor IDE bubble format)                   #
# --------------------------------------------------------------------------- #
def test_parse_json_str_ok():
    assert _parse_json('{"a": 1}') == {"a": 1}


def test_parse_json_bytes_ok():
    assert _parse_json(b'{"a": 1}') == {"a": 1}


def test_parse_json_not_json_returns_none():
    assert _parse_json("not json") is None


def test_parse_json_none_returns_none():
    assert _parse_json(None) is None


def test_bubble_user_type_1_bumps_turn():
    evs, bumps = _bubble_to_events({"type": 1, "text": "hello"}, "s", None, 0)
    assert bumps is True
    assert len(evs) == 1
    assert evs[0].event_type == EVENT_USER_MSG


def test_bubble_assistant_type_2_emits_assistant_msg():
    evs, bumps = _bubble_to_events({"type": 2, "text": "sure"}, "s", None, 1)
    assert bumps is False
    assert len(evs) == 1
    assert evs[0].event_type == EVENT_ASSISTANT_MSG


def test_bubble_with_toolResults_emits_tool_call_and_result():
    body = {"type": 2, "text": "running tool", "toolResults": [
        {"toolCallId": "t1", "toolName": "Read",
         "args": {"file_path": "/x"}, "result": "contents", "isError": False}
    ]}
    evs, _ = _bubble_to_events(body, "s", None, 1)
    types = [e.event_type for e in evs]
    assert EVENT_ASSISTANT_MSG in types
    assert EVENT_TOOL_CALL in types
    assert EVENT_TOOL_RESULT in types
    tc = next(e for e in evs if e.event_type == EVENT_TOOL_CALL)
    assert tc.payload["name"] == "Read"
    assert tc.payload["file_path"] == "/x"


def test_bubble_empty_text_no_events():
    evs, _ = _bubble_to_events({"type": 1, "text": ""}, "s", None, 0)
    assert evs == []


def test_bubble_unknown_type_no_events():
    evs, _ = _bubble_to_events({"type": 99}, "s", None, 0)
    assert evs == []


# --------------------------------------------------------------------------- #
# WSL fixture: build a real store.db                                           #
# --------------------------------------------------------------------------- #
def _build_wsl_store(path: Path, agent_id: str, blobs: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE blobs(id TEXT, data TEXT)")
    c.execute("CREATE TABLE meta(key TEXT, value TEXT)")
    meta_obj = {
        "agentId": agent_id, "latestRootBlobId": "x", "name": "test", "mode": "default",
        "createdAt": 1715500000000,
    }
    c.execute("INSERT INTO meta VALUES ('0', ?)",
              (json.dumps(meta_obj).encode().hex(),))
    for i, b in enumerate(blobs):
        c.execute("INSERT INTO blobs VALUES (?, ?)", (f"b{i}", json.dumps(b)))
    c.commit()
    c.close()


def test_ingest_wsl_session_end_to_end(tmp_path: Path):
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    store = tmp_path / "chats" / "chatX" / "agentY" / "store.db"
    _build_wsl_store(store, "agentY", [
        {"role": "system", "content": "sys prompt"},
        {"role": "user", "content": "do the thing"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "Sure"},
            {"type": "tool-call", "toolCallId": "tc1", "toolName": "Read",
             "input": {"file_path": "/a"}},
        ]},
        {"role": "tool", "content": [
            {"type": "tool-result", "toolCallId": "tc1", "result": "<contents>",
             "isError": False}
        ]},
    ])
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    stats = ingest_wsl(c, tmp_path / "chats")
    assert stats["files"] == 1
    assert stats["files_processed"] == 1
    assert stats["events_inserted"] > 0

    sess = c.execute("SELECT * FROM sessions").fetchall()
    assert len(sess) == 1
    assert sess[0]["id"] == "agentY"
    assert sess[0]["source"] == "cursor-wsl"

    types = [r[0] for r in c.execute("SELECT event_type FROM events")]
    assert EVENT_USER_MSG in types
    assert EVENT_ASSISTANT_MSG in types
    assert EVENT_TOOL_CALL in types
    assert EVENT_TOOL_RESULT in types
    assert EVENT_SYSTEM in types
    c.close()


def test_ingest_wsl_is_incremental(tmp_path: Path):
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    store = tmp_path / "chats" / "chatX" / "agentY" / "store.db"
    _build_wsl_store(store, "agentY", [{"role": "user", "content": "first"}])
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    s1 = ingest_wsl(c, tmp_path / "chats")
    s2 = ingest_wsl(c, tmp_path / "chats")
    assert s1["events_inserted"] > 0
    assert s2["events_inserted"] == 0
    c.close()


def test_discover_wsl_sessions_recursive(tmp_path: Path):
    (tmp_path / "a" / "b" / "store.db").parent.mkdir(parents=True)
    (tmp_path / "a" / "b" / "store.db").write_text("")
    (tmp_path / "c" / "d" / "store.db").parent.mkdir(parents=True)
    (tmp_path / "c" / "d" / "store.db").write_text("")
    assert len(discover_wsl_sessions(tmp_path)) == 2


def test_ingest_wsl_handles_missing_root(tmp_path: Path):
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    stats = ingest_wsl(c, tmp_path / "does-not-exist")
    assert stats["files"] == 0
    c.close()


# --------------------------------------------------------------------------- #
# Win fixture: build a globalStorage state.vscdb mimic                         #
# --------------------------------------------------------------------------- #
def _build_win_db(path: Path, conv_id: str, bubbles: list[dict]) -> None:
    """Build a Cursor IDE-shaped state.vscdb: composerData header + per-bubble bodies."""
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE cursorDiskKV(key TEXT, value TEXT)")
    headers = []
    for i, b in enumerate(bubbles):
        bid = f"bubble-{i:08d}-aaaa-bbbb-cccc-deadbeefcafe"
        headers.append({"bubbleId": bid, "type": b.get("type", 1)})
        c.execute(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            (f"bubbleId:{conv_id}:{bid}", json.dumps(b)),
        )
    composer_data = {
        "composerId": conv_id,
        "name": "Test conv",
        "createdAt": 1715500000000,
        "lastUpdatedAt": 1715500120000,
        "fullConversationHeadersOnly": headers,
    }
    c.execute(
        "INSERT INTO cursorDiskKV VALUES (?, ?)",
        (f"composerData:{conv_id}", json.dumps(composer_data)),
    )
    c.commit()
    c.close()


def test_ingest_win_end_to_end(tmp_path: Path):
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    win = tmp_path / "state.vscdb"
    _build_win_db(win, "conv-123", [
        {"type": 1, "text": "the prompt"},
        {"type": 2, "text": "ok", "toolResults": [
            {"toolCallId": "tc1", "toolName": "Read",
             "args": {"file_path": "/x"}, "result": "contents"}
        ]},
        {"type": 1, "text": "thanks"},
    ])
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    stats = ingest_win(c, win)
    assert stats["conversations"] == 1
    assert stats["bubbles_processed"] == 3
    assert stats["events_inserted"] > 0
    sess = c.execute("SELECT * FROM sessions WHERE source='cursor-win'").fetchall()
    assert len(sess) == 1
    assert sess[0]["id"] == "conv-123"
    assert sess[0]["cwd"] == "Test conv"  # name stored here
    types = [r[0] for r in c.execute("SELECT event_type FROM events")]
    assert EVENT_USER_MSG in types
    assert EVENT_ASSISTANT_MSG in types
    assert EVENT_TOOL_CALL in types
    assert EVENT_TOOL_RESULT in types
    c.close()


def test_ingest_win_skips_short_drafts(tmp_path: Path):
    """Conversations with fewer than MIN_BUBBLES_PER_CONV are skipped (drafts)."""
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    win = tmp_path / "state.vscdb"
    _build_win_db(win, "draft-001", [{"type": 1, "text": "just one"}])  # 1 bubble only
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    stats = ingest_win(c, win)
    assert stats["conversations"] == 0
    assert stats["events_inserted"] == 0
    c.close()


def test_ingest_win_skips_missing_bubble_row(tmp_path: Path):
    """If composerData lists a bubbleId but the bubbleId:* row is absent, increment counter."""
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    win = tmp_path / "state.vscdb"
    c = sqlite3.connect(win)
    c.execute("CREATE TABLE cursorDiskKV(key TEXT, value TEXT)")
    composer = {
        "composerId": "conv-x",
        "createdAt": 1, "lastUpdatedAt": 2,
        "fullConversationHeadersOnly": [
            {"bubbleId": "a", "type": 1}, {"bubbleId": "b", "type": 2}
        ],
    }
    c.execute("INSERT INTO cursorDiskKV VALUES (?, ?)",
              ("composerData:conv-x", json.dumps(composer)))
    # Only bubble 'a' is present; 'b' is missing.
    c.execute("INSERT INTO cursorDiskKV VALUES (?, ?)",
              ("bubbleId:conv-x:a", json.dumps({"type": 1, "text": "hi"})))
    c.commit()
    c.close()
    sf = sqlite3.connect(db)
    sf.row_factory = sqlite3.Row
    stats = ingest_win(sf, win)
    assert stats["bubbles_missing"] == 1
    assert stats["events_inserted"] > 0
    sf.close()


def test_ingest_source_dispatches(tmp_path: Path):
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    # Both should at least not crash on empty roots.
    s1 = ingest_source(c, tmp_path / "empty-wsl", "cursor-wsl")
    s2 = ingest_source(c, tmp_path / "nonexistent.vscdb", "cursor-win")
    assert s1["events_inserted"] == 0
    assert s2["events_inserted"] == 0
    c.close()


def test_ingest_source_rejects_unknown_tag(tmp_path: Path):
    db = tmp_path / "selfreflect.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    with pytest.raises(ValueError):
        ingest_source(c, tmp_path, "unknown-tag")
    c.close()

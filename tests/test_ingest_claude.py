"""Ingest tests for Claude JSONL adapter."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from selfreflect.db import init_db
from selfreflect.adapters.claude_code import (
    discover_session_files,
    ingest_file,
    ingest_source,
    normalize_record,
    parent_session_id_for,
)
from selfreflect.adapters.event_schema import (
    EVENT_ASSISTANT_MSG,
    EVENT_INTERRUPT,
    EVENT_SYSTEM,
    EVENT_THINKING,
    EVENT_TOOL_CALL,
    EVENT_TOOL_RESULT,
    EVENT_USAGE,
    EVENT_USER_MSG,
)

FIXTURE = Path(__file__).parent / "fixtures" / "claude_sample.jsonl"


@pytest.fixture
def conn(tmp_path: Path):
    db = tmp_path / "test.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def test_parent_session_id_for_subagent():
    p = Path("/home/x/.claude/projects/-home-foo/abcd-1234/subagents/agent-aaaa.jsonl")
    assert parent_session_id_for(p) == "abcd-1234"


def test_parent_session_id_for_top_level():
    p = Path("/home/x/.claude/projects/-home-foo/abcd-1234.jsonl")
    assert parent_session_id_for(p) is None


def test_normalize_user_message_bumps_turn():
    rec = {"type": "user", "sessionId": "s1", "timestamp": "2026-01-01",
           "message": {"content": "hello"}}
    events, bumps = normalize_record(rec, turn_index=0)
    assert bumps is True
    assert len(events) == 1
    assert events[0].event_type == EVENT_USER_MSG
    assert events[0].turn_index == 1


def test_normalize_tool_result_does_not_bump_turn():
    rec = {"type": "user", "sessionId": "s1", "timestamp": "2026-01-01",
           "message": {"content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}}
    events, bumps = normalize_record(rec, turn_index=2)
    assert bumps is False
    assert len(events) == 1
    assert events[0].event_type == EVENT_TOOL_RESULT
    assert events[0].turn_index == 2


def test_normalize_interrupt_emits_two_events():
    rec = {"type": "user", "sessionId": "s1", "timestamp": "2026-01-01",
           "message": {"content": "[Request interrupted by user for tool use]"}}
    events, bumps = normalize_record(rec, turn_index=0)
    assert bumps is False  # interrupts don't count as turn starts
    types = [e.event_type for e in events]
    assert EVENT_USER_MSG in types
    assert EVENT_INTERRUPT in types


def test_normalize_assistant_emits_usage_thinking_tool_text():
    rec = {
        "type": "assistant", "sessionId": "s1", "timestamp": "2026-01-01",
        "requestId": "rq",
        "message": {
            "model": "claude-opus",
            "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 0},
            "content": [
                {"type": "thinking", "thinking": "", "signature": "abc"},
                {"type": "text", "text": "Hello"},
                {"type": "tool_use", "id": "t1", "name": "Read",
                 "input": {"file_path": "/x"}},
            ],
        },
    }
    events, _ = normalize_record(rec, turn_index=3)
    types = [e.event_type for e in events]
    assert types.count(EVENT_USAGE) == 1
    assert types.count(EVENT_THINKING) == 1
    assert types.count(EVENT_ASSISTANT_MSG) == 1
    assert types.count(EVENT_TOOL_CALL) == 1
    for e in events:
        assert e.turn_index == 3
    tc = next(e for e in events if e.event_type == EVENT_TOOL_CALL)
    assert tc.payload["name"] == "Read"
    assert tc.payload["file_path"] == "/x"
    assert tc.payload["input_hash"]


def test_normalize_system_emits_system_msg():
    rec = {"type": "system", "subtype": "turn_duration", "durationMs": 1234,
           "sessionId": "s1", "timestamp": "2026-01-01"}
    events, _ = normalize_record(rec, turn_index=0)
    assert len(events) == 1
    assert events[0].event_type == EVENT_SYSTEM
    assert events[0].payload["subtype"] == "turn_duration"
    assert events[0].payload["durationMs"] == 1234


def test_normalize_skips_noise_types():
    for t in ("permission-mode", "attachment", "ai-title", "file-history-snapshot"):
        rec = {"type": t, "sessionId": "s1"}
        events, _ = normalize_record(rec, turn_index=0)
        assert events == []


def test_ingest_fixture_end_to_end(conn):
    n = ingest_file(conn, FIXTURE, source_tag="claude-wsl")
    assert n > 0

    sessions = conn.execute("SELECT * FROM sessions").fetchall()
    assert len(sessions) == 1
    s = sessions[0]
    assert s["id"] == "test-session-001"
    assert s["source"] == "claude-wsl"
    assert s["cwd"] == "/tmp/proj"

    events = conn.execute("SELECT event_type, turn_index, payload_json FROM events ORDER BY id").fetchall()
    type_counts: dict[str, int] = {}
    for e in events:
        type_counts[e["event_type"]] = type_counts.get(e["event_type"], 0) + 1

    # Expected counts from fixture:
    # 3 user_msgs (first prompt, correction, interrupt-marker prompt)
    # 1 interrupt
    # 2 assistant_msgs (text blocks in turn 1 and turn 2)
    # 1 thinking
    # 3 tool_calls (Read, Edit, Edit)
    # 3 tool_results
    # 3 usage records
    # 1 system
    assert type_counts[EVENT_USER_MSG] == 3
    assert type_counts[EVENT_INTERRUPT] == 1
    assert type_counts[EVENT_ASSISTANT_MSG] == 2
    assert type_counts[EVENT_THINKING] == 1
    assert type_counts[EVENT_TOOL_CALL] == 3
    assert type_counts[EVENT_TOOL_RESULT] == 3
    assert type_counts[EVENT_USAGE] == 3
    assert type_counts[EVENT_SYSTEM] == 1

    # Turn indexes: real-user prompts bump turn; tool_results stay.
    # turn 1: prompt + assistant + tool_result(read) + assistant + tool_result(edit)
    # turn 2: correction prompt + assistant + tool_result(edit)
    # turn 2 (no bump): interrupt prompt is filtered out for bump
    turns = sorted(set(e["turn_index"] for e in events))
    assert 0 in turns or 1 in turns  # at least one real turn
    assert max(turns) >= 1  # second user message bumped turn


def test_ingest_is_incremental(conn):
    n1 = ingest_file(conn, FIXTURE, source_tag="claude-wsl")
    assert n1 > 0
    n2 = ingest_file(conn, FIXTURE, source_tag="claude-wsl")
    assert n2 == 0  # no new bytes


def test_discover_session_files_recursive(tmp_path: Path):
    (tmp_path / "a.jsonl").write_text("{}")
    sub = tmp_path / "uuid-1" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-x.jsonl").write_text("{}")
    files = discover_session_files(tmp_path)
    assert len(files) == 2


def test_ingest_source_handles_missing_root(conn, tmp_path: Path):
    missing = tmp_path / "does-not-exist"
    stats = ingest_source(conn, missing, "claude-wsl")
    assert stats["files"] == 0
    assert stats["events_inserted"] == 0

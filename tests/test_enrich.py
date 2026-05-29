"""Enrichment pipeline tests (no real LLM calls)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from selfreflect.db import init_db
from selfreflect.enrich import (
    CallbackClient,
    build_context_excerpt,
    build_prompt,
    enrich_signals,
    estimate_token_budget,
    parse_response,
)


def test_parse_response_clean_json():
    raw = ('{"root_cause": "missing-info", "diagnosis": "x", '
           '"suggestion": "y", "user_tip": "z"}')
    out = parse_response(raw)
    assert out == {
        "root_cause": "missing-info", "diagnosis": "x",
        "suggestion": "y", "user_tip": "z",
    }


def test_parse_response_user_tip_optional():
    raw = '{"root_cause": "model-error", "diagnosis": "d", "suggestion": "s"}'
    out = parse_response(raw)
    assert out["user_tip"] == ""  # absent field defaults to empty string


def test_parse_response_strips_markdown_fences():
    raw = '```json\n{"root_cause":"wrong-tool","diagnosis":"d","suggestion":"s"}\n```'
    out = parse_response(raw)
    assert out["root_cause"] == "wrong-tool"


def test_parse_response_extracts_embedded_json():
    raw = 'Here is the analysis: {"root_cause":"model-error","diagnosis":"d","suggestion":"s"} hope this helps'
    out = parse_response(raw)
    assert out["root_cause"] == "model-error"


def test_parse_response_raises_on_garbage():
    with pytest.raises(ValueError):
        parse_response("not json")


def test_build_context_excerpt_filters_turns():
    events = [
        {"id": 1, "ts": "t1", "turn_index": 0, "event_type": "user_msg",
         "payload": {"text": "hello"}},
        {"id": 2, "ts": "t1", "turn_index": 5, "event_type": "tool_call",
         "payload": {"name": "Read", "input_preview": "/x.py"}},
        {"id": 3, "ts": "t2", "turn_index": 30, "event_type": "user_msg",
         "payload": {"text": "far away"}},
    ]
    out = build_context_excerpt(events, target_turn=5, surround=10)
    assert "hello" in out
    assert "Read" in out
    assert "far away" not in out


def test_build_context_excerpt_redacts_when_enabled():
    events = [{"id": 1, "ts": "t", "turn_index": 0, "event_type": "user_msg",
               "payload": {"text": "use AKIAIOSFODNN7EXAMPLE"}}]
    redacted = build_context_excerpt(events, target_turn=0, redaction_enabled=True)
    assert "[REDACTED:aws-access-key]" in redacted
    assert "AKIA" not in redacted
    raw = build_context_excerpt(events, target_turn=0, redaction_enabled=False)
    assert "AKIA" in raw


def test_estimate_token_budget_sums():
    p1 = "x" * 400
    p2 = "y" * 800
    assert estimate_token_budget([p1, p2]) == 300  # (400+800) // 4


def test_enrich_signals_dry_run_writes_nothing(tmp_path: Path, capsys):
    db = tmp_path / "test.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    # Seed a session + an event + a signal
    c.execute("INSERT INTO sessions(id, source, file_path) VALUES ('s1', 'claude-wsl', '/x')")
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', 't', 1, 'user_msg', ?)",
        (json.dumps({"text": "no, that's wrong"}),),
    )
    c.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s1', 'user_correction', 'meta', 1, 'high', '{}', 't')"
    )
    c.commit()

    client = CallbackClient(fn=lambda p, m: '{"root_cause":"x","diagnosis":"y","suggestion":"z"}')
    stats = enrich_signals(c, client=client, model="claude-opus-4-7",
                           limit=10, dry_run=True)
    assert stats["selected"] == 1
    assert stats["enriched"] == 0
    assert client.calls == []
    # Nothing in enrichments
    n = c.execute("SELECT COUNT(*) FROM enrichments").fetchone()[0]
    assert n == 0


def test_enrich_signals_calls_client_and_persists(tmp_path: Path):
    db = tmp_path / "test.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    c.execute("INSERT INTO sessions(id, source, file_path) VALUES ('s1', 'claude-wsl', '/x')")
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', 't', 1, 'user_msg', ?)",
        (json.dumps({"text": "no, wrong"}),),
    )
    c.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s1', 'user_correction', 'meta', 1, 'high', '{}', 't')"
    )
    c.commit()

    client = CallbackClient(fn=lambda p, m: '{"root_cause":"ambiguous-instruction","diagnosis":"D","suggestion":"S"}')
    stats = enrich_signals(c, client=client, model="claude-opus-4-7", limit=10)
    assert stats["enriched"] == 1
    assert stats["errors"] == 0
    assert len(client.calls) == 1
    row = c.execute("SELECT * FROM enrichments").fetchone()
    assert row["root_cause"] == "ambiguous-instruction"
    assert row["diagnosis"] == "D"
    assert row["suggestion"] == "S"


def test_enrich_signals_budget_guard(tmp_path: Path):
    db = tmp_path / "test.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    c.execute("INSERT INTO sessions(id, source, file_path) VALUES ('s1', 'claude-wsl', '/x')")
    big_text = "x" * 50000
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', 't', 1, 'user_msg', ?)",
        (json.dumps({"text": big_text}),),
    )
    c.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s1', 'user_correction', 'meta', 1, 'high', '{}', 't')"
    )
    c.commit()

    client = CallbackClient(fn=lambda p, m: '{}')
    with pytest.raises(RuntimeError, match="exceeds budget"):
        enrich_signals(c, client=client, model="claude-opus-4-7",
                       limit=10, token_budget=100)

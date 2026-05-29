"""Tests for per-session synthesis (no real LLM calls)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from selfreflect.db import init_db
from selfreflect.enrich import CallbackClient
from selfreflect.synthesize import (
    build_synthesis_prompt,
    parse_synthesis_response,
    synthesize_sessions,
)


@pytest.fixture
def conn(tmp_path: Path):
    db = tmp_path / "test.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    c.execute(
        "INSERT INTO sessions(id, source, file_path, cwd, started_at, last_seen_at) "
        "VALUES ('s1', 'cursor-wsl', '/x.jsonl', '/p', "
        "'2026-05-12T10:00:00Z', '2026-05-12T10:30:00Z')"
    )
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', 't', 0, 'user_msg', ?)",
        (json.dumps({"text": "Please add a feature"}),),
    )
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', 't', 0, 'tool_call', ?)",
        (json.dumps({"name": "Edit", "file_path": "/p/foo.py"}),),
    )
    c.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s1', 'edit_without_read', 'memory', 0, 'warn', '{\"x\":1}', 't')"
    )
    c.commit()
    yield c
    c.close()


def test_parse_synthesis_response_clean():
    raw = json.dumps({
        "takeaway": "x",
        "session_outcome": {"verdict": "rework", "outcome_evidence": "user pivoted"},
        "agent_recommendations": [{"title": "T", "priority": "high",
                                   "rationale": "r", "claude_md_line": "L"}],
        "user_recommendations": [{"title": "U", "priority": "medium",
                                  "rationale": "r2", "user_tip": "tip"}],
    })
    out = parse_synthesis_response(raw)
    assert out["takeaway"] == "x"
    assert out["session_outcome"]["verdict"] == "rework"
    assert out["session_outcome"]["outcome_evidence"] == "user pivoted"
    assert len(out["agent_recommendations"]) == 1
    assert out["agent_recommendations"][0]["title"] == "T"
    assert len(out["user_recommendations"]) == 1
    assert out["user_recommendations"][0]["user_tip"] == "tip"


def test_parse_synthesis_response_missing_outcome_defaults_empty():
    raw = json.dumps({
        "takeaway": "x",
        "agent_recommendations": [], "user_recommendations": [],
    })
    out = parse_synthesis_response(raw)
    assert out["session_outcome"] == {"verdict": "", "outcome_evidence": ""}


def test_parse_synthesis_response_with_approach_review():
    raw = json.dumps({
        "takeaway": "x",
        "approach_review": {
            "verdict": "partly-effective",
            "what_worked": "Good scope.",
            "what_didnt": "Missed pinning the target file.",
        },
        "agent_recommendations": [],
        "user_recommendations": [],
    })
    out = parse_synthesis_response(raw)
    ar = out["approach_review"]
    assert ar["verdict"] == "partly-effective"
    assert ar["what_worked"] == "Good scope."
    assert ar["what_didnt"] == "Missed pinning the target file."


def test_parse_synthesis_response_richer_fields_carried_through():
    raw = json.dumps({
        "takeaway": "x",
        "agent_recommendations": [{
            "title": "T", "priority": "high",
            "why_it_matters": "underlying dynamic",
            "how_to_apply": "concrete pattern with example",
            "example_from_session": "Turn 5 quote",
            "claude_md_line": "L",
        }],
        "user_recommendations": [],
    })
    out = parse_synthesis_response(raw)
    rec = out["agent_recommendations"][0]
    assert rec["why_it_matters"] == "underlying dynamic"
    assert rec["how_to_apply"] == "concrete pattern with example"
    assert rec["example_from_session"] == "Turn 5 quote"


def test_parse_synthesis_response_missing_approach_review_defaults_empty():
    raw = json.dumps({
        "takeaway": "x",
        "agent_recommendations": [],
        "user_recommendations": [],
    })
    out = parse_synthesis_response(raw)
    ar = out["approach_review"]
    assert ar == {"verdict": "", "what_worked": "", "what_didnt": ""}


def test_parse_synthesis_response_legacy_flat_format():
    """Old single-list format is treated as agent-only for backward compat."""
    raw = json.dumps({
        "takeaway": "old",
        "recommendations": [{"title": "T", "priority": "high",
                             "rationale": "r", "claude_md_line": "L"}],
    })
    out = parse_synthesis_response(raw)
    assert out["agent_recommendations"][0]["title"] == "T"
    assert out["user_recommendations"] == []


def test_parse_synthesis_response_strips_fences():
    raw = ('```json\n{"takeaway":"y","agent_recommendations":[],'
           '"user_recommendations":[]}\n```')
    out = parse_synthesis_response(raw)
    assert out["takeaway"] == "y"


def test_parse_synthesis_response_raises_on_garbage():
    with pytest.raises(ValueError):
        parse_synthesis_response("nope")


def test_build_synthesis_prompt_includes_context(conn):
    prompt = build_synthesis_prompt(conn, "s1")
    assert "cursor-wsl" in prompt
    assert "Please add a feature" in prompt
    assert "edit_without_read" in prompt
    assert "Edit" in prompt  # in tool counts


def test_synthesize_sessions_dry_run_writes_nothing(conn):
    client = CallbackClient(fn=lambda p, m: '{"takeaway":"x","recommendations":[]}')
    stats = synthesize_sessions(conn, client=client, model="claude-opus-4-7", dry_run=True)
    assert stats["selected"] == 1
    assert stats["synthesized"] == 0
    assert client.calls == []
    n = conn.execute("SELECT COUNT(*) FROM session_synthesis").fetchone()[0]
    assert n == 0


def test_synthesize_sessions_persists(conn):
    fake = json.dumps({
        "takeaway": "Read before every write; the user can pin file paths upfront.",
        "agent_recommendations": [
            {"title": "Read before Write", "rationale": "1 signal in this session",
             "claude_md_line": "Before every Write, Read the target file.",
             "priority": "high"}
        ],
        "user_recommendations": [
            {"title": "Name the target file", "rationale": "ambiguous reference",
             "user_tip": "Name the exact path you want edited.",
             "priority": "medium"}
        ],
    })
    client = CallbackClient(fn=lambda p, m: fake)
    stats = synthesize_sessions(conn, client=client, model="claude-opus-4-7")
    assert stats["synthesized"] == 1
    row = conn.execute("SELECT * FROM session_synthesis WHERE session_id='s1'").fetchone()
    assert "Read before every write" in row["takeaway"]
    data = json.loads(row["recommendations_json"])
    assert data["agent_recommendations"][0]["title"] == "Read before Write"
    assert data["user_recommendations"][0]["title"] == "Name the target file"


def test_synthesize_source_filter(conn):
    """When --source is set, only sessions from that source are picked."""
    import json as _json
    # Add a second session in claude-win
    conn.execute(
        "INSERT INTO sessions(id, source, file_path, cwd, started_at, last_seen_at) "
        "VALUES ('s2', 'claude-win', '/y', '/p2', "
        "'2026-05-12T11:00:00Z', '2026-05-12T11:30:00Z')"
    )
    conn.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s2', 't', 0, 'user_msg', ?)",
        (_json.dumps({"text": "help"}),),
    )
    conn.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s2', 'edit_without_read', 'memory', 0, 'warn', '{}', 't')"
    )
    conn.commit()

    fake = _json.dumps({"takeaway": "x", "recommendations": []})
    client = CallbackClient(fn=lambda p, m: fake)
    stats = synthesize_sessions(conn, client=client, model="m", source="claude-win")
    assert stats["selected"] == 1
    # Only s2 (claude-win) was picked, not s1 (cursor-wsl).
    row = conn.execute("SELECT session_id FROM session_synthesis").fetchone()
    assert row[0] == "s2"


def test_synthesize_skips_already_synthesized_unless_force(conn):
    fake = json.dumps({"takeaway": "a", "recommendations": []})
    client = CallbackClient(fn=lambda p, m: fake)
    synthesize_sessions(conn, client=client, model="m")  # first run
    stats2 = synthesize_sessions(conn, client=client, model="m")  # second run
    assert stats2["selected"] == 0
    stats3 = synthesize_sessions(conn, client=client, model="m", force=True)
    assert stats3["selected"] == 1

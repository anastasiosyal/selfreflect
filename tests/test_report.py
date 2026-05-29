"""Tests for session report renderer."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from selfreflect.db import init_db
from selfreflect.report.session import render_session_report


@pytest.fixture
def conn_with_session(tmp_path: Path, monkeypatch):
    db = tmp_path / "test.sqlite"
    init_db(db)
    # Redirect REPORTS_DIR to tmp.
    from selfreflect.report import session as session_mod
    monkeypatch.setattr(session_mod, "REPORTS_DIR", tmp_path / "reports")

    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    c.execute(
        "INSERT INTO sessions(id, source, file_path, cwd, started_at, last_seen_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("s1", "claude-wsl", "/tmp/x.jsonl", "/proj",
         "2026-05-12T10:00:00Z", "2026-05-12T10:30:00Z"),
    )
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', '2026-05-12T10:00:00Z', 0, 'user_msg', ?)",
        (json.dumps({"text": "Please add a hello function"}),),
    )
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', '2026-05-12T10:00:05Z', 0, 'tool_call', ?)",
        (json.dumps({"name": "Bash", "input_preview": "ls"}),),
    )
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', '2026-05-12T10:00:06Z', 0, 'tool_call', ?)",
        (json.dumps({"name": "Edit", "file_path": "/proj/foo.py"}),),
    )
    c.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s1', 'edit_without_read', 'memory', 0, 'warn', ?, 't')",
        (json.dumps({"tool": "Edit", "file_path": "/proj/foo.py", "event_id": 3}),),
    )
    last = c.execute("SELECT MAX(id) FROM signals").fetchone()[0]
    c.execute(
        "INSERT INTO enrichments(signal_id, root_cause, diagnosis, suggestion, user_tip, "
        "model, tokens_in, tokens_out, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (last, "missing-info", "The model edited without reading the file first.",
         "Always Read before Edit. Add to CLAUDE.md: 'Read target file before editing.'",
         "When asking for an edit, name the file path so the agent reads the right file first.",
         "claude-opus-4-7", 1000, 100, "t"),
    )
    c.commit()
    yield c
    c.close()


def test_render_session_report_writes_file_and_returns_markdown(conn_with_session, tmp_path):
    report = render_session_report(conn_with_session, "s1")
    assert report is not None
    assert report.session_id == "s1"
    assert report.source == "claude-wsl"
    assert report.signal_count == 1
    assert report.enriched_count == 1
    assert report.output_path.exists()
    md = report.output_path.read_text()
    assert "# Session Retrospective" in md
    assert "Please add a hello function" in md
    assert "edit_without_read" in md
    assert "memory" in md
    assert "missing-info" in md
    assert "Always Read before Edit" in md
    assert "Bash" in md  # tool usage section


def test_render_session_report_returns_none_for_missing(conn_with_session):
    assert render_session_report(conn_with_session, "nonexistent") is None

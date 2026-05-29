"""Tests for daily summary + weekly trends reports."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from selfreflect.db import init_db


@pytest.fixture
def conn_with_data(tmp_path: Path, monkeypatch):
    db = tmp_path / "test.sqlite"
    init_db(db)
    from selfreflect.report import aggregate
    monkeypatch.setattr(aggregate, "REPORTS_DIR", tmp_path / "reports")

    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ts = f"{today}T10:00:00+00:00"

    # Two sessions today across two sources
    c.execute(
        "INSERT INTO sessions(id, source, file_path, cwd, started_at, last_seen_at) "
        "VALUES ('s1', 'claude-wsl', '/x', '/p1', ?, ?)",
        (ts, ts),
    )
    c.execute(
        "INSERT INTO sessions(id, source, file_path, cwd, started_at, last_seen_at) "
        "VALUES ('s2', 'claude-win', '/y', '/p2', ?, ?)",
        (ts, ts),
    )
    # Add signals
    c.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s1', 'edit_without_read', 'memory', 0, 'warn', '{}', 't')"
    )
    c.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s2', 'grep_storm', 'planning', 0, 'warn', '{}', 't')"
    )
    # Tool calls
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s1', ?, 0, 'tool_call', ?)",
        (ts, json.dumps({"name": "Bash"})),
    )
    c.execute(
        "INSERT INTO events(session_id, ts, turn_index, event_type, payload_json) "
        "VALUES ('s2', ?, 0, 'tool_call', ?)",
        (ts, json.dumps({"name": "Read"})),
    )
    # Synthesis recommendation (new dual-track format)
    c.execute(
        "INSERT INTO session_synthesis(session_id, takeaway, recommendations_json, "
        "model, tokens_in, tokens_out, created_at) "
        "VALUES ('s1', 'Read before write', ?, 'opus', 100, 50, ?)",
        (json.dumps({
            "agent_recommendations": [{
                "title": "Read before Write", "rationale": "1 signal",
                "claude_md_line": "Always Read before Edit", "priority": "high",
            }],
            "user_recommendations": [{
                "title": "Name the target file upfront", "rationale": "ambiguous reference",
                "user_tip": "When asking for an edit, name the exact path.",
                "priority": "medium",
            }],
        }), ts),
    )
    c.commit()
    yield c
    c.close()


def test_daily_summary_renders_today(conn_with_data, tmp_path):
    from selfreflect.report.aggregate import render_daily_summary
    rep = render_daily_summary(conn_with_data, "today")
    assert rep is not None
    assert rep.n_sessions == 2
    assert rep.n_signals == 2
    assert rep.output_path.exists()
    md = rep.output_path.read_text()
    assert "Daily Summary" in md
    assert "claude-wsl" in md
    assert "claude-win" in md
    assert "edit_without_read" in md
    assert "Read before Write" in md  # agent-side recommendation surfaced
    assert "Always Read before Edit" in md
    assert "Name the target file upfront" in md  # user-side recommendation surfaced
    assert "How the AI should adapt" in md
    assert "How to prompt more effectively" in md


def test_daily_summary_returns_none_when_empty(conn_with_data):
    from selfreflect.report.aggregate import render_daily_summary
    rep = render_daily_summary(conn_with_data, "1900-01-01")
    assert rep is None


def test_weekly_trends_renders(conn_with_data):
    from selfreflect.report.aggregate import render_weekly_trends
    rep = render_weekly_trends(conn_with_data, weeks=2)
    assert rep.output_path.exists()
    md = rep.output_path.read_text()
    assert "Weekly Trends" in md
    assert "Sessions per week" in md
    assert "Signals per week" in md
    assert "Top friction types" in md


def test_recommendations_index_consolidates(conn_with_data, tmp_path):
    from selfreflect.report.aggregate import render_recommendations_index
    # Add a second session with DIFFERENT recs on both tracks
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT11:00:00+00:00")
    conn_with_data.execute(
        "INSERT INTO sessions(id, source, file_path, started_at, last_seen_at) "
        "VALUES ('s_alt', 'cursor-win', '/q', ?, ?)", (ts, ts),
    )
    conn_with_data.execute(
        "INSERT INTO session_synthesis(session_id, takeaway, recommendations_json, "
        "model, tokens_in, tokens_out, created_at) "
        "VALUES ('s_alt', 'Use semantic search', ?, 'opus', 100, 50, ?)",
        (json.dumps({
            "agent_recommendations": [{
                "title": "Prefer semantic_search over Grep",
                "rationale": "1 grep_storm signal",
                "claude_md_line": "Use semantic_search MCP for repo-wide questions.",
                "priority": "medium",
            }],
            "user_recommendations": [{
                "title": "Say what you want to find, not 'search for it'",
                "rationale": "vague search intent",
                "user_tip": "Phrase the question in terms of behavior, not strings.",
                "priority": "medium",
            }],
        }), ts),
    )
    conn_with_data.commit()
    idx = render_recommendations_index(conn_with_data)
    assert idx.n_total == 4  # 2 agent + 2 user
    assert idx.n_unique == 4  # all distinct titles
    assert idx.n_sessions == 2
    md = idx.output_path.read_text()
    assert "All Recommendations" in md
    assert "Read before Write" in md
    assert "Prefer semantic_search over Grep" in md
    assert "Name the target file upfront" in md
    assert "Say what you want to find" in md
    assert "How the AI should adapt" in md
    assert "How to prompt more effectively" in md
    assert "claude-wsl" in md
    assert "cursor-win" in md


def test_recommendations_index_dedupes_by_title(conn_with_data, tmp_path):
    """Two sessions emit agent-side recommendations with the same title — merged."""
    from selfreflect.report.aggregate import render_recommendations_index
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT11:00:00+00:00")
    conn_with_data.execute(
        "INSERT INTO sessions(id, source, file_path, started_at, last_seen_at) "
        "VALUES ('s_dup', 'claude-win', '/q', ?, ?)", (ts, ts),
    )
    conn_with_data.execute(
        "INSERT INTO session_synthesis(session_id, takeaway, recommendations_json, "
        "model, tokens_in, tokens_out, created_at) "
        "VALUES ('s_dup', 't', ?, 'opus', 100, 50, ?)",
        (json.dumps({
            "agent_recommendations": [{
                "title": "Read before Write",
                "rationale": "another grep_storm",
                "claude_md_line": "Always Read before Edit (variant phrasing)",
                "priority": "high",
            }],
            "user_recommendations": [],
        }), ts),
    )
    conn_with_data.commit()
    idx = render_recommendations_index(conn_with_data)
    # Fixture s1 contributes 1 agent + 1 user; s_dup contributes 1 agent (dup title)
    assert idx.n_total == 3
    # Agent track dedup: "Read before Write" merges. User has 1 unique. Total unique = 2.
    assert idx.n_unique == 2
    md = idx.output_path.read_text()
    assert "2 session(s)" in md  # the dedup'd entry


def test_recommendations_index_empty(tmp_path, monkeypatch):
    from selfreflect.db import init_db
    from selfreflect.report import aggregate
    monkeypatch.setattr(aggregate, "REPORTS_DIR", tmp_path / "reports")
    db = tmp_path / "test.sqlite"
    init_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    idx = aggregate.render_recommendations_index(c)
    assert idx.n_total == 0
    assert idx.n_unique == 0
    md = idx.output_path.read_text()
    assert "No recommendations yet" in md
    c.close()


def test_daily_summary_dedupes_recommendations(conn_with_data, tmp_path):
    from selfreflect.report.aggregate import render_daily_summary
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT10:00:00+00:00")
    conn_with_data.execute(
        "INSERT INTO sessions(id, source, file_path, started_at, last_seen_at) "
        "VALUES ('s3', 'claude-wsl', '/z', ?, ?)", (ts, ts),
    )
    conn_with_data.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES ('s3', 'edit_without_read', 'memory', 0, 'warn', '{}', 't')"
    )
    conn_with_data.execute(
        "INSERT INTO session_synthesis(session_id, takeaway, recommendations_json, "
        "model, tokens_in, tokens_out, created_at) "
        "VALUES ('s3', 'Read before write', ?, 'opus', 100, 50, ?)",
        (json.dumps({
            "agent_recommendations": [{
                "title": "Read before Write", "rationale": "another signal",
                "claude_md_line": "Always Read before Edit", "priority": "high",
            }],
            "user_recommendations": [],
        }), ts),
    )
    conn_with_data.commit()
    rep = render_daily_summary(conn_with_data, "today")
    assert rep is not None
    md = rep.output_path.read_text()
    assert "appears in 2 sessions" in md

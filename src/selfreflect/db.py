"""SQLite schema + connection helpers for ~/.selfreflect/db.sqlite."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import DB_PATH

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id                 TEXT PRIMARY KEY,
    source             TEXT NOT NULL,            -- claude-wsl | claude-win | cursor-wsl | cursor-win
    file_path          TEXT NOT NULL,
    cwd                TEXT,
    started_at         TEXT,
    last_seen_at       TEXT,
    parent_session_id  TEXT,                     -- non-null for subagent sessions
    processed_offset   INTEGER NOT NULL DEFAULT 0,
    file_size          INTEGER NOT NULL DEFAULT 0,
    file_mtime         REAL NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions(source);
CREATE INDEX IF NOT EXISTS idx_sessions_last_seen ON sessions(last_seen_at);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL,
    ts           TEXT,
    turn_index   INTEGER NOT NULL,
    event_type   TEXT NOT NULL,                  -- user_msg | assistant_msg | tool_call | tool_result | thinking | interrupt
    payload_json TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE INDEX IF NOT EXISTS idx_events_session_turn ON events(session_id, turn_index);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS signals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL,
    type           TEXT NOT NULL,                -- e.g. edit_without_read, grep_storm, ...
    category       TEXT NOT NULL,                -- AgentErrorTaxonomy top-level: memory|reflection|planning|action|system|meta
    turn_index     INTEGER NOT NULL,
    severity       TEXT NOT NULL DEFAULT 'info', -- info | warn | high
    evidence_json  TEXT NOT NULL,                -- minimal context: turn ids, tool names, snippets
    created_at     TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE INDEX IF NOT EXISTS idx_signals_session ON signals(session_id);
CREATE INDEX IF NOT EXISTS idx_signals_type ON signals(type);
CREATE INDEX IF NOT EXISTS idx_signals_category ON signals(category);

CREATE TABLE IF NOT EXISTS enrichments (
    signal_id    INTEGER PRIMARY KEY,
    root_cause   TEXT,
    diagnosis    TEXT,
    suggestion   TEXT,                       -- agent-side recommendation
    user_tip     TEXT DEFAULT '',            -- user-side prompt-skills tip
    model        TEXT,
    tokens_in    INTEGER,
    tokens_out   INTEGER,
    created_at   TEXT NOT NULL,
    FOREIGN KEY (signal_id) REFERENCES signals(id)
);

CREATE TABLE IF NOT EXISTS session_synthesis (
    session_id          TEXT PRIMARY KEY,
    takeaway            TEXT,
    recommendations_json TEXT NOT NULL,    -- JSON array of {title, rationale, claude_md_line, priority}
    model               TEXT,
    tokens_in           INTEGER,
    tokens_out          INTEGER,
    created_at          TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
"""


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(path: Path = DB_PATH) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        # Idempotent migration: add user_tip column to enrichments if missing
        # (older DBs predating the user-effectiveness track).
        cols = {r[1] for r in conn.execute("PRAGMA table_info(enrichments)")}
        if "user_tip" not in cols:
            conn.execute("ALTER TABLE enrichments ADD COLUMN user_tip TEXT DEFAULT ''")
        conn.commit()

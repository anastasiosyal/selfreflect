"""Signal infrastructure: dataclass, session-event loader, insert helper."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# AgentErrorTaxonomy top-level categories (+ "meta" for evidence-of-failure signals).
CATEGORY_MEMORY = "memory"
CATEGORY_REFLECTION = "reflection"
CATEGORY_PLANNING = "planning"
CATEGORY_ACTION = "action"
CATEGORY_SYSTEM = "system"
CATEGORY_META = "meta"

SEVERITY_INFO = "info"
SEVERITY_WARN = "warn"
SEVERITY_HIGH = "high"


@dataclass
class Signal:
    session_id: str
    type: str
    category: str
    turn_index: int
    evidence: dict[str, Any] = field(default_factory=dict)
    severity: str = SEVERITY_INFO


def load_session_events(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    """Return ordered list of events for a session, with payload already JSON-decoded."""
    rows = conn.execute(
        "SELECT id, ts, turn_index, event_type, payload_json "
        "FROM events WHERE session_id = ? ORDER BY id",
        (session_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = {
            "id": r["id"],
            "ts": r["ts"],
            "turn_index": r["turn_index"],
            "event_type": r["event_type"],
            "payload": json.loads(r["payload_json"]),
        }
        out.append(d)
    return out


def insert_signal(conn: sqlite3.Connection, sig: Signal) -> int:
    cur = conn.execute(
        "INSERT INTO signals(session_id, type, category, turn_index, severity, evidence_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            sig.session_id, sig.type, sig.category, sig.turn_index,
            sig.severity, json.dumps(sig.evidence, default=str),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return cur.lastrowid


def clear_signals(conn: sqlite3.Connection) -> None:
    """Wipe signals + enrichments for a clean re-detection pass."""
    conn.execute("DELETE FROM enrichments")
    conn.execute("DELETE FROM signals")
    conn.commit()

"""Run all detectors across all sessions and persist signals."""
from __future__ import annotations

import sqlite3

from .base import clear_signals, insert_signal, load_session_events
from .detectors import DETECTORS


def run_all(conn: sqlite3.Connection, wipe: bool = True) -> dict[str, int]:
    """Detect all signal types across all sessions. Returns {detector_name: count}."""
    if wipe:
        clear_signals(conn)

    sessions = [r["id"] for r in conn.execute("SELECT id FROM sessions")]
    counts: dict[str, int] = {name: 0 for name, _ in DETECTORS}
    for sid in sessions:
        events = load_session_events(conn, sid)
        if not events:
            continue
        for name, detect_fn in DETECTORS:
            for sig in detect_fn(events):
                sig.session_id = sid
                insert_signal(conn, sig)
                counts[name] += 1
    conn.commit()
    return counts

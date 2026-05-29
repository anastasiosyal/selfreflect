"""Normalized event types + helpers shared across source adapters."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

# Event type enum (strings to keep SQLite trivial).
EVENT_USER_MSG = "user_msg"
EVENT_ASSISTANT_MSG = "assistant_msg"
EVENT_THINKING = "thinking"
EVENT_TOOL_CALL = "tool_call"
EVENT_TOOL_RESULT = "tool_result"
EVENT_INTERRUPT = "interrupt"
EVENT_SYSTEM = "system_msg"
EVENT_USAGE = "usage"

EVENT_TYPES = frozenset({
    EVENT_USER_MSG, EVENT_ASSISTANT_MSG, EVENT_THINKING,
    EVENT_TOOL_CALL, EVENT_TOOL_RESULT, EVENT_INTERRUPT,
    EVENT_SYSTEM, EVENT_USAGE,
})

# Truncation budgets to keep payload_json compact.
MAX_TEXT = 8_192
MAX_TOOL_INPUT = 2_048
MAX_TOOL_OUTPUT = 4_096


@dataclass
class NormalizedEvent:
    session_id: str
    ts: str | None
    turn_index: int
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)


def truncate(s: str, limit: int) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + f"…[truncated {len(s) - limit} chars]"


def hash_tool_input(tool_input: Any) -> str:
    """Stable hash of canonical tool input — used to detect retries with same args."""
    try:
        canonical = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        canonical = repr(tool_input)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def looks_like_interrupt(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    return "[request interrupted" in t or "[interrupted" in t

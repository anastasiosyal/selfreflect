"""Shared normalization entry point.

The per-source adapters (ingest/claude.py, ingest/cursor.py) handle source-specific
parsing and emit `NormalizedEvent` instances defined in `ingest/schema.py`. This module
exists as the common import surface and as the integration point for future cross-source
normalization (e.g. unified turn-boundary detection, multi-source dedup).
"""
from __future__ import annotations

from .adapters.event_schema import (  # re-export
    EVENT_ASSISTANT_MSG,
    EVENT_INTERRUPT,
    EVENT_SYSTEM,
    EVENT_THINKING,
    EVENT_TOOL_CALL,
    EVENT_TOOL_RESULT,
    EVENT_USAGE,
    EVENT_USER_MSG,
    EVENT_TYPES,
    NormalizedEvent,
)

__all__ = [
    "EVENT_USER_MSG", "EVENT_ASSISTANT_MSG", "EVENT_THINKING",
    "EVENT_TOOL_CALL", "EVENT_TOOL_RESULT", "EVENT_INTERRUPT",
    "EVENT_SYSTEM", "EVENT_USAGE", "EVENT_TYPES", "NormalizedEvent",
]

"""LLM enrichment: per-signal diagnosis + actionable suggestion via `claude -p`.

For each unenriched signal we:
  1. Load ~30 surrounding turns of context from the events table
  2. Apply redaction
  3. Build a structured prompt with AgentErrorTaxonomy rubric
  4. Call `claude -p --model <model> --output-format json` (or our fake client in tests)
  5. Parse JSON response { root_cause, diagnosis, suggestion } and persist
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Protocol

from .redact import redact_event_text
from .signals.base import load_session_events

# How many turns of context to include on either side of a signal.
# In real Claude sessions, one turn can contain dozens of tool calls + results,
# so a ±5 turn window already yields rich context. Tighten further if budgets blow.
CONTEXT_TURNS = 5

# Hard cap on total rendered context chars to keep per-signal cost predictable.
CONTEXT_CHAR_CAP = 6_000

# Event types we render to the LLM (others — thinking, usage, system — are noise
# for friction diagnosis and bulk up prompts).
RENDERED_EVENT_TYPES = frozenset({
    "user_msg", "assistant_msg", "tool_call", "tool_result", "interrupt",
})

# Rough chars-per-token for budget estimation.
CHARS_PER_TOKEN = 4

PROMPT_TEMPLATE = """\
You are analyzing one moment of friction from a coding-agent session.

SIGNAL: {signal_type}
TAXONOMY CATEGORY: {category} (AgentErrorTaxonomy: memory | reflection | planning | action | system | meta)
EVIDENCE: {evidence_json}

SURROUNDING CONTEXT (compact event log around the flagged turn):
---
{context_text}
---

Analyze this specific moment. Respond with EXACTLY one JSON object, no markdown fences:

{{
  "root_cause": "one of: missing-info | wrong-tool | ambiguous-instruction | model-error | bad-tool-design | user-error | not-friction",
  "diagnosis": "1-2 sentences explaining what happened at the flagged turn",
  "suggestion": "AGENT-side action: a CLAUDE.md line, a tool/MCP to prefer, or a phrase to avoid. Empty string if root_cause was entirely user-error.",
  "user_tip": "USER-side prompt-skills tip if the user could have prevented this with better prompting (e.g. 'state target platform upfront', 'break large asks into a checklist'). Empty string if friction was entirely AI-side. NOT for blaming — for making the user more effective."
}}

If root_cause is 'not-friction', use both suggestion AND user_tip to explain why the heuristic mis-fired.
"""

JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


# --------------------------------------------------------------------------- #
# LLM client                                                                   #
# --------------------------------------------------------------------------- #
class LLMClient(Protocol):
    def complete(self, prompt: str, model: str) -> str: ...


@dataclass
class ClaudeCliClient:
    """Calls the `claude` CLI in headless print mode."""
    cli_path: str = "claude"
    timeout: int = 120

    def complete(self, prompt: str, model: str) -> str:
        if shutil.which(self.cli_path) is None:
            raise RuntimeError(f"`{self.cli_path}` not found on PATH")
        proc = subprocess.run(
            [self.cli_path, "-p", "--model", model],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=self.timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"claude CLI exited {proc.returncode}: {proc.stderr[:500]}")
        return proc.stdout


@dataclass
class CallbackClient:
    """Test/fake client that runs a Python callable. Records prompt + model."""
    fn: Callable[[str, str], str]
    calls: list[tuple[str, str]] = None  # populated post-init

    def __post_init__(self):
        self.calls = []

    def complete(self, prompt: str, model: str) -> str:
        self.calls.append((prompt, model))
        return self.fn(prompt, model)


# --------------------------------------------------------------------------- #
# Context rendering                                                            #
# --------------------------------------------------------------------------- #
def _render_event(e: dict) -> str:
    """Render a single normalized event to a compact one-line string."""
    et = e["event_type"]
    p = e["payload"]
    ti = e["turn_index"]
    if et == "user_msg":
        return f"  [t{ti}] USER: {p.get('text', '')[:300]}"
    if et == "assistant_msg":
        return f"  [t{ti}] ASST: {p.get('text', '')[:300]}"
    if et == "tool_call":
        inp = (p.get("input_preview") or "")[:150]
        return f"  [t{ti}] CALL {p.get('name')}({inp})"
    if et == "tool_result":
        err = "ERR " if p.get("is_error") else ""
        out = (p.get("output_preview") or "")[:200]
        return f"  [t{ti}] RESULT {err}{out}"
    if et == "interrupt":
        return f"  [t{ti}] INTERRUPT"
    return f"  [t{ti}] {et}"


def build_context_excerpt(
    events: list[dict],
    target_turn: int,
    surround: int = CONTEXT_TURNS,
    redaction_enabled: bool = True,
    char_cap: int = CONTEXT_CHAR_CAP,
) -> str:
    """Compact event log around target_turn. Hard-capped at char_cap chars by
    trimming from the edges toward the target turn (keep the most-relevant middle)."""
    lo, hi = target_turn - surround, target_turn + surround
    chunk = [
        e for e in events
        if lo <= e["turn_index"] <= hi and e["event_type"] in RENDERED_EVENT_TYPES
    ]
    if redaction_enabled:
        chunk = [redact_event_text({**e, "payload": dict(e["payload"])}) for e in chunk]

    lines = [_render_event(e) for e in chunk]

    # If under cap, return as-is. Otherwise trim from outside toward target_turn.
    total = sum(len(l) + 1 for l in lines)
    if total <= char_cap:
        return "\n".join(lines)

    # Find the line nearest the target turn; expand outward until we hit the cap.
    if not lines:
        return ""
    distances = [abs(e["turn_index"] - target_turn) for e in chunk]
    order = sorted(range(len(lines)), key=lambda i: (distances[i], i))
    kept_idx: set[int] = set()
    used = 0
    for i in order:
        cost = len(lines[i]) + 1
        if used + cost > char_cap:
            continue
        kept_idx.add(i)
        used += cost
    out_lines = [lines[i] for i in sorted(kept_idx)]
    if len(out_lines) < len(lines):
        out_lines.append(f"  [+{len(lines) - len(out_lines)} more events trimmed for budget]")
    return "\n".join(out_lines)


# --------------------------------------------------------------------------- #
# Prompt building + response parsing                                           #
# --------------------------------------------------------------------------- #
def build_prompt(signal_row: dict, context_text: str) -> str:
    evidence_json = signal_row["evidence_json"]
    return PROMPT_TEMPLATE.format(
        signal_type=signal_row["type"],
        category=signal_row["category"],
        evidence_json=evidence_json,
        context_text=context_text,
    )


def parse_response(raw: str) -> dict:
    """Extract JSON object from LLM response; raise ValueError on malformed."""
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    m = JSON_BLOCK_RE.search(s)
    if not m:
        raise ValueError(f"no JSON object in response: {raw[:200]}")
    obj = json.loads(m.group(0))
    return {
        "root_cause": str(obj.get("root_cause", "")),
        "diagnosis": str(obj.get("diagnosis", "")),
        "suggestion": str(obj.get("suggestion", "")),
        "user_tip": str(obj.get("user_tip", "")),
    }


# --------------------------------------------------------------------------- #
# Runner                                                                       #
# --------------------------------------------------------------------------- #
def _select_signals(
    conn: sqlite3.Connection,
    limit: int,
    severity_filter: str | None,
    source_filter: str | None = None,
) -> list[sqlite3.Row]:
    sql = (
        "SELECT s.id AS id, s.session_id, s.type, s.category, s.turn_index, "
        "       s.severity, s.evidence_json "
        "FROM signals s LEFT JOIN enrichments e ON e.signal_id = s.id "
        "JOIN sessions ss ON ss.id = s.session_id "
        "WHERE e.signal_id IS NULL "
    )
    params: list = []
    if severity_filter:
        sql += "AND s.severity = ? "
        params.append(severity_filter)
    if source_filter:
        sql += "AND ss.source = ? "
        params.append(source_filter)
    sql += (
        "ORDER BY CASE s.severity WHEN 'high' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, "
        "s.type, s.id LIMIT ?"
    )
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def estimate_token_budget(prompts: Iterable[str]) -> int:
    return sum(len(p) // CHARS_PER_TOKEN for p in prompts)


def enrich_signals(
    conn: sqlite3.Connection,
    *,
    client: LLMClient,
    model: str,
    limit: int = 10,
    severity: str | None = None,
    source: str | None = None,
    redaction_enabled: bool = True,
    token_budget: int = 50_000,
    dry_run: bool = False,
) -> dict:
    """Enrich up to `limit` un-enriched signals. Returns stats dict."""
    sig_rows = _select_signals(conn, limit, severity, source)
    if not sig_rows:
        return {"selected": 0, "enriched": 0, "errors": 0, "tokens_est": 0, "dry_run": dry_run}

    # Pre-build all prompts to estimate budget before any LLM calls.
    pending: list[tuple[sqlite3.Row, str]] = []
    for s in sig_rows:
        events = load_session_events(conn, s["session_id"])
        ctx = build_context_excerpt(
            events,
            target_turn=s["turn_index"],
            redaction_enabled=redaction_enabled,
        )
        prompt = build_prompt(dict(s), ctx)
        pending.append((s, prompt))

    est_tokens = estimate_token_budget(p for _, p in pending)
    if est_tokens > token_budget:
        raise RuntimeError(
            f"Estimated {est_tokens} tokens exceeds budget {token_budget}. "
            f"Lower --limit or pass --force-budget."
        )

    if dry_run:
        for s, p in pending:
            print(f"\n--- signal {s['id']} ({s['type']}, severity={s['severity']}) ---")
            print(p[:600])
            print(f"  ... ({len(p)} chars total)")
        return {"selected": len(pending), "enriched": 0, "errors": 0,
                "tokens_est": est_tokens, "dry_run": True}

    enriched = 0
    errors = 0
    for s, prompt in pending:
        try:
            raw = client.complete(prompt, model)
            parsed = parse_response(raw)
            conn.execute(
                "INSERT OR REPLACE INTO enrichments(signal_id, root_cause, diagnosis, suggestion, "
                "user_tip, model, tokens_in, tokens_out, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    s["id"], parsed["root_cause"], parsed["diagnosis"], parsed["suggestion"],
                    parsed["user_tip"],
                    model, len(prompt) // CHARS_PER_TOKEN, len(raw) // CHARS_PER_TOKEN,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
            enriched += 1
        except Exception as exc:  # noqa: BLE001 — log per-signal, continue batch
            errors += 1
            print(f"  enrich error on signal {s['id']} ({s['type']}): {exc}")
    return {"selected": len(pending), "enriched": enriched, "errors": errors,
            "tokens_est": est_tokens, "dry_run": False}

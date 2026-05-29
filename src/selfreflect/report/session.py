"""Per-session markdown report renderer.

Template structure adapted from accidentalrebel/claude-skill-session-retrospective
(MIT — see NOTICE). Populated from signals + enrichments + raw events.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..config import REPORTS_DIR


@dataclass
class SessionReport:
    session_id: str
    source: str
    output_path: Path
    enriched_count: int
    signal_count: int
    rendered: str


def _first_user_message(conn: sqlite3.Connection, session_id: str) -> str:
    row = conn.execute(
        "SELECT payload_json FROM events "
        "WHERE session_id = ? AND event_type = 'user_msg' "
        "ORDER BY id ASC LIMIT 1",
        (session_id,),
    ).fetchone()
    if not row:
        return ""
    return json.loads(row["payload_json"]).get("text", "")


def _duration_str(started: str | None, ended: str | None) -> str:
    if not (started and ended):
        return "unknown"
    try:
        a = datetime.fromisoformat(started.replace("Z", "+00:00"))
        b = datetime.fromisoformat(ended.replace("Z", "+00:00"))
        delta = b - a
        secs = int(delta.total_seconds())
        if secs < 60:
            return f"{secs}s"
        if secs < 3600:
            return f"{secs // 60}m {secs % 60}s"
        return f"{secs // 3600}h {(secs % 3600) // 60}m"
    except (ValueError, TypeError):
        return "unknown"


def _tool_counts(conn: sqlite3.Connection, session_id: str) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT json_extract(payload_json, '$.name') AS name, COUNT(*) AS n "
        "FROM events WHERE session_id = ? AND event_type = 'tool_call' "
        "GROUP BY name ORDER BY n DESC",
        (session_id,),
    ).fetchall()
    return [(r["name"] or "unknown", r["n"]) for r in rows]


def _signal_counts(conn: sqlite3.Connection, session_id: str) -> Counter:
    c: Counter = Counter()
    for r in conn.execute(
        "SELECT type FROM signals WHERE session_id = ?", (session_id,),
    ):
        c[r["type"]] += 1
    return c


def _truncate(s: str, n: int) -> str:
    s = s.strip()
    if len(s) <= n:
        return s
    return s[:n].rstrip() + "…"


def _tldr(signal_counts: Counter, enriched_count: int) -> str:
    total = sum(signal_counts.values())
    if total == 0:
        return "No friction signals detected for this session."
    top = signal_counts.most_common(4)
    pieces = ", ".join(f"{n} {t}" for t, n in top)
    enriched_note = ""
    if enriched_count > 0:
        enriched_note = f" Of these, {enriched_count} have LLM-enriched diagnosis + suggestions below."
    return f"{total} friction signals detected: {pieces}.{enriched_note}"


def render_session_report(conn: sqlite3.Connection, session_id: str) -> SessionReport | None:
    """Render markdown report for one session. Returns None if session not found."""
    sess = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if not sess:
        return None

    first_user = _first_user_message(conn, session_id)
    title = _truncate(first_user, 80) or "Untitled session"

    event_count = conn.execute(
        "SELECT COUNT(*) AS n FROM events WHERE session_id = ?", (session_id,),
    ).fetchone()["n"]
    max_turn_row = conn.execute(
        "SELECT MAX(turn_index) AS m FROM events WHERE session_id = ?", (session_id,),
    ).fetchone()
    max_turn = max_turn_row["m"] if max_turn_row["m"] is not None else 0

    sig_counts = _signal_counts(conn, session_id)
    sig_total = sum(sig_counts.values())

    # Enrichments + non-enriched signals.
    enriched_rows = conn.execute(
        "SELECT s.id, s.type, s.category, s.turn_index, s.severity, s.evidence_json, "
        "       e.root_cause, e.diagnosis, e.suggestion, e.user_tip, e.model "
        "FROM enrichments e JOIN signals s ON s.id = e.signal_id "
        "WHERE s.session_id = ? "
        "ORDER BY CASE s.severity WHEN 'high' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, s.turn_index",
        (session_id,),
    ).fetchall()

    bare_rows = conn.execute(
        "SELECT s.type, s.category, s.turn_index, s.severity, s.evidence_json "
        "FROM signals s LEFT JOIN enrichments e ON e.signal_id = s.id "
        "WHERE s.session_id = ? AND e.signal_id IS NULL "
        "ORDER BY CASE s.severity WHEN 'high' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, s.turn_index "
        "LIMIT 50",
        (session_id,),
    ).fetchall()

    tool_counts = _tool_counts(conn, session_id)
    total_tools = sum(n for _, n in tool_counts)

    # Build markdown.
    lines: list[str] = []
    lines.append(f"# Session Retrospective: {title}")
    lines.append("")
    lines.append(f"- **Session ID**: `{session_id}`")
    lines.append(f"- **Source**: `{sess['source']}`")
    lines.append(f"- **Project**: `{sess['cwd'] or 'unknown'}`")
    lines.append(f"- **Started**: {sess['started_at'] or 'unknown'}")
    lines.append(f"- **Duration**: {_duration_str(sess['started_at'], sess['last_seen_at'])}")
    lines.append(f"- **Events**: {event_count} · **Turns**: {max_turn + 1} · "
                 f"**Signals**: {sig_total} · **Enriched**: {len(enriched_rows)}")
    if sess["parent_session_id"]:
        lines.append(f"- **Subagent of**: `{sess['parent_session_id']}`")
    lines.append("")

    # Synthesis-driven content: approach review + dual-track recommendations.
    synth_row = conn.execute(
        "SELECT takeaway, recommendations_json FROM session_synthesis WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if synth_row and synth_row["recommendations_json"]:
        try:
            data = json.loads(synth_row["recommendations_json"])
        except json.JSONDecodeError:
            data = {}
        # Accept new shape (dict with approach_review + agent/user lists)
        # OR legacy flat list (= agent-only, pre-dual-track).
        if isinstance(data, list):
            agent_recs, user_recs = data, []
            approach: dict = {}
            outcome: dict = {}
        elif isinstance(data, dict):
            agent_recs = data.get("agent_recommendations", [])
            user_recs = data.get("user_recommendations", [])
            approach = data.get("approach_review") or {}
            outcome = data.get("session_outcome") or {}
        else:
            agent_recs, user_recs = [], []
            approach = {}
            outcome = {}

        if synth_row["takeaway"]:
            lines.append("## Takeaway")
            lines.append("")
            lines.append(f"> {synth_row['takeaway']}")
            lines.append("")

        if outcome and (outcome.get("verdict") or outcome.get("outcome_evidence")):
            v = (outcome.get("verdict") or "").lower()
            badge = {"success": "✅ success",
                     "partial": "🟡 partial",
                     "rework": "🔄 rework",
                     "abandoned": "❌ abandoned",
                     "unclear": "❓ unclear"}.get(v, v or "?")
            lines.append("## Session outcome")
            lines.append("")
            lines.append(f"**Verdict**: {badge}")
            if outcome.get("outcome_evidence"):
                lines.append("")
                lines.append(f"_{outcome['outcome_evidence']}_")
            lines.append("")

        if approach and (approach.get("verdict") or approach.get("what_worked")
                          or approach.get("what_didnt")):
            verdict = (approach.get("verdict") or "").lower()
            badge = {"effective": "✅ effective",
                     "partly-effective": "⚠️ partly-effective",
                     "suboptimal": "❌ suboptimal"}.get(verdict, verdict or "?")
            lines.append("## How you approached this session")
            lines.append("")
            lines.append(f"**Verdict**: {badge}")
            lines.append("")
            if approach.get("what_worked"):
                lines.append(f"**What worked** — {approach['what_worked']}")
                lines.append("")
            if approach.get("what_didnt"):
                lines.append(f"**What the approach got wrong** — {approach['what_didnt']}")
                lines.append("")

        def _render_rich_rec_block(heading: str, intro: str, recs: list, body_field: str,
                                    body_label: str):
            if not recs:
                return
            lines.append(f"## {heading}")
            lines.append("")
            lines.append(intro)
            lines.append("")
            for i, rec in enumerate(recs, 1):
                if not isinstance(rec, dict):
                    continue
                title = rec.get("title", "Untitled")
                priority = (rec.get("priority") or "medium").upper()
                lines.append(f"### {i}. [{priority}] {title}")
                lines.append("")
                if rec.get("rationale"):
                    lines.append(f"_{rec['rationale']}_")
                    lines.append("")
                if rec.get("why_it_matters"):
                    lines.append(f"**Why it matters** — {rec['why_it_matters']}")
                    lines.append("")
                if rec.get("impact_in_these_sessions"):
                    lines.append(f"**What it cost in this session** — {rec['impact_in_these_sessions']}")
                    lines.append("")
                if rec.get("expected_outcome_change"):
                    lines.append(f"**If applied next time** — {rec['expected_outcome_change']}")
                    lines.append("")
                if rec.get("how_to_apply"):
                    lines.append(f"**How to apply** — {rec['how_to_apply']}")
                    lines.append("")
                if rec.get("example_from_session"):
                    lines.append(f"**Example from this session** — {rec['example_from_session']}")
                    lines.append("")
                body = rec.get(body_field, "")
                if body:
                    lines.append(f"**{body_label}:**")
                    lines.append("")
                    lines.append("```")
                    lines.append(body)
                    lines.append("```")
                    lines.append("")

        _render_rich_rec_block(
            "How the AI should adapt",
            "_Agent-side recommendations to add to CLAUDE.md or agent config:_",
            agent_recs, "claude_md_line", "CLAUDE.md line",
        )
        _render_rich_rec_block(
            "How to prompt more effectively",
            "_User-side prompt-skills tips:_",
            user_recs, "user_tip", "Tip (paste into team docs)",
        )

    lines.append("## TL;DR")
    lines.append("")
    lines.append(_tldr(sig_counts, len(enriched_rows)))
    lines.append("")

    if first_user:
        lines.append("## What We Set Out To Do")
        lines.append("")
        lines.append("> " + _truncate(first_user, 1000).replace("\n", "\n> "))
        lines.append("")

    if enriched_rows:
        lines.append("## Friction Moments (Diagnosed)")
        lines.append("")
        for r in enriched_rows:
            cat = r["category"]
            sev = r["severity"]
            evidence = json.loads(r["evidence_json"])
            ev_pretty = ", ".join(f"`{k}={v}`" for k, v in list(evidence.items())[:4])
            lines.append(f"### turn {r['turn_index']} · `{r['type']}` · {cat} · severity={sev}")
            lines.append("")
            lines.append(f"- **Evidence**: {ev_pretty}")
            if r["root_cause"]:
                lines.append(f"- **Root cause**: `{r['root_cause']}`")
            if r["diagnosis"]:
                lines.append("")
                lines.append(f"**Diagnosis** — {r['diagnosis']}")
            if r["suggestion"]:
                lines.append("")
                lines.append(f"**For the AI** — {r['suggestion']}")
            user_tip = r["user_tip"] if "user_tip" in r.keys() else None
            if user_tip:
                lines.append("")
                lines.append(f"**For you** — {user_tip}")
            lines.append("")

    if bare_rows:
        lines.append("## Heuristic Flags (Not Enriched)")
        lines.append("")
        lines.append("Detected by tier-1 heuristics. Run `selfreflect enrich` to get LLM diagnosis + suggestions.")
        lines.append("")
        lines.append("| Turn | Type | Severity | Evidence |")
        lines.append("|------|------|----------|----------|")
        for r in bare_rows:
            evidence = json.loads(r["evidence_json"])
            preview = _truncate(", ".join(f"{k}={v}" for k, v in evidence.items()), 80)
            lines.append(f"| {r['turn_index']} | `{r['type']}` | {r['severity']} | {preview} |")
        lines.append("")

    if tool_counts:
        lines.append("## Tool Usage")
        lines.append("")
        lines.append("| Tool | Count | % |")
        lines.append("|------|-------|---|")
        for name, n in tool_counts[:15]:
            pct = (n / total_tools * 100) if total_tools else 0
            lines.append(f"| {name} | {n} | {pct:.1f}% |")
        lines.append("")

    rendered = "\n".join(lines)

    # Per-session reports live under ~/.selfreflect/reports/sessions/<trace-date>/<id>.md
    # — the `sessions/` parent makes it clear the date refers to when the SESSION ran,
    # not when the report was generated.
    date_label = (sess["last_seen_at"] or sess["started_at"] or
                  datetime.now().isoformat())[:10]
    out_dir = REPORTS_DIR / "sessions" / date_label
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{session_id}.md"
    out_path.write_text(rendered)

    return SessionReport(
        session_id=session_id,
        source=sess["source"],
        output_path=out_path,
        enriched_count=len(enriched_rows),
        signal_count=sig_total,
        rendered=rendered,
    )


def render_all_session_reports(
    conn: sqlite3.Connection,
    *,
    only_with_signals: bool = True,
) -> list[SessionReport]:
    """Render reports for every session (default: only those with ≥1 signal)."""
    if only_with_signals:
        sql = (
            "SELECT DISTINCT s.id FROM sessions s "
            "JOIN signals sg ON sg.session_id = s.id"
        )
    else:
        sql = "SELECT id FROM sessions"
    ids = [r["id"] for r in conn.execute(sql)]
    out: list[SessionReport] = []
    for sid in ids:
        rep = render_session_report(conn, sid)
        if rep:
            out.append(rep)
    return out

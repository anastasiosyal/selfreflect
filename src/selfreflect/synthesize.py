"""Per-session synthesis: top-N prioritized recommendations from a session's signals.

One LLM call per session. Input: signal type counts + high-severity signal evidence +
existing per-signal enrichments + first user prompt + tool usage summary. Output: a
structured JSON object with a 1-2 sentence session takeaway and 3-5 prioritized,
deduplicated recommendations ready to paste into CLAUDE.md.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from .enrich import CHARS_PER_TOKEN, LLMClient
from .redact import redact

# Bounds per session prompt section.
MAX_HIGH_SEVERITY_SIGNALS = 10
MAX_ENRICHMENTS = 10
MAX_TOOLS = 10
MAX_FIRST_USER_CHARS = 1500

JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)

PROMPT_TEMPLATE = """\
You are synthesizing one coding-agent session into team-shareable lessons.
Be diagnostic and substantive — not a list of one-liners. Quantify cost.
Don't take "task completed" at face value — look for rework, abandonment, pivots.

SESSION OVERVIEW:
- Source: {source}
- Project: {cwd}
- Duration: {duration}
- Events: {n_events}   Turns: {n_turns}   Signals: {n_signals}

USER OPENED WITH:
> {first_user}

USER'S LAST 3 MESSAGES (chronological — the ending tells you whether they got what they wanted):
{last_user_messages}

SIGNAL COUNTS (heuristic detectors):
{signal_counts}

TOOL USAGE (top {n_tools}):
{tool_counts}

HIGH-SEVERITY MOMENTS:
{high_severity}

PRIOR PER-SIGNAL LLM DIAGNOSES (use these as authoritative input):
{enrichments}

Produce FOUR blocks of output:

(A) **session_outcome** — your honest read of HOW THIS SESSION RESOLVED. Don't take
    "the AI finished the task" at face value — read the user's last 3 messages and
    the trajectory.

    Use a generous bar for `success`. Success is success even if it took a few iterations
    or had minor friction. Only flag `partial` / `rework` / `abandoned` when there's
    REAL cost — work redone, work thrown away, scope abandoned. Default to `success`
    when in doubt about a working session.

    Choose ONE:
      - `success`   — user landed on a working result. Minor follow-up, normal iteration,
                      or a few corrections along the way DO NOT demote a session to partial.
                      This is the default for completed work.
      - `partial`   — user got something but had to redo a SUBSTANTIAL chunk, OR explicitly
                      flagged dissatisfaction at the end despite AI claiming completion.
                      Reserve this for sessions where there's measurable rework.
      - `rework`    — user explicitly redirected mid-stream and significant work was
                      thrown away or rewritten before landing.
      - `abandoned` — user gave up, pivoted to a different approach, or interrupted
                      without resolution. The AI may have "completed" but the work
                      didn't land.
      - `unclear`   — genuinely can't tell from the evidence. Use sparingly; prefer
                      `success` when the trajectory looks normal.

    Also produce a `outcome_evidence` field — 1-2 sentences citing WHAT in the
    trajectory led to this verdict.

(B) **approach_review** — diagnostic of how the USER approached this session. Coaching,
    not blaming.
    - verdict: `effective` / `partly-effective` / `suboptimal`
    - what_worked: 1-2 sentences
    - what_didnt:  1-2 sentences (or 'nothing — friction was AI-side')

(C) **agent_recommendations** — how the AI should adapt. Each is something to add
    to the AGENT's instructions.

(D) **user_recommendations** — prompt-skills the human can apply. Output `[]` if
    friction was entirely AI-side.

For EACH recommendation in (C) and (D), produce these fields:

  - `title`           — short slug
  - `priority`        — `high` / `medium` / `low`
  - `rationale`       — 1 sentence citing within-session evidence
  - `why_it_matters`  — 2-3 sentences on the underlying dynamic in human-AI collaboration
                        (general principle, NOT session-specific)
  - `how_to_apply`    — 1-2 sentences: concrete pattern + brief before/after example
  - `example_from_session` — quote or paraphrase ONE turn that demonstrates the pattern
                             (or 'N/A — preventative')
  - `impact_in_these_sessions` — QUANTIFY THE COST in THIS session. How many turns were
                                 spent on the wrong track? Was work rewritten? Was the
                                 final landed result smaller than what was speculatively
                                 built? Did the user pivot or abandon? Don't be abstract.
                                 Example: "Caused 14 turns of speculative implementation
                                 across 4 scenes; user pivoted at turn 15; the eventual
                                 landed code was ~1/5 the size of what had been built."
  - `expected_outcome_change` — IF this rule were applied next session, what changes?
                                Quantify: "Expect 3-5 fewer corrective turns; avoid the
                                speculative rewrite class entirely."
  - PLUS one of:
    - `claude_md_line` (agent block) — literal one-line text to add to CLAUDE.md
    - `user_tip`       (user block)  — literal one-line tip for team docs

Rules:
- Substantive, not bullet-soup. Quantify cost in `impact_in_these_sessions`.
- Skip lessons that prior enrichments flagged as 'not-friction'.
- If the session_outcome is `success` and the friction was minor, EMIT FEWER recommendations
  (1-2 rather than 5) — not every session needs a long list. Quality over quantity.

Respond with EXACTLY one JSON object, no markdown fences:

{{
  "takeaway": "1-2 sentence overall lesson",
  "session_outcome": {{
    "verdict": "success | partial | rework | abandoned | unclear",
    "outcome_evidence": "1-2 sentences citing the user's last messages and the trajectory"
  }},
  "approach_review": {{
    "verdict": "effective | partly-effective | suboptimal",
    "what_worked": "...",
    "what_didnt":  "..."
  }},
  "agent_recommendations": [
    {{
      "title": "...",
      "priority": "high",
      "rationale": "...",
      "why_it_matters": "...",
      "how_to_apply": "...",
      "example_from_session": "...",
      "impact_in_these_sessions": "...",
      "expected_outcome_change": "...",
      "claude_md_line": "..."
    }}
  ],
  "user_recommendations": [
    {{
      "title": "...",
      "priority": "high",
      "rationale": "...",
      "why_it_matters": "...",
      "how_to_apply": "...",
      "example_from_session": "...",
      "impact_in_these_sessions": "...",
      "expected_outcome_change": "...",
      "user_tip": "..."
    }}
  ]
}}
"""


# --------------------------------------------------------------------------- #
# Data gathering                                                               #
# --------------------------------------------------------------------------- #
def _first_user_text(conn: sqlite3.Connection, session_id: str) -> str:
    row = conn.execute(
        "SELECT payload_json FROM events "
        "WHERE session_id = ? AND event_type = 'user_msg' "
        "ORDER BY id ASC LIMIT 1",
        (session_id,),
    ).fetchone()
    if not row:
        return "(no user prompt found)"
    text = json.loads(row[0]).get("text", "")
    if len(text) > MAX_FIRST_USER_CHARS:
        text = text[:MAX_FIRST_USER_CHARS] + "…"
    return text or "(empty)"


def _last_user_messages(conn: sqlite3.Connection, session_id: str, n: int = 3,
                         max_chars: int = 600) -> str:
    """Return the last N user messages, oldest-first, truncated. Used by the LLM
    to read the session's resolution — was the user satisfied, frustrated, pivoting?"""
    rows = conn.execute(
        "SELECT payload_json FROM events "
        "WHERE session_id = ? AND event_type = 'user_msg' "
        "ORDER BY id DESC LIMIT ?",
        (session_id, n),
    ).fetchall()
    if not rows:
        return "(no user messages)"
    msgs = []
    for r in reversed(rows):
        try:
            text = json.loads(r[0]).get("text", "")
        except (TypeError, json.JSONDecodeError):
            text = ""
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        if text.strip():
            msgs.append(text.strip())
    if not msgs:
        return "(no readable user messages)"
    return "\n\n".join(f"[t-{len(msgs) - i}] {m}" for i, m in enumerate(msgs))


def _signal_count_summary(conn: sqlite3.Connection, session_id: str) -> tuple[Counter, int]:
    counts: Counter = Counter()
    for r in conn.execute(
        "SELECT type FROM signals WHERE session_id = ?", (session_id,),
    ):
        counts[r[0]] += 1
    return counts, sum(counts.values())


def _tool_count_summary(conn: sqlite3.Connection, session_id: str) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT json_extract(payload_json, '$.name') AS name, COUNT(*) AS n "
        "FROM events WHERE session_id = ? AND event_type = 'tool_call' "
        "GROUP BY name ORDER BY n DESC LIMIT ?",
        (session_id, MAX_TOOLS),
    ).fetchall()
    return [(r[0] or "unknown", r[1]) for r in rows]


def _high_severity_signals(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT type, category, turn_index, severity, evidence_json "
        "FROM signals WHERE session_id = ? AND severity = 'high' "
        "ORDER BY id LIMIT ?",
        (session_id, MAX_HIGH_SEVERITY_SIGNALS),
    ).fetchall()
    out = []
    for r in rows:
        ev = json.loads(r[4])
        # Trim long evidence values.
        ev = {k: (v[:200] if isinstance(v, str) else v) for k, v in ev.items()}
        out.append({"type": r[0], "category": r[1], "turn": r[2], "severity": r[3], "evidence": ev})
    return out


def _existing_enrichments(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT s.type, s.turn_index, e.root_cause, e.diagnosis, e.suggestion "
        "FROM enrichments e JOIN signals s ON s.id = e.signal_id "
        "WHERE s.session_id = ? "
        "ORDER BY CASE s.severity WHEN 'high' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END "
        "LIMIT ?",
        (session_id, MAX_ENRICHMENTS),
    ).fetchall()
    return [
        {"type": r[0], "turn": r[1], "root_cause": r[2],
         "diagnosis": r[3], "suggestion": r[4]}
        for r in rows
    ]


def _duration_str(started: str | None, ended: str | None) -> str:
    if not (started and ended):
        return "unknown"
    try:
        a = datetime.fromisoformat(started.replace("Z", "+00:00"))
        b = datetime.fromisoformat(ended.replace("Z", "+00:00"))
        secs = max(0, int((b - a).total_seconds()))
        if secs < 60:
            return f"{secs}s"
        if secs < 3600:
            return f"{secs // 60}m {secs % 60}s"
        return f"{secs // 3600}h {(secs % 3600) // 60}m"
    except (ValueError, TypeError):
        return "unknown"


# --------------------------------------------------------------------------- #
# Prompt + response                                                            #
# --------------------------------------------------------------------------- #
def build_synthesis_prompt(conn: sqlite3.Connection, session_id: str,
                           redaction_enabled: bool = True) -> str:
    sess = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if not sess:
        raise ValueError(f"session {session_id!r} not found")

    n_events = conn.execute(
        "SELECT COUNT(*) FROM events WHERE session_id = ?", (session_id,),
    ).fetchone()[0]
    n_turns_row = conn.execute(
        "SELECT MAX(turn_index) FROM events WHERE session_id = ?", (session_id,),
    ).fetchone()
    n_turns = (n_turns_row[0] or 0) + 1

    sig_counts, n_signals = _signal_count_summary(conn, session_id)
    tool_counts = _tool_count_summary(conn, session_id)
    high_sev = _high_severity_signals(conn, session_id)
    enrichments = _existing_enrichments(conn, session_id)
    first_user = _first_user_text(conn, session_id)
    last_users = _last_user_messages(conn, session_id)

    if redaction_enabled:
        first_user = redact(first_user)
        last_users = redact(last_users)
        for e in enrichments:
            for k in ("diagnosis", "suggestion"):
                if e.get(k):
                    e[k] = redact(e[k])

    sig_count_lines = "\n".join(
        f"  - {t}: {n}" for t, n in sig_counts.most_common()
    ) or "  (none)"
    tool_count_lines = "\n".join(
        f"  - {t}: {n}" for t, n in tool_counts
    ) or "  (none)"
    high_sev_lines = "\n".join(
        f"  - [turn {s['turn']}] {s['type']} ({s['category']}): "
        f"{json.dumps(s['evidence'], default=str)[:300]}"
        for s in high_sev
    ) or "  (none — all signals are warn or info severity)"
    enrichment_lines = "\n".join(
        f"  - [turn {e['turn']}] {e['type']} → root={e['root_cause']}\n"
        f"      diagnosis: {(e['diagnosis'] or '')[:300]}\n"
        f"      suggestion: {(e['suggestion'] or '')[:300]}"
        for e in enrichments
    ) or "  (no prior enrichments — base synthesis on signal patterns alone)"

    return PROMPT_TEMPLATE.format(
        source=sess["source"],
        cwd=sess["cwd"] or "unknown",
        duration=_duration_str(sess["started_at"], sess["last_seen_at"]),
        n_events=n_events,
        n_turns=n_turns,
        n_signals=n_signals,
        first_user=first_user.replace("\n", "\n> "),
        last_user_messages=last_users,
        signal_counts=sig_count_lines,
        n_tools=MAX_TOOLS,
        tool_counts=tool_count_lines,
        high_severity=high_sev_lines,
        enrichments=enrichment_lines,
    )


def parse_synthesis_response(raw: str) -> dict:
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    m = JSON_BLOCK_RE.search(s)
    if not m:
        raise ValueError(f"no JSON in synthesis response: {raw[:200]}")
    obj = json.loads(m.group(0))
    # Accept the new (split) shape OR the legacy single-list shape for
    # backward compatibility with older saved syntheses.
    if "agent_recommendations" in obj or "user_recommendations" in obj:
        agent = list(obj.get("agent_recommendations", []))
        user = list(obj.get("user_recommendations", []))
    else:
        # Legacy: everything was agent-side.
        agent = list(obj.get("recommendations", []))
        user = []
    approach = obj.get("approach_review") or {}
    if not isinstance(approach, dict):
        approach = {}
    outcome = obj.get("session_outcome") or {}
    if not isinstance(outcome, dict):
        outcome = {}
    return {
        "takeaway": str(obj.get("takeaway", "")),
        "session_outcome": {
            "verdict": str(outcome.get("verdict", "")),
            "outcome_evidence": str(outcome.get("outcome_evidence", "")),
        },
        "approach_review": {
            "verdict": str(approach.get("verdict", "")),
            "what_worked": str(approach.get("what_worked", "")),
            "what_didnt": str(approach.get("what_didnt", "")),
        },
        "agent_recommendations": agent,
        "user_recommendations": user,
    }


# --------------------------------------------------------------------------- #
# Runner                                                                       #
# --------------------------------------------------------------------------- #
def _select_sessions(
    conn: sqlite3.Connection,
    limit: int,
    source_filter: str | None,
    skip_existing: bool,
) -> list[str]:
    sql = (
        "SELECT s.id FROM sessions s "
        "JOIN signals sg ON sg.session_id = s.id "
    )
    if skip_existing:
        sql += "LEFT JOIN session_synthesis ss ON ss.session_id = s.id WHERE ss.session_id IS NULL "
        joiner = "AND"
    else:
        sql += "WHERE 1=1 "
        joiner = "AND"
    params: list = []
    if source_filter:
        sql += f"{joiner} s.source = ? "
        params.append(source_filter)
    sql += "GROUP BY s.id ORDER BY s.last_seen_at DESC LIMIT ?"
    params.append(limit)
    return [r[0] for r in conn.execute(sql, params).fetchall()]


def synthesize_sessions(
    conn: sqlite3.Connection,
    *,
    client: LLMClient,
    model: str,
    limit: int = 50,
    source: str | None = None,
    redaction_enabled: bool = True,
    token_budget: int = 50_000,
    force: bool = False,
    dry_run: bool = False,
    concurrency: int = 1,
) -> dict:
    """Synthesize per-session recommendations for sessions that have ≥1 signal.

    `concurrency` runs claude -p subprocess calls in parallel via a ThreadPool.
    Each subprocess is fully independent; DB writes stay in the main thread to
    avoid SQLite multi-writer contention. Default 1 (sequential).
    """
    session_ids = _select_sessions(conn, limit, source, skip_existing=not force)
    if not session_ids:
        return {"selected": 0, "synthesized": 0, "errors": 0, "tokens_est": 0, "dry_run": dry_run}

    prompts: list[tuple[str, str]] = []
    for sid in session_ids:
        prompts.append((sid, build_synthesis_prompt(conn, sid, redaction_enabled)))

    # Budget gates each individual call. Aggregate spend is bounded by --limit.
    est_tokens = sum(len(p) // CHARS_PER_TOKEN for _, p in prompts)
    max_per_call = max((len(p) // CHARS_PER_TOKEN for _, p in prompts), default=0)
    if max_per_call > token_budget:
        raise RuntimeError(
            f"Largest synthesis prompt is ~{max_per_call} tokens, exceeds per-call "
            f"budget {token_budget}. Raise the budget or trim the prompt."
        )

    if dry_run:
        for sid, p in prompts:
            print(f"\n--- synthesis prompt for session {sid[:8]}... ---")
            print(p[:1500])
            print(f"... ({len(p)} chars total)")
        return {"selected": len(prompts), "synthesized": 0, "errors": 0,
                "tokens_est": est_tokens, "dry_run": True, "concurrency": concurrency}

    def _call_one(sid: str, prompt: str):
        """Issue one LLM call; do NOT touch the DB here (thread-safety)."""
        try:
            raw = client.complete(prompt, model)
            parsed = parse_synthesis_response(raw)
            return sid, prompt, raw, parsed, None
        except Exception as exc:  # noqa: BLE001
            return sid, prompt, "", None, exc

    synthesized = 0
    errors = 0

    def _persist(sid, prompt, raw, parsed):
        conn.execute(
            "INSERT OR REPLACE INTO session_synthesis(session_id, takeaway, "
            "recommendations_json, model, tokens_in, tokens_out, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                sid, parsed["takeaway"],
                json.dumps({
                    "session_outcome": parsed["session_outcome"],
                    "approach_review": parsed["approach_review"],
                    "agent_recommendations": parsed["agent_recommendations"],
                    "user_recommendations": parsed["user_recommendations"],
                }, default=str),
                model, len(prompt) // CHARS_PER_TOKEN, len(raw) // CHARS_PER_TOKEN,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()

    if concurrency <= 1:
        for sid, prompt in prompts:
            _sid, _p, raw, parsed, exc = _call_one(sid, prompt)
            if exc is not None:
                errors += 1
                print(f"  synthesis error on {sid[:8]}...: {exc}")
                continue
            _persist(sid, prompt, raw, parsed)
            synthesized += 1
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [pool.submit(_call_one, sid, p) for sid, p in prompts]
            for fut in as_completed(futures):
                sid, prompt, raw, parsed, exc = fut.result()
                if exc is not None:
                    errors += 1
                    print(f"  synthesis error on {sid[:8]}...: {exc}")
                    continue
                _persist(sid, prompt, raw, parsed)
                synthesized += 1

    return {"selected": len(prompts), "synthesized": synthesized, "errors": errors,
            "tokens_est": est_tokens, "dry_run": False, "concurrency": concurrency}

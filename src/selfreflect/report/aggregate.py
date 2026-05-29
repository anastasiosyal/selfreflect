"""Aggregate reports: daily summary + weekly trends.

Daily summary: all sessions whose last_seen_at falls on a given date, grouped by source,
with friction counts, top recommendations (from session_synthesis), and an "MCP gap"-style
unused-tools section.

Weekly trends: rolling 7-day metrics with per-source breakdown — signal counts, top tools,
top friction types, week-over-week deltas.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from ..config import REPORTS_DIR
from ..enrich import LLMClient, CHARS_PER_TOKEN
from ..adapters.event_schema import EVENT_TOOL_CALL


# --------------------------------------------------------------------------- #
# Filtering + scoring helpers                                                  #
# --------------------------------------------------------------------------- #

# Time windows for `selfreflect recommendations --window <name>`.
WINDOW_DAYS = {"day": 1, "week": 7, "month": 30, "all": None}
DEFAULT_WINDOW = "week"

# Recency weighting: each session's contribution decays by half every HALF_LIFE_DAYS.
HALF_LIFE_DAYS = 14.0

# How many curated entries to keep per detailed-section per document.
DEFAULT_DETAILED_LIMIT = 15

# Noise filter — drop recommendations whose title is the LLM saying "nothing useful here".
_NOISE_TITLE_RE = re.compile(
    r"^(insufficient|skip synthesis|don't synthesize|don't recommend|n/a\b|nothing\b|no\s+(action|recommendation))",
    re.IGNORECASE,
)


def is_noise_recommendation(rec: dict) -> bool:
    title = (rec.get("title") or "").strip()
    if _NOISE_TITLE_RE.search(title):
        return True
    # Also drop if the body text is empty / placeholder.
    body = (rec.get("claude_md_line") or rec.get("user_tip") or "").strip()
    if not body or body.lower().startswith(("n/a", "not applicable", "skip")):
        return True
    return False


def recency_weight(date_str: str, now: datetime,
                   half_life_days: float = HALF_LIFE_DAYS) -> float:
    """Exponential recency weight in [0, 1]. Today = 1.0; +14d = 0.5; +28d = 0.25."""
    if not date_str:
        return 0.5
    try:
        d = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return 0.5
    days_old = max(0.0, (now - d).total_seconds() / 86400)
    return 2.0 ** (-days_old / half_life_days)


def window_start(window: str | None, custom_days: int | None,
                 now: datetime) -> datetime | None:
    """Return the cutoff datetime for the window, or None for 'all'."""
    if custom_days is not None:
        return now - timedelta(days=custom_days)
    if not window or window == "all":
        return None
    days = WINDOW_DAYS.get(window)
    if days is None:
        return None
    return now - timedelta(days=days)


# --------------------------------------------------------------------------- #
# Daily summary                                                                #
# --------------------------------------------------------------------------- #
@dataclass
class DailyReport:
    date: str
    output_path: Path
    n_sessions: int
    n_signals: int
    rendered: str


def _date_window_iso(date_str: str) -> tuple[str, str]:
    """Return (start_iso, end_iso) for a YYYY-MM-DD label."""
    if date_str == "today":
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    start = f"{date_str}T00:00:00+00:00"
    end_dt = datetime.fromisoformat(start) + timedelta(days=1)
    return start, end_dt.isoformat()


def _sessions_in_window(conn: sqlite3.Connection, start: str, end: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sessions WHERE last_seen_at >= ? AND last_seen_at < ? "
        "ORDER BY last_seen_at",
        (start, end),
    ).fetchall()


def _signals_for_sessions(conn: sqlite3.Connection, session_ids: list[str]) -> list[sqlite3.Row]:
    if not session_ids:
        return []
    placeholders = ",".join("?" * len(session_ids))
    return conn.execute(
        f"SELECT * FROM signals WHERE session_id IN ({placeholders})",
        session_ids,
    ).fetchall()


def _tool_usage_for_sessions(conn: sqlite3.Connection, session_ids: list[str]
                              ) -> list[tuple[str, int]]:
    if not session_ids:
        return []
    placeholders = ",".join("?" * len(session_ids))
    rows = conn.execute(
        f"SELECT json_extract(payload_json, '$.name') AS name, COUNT(*) AS n "
        f"FROM events WHERE event_type = '{EVENT_TOOL_CALL}' "
        f"AND session_id IN ({placeholders}) "
        f"GROUP BY name ORDER BY n DESC LIMIT 20",
        session_ids,
    ).fetchall()
    return [(r["name"] or "unknown", r["n"]) for r in rows]


def _split_recs(recs_json: str | None) -> tuple[list, list]:
    """Decode recommendations_json into (agent_recs, user_recs). Accepts both
    the new split shape and the legacy flat list (= agent-only)."""
    if not recs_json:
        return [], []
    try:
        data = json.loads(recs_json)
    except json.JSONDecodeError:
        return [], []
    if isinstance(data, list):
        return data, []
    if isinstance(data, dict):
        return data.get("agent_recommendations", []), data.get("user_recommendations", [])
    return [], []


def _collect_recommendations(rows, body_field: str, source_track: str) -> list[dict]:
    """Walk synthesis rows, extract one track (agent or user), dedup by title."""
    seen_titles: dict[str, dict] = {}
    for r in rows:
        agent_recs, user_recs = _split_recs(r["recommendations_json"])
        recs = agent_recs if source_track == "agent" else user_recs
        for rec in recs:
            if not isinstance(rec, dict):
                continue
            title = (rec.get("title") or "").strip().lower()
            if not title:
                continue
            if title in seen_titles:
                seen_titles[title]["count"] += 1
                continue
            seen_titles[title] = {
                "title": rec.get("title"),
                "rationale": rec.get("rationale", ""),
                body_field: rec.get(body_field, ""),
                "priority": (rec.get("priority") or "medium").lower(),
                "count": 1,
                "first_session": r["session_id"],
            }
    priority_rank = {"high": 0, "medium": 1, "low": 2}
    return sorted(
        seen_titles.values(),
        key=lambda r: (priority_rank.get(r["priority"], 99), -r["count"]),
    )


def _top_recommendations(conn: sqlite3.Connection, session_ids: list[str],
                          limit: int = 10) -> tuple[list[dict], list[dict]]:
    """Return (agent_recs, user_recs) — deduplicated and ranked across sessions in scope."""
    if not session_ids:
        return [], []
    placeholders = ",".join("?" * len(session_ids))
    rows = conn.execute(
        f"SELECT session_id, takeaway, recommendations_json FROM session_synthesis "
        f"WHERE session_id IN ({placeholders})",
        session_ids,
    ).fetchall()
    agent = _collect_recommendations(rows, "claude_md_line", "agent")[:limit]
    user = _collect_recommendations(rows, "user_tip", "user")[:limit]
    return agent, user


def render_daily_summary(conn: sqlite3.Connection, date_label: str = "today") -> DailyReport | None:
    """Render one day's aggregate report."""
    if date_label == "today":
        date_label = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    start, end = _date_window_iso(date_label)
    sessions = _sessions_in_window(conn, start, end)

    if not sessions:
        return None

    session_ids = [s["id"] for s in sessions]
    signals = _signals_for_sessions(conn, session_ids)
    tool_usage = _tool_usage_for_sessions(conn, session_ids)
    top_agent_recs, top_user_recs = _top_recommendations(conn, session_ids)

    by_source: Counter = Counter(s["source"] for s in sessions)
    sig_type_counts: Counter = Counter(s["type"] for s in signals)
    sig_by_source: dict[str, Counter] = {}
    for s in signals:
        sess_source = next(
            (sess["source"] for sess in sessions if sess["id"] == s["session_id"]),
            "unknown",
        )
        sig_by_source.setdefault(sess_source, Counter())[s["type"]] += 1

    lines: list[str] = []
    lines.append(f"# Daily Summary — {date_label}")
    lines.append("")
    lines.append(f"Sessions: **{len(sessions)}** · Signals: **{len(signals)}** · "
                 f"Tool calls: **{sum(n for _, n in tool_usage)}**")
    lines.append("")
    lines.append("## Sessions by source")
    lines.append("")
    lines.append("| Source | Sessions |")
    lines.append("|---|---|")
    for src, n in sorted(by_source.items()):
        lines.append(f"| `{src}` | {n} |")
    lines.append("")

    def _render_block(heading: str, intro: str, recs: list, body_field: str):
        if not recs:
            return
        lines.append(f"## {heading}")
        lines.append("")
        lines.append(intro)
        lines.append("")
        for i, rec in enumerate(recs, 1):
            pri = (rec["priority"] or "medium").upper()
            count_note = (f" _(appears in {rec['count']} sessions)_"
                          if rec["count"] > 1 else "")
            lines.append(f"### {i}. [{pri}] {rec['title']}{count_note}")
            if rec["rationale"]:
                lines.append("")
                lines.append(f"_{rec['rationale']}_")
            body = rec.get(body_field, "")
            if body:
                lines.append("")
                lines.append("```")
                lines.append(body)
                lines.append("```")
            lines.append("")

    _render_block(
        "How the AI should adapt (across today's sessions)",
        "_Agent-side recommendations — lines to add to CLAUDE.md or agent config:_",
        top_agent_recs, "claude_md_line",
    )
    _render_block(
        "How to prompt more effectively (across today's sessions)",
        "_User-side prompt-skills tips:_",
        top_user_recs, "user_tip",
    )

    lines.append("## Friction signals by type")
    lines.append("")
    lines.append("| Type | Count | Category |")
    lines.append("|---|---|---|")
    cat_by_type = {s["type"]: s["category"] for s in signals}
    for t, n in sig_type_counts.most_common():
        lines.append(f"| `{t}` | {n} | {cat_by_type.get(t, '?')} |")
    lines.append("")

    if sig_by_source:
        lines.append("## Friction signals by source")
        lines.append("")
        all_types = sorted({t for c in sig_by_source.values() for t in c})
        header = "| Source | " + " | ".join(f"`{t}`" for t in all_types) + " | Total |"
        sep = "|---|" + "|".join("---" for _ in all_types) + "|---|"
        lines.append(header)
        lines.append(sep)
        for src in sorted(sig_by_source):
            row = [f"`{src}`"]
            row.extend(str(sig_by_source[src][t]) for t in all_types)
            row.append(str(sum(sig_by_source[src].values())))
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")

    if tool_usage:
        lines.append("## Tool usage (top 20)")
        lines.append("")
        lines.append("| Tool | Count |")
        lines.append("|---|---|")
        for name, n in tool_usage:
            lines.append(f"| `{name}` | {n} |")
        lines.append("")

    rendered = "\n".join(lines)
    # Top-level "latest" file. Historical day-stamped copy alongside for archive.
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    latest_path = REPORTS_DIR / "summary.md"
    latest_path.write_text(rendered)
    # Archive copy by date so historical summaries are recoverable.
    archive_dir = REPORTS_DIR / "by-date" / date_label
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "summary.md").write_text(rendered)

    return DailyReport(
        date=date_label,
        output_path=latest_path,
        n_sessions=len(sessions),
        n_signals=len(signals),
        rendered=rendered,
    )


# --------------------------------------------------------------------------- #
# Weekly trends                                                                #
# --------------------------------------------------------------------------- #
@dataclass
class TrendsReport:
    weeks: int
    output_path: Path
    rendered: str


def render_weekly_trends(conn: sqlite3.Connection, weeks: int = 4,
                         end_date: str = "today") -> TrendsReport:
    """Rolling per-week metrics with per-source breakdown."""
    if end_date == "today":
        end_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    end_dt = datetime.fromisoformat(f"{end_date}T00:00:00+00:00") + timedelta(days=1)

    lines: list[str] = []
    lines.append(f"# Weekly Trends — ending {end_date}")
    lines.append("")
    lines.append(f"Rolling 7-day windows × {weeks} weeks, per source.")
    lines.append("")

    # Build the table: rows = week start, cols = source.
    week_rows = []
    for i in range(weeks):
        win_end = end_dt - timedelta(days=7 * i)
        win_start = win_end - timedelta(days=7)
        label = f"{win_start.strftime('%Y-%m-%d')} → {(win_end - timedelta(days=1)).strftime('%Y-%m-%d')}"

        # Sessions in this window
        sessions = conn.execute(
            "SELECT id, source FROM sessions "
            "WHERE last_seen_at >= ? AND last_seen_at < ?",
            (win_start.isoformat(), win_end.isoformat()),
        ).fetchall()
        sess_by_src: Counter = Counter(s["source"] for s in sessions)

        sig_by_src: Counter = Counter()
        if sessions:
            session_ids = [s["id"] for s in sessions]
            placeholders = ",".join("?" * len(session_ids))
            for r in conn.execute(
                f"SELECT s.source, COUNT(*) AS n FROM signals sg "
                f"JOIN sessions s ON s.id = sg.session_id "
                f"WHERE sg.session_id IN ({placeholders}) GROUP BY s.source",
                session_ids,
            ):
                sig_by_src[r["source"]] = r["n"]

        week_rows.append({
            "label": label,
            "sess_by_src": sess_by_src,
            "sig_by_src": sig_by_src,
        })

    all_sources = sorted({src for w in week_rows for src in w["sess_by_src"]}
                         | {src for w in week_rows for src in w["sig_by_src"]})

    lines.append("## Sessions per week (by source)")
    lines.append("")
    header = "| Week | " + " | ".join(f"`{s}`" for s in all_sources) + " | Total |"
    sep = "|---|" + "|".join("---" for _ in all_sources) + "|---|"
    lines.append(header)
    lines.append(sep)
    for w in week_rows:
        row = [w["label"]]
        total = 0
        for s in all_sources:
            n = w["sess_by_src"][s]
            total += n
            row.append(str(n))
        row.append(str(total))
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")

    lines.append("## Signals per week (by source)")
    lines.append("")
    lines.append(header)
    lines.append(sep)
    for w in week_rows:
        row = [w["label"]]
        total = 0
        for s in all_sources:
            n = w["sig_by_src"][s]
            total += n
            row.append(str(n))
        row.append(str(total))
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")

    # Top friction types across the full window
    full_start = (end_dt - timedelta(days=7 * weeks)).isoformat()
    full_end = end_dt.isoformat()
    type_counts = conn.execute(
        "SELECT sg.type, COUNT(*) AS n FROM signals sg "
        "JOIN sessions s ON s.id = sg.session_id "
        "WHERE s.last_seen_at >= ? AND s.last_seen_at < ? "
        "GROUP BY sg.type ORDER BY n DESC LIMIT 12",
        (full_start, full_end),
    ).fetchall()
    if type_counts:
        lines.append(f"## Top friction types (last {weeks} weeks)")
        lines.append("")
        lines.append("| Type | Count |")
        lines.append("|---|---|")
        for r in type_counts:
            lines.append(f"| `{r['type']}` | {r['n']} |")
        lines.append("")

    rendered = "\n".join(lines)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    # Top-level "latest" trends.
    latest_path = REPORTS_DIR / "trends.md"
    latest_path.write_text(rendered)
    # Archive copy by end date.
    archive_dir = REPORTS_DIR / "by-date" / end_date
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "trends.md").write_text(rendered)

    return TrendsReport(weeks=weeks, output_path=latest_path, rendered=rendered)


# --------------------------------------------------------------------------- #
# Global recommendations index (the "all recommendations" view)                #
# --------------------------------------------------------------------------- #
@dataclass
class RecommendationsIndex:
    output_path: Path
    n_total: int
    n_unique: int
    n_sessions: int
    rendered: str


@dataclass
class TrackReport:
    """Output of one curated track document (recommendations-personal or -for-ai)."""
    track: str               # "personal" or "for-ai"
    output_path: Path
    n_unique_kept: int       # entries shown in detail section
    n_total_unique: int      # all unique titles in the window (pre-curation)
    n_sessions_in_window: int
    has_executive_summary: bool
    rendered: str


def render_recommendations_index(
    conn: sqlite3.Connection,
    source_filter: str | None = None,
) -> RecommendationsIndex:
    """Consolidated view of every synthesis recommendation across the whole DB,
    deduplicated by case-insensitive title, ranked by high-priority count then total count.

    If `source_filter` is set (e.g. 'claude-wsl'), only syntheses from that source
    are included and the output file gets a source-suffixed name.
    """
    if source_filter:
        rows = conn.execute(
            "SELECT s.id AS session_id, s.source, s.cwd, s.last_seen_at, "
            "       ss.takeaway, ss.recommendations_json "
            "FROM session_synthesis ss "
            "JOIN sessions s ON s.id = ss.session_id "
            "WHERE s.source = ? "
            "ORDER BY s.last_seen_at DESC",
            (source_filter,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT s.id AS session_id, s.source, s.cwd, s.last_seen_at, "
            "       ss.takeaway, ss.recommendations_json "
            "FROM session_synthesis ss "
            "JOIN sessions s ON s.id = ss.session_id "
            "ORDER BY s.last_seen_at DESC"
        ).fetchall()

    def _accumulate(by_title: dict, rec: dict, body_field: str, body_key: str, r) -> bool:
        title = (rec.get("title") or "").strip()
        if not title:
            return False
        key = title.lower()
        entry = by_title.setdefault(key, {
            "title": title,
            "count": 0,
            "high_count": 0,
            "sources": set(),
            "sessions": [],
            body_key: [],
            "rationale_example": "",
            "why_it_matters": "",
            "how_to_apply": "",
            "examples_from_sessions": [],
        })
        entry["count"] += 1
        if (rec.get("priority") or "medium").lower() == "high":
            entry["high_count"] += 1
        entry["sources"].add(r["source"])
        entry["sessions"].append({
            "session_id": r["session_id"], "source": r["source"],
            "cwd": r["cwd"] or "", "date": (r["last_seen_at"] or "")[:10],
        })
        body = (rec.get(body_field) or "").strip()
        if body and body not in entry[body_key]:
            entry[body_key].append(body)
        if not entry["rationale_example"] and rec.get("rationale"):
            entry["rationale_example"] = rec["rationale"]
        # Richer fields — keep the longest variant of each (likely most substantive).
        new_why = (rec.get("why_it_matters") or "").strip()
        if new_why and len(new_why) > len(entry["why_it_matters"]):
            entry["why_it_matters"] = new_why
        new_how = (rec.get("how_to_apply") or "").strip()
        if new_how and len(new_how) > len(entry["how_to_apply"]):
            entry["how_to_apply"] = new_how
        ex = (rec.get("example_from_session") or "").strip()
        if ex and ex not in entry["examples_from_sessions"]:
            entry["examples_from_sessions"].append(ex)
        return True

    by_title_agent: dict[str, dict] = {}
    by_title_user: dict[str, dict] = {}
    total_recs = 0
    for r in rows:
        agent_recs, user_recs = _split_recs(r["recommendations_json"])
        for rec in agent_recs:
            if isinstance(rec, dict) and _accumulate(by_title_agent, rec,
                                                    "claude_md_line", "agent_variants", r):
                total_recs += 1
        for rec in user_recs:
            if isinstance(rec, dict) and _accumulate(by_title_user, rec,
                                                    "user_tip", "user_tip_variants", r):
                total_recs += 1

    ranked_agent = sorted(
        by_title_agent.values(),
        key=lambda r: (-r["high_count"], -r["count"], r["title"]),
    )
    ranked_user = sorted(
        by_title_user.values(),
        key=lambda r: (-r["high_count"], -r["count"], r["title"]),
    )
    # Combined for the legacy `ranked` variable used in totals.
    ranked = ranked_agent + ranked_user

    lines: list[str] = []
    lines.append("# All Recommendations (consolidated)")
    lines.append("")
    lines.append(
        f"{total_recs} recommendations across {len(rows)} synthesized sessions — "
        f"**{len(by_title_agent)} unique agent-side** + **{len(by_title_user)} unique user-side**. "
        f"Ranked within each track by high-priority count, then total occurrences."
    )
    lines.append("")
    lines.append(
        "_Run `selfreflect synthesize --limit 200` to expand coverage if many of "
        "your signal-bearing sessions don't appear here yet._"
    )
    lines.append("")

    if not ranked:
        lines.append("**No recommendations yet.** Run `selfreflect synthesize` first.")
        rendered = "\n".join(lines)
        fname = (f"recommendations-{source_filter}.md"
                 if source_filter else "recommendations.md")
        out_path = REPORTS_DIR / fname
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered)
        return RecommendationsIndex(
            output_path=out_path, n_total=0, n_unique=0, n_sessions=0, rendered=rendered,
        )

    def _render_track(heading: str, intro: str, ranked_list: list,
                       body_key: str, body_label: str):
        if not ranked_list:
            return
        lines.append(f"# {heading}")
        lines.append("")
        lines.append(intro)
        lines.append("")
        lines.append("## Index")
        lines.append("")
        lines.append("| # | Title | Occurrences | High-priority | Sources |")
        lines.append("|---|---|---|---|---|")
        for i, entry in enumerate(ranked_list, 1):
            srcs = ", ".join(sorted(entry["sources"]))
            lines.append(
                f"| {i} | {entry['title']} | {entry['count']} | "
                f"{entry['high_count']} | {srcs} |"
            )
        lines.append("")
        lines.append("---")
        lines.append("")
        for i, entry in enumerate(ranked_list, 1):
            lines.append(f"## {i}. {entry['title']}")
            lines.append("")
            srcs = ", ".join(f"`{s}`" for s in sorted(entry["sources"]))
            lines.append(
                f"- **Occurrences**: {entry['count']} session(s) "
                f"({entry['high_count']} high-priority)  · **Sources**: {srcs}"
            )
            lines.append("")
            if entry["why_it_matters"]:
                lines.append(f"**Why it matters** — {entry['why_it_matters']}")
                lines.append("")
            if entry["how_to_apply"]:
                lines.append(f"**How to apply** — {entry['how_to_apply']}")
                lines.append("")
            if entry["examples_from_sessions"]:
                lines.append("**Examples from your sessions:**")
                for ex in entry["examples_from_sessions"][:3]:
                    lines.append(f"- {ex}")
                if len(entry["examples_from_sessions"]) > 3:
                    lines.append(
                        f"- _(+{len(entry['examples_from_sessions']) - 3} more)_"
                    )
                lines.append("")
            variants = entry.get(body_key, [])
            if variants:
                for j, variant in enumerate(variants[:3]):
                    label = body_label if j == 0 else f"Variant #{j + 1}"
                    lines.append(f"**{label}:**")
                    lines.append("")
                    lines.append("```")
                    lines.append(variant)
                    lines.append("```")
                    lines.append("")
                if len(variants) > 3:
                    lines.append(f"_(+{len(variants) - 3} more variants)_")
                    lines.append("")
            lines.append("**Sessions where this appeared:**")
            for sess in entry["sessions"][:6]:
                cwd_short = (sess["cwd"] or "")[-60:] if sess["cwd"] else "(no cwd)"
                lines.append(
                    f"- `{sess['source']}` {sess['date']} "
                    f"`{sess['session_id'][:8]}…` — {cwd_short}"
                )
            if len(entry["sessions"]) > 6:
                lines.append(f"- _(+{len(entry['sessions']) - 6} more)_")
            lines.append("")
            lines.append("---")
            lines.append("")

    _render_track(
        "How the AI should adapt",
        "_Agent-side recommendations — lines to add to CLAUDE.md, MCP/tool config changes, or 'prefer X over Y' rules._",
        ranked_agent, "agent_variants", "CLAUDE.md line",
    )
    _render_track(
        "How to prompt more effectively",
        "_User-side prompt-skills tips — patterns to apply yourself when prompting the AI._",
        ranked_user, "user_tip_variants", "Prompt-skills tip",
    )

    rendered = "\n".join(lines)
    fname = (f"recommendations-{source_filter}.md"
             if source_filter else "recommendations.md")
    out_path = REPORTS_DIR / fname
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered)

    return RecommendationsIndex(
        output_path=out_path,
        n_total=total_recs,
        n_unique=len(by_title_agent) + len(by_title_user),
        n_sessions=len(rows),
        rendered=rendered,
    )


# --------------------------------------------------------------------------- #
# Track-specific renderers (human-shaped: one digest per audience)             #
# --------------------------------------------------------------------------- #

_TRACK_CONFIG = {
    "for-ai": {
        "filename": "recommendations-for-ai.md",
        "title": "Recommendations for the AI",
        "subtitle": "Lines to add to CLAUDE.md, MCP/tool config changes, agent behavior rules.",
        "body_field": "claude_md_line",
        "body_label": "CLAUDE.md line",
        "rec_array_key": "agent_recommendations",
    },
    "personal": {
        "filename": "recommendations-personal.md",
        "title": "Recommendations for you (prompt-skills)",
        "subtitle": "How you can prompt and collaborate with AI more effectively.",
        "body_field": "user_tip",
        "body_label": "Prompt-skills tip",
        "rec_array_key": "user_recommendations",
    },
}


def _slugify(text: str, max_len: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len] if s else "entry"


def _collect_entries_for_track(
    rows: list[sqlite3.Row], track: str, now: datetime,
) -> list[dict]:
    """Build per-title aggregate entries for one track, applying noise filter.

    Each entry carries: title, count, high_count, recency_score, sources,
    sessions[], why_it_matters (longest variant), how_to_apply (longest variant),
    examples_from_sessions[], body_variants[].
    """
    cfg = _TRACK_CONFIG[track]
    body_field = cfg["body_field"]
    rec_array_key = cfg["rec_array_key"]
    by_title: dict[str, dict] = {}

    for r in rows:
        try:
            data = json.loads(r["recommendations_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        recs = data.get(rec_array_key, [])
        for rec in recs:
            if not isinstance(rec, dict):
                continue
            if is_noise_recommendation(rec):
                continue
            title = (rec.get("title") or "").strip()
            if not title:
                continue
            key = title.lower()
            entry = by_title.setdefault(key, {
                "title": title,
                "count": 0,
                "high_count": 0,
                "recency_score": 0.0,
                "sources": set(),
                "sessions": [],
                "body_variants": [],
                "why_it_matters": "",
                "how_to_apply": "",
                "examples_from_sessions": [],
                "rationale_example": "",
            })
            entry["count"] += 1
            if (rec.get("priority") or "medium").lower() == "high":
                entry["high_count"] += 1
            entry["sources"].add(r["source"])
            date = (r["last_seen_at"] or "")[:10]
            entry["recency_score"] += recency_weight(r["last_seen_at"], now)
            entry["sessions"].append({
                "session_id": r["session_id"], "source": r["source"],
                "cwd": r["cwd"] or "", "date": date,
                "last_seen_at": r["last_seen_at"] or "",
            })
            body = (rec.get(body_field) or "").strip()
            if body and body not in entry["body_variants"]:
                entry["body_variants"].append(body)
            for fld, key_long in (("why_it_matters", "why_it_matters"),
                                   ("how_to_apply", "how_to_apply")):
                v = (rec.get(fld) or "").strip()
                if v and len(v) > len(entry[key_long]):
                    entry[key_long] = v
            ex = (rec.get("example_from_session") or "").strip()
            if ex and ex.lower() not in ("n/a", "n/a — preventative"):
                if ex not in entry["examples_from_sessions"]:
                    entry["examples_from_sessions"].append(ex)
            if not entry["rationale_example"] and rec.get("rationale"):
                entry["rationale_example"] = rec["rationale"]

    return list(by_title.values())


def _score_entry(e: dict) -> float:
    """Final ranking score: recency-weighted occurrences × priority multiplier."""
    base = e["recency_score"]
    if e["high_count"] > 0:
        base *= 1.0 + 0.5 * (e["high_count"] / max(1, e["count"]))
    return base


EXECUTIVE_SUMMARY_PROMPT = """\
You are writing a balanced, tight executive summary for a curated set of
{track_human} recommendations. The reader is on the team being analyzed —
critique-only output demoralizes them; flattery-only output is useless.
Reinforce what's working AND focus on what's actually costing the team.

Window: {window_label}
Total unique patterns in this window: {n_total}
Curated top entries shown below: {n_kept}

SOURCE-SESSION EVIDENCE (recency-ordered) — descriptive titles, outcome,
user's last message, top signals, and which numbered recommendations cite each:

{sessions_block}

CURATED RECOMMENDATION ENTRIES (numbered, ranked by recency-weighted occurrences):

{entries_block}

OUTCOME DISTRIBUTION across {n_sessions_in_window} sessions: {outcome_distribution}

REFERRING TO SESSIONS:
- ALWAYS use the descriptive title (in quotes) — NEVER the raw session UUID.
- Example GOOD: *"the .NET dependency audit"*  · *"the recommendation engine build"*
- Example BAD: *"session 4753ba94"* · *"`a1e08fb3...`"*

WRITING RULES — apply rigorously:

1. **Plain English, NO jargon.** The reader is a software engineer using AI tools,
   not a system insider. Translate internal signal names into what actually happened
   in the chat.
   - BAD: "46 edit_without_read signals on what should have been read-only"
   - GOOD: "the agent edited 46 files without first reading them, hitting a retry on
     each one — about half a session of pure ceremony"
   - BAD: "grep_storm in the SS.Atlas dependency catalog"
   - GOOD: "agent fired 12 different search variants in a row before finding the
     right keyword"

2. **Show, don't tell.** If the recommendation is "use a template" or "frame the
   opener like X", INCLUDE the actual copy-paste snippet in `action_template`. Don't
   describe a template abstractly. Examples of when to fill action_template:
   - "Open with a 3-line preamble" → include the literal 3 lines
   - "Use a constraint clause" → show the exact phrasing
   - "Format the ask as Y" → write Y out

3. **Honesty about impact.** If the only impact you can claim is "we got there in a
   few fewer turns" on already-successful sessions — DROP THE THEME. It's
   critique-for-its-sake. A theme earns its slot when:
   - It would have prevented a rework or abandoned session, OR
   - It would have saved measurable user time on a partial (>30% of session length), OR
   - It would have prevented a stakeholder-visible mistake (ticket revert, broken deploy)
   Marginal "this would have been slightly faster" doesn't earn a top-theme slot.

4. **Don't recommend defensive prompting.** Heavy opener templates, lots of
   preamble, constraint enumerations — those are friction TOO. The user doesn't
   want to write a contract to get help. Prefer recommendations that fix the agent
   side, OR recommend small one-line user-side additions that pay back many times
   over (e.g. "say WHY when redirecting" is a 5-word addition, not a template).

5. **TIGHT.** Every sentence earns its place. No adverb piles, no multi-clause sentences.

6. Lead with what's working. Critique second. Action items last.

7. Success is success even if iteration happened. Don't editorialize minor friction
   in successful sessions.

Respond with EXACTLY one JSON object, no markdown fences:

{{
  "headline_insight": "ONE sentence. Binary framing: 'X of N sessions landed; the real cost is in Y.' No editorializing about minor friction in successful sessions.",

  "outcome_summary": "ONE sentence. How many landed vs how many cost real time. Don't restate the distribution table.",

  "what_is_working": [
    {{
      "pattern": "short title — what the team is doing well",
      "saw_it_in": "descriptive title in quotes (e.g. \\"the SS.Atlas dependency audit\\") — SOURCE FROM the success-verdict sessions",
      "what_happened": "ONE sentence on the behavior that paid off (concrete: '192 turns without a redirection', 'plan-then-execute-then-verify trajectory', etc)",
      "reinforce": "ONE sentence on how to make this routine"
    }}
  ],

  "top_themes": [
    {{
      "theme": "short title",
      "saw_it_in": "1-3 descriptive session titles in quotes, comma-separated",
      "what_it_cost": "ONE sentence — plain English, no signal-name jargon. What did the USER experience.",
      "contributing_recs": [1, 3, 7],
      "action": "ONE sentence — what to do",
      "action_template": "OPTIONAL — literal copy-paste snippet/wording IF the action is to use a specific format or template. Otherwise omit or empty string. Use multi-line strings via \\n if needed.",
      "expected_impact": "ONE sentence — concrete BEFORE → AFTER. Honest about magnitude. If you can't claim something concrete here, this theme should not exist."
    }}
  ],

  "this_week_actions": [
    {{
      "step": "ONE sentence — what to do",
      "action_template": "OPTIONAL — literal text to paste IF applicable",
      "expected_impact": "ONE sentence — concrete BEFORE → AFTER"
    }}
  ]
}}

Counts:
- **top_themes**: if ≥80% of sessions landed (success+partial), emit AT MOST 3 themes —
  only the ones that meet the honesty-on-impact bar above. If you can only justify 1
  or 2 themes, that's fine — fewer-but-meaningful beats more-but-marginal.
- **what_is_working**: 2-4 items when there are ≥3 successes in window. Required.
- **this_week_actions**: up to 3, each with explicit expected_impact.

Tone: coaching peer, not consultant. The reader should finish wanting to apply ONE
change — not feel flogged AND not feel they need to write a contract to get help.
"""


def _derive_session_title(first_user_msg: str, cwd: str | None) -> str:
    """Build a short descriptive title from the first user message + project cue.

    Used to give human-readable references in the aggregator prompts and reports
    instead of opaque session UUIDs.
    """
    msg = (first_user_msg or "").strip().replace("\n", " ").replace("`", "")
    # Strip leading slash-command prefix if any.
    msg = re.sub(r"^/\w+\s+", "", msg)
    # Take up to first 80 chars / first sentence end.
    end_candidates = [msg.find(c) for c in ".!?\n" if 8 < msg.find(c) < 90]
    end = min(end_candidates) if end_candidates else min(len(msg), 80)
    title = msg[:end].strip().rstrip(",;:-")
    if len(msg) > end:
        title = title + "…"
    proj = ""
    if cwd:
        p = cwd.rstrip("/").split("/")[-1] or cwd.rstrip("\\").split("\\")[-1]
        if p and p.lower() not in title.lower() and len(p) <= 30:
            proj = p
    if not title and proj:
        return f"(session in `{proj}`)"
    if not title:
        return "(untitled session)"
    return f'"{title}" ({proj})' if proj else f'"{title}"'


def _fetch_session_evidence(
    conn: sqlite3.Connection, session_ids: list[str],
) -> dict[str, dict]:
    """For each session id, fetch the data the aggregator-LLM needs to ground claims:
    descriptive title, session_outcome, last user message, top signals, source.
    Returns {id: evidence_dict}.
    """
    if not session_ids:
        return {}
    placeholders = ",".join("?" * len(session_ids))
    rows = conn.execute(
        f"SELECT s.id, s.source, s.cwd, s.last_seen_at, ss.recommendations_json "
        f"FROM sessions s LEFT JOIN session_synthesis ss ON ss.session_id = s.id "
        f"WHERE s.id IN ({placeholders})",
        session_ids,
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        outcome_v, outcome_ev = "", ""
        try:
            data = json.loads(r["recommendations_json"] or "{}")
            so = data.get("session_outcome") or {}
            outcome_v = so.get("verdict", "") or ""
            outcome_ev = so.get("outcome_evidence", "") or ""
        except (TypeError, json.JSONDecodeError):
            pass
        # First user message — used for the descriptive title.
        first_msg_row = conn.execute(
            "SELECT payload_json FROM events WHERE session_id = ? AND event_type = 'user_msg' "
            "ORDER BY id ASC LIMIT 1", (r["id"],),
        ).fetchone()
        first_msg = ""
        if first_msg_row:
            try:
                first_msg = (json.loads(first_msg_row[0]).get("text", "") or "")[:300]
            except (TypeError, json.JSONDecodeError):
                first_msg = ""
        # Last user message — outcome signal.
        last_msg_row = conn.execute(
            "SELECT payload_json FROM events WHERE session_id = ? AND event_type = 'user_msg' "
            "ORDER BY id DESC LIMIT 1", (r["id"],),
        ).fetchone()
        last_msg = ""
        if last_msg_row:
            try:
                last_msg = (json.loads(last_msg_row[0]).get("text", "") or "")[:300]
            except (TypeError, json.JSONDecodeError):
                last_msg = ""
        # Top 3 signal types
        sig_rows = conn.execute(
            "SELECT type, COUNT(*) AS n FROM signals WHERE session_id = ? "
            "GROUP BY type ORDER BY n DESC LIMIT 3", (r["id"],),
        ).fetchall()
        top_sigs = ", ".join(f"{x['type']}×{x['n']}" for x in sig_rows) or "(none)"
        out[r["id"]] = {
            "source": r["source"],
            "cwd": (r["cwd"] or "")[:80],
            "title": _derive_session_title(first_msg, r["cwd"]),
            "date": (r["last_seen_at"] or "")[:10],
            "outcome": outcome_v,
            "outcome_evidence": outcome_ev,
            "last_user_msg": last_msg,
            "top_signals": top_sigs,
        }
    return out


def _outcome_distribution(conn: sqlite3.Connection, cutoff_iso: str | None,
                          ) -> tuple[Counter, int]:
    """Count session_outcome verdicts across all syntheses in window. Returns (counter, total)."""
    sql = (
        "SELECT s.last_seen_at, ss.recommendations_json "
        "FROM session_synthesis ss JOIN sessions s ON s.id = ss.session_id"
    )
    params: list = []
    if cutoff_iso:
        sql += " WHERE s.last_seen_at >= ?"
        params.append(cutoff_iso)
    counter: Counter = Counter()
    n = 0
    for r in conn.execute(sql, params):
        n += 1
        try:
            d = json.loads(r["recommendations_json"] or "{}")
            v = (d.get("session_outcome") or {}).get("verdict", "") or "unclear"
            counter[v] += 1
        except (TypeError, json.JSONDecodeError):
            counter["unclear"] += 1
    return counter, n


def _build_executive_summary(
    conn: sqlite3.Connection,
    entries: list[dict],
    track: str,
    window_label: str,
    n_total: int,
    n_sessions_in_window: int,
    outcome_dist: Counter,
    client: LLMClient | None,
    model: str,
    token_budget: int = 50_000,
) -> dict | None:
    """Run an LLM pass over curated entries + per-session evidence to produce a grounded
    executive summary with outcome stats and counterfactual pairs.
    """
    if not client or not entries:
        return None
    track_human = "agent-side" if track == "for-ai" else "user-side prompt-skills"

    # Build compact entries block.
    blocks = []
    for i, e in enumerate(entries, 1):
        srcs = ", ".join(sorted(e["sources"]))
        body = e["body_variants"][0] if e["body_variants"] else ""
        blocks.append(
            f"({i}) **{e['title']}** — {e['count']} session(s) ({e['high_count']} high-priority) · {srcs}\n"
            f"    why: {(e['why_it_matters'] or e['rationale_example'])[:400]}\n"
            f"    apply: {(e['how_to_apply'] or '')[:300]}\n"
            f"    body: {body[:200]}"
        )

    # Gather unique source sessions across all kept entries (top 2 per entry).
    seen: set[str] = set()
    ordered_ids: list[str] = []
    rec_for_session: dict[str, list[int]] = {}
    for i, e in enumerate(entries, 1):
        for sess in e["sessions"][:2]:
            sid = sess["session_id"]
            if sid in seen:
                rec_for_session.setdefault(sid, []).append(i)
                continue
            seen.add(sid)
            ordered_ids.append(sid)
            rec_for_session[sid] = [i]
    evidence = _fetch_session_evidence(conn, ordered_ids[:20])  # cap to 20 sessions

    session_blocks = []
    for sid in ordered_ids[:20]:
        ev = evidence.get(sid)
        if not ev:
            continue
        recs = ", ".join(f"#{i}" for i in rec_for_session.get(sid, []))
        session_blocks.append(
            f"TITLE: {ev['title']}\n"
            f"  outcome=`{ev['outcome'] or 'unset'}` · {ev['source']} · {ev['date']}\n"
            f"  cites: {recs}\n"
            f"  top_signals: {ev['top_signals']}\n"
            f"  user's last message: {ev['last_user_msg']}\n"
            f"  outcome_evidence: {ev['outcome_evidence'][:300]}"
        )

    outcome_dist_str = (
        " · ".join(f"{k}={v}" for k, v in outcome_dist.most_common()) or "(unclassified)"
    )

    prompt = EXECUTIVE_SUMMARY_PROMPT.format(
        track_human=track_human,
        window_label=window_label,
        n_total=n_total,
        n_kept=len(entries),
        n_sessions_in_window=n_sessions_in_window,
        sessions_block="\n\n".join(session_blocks) or "(no source-session evidence found)",
        entries_block="\n\n".join(blocks),
        outcome_distribution=outcome_dist_str,
    )
    est_tokens = len(prompt) // CHARS_PER_TOKEN
    if est_tokens > token_budget:
        raise RuntimeError(
            f"Executive-summary prompt ~{est_tokens} tokens exceeds budget {token_budget}"
        )
    raw = client.complete(prompt, model)
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if not m:
        raise ValueError(f"no JSON in executive-summary response: {raw[:300]}")
    obj = json.loads(m.group(0))
    # Accept the new schema or fall back to legacy fields for back-compat.
    return {
        "headline_insight": str(obj.get("headline_insight", "")),
        "outcome_summary": str(obj.get("outcome_summary", "")),
        "what_is_working": list(obj.get("what_is_working", [])),
        "top_themes": list(obj.get("top_themes", [])),
        "this_week_actions": list(
            obj.get("this_week_actions", []) or obj.get("what_to_do_now", [])
        ),
    }


def _render_executive_summary(
    summary: dict, entries: list[dict], anchors: list[str],
    outcome_dist: Counter | None = None,
) -> list[str]:
    """Render the executive summary section. Tight, balanced (positive first).
    Uses anchors[] for jumps into detail."""
    lines: list[str] = []
    if summary.get("headline_insight"):
        lines.append("## Executive Summary")
        lines.append("")
        lines.append(f"> **{summary['headline_insight']}**")
        lines.append("")
    if summary.get("outcome_summary"):
        lines.append(f"_{summary['outcome_summary']}_")
        lines.append("")
    if outcome_dist:
        dist_parts = " · ".join(f"**{k}** {v}" for k, v in outcome_dist.most_common())
        lines.append(f"Outcomes: {dist_parts}")
        lines.append("")

    # POSITIVE first — bright spots.
    working = summary.get("what_is_working") or []
    if working:
        lines.append("### What's working — keep doing this")
        lines.append("")
        for item in working:
            if not isinstance(item, dict):
                continue
            pat = item.get("pattern", "")
            saw = item.get("saw_it_in") or ""
            what = item.get("what_happened") or item.get("evidence") or ""
            re_f = item.get("reinforce", "")
            saw_str = f" — in {saw}" if saw else ""
            lines.append(f"- **{pat}**{saw_str}")
            if what:
                lines.append(f"  - {what}")
            if re_f:
                lines.append(f"  - _Reinforce:_ {re_f}")
        lines.append("")

    # Themes — each paired with concrete expected_impact + optional template.
    themes = summary.get("top_themes") or []
    if themes:
        lines.append("### Where it cost — focus here")
        lines.append("")
        for theme in themes:
            if not isinstance(theme, dict):
                continue
            title = theme.get("theme", "")
            saw = theme.get("saw_it_in") or ""
            cost = (theme.get("what_it_cost") or theme.get("cost")
                    or theme.get("summary") or "")
            action = theme.get("action") or theme.get("one_actionable_step", "")
            template = (theme.get("action_template") or "").strip()
            impact = theme.get("expected_impact") or ""
            recs_idx = theme.get("contributing_recs") or []
            links = []
            for ri in recs_idx:
                try:
                    i = int(ri)
                    if 1 <= i <= len(entries):
                        anchor = anchors[i - 1]
                        links.append(f"[#{i}](#{anchor})")
                except (TypeError, ValueError):
                    continue
            link_str = (" · " + " ".join(links)) if links else ""
            saw_str = f" — seen in {saw}" if saw else ""
            lines.append(f"- **{title}**{saw_str}{link_str}")
            if cost:
                lines.append(f"  - _Cost:_ {cost}")
            if action:
                lines.append(f"  - _Do:_ {action}")
            if template:
                lines.append("")
                lines.append("    ```")
                for tline in template.split("\n"):
                    lines.append(f"    {tline}")
                lines.append("    ```")
            if impact:
                lines.append(f"  - _Impact:_ {impact}")
        lines.append("")

    actions = summary.get("this_week_actions") or summary.get("what_to_do_now") or []
    if actions:
        lines.append("### This week — pick one")
        lines.append("")
        for i, item in enumerate(actions, 1):
            if isinstance(item, dict):
                step = item.get("step", "")
                template = (item.get("action_template") or "").strip()
                impact = item.get("expected_impact", "")
                lines.append(f"{i}. **{step}**")
                if template:
                    lines.append("")
                    lines.append("   ```")
                    for tline in template.split("\n"):
                        lines.append(f"   {tline}")
                    lines.append("   ```")
                if impact:
                    lines.append(f"   _Impact:_ {impact}")
            elif isinstance(item, str):
                lines.append(f"{i}. {item}")
        lines.append("")
    lines.append("---")
    lines.append("")
    return lines


def render_track_recommendations(
    conn: sqlite3.Connection,
    track: str,
    *,
    window: str = DEFAULT_WINDOW,
    custom_days: int | None = None,
    detailed_limit: int = DEFAULT_DETAILED_LIMIT,
    client: LLMClient | None = None,
    model: str = "claude-opus-4-7",
    now: datetime | None = None,
) -> TrackReport:
    """Render one curated track document.

    Track is 'for-ai' (agent-side) or 'personal' (user-side prompt-skills).
    Filters by `window` or `custom_days`, drops noise, recency-weighted scoring,
    keeps top `detailed_limit` entries, prepends an LLM-driven executive summary
    if `client` is supplied.
    """
    if track not in _TRACK_CONFIG:
        raise ValueError(f"unknown track: {track!r}")
    cfg = _TRACK_CONFIG[track]
    now = now or datetime.now(timezone.utc)
    cutoff = window_start(window, custom_days, now)
    window_label = (f"last {custom_days} days" if custom_days is not None
                    else f"last {window}" if window != "all" else "all time")

    sql = (
        "SELECT s.id AS session_id, s.source, s.cwd, s.last_seen_at, "
        "       ss.takeaway, ss.recommendations_json "
        "FROM session_synthesis ss "
        "JOIN sessions s ON s.id = ss.session_id"
    )
    params: list = []
    if cutoff is not None:
        sql += " WHERE s.last_seen_at >= ?"
        params.append(cutoff.isoformat())
    sql += " ORDER BY s.last_seen_at DESC"
    rows = conn.execute(sql, params).fetchall()

    all_entries = _collect_entries_for_track(rows, track, now)
    all_entries.sort(key=_score_entry, reverse=True)
    kept = all_entries[:detailed_limit]
    anchors = [f"{i+1}-{_slugify(e['title'])}" for i, e in enumerate(kept)]

    # Outcome distribution across the window (orthogonal to track).
    outcome_dist, _ = _outcome_distribution(
        conn, cutoff.isoformat() if cutoff else None,
    )

    summary: dict | None = None
    try:
        summary = _build_executive_summary(
            conn, kept, track, window_label, len(all_entries),
            n_sessions_in_window=len(rows),
            outcome_dist=outcome_dist,
            client=client, model=model,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort
        print(f"  executive summary skipped ({track}): {exc}")
        summary = None

    lines: list[str] = []
    lines.append(f"# {cfg['title']}")
    lines.append("")
    lines.append(f"_{cfg['subtitle']}_")
    lines.append("")
    lines.append(
        f"Window: **{window_label}** · "
        f"Sessions in window: **{len(rows)}** · "
        f"Curated entries: **{len(kept)} / {len(all_entries)} unique** "
        f"(noise + low-score patterns omitted)."
    )
    lines.append("")
    lines.append(
        f"_Regenerate with `selfreflect recommendations --window day|week|month|all` "
        f"or `--days N`. Source-filtered variants: `--source <tag>`._"
    )
    lines.append("")

    if summary:
        lines.extend(_render_executive_summary(summary, kept, anchors, outcome_dist))

    if not kept:
        lines.append("**No curated recommendations in this window.** "
                     "Widen the window with `--window all`, run synthesis on more sessions, "
                     "or verify there are signal-bearing sessions in the chosen period.")
    else:
        lines.append("## Detailed entries")
        lines.append("")
        lines.append(
            "_Ranked by recency-weighted occurrence × priority. "
            "Most recent traces weighted heaviest (half-life: 14 days)._"
        )
        lines.append("")
        # Index table linking to detailed entries.
        lines.append("| # | Title | Sessions | High | Sources |")
        lines.append("|---|---|---|---|---|")
        for i, e in enumerate(kept, 1):
            srcs = ", ".join(sorted(e["sources"]))
            anchor = anchors[i - 1]
            lines.append(
                f"| {i} | [{e['title']}](#{anchor}) | "
                f"{e['count']} | {e['high_count']} | {srcs} |"
            )
        lines.append("")
        # Detailed sections.
        for i, e in enumerate(kept, 1):
            anchor = anchors[i - 1]
            lines.append(f'<a id="{anchor}"></a>')
            lines.append(f"### {i}. {e['title']}")
            lines.append("")
            srcs = ", ".join(f"`{s}`" for s in sorted(e["sources"]))
            lines.append(
                f"- **Occurrences**: {e['count']} session(s) "
                f"({e['high_count']} high-priority)  · **Sources**: {srcs}"
            )
            lines.append(
                f"- **Recency score**: {e['recency_score']:.2f} "
                f"(higher = more concentrated in recent sessions)"
            )
            lines.append("")
            if e["why_it_matters"]:
                lines.append(f"**Why it matters** — {e['why_it_matters']}")
                lines.append("")
            if e["how_to_apply"]:
                lines.append(f"**How to apply** — {e['how_to_apply']}")
                lines.append("")
            if e["examples_from_sessions"]:
                lines.append("**Examples from your sessions:**")
                for ex in e["examples_from_sessions"][:2]:
                    lines.append(f"- {ex}")
                lines.append("")
            if e["body_variants"]:
                lines.append(f"**{cfg['body_label']}:**")
                lines.append("")
                lines.append("```")
                lines.append(e["body_variants"][0])
                lines.append("```")
                lines.append("")
            # Link to full origination doc(s)
            lines.append("**Source sessions** (sorted by recency):")
            sess_sorted = sorted(
                e["sessions"], key=lambda s: s["last_seen_at"] or "", reverse=True,
            )
            for sess in sess_sorted[:4]:
                cwd_short = (sess["cwd"] or "")[-60:] if sess["cwd"] else "(no cwd)"
                rel = f"sessions/{sess['date']}/{sess['session_id']}.md"
                lines.append(
                    f"- `{sess['source']}` {sess['date']} · "
                    f"[{sess['session_id'][:8]}…]({rel}) — {cwd_short}"
                )
            if len(sess_sorted) > 4:
                lines.append(f"- _(+{len(sess_sorted) - 4} more)_")
            lines.append("")
            lines.append("---")
            lines.append("")

    rendered = "\n".join(lines)
    out_path = REPORTS_DIR / cfg["filename"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered)
    return TrackReport(
        track=track, output_path=out_path,
        n_unique_kept=len(kept),
        n_total_unique=len(all_entries),
        n_sessions_in_window=len(rows),
        has_executive_summary=summary is not None,
        rendered=rendered,
    )

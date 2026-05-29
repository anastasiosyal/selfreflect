"""Proposer — turn recurring friction patterns into drafted skills / commands /
CLAUDE.md edits for the user to review and approve.

Threshold (conservative): a pattern qualifies when it appears in ≥3 sessions in
the last 14 days AND at least one source session is `rework`/`abandoned` or has
a high-priority recommendation.

For each qualifying pattern the proposer calls the LLM with the pattern's
evidence and asks it to choose ONE output shape:

  - `skill`           → ~/.claude/skills/<slug>/SKILL.md
  - `slash_command`   → ~/.claude/commands/<slug>.md (or ~/.cursor/commands/...)
  - `claude_md_edit`  → append to ~/.claude/CLAUDE.md (or ~/.cursor/rules.md)

Drafts land in ~/.selfreflect/pending-proposals/<slug>/ with:

  - `proposal.json` — metadata (kind, title, rationale, target, source sessions)
  - `payload.md`    — the literal file content that will be installed on approval

The user reviews with `selfreflect review`.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import CONFIG_DIR
from .enrich import CHARS_PER_TOKEN, LLMClient

PENDING_DIR = CONFIG_DIR / "pending-proposals"

DEFAULT_WINDOW_DAYS = 14
DEFAULT_MIN_SESSIONS = 3

# Outcomes that count as "real cost" — at least one is required to qualify.
COSTLY_OUTCOMES = frozenset({"rework", "abandoned"})

PROPOSAL_PROMPT = """\
You are drafting a proposal to address a recurring friction pattern in coding-agent sessions.
The user will REVIEW this proposal before it lands. They're not a system insider; they're a
working engineer. Write user-facing text in plain English. Tech jargon goes in the payload,
not in the review screen.

PATTERN: {title}
Appeared in {n_sessions} session(s) in the last {window_days} days.
Source platforms: {platforms}
Source-session outcomes: {outcome_dist}

Why it matters (general principle):
{why_it_matters}

How to apply:
{how_to_apply}

Concrete evidence from source sessions:
{examples_block}

Body variants the synthesizer has emitted for this pattern (one of these is the basis):
{body_variants}

Choose ONE output shape — pick the simplest that will ACTUALLY work:

  - `skill` — SKILL.md in ~/.claude/skills/<slug>/. Use when the pattern should
    TRIGGER automatically based on context (a user phrase, an action the agent
    is about to take). Claude Code only.

  - `slash_command` — markdown command in commands/. User invokes it EXPLICITLY
    (e.g. `/opener`). Use when the pattern is something the USER wants to apply
    themselves on demand (a template, a pre-flight check).

  - `claude_md_edit` — paragraph appended to CLAUDE.md / rules.md. Use when the
    pattern is a global rule the AI should always honor. Lightweight, no trigger.

WRITING RULES — apply rigorously to the USER-FACING fields
(`rationale_for_user`, `cost_before`, `outcome_after`):

1. **NO internal jargon.** Translate detector names and tool internals into
   what the user actually experienced.
   - BAD: "the edit_without_read detector fired 46 times"
   - BAD: "violates the Edit tool's uniqueness check"
   - GOOD: "the agent tried to edit 46 files without first reading them — each
     one hit an error and forced a retry"

2. **Quantify cost concretely**: turns wasted, files redone, tickets reverted,
   hours of churn. Don't be abstract.

3. **Be honest about magnitude.** If it's a small QoL nudge, say so. If it's a
   real cost-prevention rule, say that and back it with the count.

4. **Plain technical language IS fine in the payload `body`** — that text gets
   read by the AI agent, not the user. CLAUDE.md additions can use tool names
   and specifics. The review screen's user-facing text cannot.

Respond with EXACTLY one JSON object, no markdown fences:

{{
  "kind": "skill" | "slash_command" | "claude_md_edit",
  "slug": "kebab-case-name (max 40 chars; lowercase letters/digits/dashes only)",
  "title": "human-readable title for the proposal",
  "rationale_for_user": "2-3 sentences in PLAIN ENGLISH. Why this proposal exists. What pattern was seen across sessions. No detector names, no internal mechanics.",
  "cost_before": "ONE sentence. What this pattern HAS COST in the source sessions — concrete (turns, rework, files redone, hours, tickets). Plain English.",
  "outcome_after": "ONE sentence. What changes once this rule is in place. Concrete BEFORE → AFTER. Plain English.",
  "body": "the LITERAL file content that will be installed. Technical language IS OK here — this gets read by the AI agent, not the user.",
  "suggested_target_platform": "claude-code" | "cursor" | "both"
}}
"""


@dataclass
class PatternEvidence:
    title: str
    track: str               # "agent" or "user"
    n_sessions: int
    sessions: list[dict] = field(default_factory=list)  # [{id, source, outcome, ...}]
    platforms: set[str] = field(default_factory=set)
    why_it_matters: str = ""
    how_to_apply: str = ""
    body_variants: list[str] = field(default_factory=list)
    examples_from_sessions: list[str] = field(default_factory=list)
    member_titles: list[str] = field(default_factory=list)  # all member titles if clustered


CLUSTER_PROMPT = """\
You are clustering recommendation titles from coding-agent session analyses into
semantic themes. Multiple titles often describe the same underlying lesson with
slightly different wording (e.g. "Read before Edit", "Read before every Edit/Write",
"Always Read before modifying a file" — same lesson).

Titles, one per line, prefixed with the track (agent: or user:) and the count of
sessions they appeared in:

{title_lines}

Group these into semantic themes within each track. Rules:
- Only cluster titles whose underlying lesson is the same. Don't over-merge.
- A title alone in its theme is fine if no semantic partner exists.
- Don't cluster across tracks (agent ↔ user) — they apply to different actors.
- Keep canonical theme names short and active ("Read before Edit", not "Always ensure that one reads files prior to editing").

Respond with EXACTLY one JSON object, no markdown fences:

{{
  "clusters": [
    {{
      "track": "agent" | "user",
      "canonical": "short theme title",
      "members": ["verbatim member title 1", "verbatim member title 2"]
    }}
  ]
}}
"""


def _is_costly(outcome: str) -> bool:
    return outcome.lower() in COSTLY_OUTCOMES


def _collect_per_title(
    conn: sqlite3.Connection, cutoff_iso: str,
) -> dict[tuple[str, str], PatternEvidence]:
    """First pass — aggregate by (track, exact title.lower()). No semantic clustering yet."""
    rows = conn.execute(
        "SELECT s.id, s.source, s.cwd, s.last_seen_at, ss.recommendations_json "
        "FROM session_synthesis ss JOIN sessions s ON s.id = ss.session_id "
        "WHERE s.last_seen_at >= ?",
        (cutoff_iso,),
    ).fetchall()
    by_key: dict[tuple[str, str], PatternEvidence] = {}
    for r in rows:
        try:
            data = json.loads(r["recommendations_json"] or "{}")
        except json.JSONDecodeError:
            continue
        outcome = (data.get("session_outcome") or {}).get("verdict") or "unclear"
        for track, rec_array_key, body_field in (
            ("agent", "agent_recommendations", "claude_md_line"),
            ("user", "user_recommendations", "user_tip"),
        ):
            for rec in (data.get(rec_array_key) or []):
                if not isinstance(rec, dict):
                    continue
                title = (rec.get("title") or "").strip()
                if not title:
                    continue
                key = (track, title.lower())
                ev = by_key.setdefault(key, PatternEvidence(title=title, track=track,
                                                              n_sessions=0))
                ev.n_sessions += 1
                ev.platforms.add(r["source"])
                ev.sessions.append({
                    "id": r["id"], "source": r["source"], "cwd": r["cwd"] or "",
                    "date": (r["last_seen_at"] or "")[:10], "outcome": outcome,
                    "priority": (rec.get("priority") or "medium").lower(),
                    "impact_in_these_sessions": rec.get("impact_in_these_sessions", ""),
                })
                new_why = (rec.get("why_it_matters") or "").strip()
                if len(new_why) > len(ev.why_it_matters):
                    ev.why_it_matters = new_why
                new_how = (rec.get("how_to_apply") or "").strip()
                if len(new_how) > len(ev.how_to_apply):
                    ev.how_to_apply = new_how
                body = (rec.get(body_field) or "").strip()
                if body and body not in ev.body_variants:
                    ev.body_variants.append(body)
                ex = (rec.get("example_from_session") or "").strip()
                if ex and ex not in ev.examples_from_sessions and "N/A" not in ex:
                    ev.examples_from_sessions.append(ex)
    return by_key


def _cluster_titles(
    by_key: dict[tuple[str, str], PatternEvidence],
    client: LLMClient | None, model: str,
    token_budget: int = 50_000,
) -> list[PatternEvidence]:
    """Semantic clustering pass — collapse near-duplicate titles into one PatternEvidence.

    If no client is provided (or fewer than 6 titles), returns the raw per-title
    patterns unmodified.
    """
    titles = list(by_key.values())
    if not client or len(titles) < 6:
        return titles

    # Build the title-lines block grouped by track.
    title_lines: list[str] = []
    for ev in titles:
        title_lines.append(f"  {ev.track}: ({ev.n_sessions}) {ev.title}")
    prompt = CLUSTER_PROMPT.format(title_lines="\n".join(title_lines))
    est = len(prompt) // CHARS_PER_TOKEN
    if est > token_budget:
        return titles  # Too big to cluster; fall back

    try:
        raw = client.complete(prompt, model)
        s = raw.strip()
        if s.startswith("```"):
            s = re.sub(r"^```(?:json)?\s*", "", s)
            s = re.sub(r"\s*```\s*$", "", s)
        m = JSON_BLOCK_RE.search(s)
        if not m:
            return titles
        obj = json.loads(m.group(0))
        clusters = obj.get("clusters") or []
    except Exception as exc:  # noqa: BLE001
        print(f"  proposer: clustering failed, falling back to per-title — {exc}")
        return titles

    # Build a lookup from member title (lower) → (track, title) → PatternEvidence.
    lookup: dict[tuple[str, str], PatternEvidence] = by_key
    out: list[PatternEvidence] = []
    consumed: set[tuple[str, str]] = set()
    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        track = cluster.get("track", "")
        canonical = (cluster.get("canonical") or "").strip()
        members = cluster.get("members") or []
        if not (track and canonical and members):
            continue
        # Build a merged PatternEvidence from the cluster.
        merged = PatternEvidence(title=canonical, track=track, n_sessions=0)
        for member_title in members:
            mkey = (track, str(member_title).strip().lower())
            ev = lookup.get(mkey)
            if not ev:
                continue
            consumed.add(mkey)
            merged.n_sessions += ev.n_sessions
            merged.sessions.extend(ev.sessions)
            merged.platforms.update(ev.platforms)
            if len(ev.why_it_matters) > len(merged.why_it_matters):
                merged.why_it_matters = ev.why_it_matters
            if len(ev.how_to_apply) > len(merged.how_to_apply):
                merged.how_to_apply = ev.how_to_apply
            for v in ev.body_variants:
                if v not in merged.body_variants:
                    merged.body_variants.append(v)
            for ex in ev.examples_from_sessions:
                if ex not in merged.examples_from_sessions:
                    merged.examples_from_sessions.append(ex)
            merged.member_titles.append(ev.title)
        if merged.n_sessions > 0:
            out.append(merged)
    # Any unclustered titles stay as their own pattern.
    for key, ev in lookup.items():
        if key not in consumed:
            ev.member_titles = [ev.title]
            out.append(ev)
    return out


def find_qualifying_patterns(
    conn: sqlite3.Connection,
    *, window_days: int = DEFAULT_WINDOW_DAYS,
    min_sessions: int = DEFAULT_MIN_SESSIONS,
    client: LLMClient | None = None, model: str = "claude-opus-4-7",
) -> list[PatternEvidence]:
    """Walk session_synthesis rows in the window, cluster titles semantically,
    and return patterns crossing the threshold."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
    by_key = _collect_per_title(conn, cutoff)
    clustered = _cluster_titles(by_key, client, model)

    qualifying: list[PatternEvidence] = []
    for ev in clustered:
        # Recount n_sessions to be unique by session id (a session could contribute
        # multiple member titles to the same cluster).
        unique_ids = {s["id"] for s in ev.sessions}
        ev.n_sessions = len(unique_ids)
        if ev.n_sessions < min_sessions:
            continue
        any_costly = any(_is_costly(s["outcome"]) for s in ev.sessions)
        any_high = any(s["priority"] == "high" for s in ev.sessions)
        if not (any_costly or any_high):
            continue
        qualifying.append(ev)
    qualifying.sort(
        key=lambda e: (
            e.n_sessions,
            sum(1 for s in e.sessions if _is_costly(s["outcome"])),
            sum(1 for s in e.sessions if s["priority"] == "high"),
        ),
        reverse=True,
    )
    return qualifying


def _slugify(title: str, max_len: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return s[:max_len] or "untitled"


JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def draft_proposal(
    client: LLMClient, model: str, ev: PatternEvidence,
    *, window_days: int = DEFAULT_WINDOW_DAYS, token_budget: int = 50_000,
) -> dict:
    """Call the LLM to draft a proposal. Returns parsed JSON or raises ValueError."""
    examples_block = "\n".join(f"- {x}" for x in ev.examples_from_sessions[:5]) or "(none)"
    body_variants = "\n".join(f"  • {v}" for v in ev.body_variants[:3]) or "  (no body variants)"
    outcome_dist = Counter(s["outcome"] for s in ev.sessions)
    outcome_str = ", ".join(f"{k}×{v}" for k, v in outcome_dist.most_common()) or "(unset)"
    platforms_str = ", ".join(sorted(ev.platforms))

    prompt = PROPOSAL_PROMPT.format(
        title=ev.title,
        n_sessions=ev.n_sessions,
        window_days=window_days,
        platforms=platforms_str,
        outcome_dist=outcome_str,
        why_it_matters=ev.why_it_matters or "(no why_it_matters surfaced)",
        how_to_apply=ev.how_to_apply or "(no how_to_apply surfaced)",
        examples_block=examples_block,
        body_variants=body_variants,
    )
    est = len(prompt) // CHARS_PER_TOKEN
    if est > token_budget:
        raise RuntimeError(f"proposal prompt ~{est} tokens > budget {token_budget}")

    raw = client.complete(prompt, model)
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    m = JSON_BLOCK_RE.search(s)
    if not m:
        raise ValueError(f"no JSON in proposal response: {raw[:200]}")
    obj = json.loads(m.group(0))
    return {
        "kind": str(obj.get("kind", "")),
        "slug": _slugify(str(obj.get("slug") or ev.title)),
        "title": str(obj.get("title") or ev.title),
        "rationale_for_user": str(obj.get("rationale_for_user", "")),
        "cost_before": str(obj.get("cost_before", "")),
        "outcome_after": str(obj.get("outcome_after", "")),
        "body": str(obj.get("body", "")),
        "suggested_target_platform": str(obj.get("suggested_target_platform", "both")),
    }


def _payload_filename(kind: str, slug: str) -> str:
    if kind == "skill":
        return "SKILL.md"
    if kind == "slash_command":
        return f"{slug}.md"
    return "claude-md-snippet.md"


def write_proposal(
    proposal: dict, ev: PatternEvidence, *, pending_dir: Path = PENDING_DIR,
) -> Path:
    """Persist a proposal under pending-proposals/<slug>/. Returns its directory."""
    slug = proposal["slug"]
    d = pending_dir / slug
    d.mkdir(parents=True, exist_ok=True)

    meta = {
        "slug": slug,
        "kind": proposal["kind"],
        "title": proposal["title"],
        "rationale_for_user": proposal["rationale_for_user"],
        "cost_before": proposal.get("cost_before", ""),
        "outcome_after": proposal.get("outcome_after", ""),
        "suggested_target_platform": proposal["suggested_target_platform"],
        "source_pattern_title": ev.title,
        "source_track": ev.track,
        "n_sessions": ev.n_sessions,
        "platforms": sorted(ev.platforms),
        "outcomes": dict(Counter(s["outcome"] for s in ev.sessions)),
        "sessions": [
            {"id": s["id"], "source": s["source"], "date": s["date"],
             "outcome": s["outcome"], "priority": s["priority"]}
            for s in ev.sessions[:10]
        ],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "notify_count": 0,                # bumped each time notify surfaces this
        "last_notified_at": None,
        "payload_filename": _payload_filename(proposal["kind"], slug),
    }
    (d / "proposal.json").write_text(json.dumps(meta, indent=2) + "\n")
    (d / meta["payload_filename"]).write_text(proposal["body"])
    return d


def propose_all(
    conn: sqlite3.Connection,
    *, client: LLMClient, model: str,
    window_days: int = DEFAULT_WINDOW_DAYS,
    min_sessions: int = DEFAULT_MIN_SESSIONS,
    limit: int | None = None,
) -> dict:
    """Find qualifying patterns and draft one proposal per pattern. Skip patterns
    that already have a pending or installed proposal (by slug)."""
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    existing_slugs = {p.name for p in PENDING_DIR.iterdir() if p.is_dir()}

    patterns = find_qualifying_patterns(
        conn, window_days=window_days, min_sessions=min_sessions,
        client=client, model=model,
    )
    if limit is not None:
        patterns = patterns[:limit]

    stats = {"qualifying": len(patterns), "drafted": 0, "skipped_existing": 0,
             "errors": 0, "drafts": []}
    for ev in patterns:
        candidate_slug = _slugify(ev.title)
        if candidate_slug in existing_slugs:
            stats["skipped_existing"] += 1
            continue
        try:
            proposal = draft_proposal(client, model, ev, window_days=window_days)
        except Exception as exc:  # noqa: BLE001
            stats["errors"] += 1
            print(f"  proposer error on '{ev.title}': {exc}")
            continue
        # If the LLM picked a different slug, honor it (but check duplicates).
        if proposal["slug"] in existing_slugs:
            stats["skipped_existing"] += 1
            continue
        write_proposal(proposal, ev)
        existing_slugs.add(proposal["slug"])
        stats["drafted"] += 1
        stats["drafts"].append({
            "slug": proposal["slug"], "kind": proposal["kind"],
            "title": proposal["title"],
        })
    return stats

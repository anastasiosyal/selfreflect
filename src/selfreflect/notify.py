"""Session-start notification — emits a JSON envelope that Claude Code / Cursor
inject into the new session's context.

Without this, friction reports and pending proposals sit on disk unread. The
SessionStart hook calls `selfreflect notify --format <platform>` and prints the
envelope; the agent reads it as part of its initial context and naturally surfaces
the relevant bit to the user.

Stays silent (empty output) when there's nothing actionable to flag.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import REPORTS_DIR
from .proposer import PENDING_DIR


# How fresh a finding needs to be to surface.
FRESH_DAYS = 7

# Pending-decay: stop nagging about proposals that have either been ignored for
# too long OR have already been surfaced too many times. They stay in the
# pending-proposals/ dir and are still visible via `selfreflect review` — we
# just don't keep pushing them into the SessionStart heads-up forever.
STALE_AFTER_DAYS = 14
STALE_AFTER_NOTIFY_COUNT = 5


def _proposal_meta(slug_dir: Path) -> dict | None:
    meta_p = slug_dir / "proposal.json"
    if not meta_p.is_file():
        return None
    try:
        return json.loads(meta_p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _is_stale(meta: dict, now: datetime) -> bool:
    if (meta.get("notify_count") or 0) >= STALE_AFTER_NOTIFY_COUNT:
        return True
    created = meta.get("created_at") or ""
    if created:
        try:
            c = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if c.tzinfo is None:
                c = c.replace(tzinfo=timezone.utc)
            if (now - c).total_seconds() / 86400 > STALE_AFTER_DAYS:
                return True
        except (ValueError, TypeError):
            pass
    return False


def _count_pending_proposals(*, fresh_only: bool = True
                              ) -> tuple[int, list[str], int]:
    """Return (fresh_count, fresh_slugs, stale_count).

    Fresh proposals are surfaced in the heads-up. Stale ones drop out of the
    notify message but stay in the pending dir for explicit review."""
    if not PENDING_DIR.is_dir():
        return 0, [], 0
    now = datetime.now(timezone.utc)
    fresh: list[str] = []
    stale = 0
    for d in sorted(PENDING_DIR.iterdir()):
        if not d.is_dir():
            continue
        meta = _proposal_meta(d)
        if meta is None:
            continue
        if fresh_only and _is_stale(meta, now):
            stale += 1
            continue
        fresh.append(d.name)
    return len(fresh), fresh, stale


def _bump_notify_counts(slugs: list[str]) -> None:
    """Increment the notify_count on each surfaced proposal so we can decay
    after STALE_AFTER_NOTIFY_COUNT appearances."""
    now_iso = datetime.now(timezone.utc).isoformat()
    for slug in slugs:
        d = PENDING_DIR / slug
        meta_p = d / "proposal.json"
        meta = _proposal_meta(d)
        if meta is None:
            continue
        meta["notify_count"] = (meta.get("notify_count") or 0) + 1
        meta["last_notified_at"] = now_iso
        try:
            meta_p.write_text(json.dumps(meta, indent=2) + "\n")
        except OSError:
            pass


def _recent_costly_outcomes(conn: sqlite3.Connection, days: int) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    n = 0
    for r in conn.execute(
        "SELECT ss.recommendations_json FROM session_synthesis ss "
        "JOIN sessions s ON s.id = ss.session_id WHERE s.last_seen_at >= ?",
        (cutoff,),
    ):
        try:
            v = (json.loads(r[0] or "{}").get("session_outcome") or {}).get("verdict", "")
        except (json.JSONDecodeError, TypeError):
            v = ""
        if v in ("rework", "abandoned"):
            n += 1
    return n


def _top_action_this_week() -> str | None:
    """Pluck the first 'this week — pick one' action from recommendations-personal.md
    so we can surface a concrete next-step the user could apply this session."""
    candidates = [
        REPORTS_DIR / "recommendations-personal.md",
        REPORTS_DIR / "recommendations-for-ai.md",
    ]
    for p in candidates:
        if not p.is_file():
            continue
        in_section = False
        for line in p.read_text().splitlines():
            if line.strip().startswith("### This week"):
                in_section = True
                continue
            if in_section and line.strip().startswith("1. **"):
                # Strip the `1. **...**` markdown to just the headline.
                return line.strip().lstrip("1. ").strip("*").strip()
            if in_section and line.strip().startswith("##"):
                break
    return None


def build_notification(conn: sqlite3.Connection) -> dict | None:
    """Decide what (if anything) to surface at session start. Returns a dict
    with `notes` (list of short strings) and `commands` (suggested follow-ups),
    or None if there's nothing actionable."""
    n_pending, slugs, n_stale = _count_pending_proposals()
    n_rework = _recent_costly_outcomes(conn, days=FRESH_DAYS)
    top_action = _top_action_this_week()

    notes: list[str] = []
    commands: list[str] = []

    if n_pending > 0:
        preview = ", ".join(slugs[:3]) + (", …" if len(slugs) > 3 else "")
        notes.append(f"{n_pending} pending proposal(s) ({preview})")
        commands.append("`selfreflect review` to inspect")
        # Bump count for the proposals we're actually surfacing this round so
        # they decay out of the heads-up after STALE_AFTER_NOTIFY_COUNT appearances.
        _bump_notify_counts(slugs)
    if n_stale > 0 and n_pending == 0:
        # Only mention stale once everything fresh is cleared — keeps the heads-up
        # focused on what's currently actionable.
        notes.append(
            f"{n_stale} older proposal(s) waiting in `selfreflect review` "
            f"(no longer in headlines)"
        )
    if n_rework > 0:
        notes.append(
            f"{n_rework} recent session(s) ended in rework/abandoned "
            f"(last {FRESH_DAYS} days)"
        )
    if top_action:
        notes.append(f"this week's top suggestion: {top_action}")

    if not notes:
        return None
    return {
        "notes": notes,
        "commands": commands,
        "n_pending": n_pending,
        "n_stale": n_stale,
        "n_rework": n_rework,
    }


def _envelope_text(notification: dict) -> str:
    """Compose the human-readable context body that gets injected into the agent."""
    lines = ["selfreflect — heads-up:"]
    for n in notification["notes"]:
        lines.append(f"  • {n}")
    if notification.get("commands"):
        lines.append("")
        lines.append("Suggested: " + " · ".join(notification["commands"]))
    lines.append("")
    lines.append("If the user asks about session friction, the selfreflect skill is "
                 "installed and the CLI subcommands are: `selfreflect review`, "
                 "`selfreflect propose`, `selfreflect recommendations`.")
    return "\n".join(lines)


def format_envelope(platform: str, notification: dict | None) -> str:
    """Return the platform-appropriate JSON envelope (or empty string when silent)."""
    if notification is None:
        return ""
    body = _envelope_text(notification)
    if platform == "claude-code":
        return json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": body,
            }
        })
    if platform == "cursor":
        # Cursor's sessionStart hook output uses snake_case additional_context.
        return json.dumps({"additional_context": body})
    # Plain-text fallback (also useful for manual `selfreflect notify` runs).
    return body

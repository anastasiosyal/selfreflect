"""selfreflect CLI: run | ingest | signals | enrich | report | hook | install."""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .config import CONFIG_PATH, load_config
from .db import connect, init_db
from .adapters.claude_code import ingest_source as ingest_claude_source
from .adapters.cursor import ingest_source as ingest_cursor_source


def cmd_ingest(args: argparse.Namespace) -> int:
    cfg = load_config()
    init_db()
    enabled = cfg.enabled_sources()
    print(f"Ingest: {len(enabled)} source(s) enabled: {[s.tag for s in enabled]}")
    total_events = 0
    with connect() as conn:
        for src in enabled:
            if src.tag.startswith("claude-"):
                stats = ingest_claude_source(conn, src.root, src.tag)
                print(f"  [{src.tag}] files={stats['files']} processed={stats['files_processed']} "
                      f"events_inserted={stats['events_inserted']} errors={stats['errors']}")
                total_events += stats["events_inserted"]
            elif src.tag.startswith("cursor-"):
                stats = ingest_cursor_source(conn, src.root, src.tag)
                extra = ""
                if "conversations" in stats:
                    extra = (f" conversations={stats['conversations']} "
                             f"bubbles_processed={stats.get('bubbles_processed', 0)} "
                             f"bubbles_missing={stats.get('bubbles_missing', 0)}")
                print(f"  [{src.tag}] files={stats.get('files', 0)} "
                      f"processed={stats.get('files_processed', 0)} "
                      f"events_inserted={stats['events_inserted']} "
                      f"errors={stats['errors']}{extra}")
                total_events += stats["events_inserted"]
    print(f"Total new events: {total_events}")
    return 0


def cmd_signals(args: argparse.Namespace) -> int:
    from .signals.runner import run_all as run_all_signals
    init_db()
    with connect() as conn:
        counts = run_all_signals(conn, wipe=True)
    total = sum(counts.values())
    print(f"Signal extraction complete: {total} signals across {len(counts)} detectors")
    for name, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {name:22} {n:6}")
    return 0


def cmd_synthesize(args: argparse.Namespace) -> int:
    from .enrich import ClaudeCliClient
    from .synthesize import synthesize_sessions
    cfg = load_config()
    init_db()
    client = ClaudeCliClient()
    with connect() as conn:
        stats = synthesize_sessions(
            conn,
            client=client,
            model=cfg.enrichment_model,
            limit=args.limit,
            source=args.source,
            redaction_enabled=cfg.redaction_enabled,
            token_budget=cfg.enrichment_token_budget,
            force=args.force,
            dry_run=args.dry_run,
            concurrency=args.concurrency,
        )
    print(f"Synthesize: selected={stats['selected']} synthesized={stats['synthesized']} "
          f"errors={stats['errors']} tokens_est={stats['tokens_est']} "
          f"concurrency={stats.get('concurrency', 1)} dry_run={stats['dry_run']}")
    return 0


def cmd_enrich(args: argparse.Namespace) -> int:
    from .enrich import ClaudeCliClient, enrich_signals
    cfg = load_config()
    init_db()
    client = ClaudeCliClient()
    with connect() as conn:
        stats = enrich_signals(
            conn,
            client=client,
            model=cfg.enrichment_model,
            limit=args.limit,
            severity=args.severity,
            source=args.source,
            redaction_enabled=cfg.redaction_enabled,
            token_budget=cfg.enrichment_token_budget,
            dry_run=args.dry_run,
        )
    print(f"Enrich: selected={stats['selected']} enriched={stats['enriched']} "
          f"errors={stats['errors']} tokens_est={stats['tokens_est']} dry_run={stats['dry_run']}")
    return 0


def cmd_recommendations(args: argparse.Namespace) -> int:
    from .enrich import ClaudeCliClient
    from .report.aggregate import (
        render_recommendations_index, render_track_recommendations,
    )
    cfg = load_config()
    init_db()
    client = None if args.no_summary else ClaudeCliClient()
    with connect() as conn:
        if args.legacy_index:
            # Combined legacy index (kept for back-compat / source-filtered use).
            recs = render_recommendations_index(conn, source_filter=args.source)
            print(f"Legacy combined index: {recs.output_path}")
            print(f"  {recs.n_unique} unique titles, {recs.n_total} total, "
                  f"{recs.n_sessions} synthesized sessions"
                  + (f" (filtered to {args.source})" if args.source else ""))
            return 0
        for track in ("for-ai", "personal"):
            r = render_track_recommendations(
                conn, track,
                window=args.window, custom_days=args.days,
                detailed_limit=args.limit, client=client,
                model=cfg.enrichment_model,
            )
            tag = "AGENT" if track == "for-ai" else "PERSONAL"
            exec_note = " (+ exec summary)" if r.has_executive_summary else " (no exec summary)"
            print(f"[{tag}] {r.output_path}")
            print(f"        {r.n_unique_kept}/{r.n_total_unique} kept "
                  f"from {r.n_sessions_in_window} synth sessions in window {args.window}"
                  + (f" / --days {args.days}" if args.days else "") + exec_note)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone
    from .config import REPORTS_DIR
    from .enrich import ClaudeCliClient
    from .report.aggregate import (
        render_daily_summary, render_track_recommendations, render_weekly_trends,
    )
    from .report.session import render_all_session_reports
    cfg = load_config()
    init_db()
    client = None if args.no_summary else ClaudeCliClient()
    track_results: dict = {}
    with connect() as conn:
        reports = render_all_session_reports(conn, only_with_signals=not args.all)
        daily = render_daily_summary(conn, args.date)
        trends = render_weekly_trends(conn, weeks=args.weeks)
        for track in ("for-ai", "personal"):
            track_results[track] = render_track_recommendations(
                conn, track, window=args.window, custom_days=args.days,
                detailed_limit=args.limit, client=client, model=cfg.enrichment_model,
            )

    # Write a top-level index pointing at the latest of everything.
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    index_lines = [
        "# selfreflect — latest reports",
        "",
        f"Report run: **{now}** · Window: **{args.window}**"
        + (f" / --days {args.days}" if args.days else ""),
        "",
        "## Start here",
        "",
        "| What | File |",
        "|---|---|",
        "| **Recommendations for the AI** (CLAUDE.md additions, agent config) | `recommendations-for-ai.md` |",
        "| **Recommendations for you** (prompt-skills, how to work with AI) | `recommendations-personal.md` |",
        "| Weekly trends across all sources | `trends.md` |",
    ]
    if daily:
        index_lines.append("| Daily summary | `summary.md` |")
    index_lines.append("| Per-session reports (by SESSION date) | `sessions/<trace-date>/<session-id>.md` |")
    index_lines.append("| Archived run-date copies | `by-date/<YYYY-MM-DD>/` |")
    index_lines.append("")
    index_lines.append("## This run")
    for track, r in track_results.items():
        label = "Agent" if track == "for-ai" else "Personal"
        exec_str = " ✓ exec-summary" if r.has_executive_summary else ""
        index_lines.append(
            f"- **{label} recs**: {r.n_unique_kept} / {r.n_total_unique} unique kept "
            f"from {r.n_sessions_in_window} sessions in window{exec_str}"
        )
    index_lines.append(f"- **Per-session reports rendered**: {len(reports)}")
    if reports:
        by_source: dict[str, int] = {}
        for r in reports:
            by_source[r.source] = by_source.get(r.source, 0) + 1
        for src, n in sorted(by_source.items()):
            index_lines.append(f"  - `{src}`: {n}")
    (REPORTS_DIR / "README.md").write_text("\n".join(index_lines))

    print(f"Latest reports: {REPORTS_DIR}/")
    print("  README.md                       — overview / index")
    for track, r in track_results.items():
        label = "for-ai" if track == "for-ai" else "personal"
        print(f"  recommendations-{label}.md  — {r.n_unique_kept}/{r.n_total_unique} kept"
              + (" (+ exec summary)" if r.has_executive_summary else ""))
    if daily:
        print(f"  summary.md                      — daily ({daily.n_sessions} sessions, {daily.n_signals} signals)")
    print(f"  trends.md                       — weekly rolling")
    print(f"  sessions/                       — {len(reports)} per-session reports")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    print("selfreflect run — full pipeline")
    rc = cmd_ingest(args)
    if rc:
        return rc
    rc = cmd_signals(args)
    if rc:
        return rc
    rc = cmd_enrich(args)
    if rc:
        return rc
    rc = cmd_synthesize(args)
    if rc:
        return rc
    return cmd_report(args)


def cmd_notify(args: argparse.Namespace) -> int:
    """Emit the SessionStart context envelope. Silent (no output) when nothing
    actionable to surface — keeps the hook unobtrusive when there's no news."""
    from .notify import build_notification, format_envelope
    init_db()
    with connect() as conn:
        n = build_notification(conn)
    text = format_envelope(args.format, n)
    if text:
        print(text)
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    """Draft proposals for patterns that cross the conservative recurrence threshold."""
    from .enrich import ClaudeCliClient
    from .proposer import propose_all
    cfg = load_config()
    init_db()
    client = ClaudeCliClient()
    with connect() as conn:
        stats = propose_all(
            conn, client=client, model=cfg.enrichment_model,
            window_days=args.window_days, min_sessions=args.min_sessions,
            limit=args.limit,
        )
    print(f"propose: qualifying={stats['qualifying']} drafted={stats['drafted']} "
          f"skipped_existing={stats['skipped_existing']} errors={stats['errors']}")
    for d in stats["drafts"]:
        print(f"  • [{d['kind']:14}] {d['slug']:34} {d['title']}")
    if stats["drafted"] > 0:
        print(f"\nReview with: selfreflect review")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    """List / approve / edit / reject pending proposals."""
    from .review import (
        approve, edit_payload, list_pending, reject, show,
    )
    proposals = list_pending()
    if args.show:
        match = [p for p in proposals if p.slug == args.show]
        if not match:
            print(f"no pending proposal with slug '{args.show}'", file=sys.stderr)
            return 1
        print(show(match[0]))
        return 0
    if args.approve:
        match = [p for p in proposals if p.slug == args.approve]
        if not match:
            print(f"no pending proposal with slug '{args.approve}'", file=sys.stderr)
            return 1
        installed = approve(match[0], target_platform_override=args.target,
                            dry_run=args.dry_run)
        print(f"approved '{args.approve}' — {len(installed)} install location(s)")
        return 0
    if args.reject:
        match = [p for p in proposals if p.slug == args.reject]
        if not match:
            print(f"no pending proposal with slug '{args.reject}'", file=sys.stderr)
            return 1
        reject(match[0])
        print(f"rejected '{args.reject}' — moved to rejected-proposals/")
        return 0
    if args.edit:
        match = [p for p in proposals if p.slug == args.edit]
        if not match:
            print(f"no pending proposal with slug '{args.edit}'", file=sys.stderr)
            return 1
        edit_payload(match[0])
        return 0
    # No flags: list.
    if not proposals:
        print("No pending proposals. Run `selfreflect propose` to draft some.")
        return 0
    print(f"Pending proposals ({len(proposals)}):\n")
    for p in proposals:
        print(f"  [{p.kind:14}] {p.slug:34} {p.title}")
        print(f"  {' ':14}  → for: {p.target_platform}; "
              f"sources: {', '.join(p.meta.get('platforms', []))}")
        print()
    print("Inspect:  selfreflect review --show <slug>")
    print("Approve:  selfreflect review --approve <slug> [--target claude-code|cursor|both]")
    print("Edit:     selfreflect review --edit <slug>")
    print("Reject:   selfreflect review --reject <slug>")
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    """Entry called by Claude Code's SessionEnd/Stop hook and Cursor's sessionEnd."""
    from .hook import run_hook
    transcript = args.transcript or os.environ.get("CLAUDE_SESSION_FILE") \
        or os.environ.get("CURSOR_TRANSCRIPT_PATH")
    if not transcript:
        # Hooks pass JSON via stdin OR via SELFREFLECT_HOOK_INPUT env var
        # (set by our wrapper to dodge stdin-inheritance issues across forks).
        raw = os.environ.get("SELFREFLECT_HOOK_INPUT", "")
        if not raw and not sys.stdin.isatty():
            try:
                raw = sys.stdin.read()
            except (OSError, ValueError):
                raw = ""
        if raw:
            try:
                data = json.loads(raw)
                transcript = data.get("transcript_path") or data.get("session_file")
            except (json.JSONDecodeError, ValueError):
                pass
    if not transcript:
        print("selfreflect hook: no transcript path provided "
              "(set --transcript, $CLAUDE_SESSION_FILE, $CURSOR_TRANSCRIPT_PATH, "
              "or pass {'transcript_path': ...} via stdin)", file=sys.stderr)
        return 1
    return run_hook(transcript, skip_llm=args.skip_llm, verbose=args.verbose)


def cmd_install(args: argparse.Namespace) -> int:
    """Register the SessionEnd hook + SKILL.md on Claude Code and Cursor."""
    from .install import install_all
    return install_all(dry_run=args.dry_run, verbose=args.verbose)


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config()
    print(f"Config file: {CONFIG_PATH}")
    print(f"Enrichment model: {cfg.enrichment_model}")
    print(f"Redaction enabled: {cfg.redaction_enabled}")
    print("Sources:")
    for tag, src in cfg.sources.items():
        flag = "ON " if src.enabled else "off"
        root = src.root if src.root else "(unset)"
        print(f"  [{flag}] {tag:12} {root}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="selfreflect",
        description="Agent-trace friction analyzer for Claude Code and Cursor sessions.",
    )
    p.add_argument("--version", action="version", version=f"selfreflect {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    run_p = sub.add_parser("run", help="Full pipeline: ingest -> signals -> enrich -> synthesize -> report")
    run_p.add_argument("--since", default="today", help="YYYY-MM-DD or 'today'")
    run_p.add_argument("--date", default="today", help="Date label for report output dir")
    run_p.add_argument("--limit", type=int, default=10)
    run_p.add_argument("--severity", choices=("info", "warn", "high"), default=None)
    run_p.add_argument("--source", default=None)
    run_p.add_argument("--dry-run", action="store_true")
    run_p.add_argument("--force", action="store_true",
                       help="Re-synthesize sessions even if synthesis already exists")
    run_p.add_argument("--all", action="store_true")
    run_p.set_defaults(func=cmd_run)

    ingest_p = sub.add_parser("ingest", help="Discover and ingest new events from configured sources")
    ingest_p.add_argument("--since", default="today")
    ingest_p.set_defaults(func=cmd_ingest)

    signals_p = sub.add_parser("signals", help="Run heuristic signal extraction on stored events")
    signals_p.set_defaults(func=cmd_signals)

    enrich_p = sub.add_parser("enrich", help="LLM-enrich flagged signals via `claude -p`")
    enrich_p.add_argument("--limit", type=int, default=10,
                          help="Max signals to enrich this run (default 10)")
    enrich_p.add_argument("--severity", choices=("info", "warn", "high"), default=None,
                          help="Only enrich signals of this severity")
    enrich_p.add_argument("--source", default=None,
                          help="Only enrich signals from this source tag (e.g. claude-wsl)")
    enrich_p.add_argument("--dry-run", action="store_true",
                          help="Print prompts, do not call the LLM")
    enrich_p.set_defaults(func=cmd_enrich)

    synth_p = sub.add_parser("synthesize",
                             help="Per-session top-N recommendation synthesis via `claude -p`")
    synth_p.add_argument("--limit", type=int, default=50,
                         help="Max sessions to synthesize this run (default 50)")
    synth_p.add_argument("--source", default=None)
    synth_p.add_argument("--force", action="store_true",
                         help="Re-synthesize sessions even if synthesis already exists")
    synth_p.add_argument("--concurrency", type=int, default=8,
                         help="Parallel claude -p calls (default 8; set 1 for sequential)")
    synth_p.add_argument("--dry-run", action="store_true")
    synth_p.set_defaults(func=cmd_synthesize)

    report_p = sub.add_parser(
        "report",
        help=("Render per-session reports + daily summary + weekly trends + "
              "the two curated track docs (recommendations-for-ai.md + recommendations-personal.md)."),
    )
    report_p.add_argument("--date", default="today",
                          help="Date for daily summary (YYYY-MM-DD or 'today')")
    report_p.add_argument("--weeks", type=int, default=4,
                          help="Number of trailing 7-day windows for the trends report")
    report_p.add_argument("--window", default="week",
                          choices=("day", "week", "month", "all"),
                          help="Time window for the curated recommendation docs")
    report_p.add_argument("--days", type=int, default=None,
                          help="Override --window with a custom N-day window for recommendations")
    report_p.add_argument("--limit", type=int, default=15,
                          help="Max detailed entries per track document (default: 15)")
    report_p.add_argument("--no-summary", action="store_true",
                          help="Skip the LLM-driven executive summary (faster, no API cost)")
    report_p.add_argument("--all", action="store_true",
                          help="Include sessions with zero signals (default: skip them)")
    report_p.set_defaults(func=cmd_report)

    recs_p = sub.add_parser(
        "recommendations",
        help="Regenerate the curated recommendations digests (one per track).",
    )
    recs_p.add_argument("--window", default="week",
                        choices=("day", "week", "month", "all"),
                        help="Time window for which sessions count (default: week)")
    recs_p.add_argument("--days", type=int, default=None,
                        help="Override --window with a custom N-day window")
    recs_p.add_argument("--limit", type=int, default=15,
                        help="Max detailed entries per track document (default: 15)")
    recs_p.add_argument("--no-summary", action="store_true",
                        help="Skip the LLM-driven executive summary (faster, no API cost)")
    recs_p.add_argument("--source", default=None,
                        help="(legacy) Filter the legacy combined index by source tag")
    recs_p.add_argument("--legacy-index", action="store_true",
                        help="Render the legacy combined recommendations.md instead")
    recs_p.set_defaults(func=cmd_recommendations)

    notify_p = sub.add_parser(
        "notify",
        help="Emit a SessionStart context envelope. Called by the SessionStart hook "
             "so the agent sees pending proposals and recent-session warnings in its "
             "initial context.",
    )
    notify_p.add_argument("--format", default="claude-code",
                          choices=("claude-code", "cursor", "plain"),
                          help="Envelope format (default: claude-code)")
    notify_p.set_defaults(func=cmd_notify)

    propose_p = sub.add_parser(
        "propose",
        help="Draft skill / slash-command / CLAUDE.md proposals for recurring patterns.",
    )
    propose_p.add_argument("--window-days", type=int, default=14,
                           help="Look back this many days (default 14)")
    propose_p.add_argument("--min-sessions", type=int, default=3,
                           help="Pattern must appear in ≥ this many sessions (default 3)")
    propose_p.add_argument("--limit", type=int, default=None,
                           help="Cap the number of proposals drafted this run")
    propose_p.set_defaults(func=cmd_propose)

    review_p = sub.add_parser(
        "review",
        help="List, inspect, approve, edit, or reject pending proposals.",
    )
    review_p.add_argument("--show", help="Show payload for slug")
    review_p.add_argument("--approve", help="Approve + install proposal by slug")
    review_p.add_argument("--reject", help="Reject + archive proposal by slug")
    review_p.add_argument("--edit", help="Open payload in $EDITOR for slug")
    review_p.add_argument("--target", default=None,
                          choices=("claude-code", "cursor", "both"),
                          help="Override the proposal's target_platform")
    review_p.add_argument("--dry-run", action="store_true",
                          help="Don't actually write to install dirs")
    review_p.set_defaults(func=cmd_review)

    hook_p = sub.add_parser(
        "hook",
        help="Process one just-ended session. Called by Claude Code SessionEnd "
             "and Cursor sessionEnd hooks.",
    )
    hook_p.add_argument("--transcript", default=None,
                        help="Path to the session transcript (overrides $CLAUDE_SESSION_FILE / "
                             "$CURSOR_TRANSCRIPT_PATH / stdin JSON)")
    hook_p.add_argument("--skip-llm", action="store_true",
                        help="Skip per-session synthesis (signals + report only)")
    hook_p.add_argument("--verbose", action="store_true")
    hook_p.set_defaults(func=cmd_hook)

    install_p = sub.add_parser(
        "install",
        help="Register the selfreflect SessionEnd hook + skill on Claude Code "
             "and Cursor for both WSL-native and Windows-host installs.",
    )
    install_p.add_argument("--dry-run", action="store_true",
                           help="Show what would change without writing")
    install_p.add_argument("--verbose", action="store_true")
    install_p.set_defaults(func=cmd_install)

    config_p = sub.add_parser("config", help="Show resolved configuration")
    config_p.set_defaults(func=cmd_config)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

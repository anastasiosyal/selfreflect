"""Review pending proposals — list / show / approve / edit / reject.

Approval installs the payload into the appropriate platform+host directory.
Tracking which target to use is based on the `suggested_target_platform` field
in the proposal metadata and the install_targets() helper.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .adapters.platform import detect_windows_user
from .proposer import PENDING_DIR

APPROVED_LOG = PENDING_DIR.parent / "approved.log"
REJECTED_DIR = PENDING_DIR.parent / "rejected-proposals"


@dataclass
class PendingProposal:
    dir: Path
    slug: str
    kind: str
    title: str
    rationale: str
    target_platform: str
    payload_path: Path
    meta: dict


def list_pending() -> list[PendingProposal]:
    if not PENDING_DIR.is_dir():
        return []
    out: list[PendingProposal] = []
    for d in sorted(PENDING_DIR.iterdir()):
        if not d.is_dir():
            continue
        meta_p = d / "proposal.json"
        if not meta_p.is_file():
            continue
        try:
            meta = json.loads(meta_p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        payload_p = d / meta.get("payload_filename", "")
        if not payload_p.is_file():
            continue
        out.append(PendingProposal(
            dir=d, slug=meta.get("slug", d.name),
            kind=meta.get("kind", "?"),
            title=meta.get("title", ""),
            rationale=meta.get("rationale_for_user", ""),
            target_platform=meta.get("suggested_target_platform", "both"),
            payload_path=payload_p,
            meta=meta,
        ))
    return out


def _install_dirs_for_platform(platform: str, host: str) -> dict[str, Path]:
    """Return the {skills_dir, commands_dir, claude_md_path} for a platform+host."""
    if host == "windows":
        win_user = detect_windows_user()
        if not win_user:
            raise RuntimeError("Windows install target requested but couldn't detect Win user")
        home = Path(f"/mnt/c/Users/{win_user}")
    else:
        home = Path.home()
    if platform == "claude-code":
        base = home / ".claude"
        return {
            "skills": base / "skills",
            "commands": base / "commands",
            "claude_md": base / "CLAUDE.md",
        }
    if platform == "cursor":
        base = home / ".cursor"
        return {
            "skills": base / "skills",      # Cursor doesn't natively support; install anyway
            "commands": base / "commands",
            "claude_md": base / "rules.md",
        }
    raise ValueError(f"unknown platform: {platform}")


def _resolve_targets(target_platform: str) -> list[tuple[str, str]]:
    """Resolve the proposal's target_platform into concrete (platform, host) pairs
    based on what's actually installed on this machine."""
    candidates: list[tuple[str, str]] = []
    win_user = detect_windows_user()
    win_home = Path(f"/mnt/c/Users/{win_user}") if win_user else None
    home = Path.home()

    want_claude = target_platform in ("claude-code", "both")
    want_cursor = target_platform in ("cursor", "both")

    if want_claude:
        if (home / ".claude").is_dir():
            candidates.append(("claude-code", "wsl"))
        if win_home and (win_home / ".claude").is_dir():
            candidates.append(("claude-code", "windows"))
    if want_cursor:
        if (home / ".cursor").is_dir():
            candidates.append(("cursor", "wsl"))
        if win_home and (win_home / ".cursor").is_dir():
            candidates.append(("cursor", "windows"))
    return candidates


def _install_one(p: PendingProposal, platform: str, host: str) -> Path | None:
    """Install a proposal payload to one target. Returns the installed file path."""
    dirs = _install_dirs_for_platform(platform, host)
    src = p.payload_path
    body = src.read_text()

    if p.kind == "skill":
        if platform != "claude-code":
            return None  # Skills are Claude Code only
        out_dir = dirs["skills"] / p.slug
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "SKILL.md"
        out.write_text(body)
        return out

    if p.kind == "slash_command":
        out_dir = dirs["commands"]
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{p.slug}.md"
        out.write_text(body)
        return out

    if p.kind == "claude_md_edit":
        out = dirs["claude_md"]
        out.parent.mkdir(parents=True, exist_ok=True)
        marker = f"<!-- selfreflect:{p.slug} -->"
        existing = out.read_text() if out.is_file() else ""
        if marker in existing:
            return out  # Already installed, idempotent
        snippet = (
            f"\n\n{marker}\n"
            f"<!-- Installed by selfreflect from pending proposal '{p.slug}' on "
            f"{p.meta.get('created_at', '?')} -->\n"
            f"{body.strip()}\n"
        )
        with out.open("a") as f:
            f.write(snippet)
        return out

    raise ValueError(f"unknown proposal kind: {p.kind}")


def approve(p: PendingProposal, *, target_platform_override: str | None = None,
             dry_run: bool = False) -> list[Path]:
    """Approve and install across all applicable targets. Move source to approved/."""
    target_pref = target_platform_override or p.target_platform
    targets = _resolve_targets(target_pref)
    if not targets:
        raise RuntimeError(
            f"No install targets resolved for platform pref '{target_pref}'. "
            f"Is the relevant skills/commands dir present?"
        )
    installed: list[Path] = []
    for platform, host in targets:
        if dry_run:
            print(f"  [dry-run] would install to: {platform}/{host}")
            continue
        try:
            out = _install_one(p, platform, host)
            if out:
                installed.append(out)
                print(f"  installed: {platform}/{host} → {out}")
        except Exception as exc:  # noqa: BLE001
            print(f"  install error on {platform}/{host}: {exc}", file=sys.stderr)
    if not dry_run and installed:
        APPROVED_LOG.parent.mkdir(parents=True, exist_ok=True)
        with APPROVED_LOG.open("a") as f:
            f.write(f"{p.slug}\t{p.kind}\t" + "\t".join(str(x) for x in installed) + "\n")
        shutil.rmtree(p.dir, ignore_errors=True)
    return installed


def reject(p: PendingProposal) -> None:
    REJECTED_DIR.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p.dir), str(REJECTED_DIR / p.slug))


def edit_payload(p: PendingProposal) -> None:
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL") or "vi"
    subprocess.run([editor, str(p.payload_path)], check=False)


def show(p: PendingProposal, *, with_payload: bool = True) -> str:
    """User-facing detail view of one pending proposal.

    Leads with the WHY, then the COST, then the AFTER. Source-session attribution
    is at the bottom (it's provenance, not the headline). Payload is shown last
    because that's the technical artifact, not the case for approving.
    """
    cost_before = (p.meta.get("cost_before") or "").strip()
    outcome_after = (p.meta.get("outcome_after") or "").strip()
    lines = [
        f"[{p.kind}] {p.slug} — {p.title}",
        "",
        f"  **Why** — {p.rationale}",
    ]
    if cost_before:
        lines += ["", f"  **What it's costing** — {cost_before}"]
    if outcome_after:
        lines += ["", f"  **What changes once in place** — {outcome_after}"]
    lines += [
        "",
        f"  ---",
        f"  Targets: {p.target_platform} · seen in {p.meta.get('n_sessions', '?')} "
        f"session(s) across {', '.join(p.meta.get('platforms', []))}",
        f"  Outcome mix in source sessions: {p.meta.get('outcomes')}",
    ]
    if with_payload:
        lines += ["", "  Payload to install (technical — read by the agent):"]
        for ln in p.payload_path.read_text().splitlines()[:30]:
            lines.append(f"    {ln}")
    return "\n".join(lines)

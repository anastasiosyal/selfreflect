"""Platform/host detection from transcript paths and environment.

A single hook script runs the same selfreflect entry point on both Claude Code
and Cursor, on either WSL-native or Windows-via-WSL. We infer:
  - platform: claude-code | cursor | unknown
  - host:     wsl (Linux-native install) | windows (accessed via /mnt/c) | linux

The returned tuple drives BOTH:
  - the source tag stored against the session (claude-wsl, claude-win, cursor-wsl, cursor-win)
  - the install directory used by the proposer when landing a new skill/command
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

CLAUDE_PATH_MARKERS = ("/.claude/projects/",)
CURSOR_CLI_MARKERS = ("/.cursor/chats/",)
CURSOR_IDE_MARKERS = (
    "/Cursor/User/globalStorage",
    "/Cursor/User/workspaceStorage",
    "/AppData/Roaming/Cursor/",
)
WIN_MOUNT_PREFIX = "/mnt/c/"


@dataclass(frozen=True)
class PlatformInfo:
    platform: str          # claude-code | cursor | unknown
    host: str              # wsl | windows | linux | unknown
    source_tag: str        # claude-wsl | claude-win | cursor-wsl | cursor-win | unknown
    home: Path             # the user's home dir for *this* platform/host combo


def _is_wsl() -> bool:
    """True when running inside WSL2 (Linux kernel with /mnt/c bridge)."""
    if not Path("/mnt/c").is_dir():
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def detect_windows_user() -> str | None:
    """Resolve the Windows username from WSL. Returns None when not on WSL."""
    if not _is_wsl():
        return None
    for cmd in (
        ["cmd.exe", "/c", "echo %USERNAME%"],
        ["powershell.exe", "-NoProfile", "-Command", "[Environment]::UserName"],
    ):
        try:
            out = subprocess.run(
                cmd, capture_output=True, text=True, timeout=5, cwd="/mnt/c",
            )
            user = out.stdout.strip().replace("\r", "")
            if user and "%USERNAME%" not in user:
                return user
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return None


def detect_from_transcript(transcript_path: str | Path) -> PlatformInfo:
    """Identify platform + host from the transcript path.

    Examples:
      /home/me/.claude/projects/...jsonl  → claude-code, wsl, claude-wsl
      /mnt/c/Users/Me/.claude/projects/...jsonl → claude-code, windows, claude-win
      /home/me/.cursor/chats/<id>/<sub>/store.db → cursor, wsl, cursor-wsl
      /mnt/c/Users/Me/AppData/Roaming/Cursor/.../state.vscdb → cursor, windows, cursor-win
    """
    p = str(transcript_path)

    # Host detection: /mnt/c/ ⇒ Windows host via WSL mount.
    if p.startswith(WIN_MOUNT_PREFIX):
        host = "windows"
    elif _is_wsl():
        host = "wsl"
    elif Path("/proc/version").is_file():
        host = "linux"
    else:
        host = "unknown"

    # Platform detection.
    if any(m in p for m in CLAUDE_PATH_MARKERS):
        platform = "claude-code"
    elif any(m in p for m in CURSOR_CLI_MARKERS) or any(m in p for m in CURSOR_IDE_MARKERS):
        platform = "cursor"
    else:
        platform = "unknown"

    # Compose source tag (matches the existing column values in `sessions.source`).
    source_tag = "unknown"
    if platform != "unknown":
        prefix = "claude" if platform == "claude-code" else "cursor"
        suffix = "win" if host == "windows" else ("wsl" if host == "wsl" else host)
        source_tag = f"{prefix}-{suffix}"

    # Resolve home dir for the right user.
    home = Path.home()
    if host == "windows":
        win_user = detect_windows_user()
        if win_user:
            home = Path(f"/mnt/c/Users/{win_user}")

    return PlatformInfo(platform=platform, host=host, source_tag=source_tag, home=home)


def install_targets(info: PlatformInfo) -> dict[str, Path | None]:
    """Where to write proposed skills/commands/CLAUDE.md edits for a given platform+host.

    Cursor doesn't have a skills primitive matching Claude Code's; skill proposals
    on Cursor fall back to a slash-command/rules-file equivalent.
    """
    home = info.home
    if info.platform == "claude-code":
        base = home / ".claude"
        return {
            "skills_dir": base / "skills",
            "commands_dir": base / "commands",
            "claude_md": base / "CLAUDE.md",
            "settings_json": base / "settings.json",
            "hooks_json": None,        # Claude Code uses settings.json for hooks
        }
    if info.platform == "cursor":
        base = home / ".cursor"
        return {
            "skills_dir": None,         # Cursor: no skills primitive — use commands_dir / rules
            "commands_dir": base / "commands",
            "claude_md": base / "rules.md",
            "settings_json": None,
            "hooks_json": base / "hooks.json",
        }
    return {"skills_dir": None, "commands_dir": None, "claude_md": None,
            "settings_json": None, "hooks_json": None}

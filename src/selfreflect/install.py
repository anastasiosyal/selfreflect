"""Install the selfreflect skill + session-end hook on Claude Code and Cursor,
covering both WSL-native and Windows-host installs.

NB: The hook script is patched on copy so SELFREFLECT_BIN defaults to the absolute
path of the binary currently running. Otherwise the hook would fail with
'selfreflect: command not found' since editable installs put the binary in a
.venv/bin not on the user's default PATH.

What gets written, idempotently:

  ~/.selfreflect/bin/session-end.sh           ← copy of the shell hook (absolute path)
  ~/.claude/skills/selfreflect/SKILL.md       ← skill definition (Claude Code only)
  ~/.claude/settings.json                     ← merged: hooks.SessionEnd entry pointing
                                                at the shell hook above
  ~/.cursor/hooks.json                        ← merged: sessionEnd hook entry
  (and the Windows-side equivalents under /mnt/c/Users/<win_user>/...)

Re-running `selfreflect install` is safe — existing hook entries pointing at our
shell hook are detected by path and not duplicated.
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .adapters.platform import detect_windows_user
from .config import CONFIG_DIR


def _resolve_selfreflect_binary() -> str:
    """Find the absolute path to the running selfreflect binary so the hook can
    invoke it without requiring it to be on the user's PATH."""
    # Preferred: the currently-running binary's argv[0].
    if sys.argv and sys.argv[0]:
        p = Path(sys.argv[0]).resolve()
        if p.is_file() and p.name == "selfreflect":
            return str(p)
    # Fall back: look in PATH.
    found = shutil.which("selfreflect")
    if found:
        return found
    # Last resort: alongside the current python interpreter.
    interp = Path(sys.executable).resolve()
    candidate = interp.parent / "selfreflect"
    if candidate.is_file():
        return str(candidate)
    return "selfreflect"  # accept the failure; user can edit hook script

def _find_bundled_hook(name: str) -> Path:
    """Locate a bundled hook script (session-start.sh / session-end.sh) regardless
    of whether selfreflect is installed editably from a repo or as a wheel."""
    candidates = [
        Path(__file__).resolve().parents[2] / "hooks" / name,  # editable install
        Path(__file__).resolve().parent / "hooks" / name,      # bundled fallback
    ]
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError(
        f"{name} not found in any of: {candidates}. "
        f"Re-install selfreflect from the repo root."
    )


def _find_bundled_commands_dir() -> Path | None:
    """Locate the commands/ directory shipped with selfreflect (editable install
    or bundled). Returns None if absent."""
    candidates = [
        Path(__file__).resolve().parents[2] / "commands",
        Path(__file__).resolve().parent / "commands",
    ]
    for p in candidates:
        if p.is_dir():
            return p
    return None


@dataclass
class InstallTarget:
    label: str                        # e.g. "Claude Code (WSL)"
    skill_path: Path | None           # SKILL.md destination (None for Cursor)
    settings_path: Path | None        # Claude Code settings.json
    hooks_json_path: Path | None      # Cursor hooks.json
    commands_dir: Path | None         # slash-command markdown destination dir
    hook_kind: str                    # "claude-code" | "cursor"


def _candidates() -> list[InstallTarget]:
    """All install targets present on this machine."""
    targets: list[InstallTarget] = []
    home = Path.home()
    win_user = detect_windows_user()
    win_home = Path(f"/mnt/c/Users/{win_user}") if win_user else None

    # Claude Code WSL (always considered — install creates it if missing).
    targets.append(InstallTarget(
        label="Claude Code (WSL)",
        skill_path=home / ".claude" / "skills" / "selfreflect" / "SKILL.md",
        settings_path=home / ".claude" / "settings.json",
        hooks_json_path=None,
        commands_dir=home / ".claude" / "commands",
        hook_kind="claude-code",
    ))

    # Claude Code Windows host (only if /mnt/c/Users/<win_user>/.claude exists).
    if win_home and (win_home / ".claude").is_dir():
        targets.append(InstallTarget(
            label="Claude Code (Windows host)",
            skill_path=win_home / ".claude" / "skills" / "selfreflect" / "SKILL.md",
            settings_path=win_home / ".claude" / "settings.json",
            hooks_json_path=None,
            commands_dir=win_home / ".claude" / "commands",
            hook_kind="claude-code",
        ))

    # Cursor WSL — install only if ~/.cursor exists (i.e. Cursor CLI present).
    if (home / ".cursor").is_dir():
        targets.append(InstallTarget(
            label="Cursor (WSL)",
            skill_path=None,
            settings_path=None,
            hooks_json_path=home / ".cursor" / "hooks.json",
            commands_dir=home / ".cursor" / "commands",
            hook_kind="cursor",
        ))

    # Cursor Windows host — install only if /mnt/c/.../.cursor exists.
    if win_home and (win_home / ".cursor").is_dir():
        targets.append(InstallTarget(
            label="Cursor (Windows host)",
            skill_path=None,
            settings_path=None,
            hooks_json_path=win_home / ".cursor" / "hooks.json",
            commands_dir=win_home / ".cursor" / "commands",
            hook_kind="cursor",
        ))

    return targets


def _install_slash_commands(commands_dir: Path, dry_run: bool) -> str:
    """Copy each bundled command file into the target's commands dir. Idempotent —
    overwrites existing copies with the same name (assumes ours is authoritative)."""
    src_dir = _find_bundled_commands_dir()
    if not src_dir:
        return "no-source-dir"
    n_written = 0
    n_skipped = 0
    if not dry_run:
        commands_dir.mkdir(parents=True, exist_ok=True)
    for src in src_dir.glob("selfreflect*.md"):
        dst = commands_dir / src.name
        if not dry_run:
            if dst.is_file() and dst.read_text() == src.read_text():
                n_skipped += 1
                continue
            dst.write_text(src.read_text())
        n_written += 1
    return f"wrote {n_written}, unchanged {n_skipped}"


def _copy_hook_script(name: str) -> Path:
    """Copy a bundled hook script into ~/.selfreflect/bin/ — and patch the
    `SELFREFLECT_BIN` fallback to the absolute path of the running binary so the
    hook works regardless of PATH state in the launching shell."""
    src = _find_bundled_hook(name)
    dst_dir = CONFIG_DIR / "bin"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / name
    body = src.read_text()
    abs_bin = _resolve_selfreflect_binary()
    body = re.sub(
        r'SELFREFLECT_BIN="\$\{SELFREFLECT_BIN:-[^}]*\}"',
        f'SELFREFLECT_BIN="${{SELFREFLECT_BIN:-{abs_bin}}}"',
        body,
    )
    dst.write_text(body)
    dst.chmod(0o755)
    return dst


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _ensure_claude_code_hook(settings_path: Path, hook_script: Path,
                              event_name: str, dry_run: bool) -> str:
    """Merge our hook into a Claude Code settings.json under hooks.<event_name>.
    Idempotent — re-running detects an existing entry pointing at our script."""
    data = _read_json(settings_path)
    hooks = data.setdefault("hooks", {})
    arr = hooks.setdefault(event_name, [])
    cmd = str(hook_script)
    for entry in arr:
        for h in (entry.get("hooks") or []):
            if h.get("type") == "command" and h.get("command") == cmd:
                return "already-registered"
    arr.append({
        "matcher": "",
        "hooks": [{"type": "command", "command": cmd}],
    })
    if not dry_run:
        _write_json(settings_path, data)
    return "added"


def _ensure_cursor_hook(hooks_json_path: Path, hook_script: Path,
                        event_name: str, dry_run: bool) -> str:
    """Merge our hook into a Cursor hooks.json under hooks.<event_name>. Idempotent.

    Cursor's hooks.json: {"version": 1, "hooks": {"sessionStart": [{"command": "..."}], ...}}
    """
    data = _read_json(hooks_json_path)
    data.setdefault("version", 1)
    hooks = data.setdefault("hooks", {})
    arr = hooks.setdefault(event_name, [])
    cmd = str(hook_script)
    for entry in arr:
        if entry.get("command") == cmd:
            return "already-registered"
    arr.append({"command": cmd})
    if not dry_run:
        _write_json(hooks_json_path, data)
    return "added"


def _write_skill(skill_path: Path, dry_run: bool) -> str:
    """Copy SKILL.md to ~/.claude/skills/selfreflect/SKILL.md (always overwrite)."""
    src = Path(__file__).resolve().parents[2] / "SKILL.md"
    if not src.is_file():
        # Fall back: also check installed package data location.
        for cand in (Path(__file__).resolve().parent / "SKILL.md",):
            if cand.is_file():
                src = cand
                break
        else:
            return "skill-source-not-found"
    if not dry_run:
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, skill_path)
    return "written"


def install_all(*, dry_run: bool = False, verbose: bool = False) -> int:
    """Run the full install across every detected platform+host pair."""
    targets = _candidates()
    if not targets:
        print("selfreflect install: no install targets detected.")
        return 1

    if dry_run:
        print("(dry-run — no files will be written)")
    print(f"Detected {len(targets)} install target(s):")
    for t in targets:
        print(f"  • {t.label}")
    print()

    # Step 1: copy both hook scripts to stable absolute paths.
    if not dry_run:
        end_script = _copy_hook_script("session-end.sh")
        start_script = _copy_hook_script("session-start.sh")
    else:
        end_script = CONFIG_DIR / "bin" / "session-end.sh"
        start_script = CONFIG_DIR / "bin" / "session-start.sh"
    print(f"Hook scripts:")
    print(f"  session-start → {start_script}")
    print(f"  session-end   → {end_script}")
    print()

    for t in targets:
        print(f"== {t.label} ==")
        if t.skill_path:
            r = _write_skill(t.skill_path, dry_run)
            print(f"  SKILL.md:           {r} → {t.skill_path}")
        if t.settings_path:
            r_start = _ensure_claude_code_hook(
                t.settings_path, start_script, "SessionStart", dry_run,
            )
            r_end = _ensure_claude_code_hook(
                t.settings_path, end_script, "SessionEnd", dry_run,
            )
            print(f"  hook SessionStart:  {r_start}")
            print(f"  hook SessionEnd:    {r_end}")
            print(f"                      → {t.settings_path}")
        if t.hooks_json_path:
            r_start = _ensure_cursor_hook(
                t.hooks_json_path, start_script, "sessionStart", dry_run,
            )
            r_end = _ensure_cursor_hook(
                t.hooks_json_path, end_script, "sessionEnd", dry_run,
            )
            print(f"  hook sessionStart:  {r_start}")
            print(f"  hook sessionEnd:    {r_end}")
            print(f"                      → {t.hooks_json_path}")
        if t.commands_dir:
            r = _install_slash_commands(t.commands_dir, dry_run)
            print(f"  slash commands:     {r} → {t.commands_dir}/selfreflect*.md")
        print()

    print("Done." + (" (dry-run — nothing written)" if dry_run else ""))
    return 0

"""Configuration: load/auto-detect ~/.selfreflect/config.toml."""
from __future__ import annotations

import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path.home() / ".selfreflect"
CONFIG_PATH = CONFIG_DIR / "config.toml"
DB_PATH = CONFIG_DIR / "db.sqlite"
REPORTS_DIR = CONFIG_DIR / "reports"

SOURCE_TAGS = ("claude-wsl", "claude-win", "cursor-wsl", "cursor-win")


@dataclass
class SourceConfig:
    tag: str
    root: Path | None
    enabled: bool


@dataclass
class Config:
    sources: dict[str, SourceConfig] = field(default_factory=dict)
    redaction_enabled: bool = True
    enrichment_model: str = "claude-opus-4-7"
    enrichment_token_budget: int = 50_000

    def enabled_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources.values() if s.enabled and s.root]


def detect_windows_user() -> str | None:
    """Detect Windows username from WSL via cmd.exe → powershell.exe fallback.

    Returns None when not running on WSL or when neither shell is reachable.
    """
    if not Path("/mnt/c").is_dir():
        return None
    for cmd in (
        ["cmd.exe", "/c", "echo %USERNAME%"],
        ["powershell.exe", "-NoProfile", "-Command", "[Environment]::UserName"],
    ):
        try:
            out = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
                cwd="/mnt/c",
            )
            user = out.stdout.strip().replace("\r", "")
            if user and "%USERNAME%" not in user:
                return user
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return None


def autodetect() -> Config:
    """Probe filesystem for trace roots, return a Config with detected sources."""
    cfg = Config()
    cfg.sources = {tag: SourceConfig(tag=tag, root=None, enabled=False) for tag in SOURCE_TAGS}

    wsl_claude = Path.home() / ".claude" / "projects"
    if wsl_claude.is_dir():
        cfg.sources["claude-wsl"] = SourceConfig("claude-wsl", wsl_claude, True)

    # WSL Cursor CLI: ~/.cursor/chats/<chatId>/<agentId>/store.db
    wsl_cursor = Path.home() / ".cursor" / "chats"
    if wsl_cursor.is_dir():
        cfg.sources["cursor-wsl"] = SourceConfig("cursor-wsl", wsl_cursor, True)

    win_user = detect_windows_user()
    if win_user:
        win_claude = Path(f"/mnt/c/Users/{win_user}/.claude/projects")
        if win_claude.is_dir():
            cfg.sources["claude-win"] = SourceConfig("claude-win", win_claude, True)
        # Windows Cursor IDE: cursorDiskKV is in globalStorage, NOT workspaceStorage.
        win_cursor = Path(f"/mnt/c/Users/{win_user}/AppData/Roaming/Cursor/User/globalStorage/state.vscdb")
        if win_cursor.is_file():
            cfg.sources["cursor-win"] = SourceConfig("cursor-win", win_cursor, True)

    return cfg


def write_default_config(cfg: Config, path: Path = CONFIG_PATH) -> None:
    """Hand-format and write a TOML config (avoids adding a tomli_w dependency)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# selfreflect config — edit to override auto-detected paths.",
        "# Disable a source by setting `enabled = false`.",
        "",
        f'enrichment_model = "{cfg.enrichment_model}"',
        f"enrichment_token_budget = {cfg.enrichment_token_budget}",
        f"redaction_enabled = {str(cfg.redaction_enabled).lower()}",
        "",
    ]
    for tag in SOURCE_TAGS:
        src = cfg.sources.get(tag) or SourceConfig(tag, None, False)
        root_str = str(src.root) if src.root else ""
        lines += [
            f"[sources.{tag}]",
            f'root = "{root_str}"',
            f"enabled = {str(src.enabled).lower()}",
            "",
        ]
    path.write_text("\n".join(lines))


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Load config from disk; if absent, autodetect and persist."""
    if not path.exists():
        cfg = autodetect()
        write_default_config(cfg, path)
        return cfg

    data = tomllib.loads(path.read_text())
    cfg = Config(
        redaction_enabled=data.get("redaction_enabled", True),
        enrichment_model=data.get("enrichment_model", "claude-opus-4-7"),
        enrichment_token_budget=data.get("enrichment_token_budget", 50_000),
    )
    src_data = data.get("sources", {})
    for tag in SOURCE_TAGS:
        s = src_data.get(tag, {})
        root_val = s.get("root", "")
        cfg.sources[tag] = SourceConfig(
            tag=tag,
            root=Path(root_val) if root_val else None,
            enabled=bool(s.get("enabled", False)),
        )
    return cfg

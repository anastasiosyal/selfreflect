"""Smoke tests: package imports, CLI parses, DB schema initializes."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from selfreflect import __version__
from selfreflect.cli import build_parser
from selfreflect.config import Config, autodetect, load_config, write_default_config
from selfreflect.db import init_db


def test_version_string():
    assert isinstance(__version__, str) and __version__


def test_cli_parses_all_subcommands():
    parser = build_parser()
    for sub in ("run", "ingest", "signals", "enrich", "report", "config"):
        args = parser.parse_args([sub])
        assert args.cmd == sub
        assert callable(args.func)


def test_db_init_creates_schema(tmp_path: Path):
    db = tmp_path / "test.sqlite"
    init_db(db)
    with sqlite3.connect(db) as conn:
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    assert {"sessions", "events", "signals", "enrichments"}.issubset(names)


def test_config_roundtrip(tmp_path: Path):
    cfg = autodetect()
    cfg_path = tmp_path / "config.toml"
    write_default_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert isinstance(loaded, Config)
    assert set(loaded.sources.keys()) == set(cfg.sources.keys())


def test_config_autodetect_returns_config():
    cfg = autodetect()
    assert isinstance(cfg, Config)
    # On this WSL machine, claude-wsl should be detected
    if (Path.home() / ".claude" / "projects").is_dir():
        assert cfg.sources["claude-wsl"].enabled

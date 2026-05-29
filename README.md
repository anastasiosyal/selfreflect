# selfreflect

Agent-trace friction analyzer for Claude Code and Cursor sessions. Parses local trace files, detects friction patterns (poor tool choice, repeat-search churn, user corrections, hedging, retry loops), and produces per-session and aggregate reports with concrete suggestions.

**Why:** your coding-agent sessions are already logged to disk as JSONL/SQLite. That's untapped observability data. `selfreflect` reads it locally, flags the moments where you and the agent fought the work instead of doing it, and turns those moments into specific suggestions — so the next session goes smoother. Runs entirely on your machine; secrets and PII are redacted before anything is stored or sent to an LLM.

Status: v0.1 alpha.

## Install

```bash
pip install -e .
```

Requires Python 3.11+. No runtime dependencies (stdlib only). For tests: `pip install -e '.[dev]'`.

## Usage

```bash
selfreflect run                 # full pipeline: ingest -> signals -> enrich -> report
selfreflect ingest              # discover and ingest new events from configured sources
selfreflect signals             # re-run heuristic signal extraction on stored events
selfreflect enrich              # LLM-enrich flagged signals via `claude -p`
selfreflect report --date today # render per-session markdown reports
```

## Sources

Auto-detected on first run, written to `~/.selfreflect/config.toml` — edit to override.

| Tag | Default root | Notes |
|---|---|---|
| `claude-wsl` | `~/.claude/projects` | Claude Code installed inside WSL |
| `claude-win` | `/mnt/c/Users/<WIN_USER>/.claude/projects` | Claude Code on Windows host (auto-detected via `cmd.exe`) |
| `cursor-win` | `/mnt/c/Users/<WIN_USER>/AppData/Roaming/Cursor/User/globalStorage/state.vscdb` | Cursor on Windows host |
| `cursor-wsl` | (configurable) | Cursor inside WSL — rare |

## Storage

- SQLite database at `~/.selfreflect/db.sqlite`
- Reports at `~/.selfreflect/reports/YYYY-MM-DD/`

## Reports

`selfreflect report` produces three kinds of output under `~/.selfreflect/reports/`:

- `YYYY-MM-DD/sessions/<id>.md` — per-session retrospective with "Top Recommendations" (from synthesis), enriched friction moments, heuristic flags table, and tool usage.
- `YYYY-MM-DD/summary.md` — daily aggregate across all sources: sessions count, signals by source × type, deduplicated top recommendations.
- `trends/weekly-ending-YYYY-MM-DD.md` — rolling 4-week windows with per-source breakdown.

## Scheduling an end-of-day run

`selfreflect run` is idempotent (ingestion uses byte-offsets / row-IDs to skip already-processed events) and safe to schedule. Two options on WSL/Linux:

### Option A — `cron`

In WSL, the cron daemon is not started by default. Start it once per WSL boot:

```bash
sudo service cron start
```

Then `crontab -e` and add (replace `/path/to/venv` with your venv):

```cron
# Run selfreflect every weekday at 23:00 local time
0 23 * * 1-5 /path/to/venv/bin/selfreflect run >> ~/.selfreflect/cron.log 2>&1
```

Note: if WSL is shut down at the scheduled time, cron will not fire (it doesn't catch up). For "must-run" jobs, use Windows Task Scheduler invoking `wsl -e bash -c '...'`.

### Option B — `systemd --user` (recommended if systemd is available)

Doesn't need root; doesn't need WSL to be running 24/7 (systemd-user will catch up when the session starts if you set `Persistent=true`).

Create `~/.config/systemd/user/selfreflect.service`:

```ini
[Unit]
Description=selfreflect end-of-day analyzer run

[Service]
Type=oneshot
ExecStart=%h/path/to/venv/bin/selfreflect run
StandardOutput=append:%h/.selfreflect/systemd.log
StandardError=append:%h/.selfreflect/systemd.log
```

Create `~/.config/systemd/user/selfreflect.timer`:

```ini
[Unit]
Description=Run selfreflect daily at 23:00

[Timer]
OnCalendar=Mon..Fri *-*-* 23:00:00
Persistent=true
Unit=selfreflect.service

[Install]
WantedBy=timers.target
```

Enable:

```bash
systemctl --user daemon-reload
systemctl --user enable --now selfreflect.timer
systemctl --user list-timers
```

WSL systemd note: requires `[boot]\nsystemd=true` in `/etc/wsl.conf` and a `wsl --shutdown` to take effect. If your WSL doesn't have systemd, fall back to Option A.

## See also

- `docs/prior-art-lift-plan.md` — design rationale, prior-art audit, signal taxonomy
- `NOTICE` — MIT attributions for incorporated work

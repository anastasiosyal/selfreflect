# Prior-Art Lift Plan — selfreflect (agent trace friction analyzer)

> CLI/package name is **`selfreflect`**. Earlier drafts used `friction` as a placeholder; the project is named `selfreflect`. Treat any remaining `friction` references in this doc as `selfreflect`.


Researched: 2026-05-12. (Paths below use `<WIN_USER>` for the Windows host username.)

## Verdict

The exact combination we want (Claude + Cursor adapters, friction-signal extraction + LLM enrichment + actionable suggestions + per-session and aggregate output) does **not exist**. But the components have meaningful prior art — about 35–40% of the heuristic layer can be lifted rather than rewritten. The biggest novel surface is the LLM-enrichment pass that turns raw signals into per-moment, actionable suggestions, plus the Cursor adapter which has zero analytical prior art.

## Per-repo audit

### lucemia/claude-session-analyzer (MIT, ~6★, active)

Single Python script (`analyze_sessions.py`, ~1350 lines), no dependencies, replicates the methodology from [anthropics/claude-code#42796](https://github.com/anthropics/claude-code/issues/42796) (Stella Laurenzo's analysis of 6,852 sessions during the April 2026 quality regression).

**Signals it extracts** (aggregate-only, no per-moment attribution):
- Thinking depth — uses thinking `signature` length as a proxy when content is redacted (Pearson r ≈ 0.99 on visible samples)
- Read:Edit ratio, Research:Mutation ratio, Write % of mutations
- **Edits without prior Read** (10-call lookback window) — this one is good
- Repeated edits to same file (3+ in 10 calls)
- Hedge / reasoning-loop phrase counts
- Frustration words in user prompts
- User interrupts (`[request interrupted`)
- Sentiment ratio (positive vs negative word counts)
- Cost estimation at Bedrock prices
- Period comparison (auto-splits date range in halves)
- Hourly thinking depth (tests for platform-load sensitivity)

**Empirical benchmark thresholds it ships** (from the GitHub issue):

| Metric | Good | Transition | Degraded |
|---|---|---|---|
| Read:Edit | >6.0 | 2.0–6.0 | <2.0 |
| Edits without prior Read | <10% | 10–25% | >25% |
| Reasoning loops /1K TC | <10 | 10–20 | >20 |
| Frustration % | <6% | 6–10% | >10% |
| Sentiment (pos:neg) | >4:1 | 3–4:1 | <3:1 |
| Interrupts /1K TC | <1 | 1–5 | >5 |

Caveat: thresholds were derived during a specific quality-regression event; may not generalize cleanly to steady-state usage.

**Gaps vs our scope**: no LLM enrichment, no per-moment attribution (only scalar aggregates), no Cursor, no SQLite, no suggestions, no tool-failure analysis, no permission-denial tracking, no MCP-mismatch detection.

### tomatio/session-analyzer (~0★, minimal but architecturally interesting)

Multi-source design with `claude_session_adapter.py` + `codex_session_adapter.py` + shared `session_analysis_core.py`. Japanese-language CLI output. **The closest architectural template for our multi-source design.**

**Things to lift**:
- The **adapter pattern** — normalize Claude/Codex events into a common turn structure with `tool_calls[]`, durations, error flags. We add `cursor_session_adapter.py`.
- **Turn-based aggregation** (groups events between consecutive user messages) — this is the right grain for friction attribution.
- **Per-tool error rate and duration tracking** (`tool_errors: Counter`, `tool_durations: defaultdict(list)`) — foundation for retry-loop detection.
- **Wait time between turns** (user thinking time) — useful UX signal.
- **Skill-call detection trick**: a `Read` of `*/SKILL.md` is treated as a skill invocation, with the parent directory name as the skill name. Clever and we can adopt.
- **Slowest-turns ranking** (top 10 by duration + tool composition) — perfect UI surface for "which moments to look at first."

**Gaps**: no friction taxonomy, no LLM, no Cursor, no suggestions, output is print statements not structured data.

### accidentalrebel/claude-skill-session-retrospective (~8★)

A Claude Code skill (single `SKILL.md` + `get-session.sh`). Prompts Claude to produce a "blog-post-friendly" retro of the current session.

**What to lift**:
- The per-session report **template structure** for our human-readable output:
  ```
  # Session Retrospective: [Title]
  ## TL;DR
  ## What We Set Out To Do
  ## The Journey  (challenges, phases)
  ## Mistakes Made (And What I Learned)
  ## Techniques Worth Remembering
  ## Key Takeaways
  ```
- The "be specific (real error messages, file paths)" guideline for the LLM prompt.

**Gaps**: single-session only, no signal pre-extraction, no aggregate, no suggestions framed as CLAUDE.md edits.

### martinalderson/claude-log-cli (C# / .NET 10 AOT)

Pure browser/searcher (`sessions list/show/messages/prompts/search/tools`). No analysis. The CLI is built to feed the workflow in his blog post.

**What to lift from the blog post** (`martinalderson.com/posts/self-improving-claude-md-files/`): the verbatim baseline prompt that we should outperform:

> *"please search through my claude jsonl history files for this project, and analyse improvements to the current claude.md file. Note any times I get frustrated or any patterns of me asking the same thing between sessions"*

His approach is aggregate-scope, human-curated, no false-positive handling. Our LLM-enrichment pass should produce strictly better suggestions because we hand it pre-flagged friction segments rather than asking it to scan everything.

## Cross-OS Trace Sourcing (WSL host)

selfreflect runs in WSL2 but the user runs Claude Code and Cursor on the Windows host too. Both must be ingested. Confirmed by environment probe on 2026-05-12:

| Source | Path (resolved on this machine) | Verified |
|---|---|---|
| `claude-wsl` | `~/.claude/projects/**/*.jsonl` | 5 root sessions + many subagent files |
| `claude-win` | `/mnt/c/Users/<WIN_USER>/.claude/projects/**/*.jsonl` | 14 jsonl files |
| `cursor-win` (IDE) | `/mnt/c/Users/<WIN_USER>/AppData/Roaming/Cursor/User/globalStorage/state.vscdb` | **`cursorDiskKV` lives in globalStorage, not workspaceStorage** (workspace `state.vscdb`s only have UI/VSCode keys, no conversation data) |
| `cursor-wsl` (CLI) | `~/.cursor/chats/<chatId>/<agentId>/store.db` (one SQLite per session) | **mandatory**, not optional — user runs Cursor CLI (`cursor-agent`) on WSL; entirely different schema from the IDE |

### Detection commands

```bash
# Windows username (primary)
WIN_USER=$(cd /mnt/c && cmd.exe /c "echo %USERNAME%" 2>/dev/null | tr -d '\r')
# Fallback if cmd.exe is unavailable
WIN_USER=$(powershell.exe -NoProfile -Command "[Environment]::UserName" 2>/dev/null | tr -d '\r\n')
# Translate %USERPROFILE% to a WSL path
WIN_HOME=$(wslpath "$(cd /mnt/c && cmd.exe /c 'echo %USERPROFILE%' 2>/dev/null | tr -d '\r')")
```

`cd /mnt/c` before shelling out suppresses the *"UNC paths are not supported"* warning that cmd.exe emits when CWD is inside the WSL filesystem. CRLF stripping via `tr -d '\r'` is essential — Windows tools emit `\r\n` and unstripped values silently corrupt path comparisons.

### Glob pattern (important — revised from initial spec)

Both Claude roots contain **subagent transcripts** in `<session_uuid>/subagents/*.jsonl`. The ingest glob must be `**/*.jsonl`, not `*.jsonl`. Subagents are first-class trace material (about 80% of files in this user's tree by count); we tag them with the parent session in the normalized `events` table via `payload_json.parent_session_id` so a friction report can reference "subagent X spawned by Y returned no useful summary".

Real-world observation: project-path encoding like `-mnt-c-sporting` inside `~/.claude/projects/` shows Claude Code running in WSL with CWD on a Windows mount. Source tagging is by *where the JSONL lives* (which Claude install wrote it), not by the encoded CWD. So a `-mnt-c-foo` session inside WSL's `.claude/projects/` is `claude-wsl`.

### Cursor schemas (revised after probing real data 2026-05-12)

Both Cursor stores are content-addressable blob graphs but with very different access patterns:

**`cursor-win` (IDE) — `cursorDiskKV` in globalStorage**
- Single DB shared across ALL conversations: `AppData/Roaming/Cursor/User/globalStorage/state.vscdb`
- Workspace-level `state.vscdb` files (122 of them) only carry VSCode UI state (`ItemTable`); they are NOT the source of chat data and should be ignored for friction analysis.
- `cursorDiskKV` key conventions:
  - `agentKv:blob:<sha256>` — content blob (JSON message body)
  - `agentKv:bubbleCheckpoint:<conversationId>:<bubbleId>` — per-message index entry; group by `conversationId` to reconstruct a session.
- Reconstruct a conversation: SELECT all bubbleCheckpoints for one conversationId, parse each to find its blob reference, then fetch + decode that blob.

**`cursor-wsl` (CLI) — one SQLite per session**
- `~/.cursor/chats/<chatId>/<agentId>/store.db` — each `<agentId>` is a distinct session.
- Two tables:
  - `meta(key, value)` — single row; `value` is hex-encoded JSON containing `{agentId, latestRootBlobId, name, mode, createdAt}`.
  - `blobs(id, data)` — content-addressed; `id` is the SHA256 of `data`; `data` is JSON `{role: system|user|assistant|tool, content, id, providerOptions}`.
- Blob fields confirmed by enumerating 30 blobs in one session: only `role`, `content`, `id` (internal message id), `providerOptions`. Ordering by ingestion is by message-`id` or by timestamps inside `providerOptions`; the blob graph is otherwise flat (no explicit parent linkage in the JSON itself — root pointer is in `meta`).

Both feed the same normalized event schema. WSL CLI is the simpler of the two to parse; Windows IDE requires walking the bubbleCheckpoint → blob indirection.

### Cursor SQLite live-lock handling

Cursor's `state.vscdb` is a SQLite file with WAL journaling. When Cursor is running it holds an exclusive lock on the WAL. Open with read-only URI to avoid contention:

```python
conn = sqlite3.connect(
    f"file:{db_path}?mode=ro&immutable=1",
    uri=True,
)
```

If `mode=ro` still blocks (rare), fall back to copying the file to `/tmp/selfreflect/cursor-snapshot-<hash>.vscdb` and reading the copy. Don't fail silently.

### Source tagging in schema

`sessions.source` is a string column accepting one of: `claude-wsl`, `claude-win`, `cursor-wsl`, `cursor-win`. Cross-session aggregate queries default to `GROUP BY source` so reports surface per-source breakdowns. Filtering by source is `WHERE source IN (...)`.

### Config (`~/.selfreflect/config.toml`)

Auto-detected on first `selfreflect run`; user can override any root:

```toml
[sources.claude-wsl]
root = "~/.claude/projects"
enabled = true

[sources.claude-win]
root = "/mnt/c/Users/<WIN_USER>/.claude/projects"
enabled = true

[sources.cursor-win]
root = "/mnt/c/Users/<WIN_USER>/AppData/Roaming/Cursor/User/globalStorage/state.vscdb"
enabled = true

[sources.cursor-wsl]
root = "~/.cursor/chats"
enabled = true
```

## Taxonomy anchor: AgentErrorTaxonomy (arxiv 2509.25370)

Use as the primary category schema for the `signals.type` column. Cleaner than MAST (which is multi-agent oriented) and maps directly to our planned signals.

| Top-level | Subcategories | Our signals that map here |
|---|---|---|
| **Memory** | Context Length Exceeded · Information Loss · Hallucinated Memory | `cold_compaction`, `reread_loop`, `edit_without_read` (lifted from lucemia) |
| **Reflection** | Insufficient Analysis · Incorrect Attribution · Ineffective Correction | `hedge_density`, `reasoning_loop`, `self_admitted_error` (phrase lists from lucemia) |
| **Planning** | Suboptimal Strategy · Incomplete Decomposition · Constraint Violation | `grep_storm`, `subagent_waste`, `tool_overuse`, `replan_thrash` |
| **Action** | Incorrect Tool Selection · Misuse of Tool · Execution Failure | `tool_mismatch_*` (narrow detectors), `bash_misuse`, `tool_retry`, `permission_denial` |
| **System** | Tool Unavailability · Environmental Constraint · Malformed Input | `mcp_unavailable`, `permission_denial` (could go here too) |
| *(meta)* | — | `user_correction`, `frustration_marker`, `interrupt` — these aren't failures themselves but evidence of upstream failure; store as `evidence` linked to the inferred root cause |

Reference MAST (arxiv 2503.13657) as secondary; cite its `FM-3.4 Step Repetition` for our retry-loop signal and `FM-3.2 Hallucinated Task Completion` for premature-stop phrasing.

## Updated v1 signal catalog

Tier 1 (cheap heuristic, ship in week 1):

| Signal | Lifted? | Maps to taxonomy |
|---|---|---|
| `edit_without_read` | **lift from lucemia** (10-call lookback) | Memory · Information Loss |
| `reread_loop` (≥3 reads same path in 20 turns) | new | Memory · Information Loss |
| `hedge_density` | **lift phrase lists from lucemia** | Reflection · Insufficient Analysis |
| `reasoning_loop` | **lift phrase lists from lucemia** | Reflection · Ineffective Correction |
| `grep_storm` (≥3 Grep in 5 turns, diff patterns, no Read between) | new | Planning · Suboptimal Strategy |
| `tool_retry` (same tool + same args, both errored) | **build on tomatio's** per-tool error tracking | Action · Execution Failure |
| `user_correction` (regex on user msgs) | **lift word list from lucemia** | meta-evidence |
| `frustration_marker` | **lift word list from lucemia** | meta-evidence |
| `interrupt` (`[request interrupted` in user msg) | **lift detector from lucemia** | meta-evidence |
| `bash_misuse` (cat/sed/echo > when Read/Edit/Write was policy) | new | Action · Incorrect Tool Selection |

Tier 2 (week 2):

| Signal | Notes |
|---|---|
| `permission_denial` | needs schema for denial events; verify in actual JSONL |
| `tool_overuse` | "many tool calls preceding a turn that didn't depend on them" — LLM-judged appropriateness |
| `cold_compaction` | post-compaction re-read of pre-compaction files |
| `subagent_waste` | Agent call whose summary isn't referenced afterward |
| `tool_mismatch_search` | grep_storm fires AND a `semantic_search`-style MCP is configured |
| `replan_thrash` | TodoWrite called ≥3× with substantial rewrites |

Explicitly **dropping** the original "MCP gap" signal — strict configured-but-unused is wrong (you flagged this). Replaced with narrow `tool_mismatch_*` detectors that fire only when a specific anti-pattern co-occurs with a specific available tool.

## Lift summary (what to copy vs. extend)

**Copy directly** (with attribution + MIT license note):
- lucemia's JSONL parser inner loop (rec_type / content-block iteration)
- lucemia's phrase lists: reasoning-loop, simplest, premature-stop, self-error, frustration, positive, negative
- lucemia's `edit_without_read` 10-call lookback
- lucemia's empirical thresholds table (cite the GitHub issue)
- tomatio's adapter pattern + turn structure + per-tool error/duration tracking + skill-call detection
- accidentalrebel's per-session markdown template

**New, no prior art**:
- SQLite-backed normalized event store with incremental ingestion
- Cursor adapter (`workspaceStorage/*/state.vscdb`, `cursorDiskKV`)
- LLM enrichment pass with structured JSON output and AgentErrorTaxonomy categorization
- Per-friction-moment attribution (signal → turn index → surrounding context → root cause → suggestion)
- Cross-session aggregation queries (e.g. "tools most associated with retry")
- Auto-redaction before sending segments to Opus
- (Week 3+) CLAUDE.md-edit proposals as diffs, not prose

## Risks worth flagging now

1. **lucemia's phrase lists are tuned to one quality regression event.** The "simplest" / "should I continue" markers fire on natural language too. Plan to validate false-positive rate on our own sessions before trusting them.
2. **Stella Laurenzo's thresholds (>6 Read:Edit etc.) are point-in-time benchmarks.** They were calibrated during a regression. We should derive our own baselines from our own session history and treat the lucemia thresholds as one data point, not ground truth.
3. **tomatio's turn-boundary logic assumes Claude's current JSONL schema.** When Anthropic ships schema changes, this is the first thing that breaks. Pin a schema version and write a single contract test.
4. **Cursor schema drift is the highest-maintenance risk.** The four existing Cursor MCP servers (S2thend, jbdamask, vltansky, markelaugust74) all wrap the same `cursorDiskKV` table — read their code before we write our adapter, to see what's stable across versions.
5. **Hedge / sentiment counting is genuinely noisy.** "wrong" appears in legitimate code-review contexts ("the test expected the wrong value"). Treat tier-1 signals as candidate-generators for the LLM pass, not as standalone verdicts in reports.
6. **The "self-improving" framing has a credibility ceiling** unless suggestions land as concrete diffs. Pure prose reports will get skimmed and abandoned. Plan to ship CLAUDE.md-diff proposals by week 3.

## Decision

Anchor on AgentErrorTaxonomy, lift the heuristic layer from lucemia + tomatio, build the LLM-enrichment + Cursor adapter + per-moment attribution + SQLite + suggestion-delivery layers ourselves. Week-1 scope shrinks slightly because phrase-list signals are now copy-paste.

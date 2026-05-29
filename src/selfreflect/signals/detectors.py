"""Five tier-1 signal detectors:

- edit_without_read   (Memory · Information Loss)
- grep_storm          (Planning · Suboptimal Strategy)
- user_correction     (meta — evidence of upstream failure)
- tool_retry          (Action · Execution Failure)
- hedge_density       (Reflection · Insufficient Analysis)

Each detector is a function `(events: list[dict]) -> Iterable[Signal]`.
Operates on chronologically-ordered events of a single session.
"""
from __future__ import annotations

import re
from typing import Iterable

from .base import (
    CATEGORY_ACTION,
    CATEGORY_MEMORY,
    CATEGORY_META,
    CATEGORY_PLANNING,
    CATEGORY_REFLECTION,
    SEVERITY_HIGH,
    SEVERITY_INFO,
    SEVERITY_WARN,
    Signal,
)
from .phrases import (
    FRUSTRATION_WORDS,
    HEDGE_PHRASES,
    REASONING_LOOP_PHRASES,
)

# Module-level constants for clarity.
EDIT_LOOKBACK = 10        # tool calls
GREP_WINDOW = 5           # turns
GREP_MIN_COUNT = 3        # min consecutive Grep/Glob calls to flag a storm
HEDGE_DENSITY_THRESHOLD = 3.0   # markers per 100 words
HEDGE_MIN_WORDS = 50            # ignore very short assistant messages

REREAD_WINDOW_TURNS = 20  # window for reread_loop
REREAD_MIN_COUNT = 3      # ≥3 reads of same path within window

TOOL_OVERUSE_THRESHOLD = 10  # tool_calls per turn ≥ this AND short user prompt

USER_CORRECTION_RE = re.compile(
    r"^\s*(no\b|stop\b|don'?t\b|wrong\b|actually\b|that'?s not\b|instead\b)",
    re.IGNORECASE,
)

# Bash misuse patterns: cat/sed/awk/head/tail reading source files,
# or `echo ... > path` overwriting a file (Write tool should be used).
BASH_MISUSE_READ_RE = re.compile(
    r"\b(cat|sed|awk|head|tail)\s+\S+\.(py|md|json|yaml|yml|toml|js|ts|tsx|jsx|sql|sh|rs|go|java|cs|cpp|c|h|hpp)\b",
    re.IGNORECASE,
)
BASH_MISUSE_WRITE_RE = re.compile(
    # `echo "..." > path.ext` (quoted content + redirect to a path with extension).
    # Lookbehind (?<!\d) excludes 2>/1>/&> shell stream redirects which would
    # otherwise cause massive false positives on multi-line scripts.
    r'\becho\s+[\'"][^\'"\n]*[\'"]\s*(?<!\d)>\s*[^\s;|&]+\.[a-zA-Z]{1,5}\b',
    re.IGNORECASE,
)

EDITING_TOOLS = frozenset({"Edit", "Write", "NotebookEdit"})
SEARCH_TOOLS = frozenset({"Grep", "Glob"})

# system_msg subtype that marks a context compaction boundary.
COMPACT_BOUNDARY_SUBTYPE = "compact_boundary"


# --------------------------------------------------------------------------- #
# edit_without_read                                                            #
# --------------------------------------------------------------------------- #
def detect_edit_without_read(events: list[dict]) -> Iterable[Signal]:
    """For each Edit/Write of a file_path, check the preceding EDIT_LOOKBACK tool_calls
    for a Read of the same path. If absent, emit a signal.

    Lifted from lucemia/claude-session-analyzer (MIT — see NOTICE).
    """
    tool_calls = [e for e in events if e["event_type"] == "tool_call"]
    for i, e in enumerate(tool_calls):
        name = e["payload"].get("name")
        path = e["payload"].get("file_path")
        if name not in EDITING_TOOLS or not path:
            continue
        window = tool_calls[max(0, i - EDIT_LOOKBACK):i]
        found_read = any(
            w["payload"].get("name") == "Read" and w["payload"].get("file_path") == path
            for w in window
        )
        if not found_read:
            yield Signal(
                session_id="",
                type="edit_without_read",
                category=CATEGORY_MEMORY,
                turn_index=e["turn_index"],
                severity=SEVERITY_WARN,
                evidence={
                    "tool": name,
                    "file_path": path,
                    "event_id": e["id"],
                    "lookback": EDIT_LOOKBACK,
                },
            )


# --------------------------------------------------------------------------- #
# grep_storm                                                                   #
# --------------------------------------------------------------------------- #
def detect_grep_storm(events: list[dict]) -> Iterable[Signal]:
    """≥GREP_MIN_COUNT search-tool calls within GREP_WINDOW turns, with distinct
    input hashes and no Read tool call between them. Emit at the first call in
    the storm."""
    tool_calls = [e for e in events if e["event_type"] == "tool_call"]
    flagged: set[int] = set()  # avoid emitting overlapping storms

    for i, e in enumerate(tool_calls):
        if i in flagged:
            continue
        if e["payload"].get("name") not in SEARCH_TOOLS:
            continue
        start_turn = e["turn_index"]
        seen_hashes = {e["payload"].get("input_hash")}
        member_ids = [e["id"]]
        member_indexes = [i]
        for j in range(i + 1, len(tool_calls)):
            f = tool_calls[j]
            if f["turn_index"] - start_turn > GREP_WINDOW:
                break
            name = f["payload"].get("name")
            if name == "Read":
                # A Read between search calls means progress — break the storm.
                break
            if name in SEARCH_TOOLS:
                h = f["payload"].get("input_hash")
                if h not in seen_hashes:
                    seen_hashes.add(h)
                    member_ids.append(f["id"])
                    member_indexes.append(j)
        if len(member_ids) >= GREP_MIN_COUNT:
            flagged.update(member_indexes)
            yield Signal(
                session_id="",
                type="grep_storm",
                category=CATEGORY_PLANNING,
                turn_index=start_turn,
                severity=SEVERITY_WARN,
                evidence={
                    "count": len(member_ids),
                    "window_turns": GREP_WINDOW,
                    "first_event_id": e["id"],
                    "member_event_ids": member_ids,
                    "distinct_patterns": len(seen_hashes),
                },
            )


# --------------------------------------------------------------------------- #
# user_correction                                                              #
# --------------------------------------------------------------------------- #
def detect_user_correction(events: list[dict]) -> Iterable[Signal]:
    """User message starting with no/stop/don't/wrong/actually/instead/that's not.

    Anchored at start to avoid false positives ("no wait, the test expected wrong value").
    """
    for e in events:
        if e["event_type"] != "user_msg":
            continue
        text = e["payload"].get("text", "")
        if USER_CORRECTION_RE.search(text):
            yield Signal(
                session_id="",
                type="user_correction",
                category=CATEGORY_META,
                turn_index=e["turn_index"],
                severity=SEVERITY_HIGH,
                evidence={
                    "event_id": e["id"],
                    "text_preview": text[:200],
                },
            )


# --------------------------------------------------------------------------- #
# tool_retry                                                                   #
# --------------------------------------------------------------------------- #
def detect_tool_retry(events: list[dict]) -> Iterable[Signal]:
    """Two consecutive same-tool calls with identical input_hash, where both
    resulted in tool_result.is_error=true.

    We pair each tool_call with the next tool_result for the same tool_use_id.
    """
    # Map tool_use_id -> is_error from tool_result events.
    error_by_id: dict[str, bool] = {}
    for e in events:
        if e["event_type"] == "tool_result":
            tid = e["payload"].get("tool_use_id")
            if tid:
                error_by_id[tid] = bool(e["payload"].get("is_error", False))

    tool_calls = [e for e in events if e["event_type"] == "tool_call"]
    for prev, curr in zip(tool_calls, tool_calls[1:]):
        if prev["payload"].get("name") != curr["payload"].get("name"):
            continue
        if prev["payload"].get("input_hash") != curr["payload"].get("input_hash"):
            continue
        prev_err = error_by_id.get(prev["payload"].get("tool_use_id"), False)
        curr_err = error_by_id.get(curr["payload"].get("tool_use_id"), False)
        if prev_err and curr_err:
            yield Signal(
                session_id="",
                type="tool_retry",
                category=CATEGORY_ACTION,
                turn_index=curr["turn_index"],
                severity=SEVERITY_HIGH,
                evidence={
                    "tool": curr["payload"].get("name"),
                    "prev_event_id": prev["id"],
                    "curr_event_id": curr["id"],
                    "input_hash": curr["payload"].get("input_hash"),
                },
            )


# --------------------------------------------------------------------------- #
# hedge_density                                                                #
# --------------------------------------------------------------------------- #
def _count_hedges(text: str) -> int:
    lower = text.lower()
    return sum(lower.count(p) for p in HEDGE_PHRASES)


def detect_hedge_density(events: list[dict]) -> Iterable[Signal]:
    """Assistant messages with hedge-phrase density above HEDGE_DENSITY_THRESHOLD
    per 100 words (after filtering very short messages)."""
    for e in events:
        if e["event_type"] != "assistant_msg":
            continue
        text = e["payload"].get("text", "")
        word_count = len(text.split())
        if word_count < HEDGE_MIN_WORDS:
            continue
        hedges = _count_hedges(text)
        density = hedges / word_count * 100
        if density >= HEDGE_DENSITY_THRESHOLD:
            yield Signal(
                session_id="",
                type="hedge_density",
                category=CATEGORY_REFLECTION,
                turn_index=e["turn_index"],
                severity=SEVERITY_INFO if density < 5 else SEVERITY_WARN,
                evidence={
                    "event_id": e["id"],
                    "hedges": hedges,
                    "words": word_count,
                    "density_per_100": round(density, 2),
                    "text_preview": text[:300],
                },
            )


# --------------------------------------------------------------------------- #
# reread_loop (Memory · Information Loss)                                      #
# --------------------------------------------------------------------------- #
def detect_reread_loop(events: list[dict]) -> Iterable[Signal]:
    """≥REREAD_MIN_COUNT Read calls of the same file_path within REREAD_WINDOW_TURNS turns.

    Indicates the model forgot what was in the file and re-read it instead of using
    its prior context. Emits one signal per file_path (at the first re-read).
    """
    reads = [
        e for e in events
        if e["event_type"] == "tool_call"
        and e["payload"].get("name") == "Read"
        and e["payload"].get("file_path")
    ]
    by_path: dict[str, list[tuple[int, int]]] = {}
    for r in reads:
        by_path.setdefault(r["payload"]["file_path"], []).append((r["turn_index"], r["id"]))
    for path, occurrences in by_path.items():
        if len(occurrences) < REREAD_MIN_COUNT:
            continue
        for i in range(len(occurrences) - REREAD_MIN_COUNT + 1):
            window = occurrences[i:i + REREAD_MIN_COUNT]
            if window[-1][0] - window[0][0] <= REREAD_WINDOW_TURNS:
                yield Signal(
                    session_id="",
                    type="reread_loop",
                    category=CATEGORY_MEMORY,
                    turn_index=window[0][0],
                    severity=SEVERITY_WARN,
                    evidence={
                        "file_path": path,
                        "count": len(occurrences),
                        "first_event_id": window[0][1],
                        "window_first_turn": window[0][0],
                        "window_last_turn": window[-1][0],
                    },
                )
                break  # one signal per path


# --------------------------------------------------------------------------- #
# bash_misuse (Action · Incorrect Tool Selection)                              #
# --------------------------------------------------------------------------- #
def detect_bash_misuse(events: list[dict]) -> Iterable[Signal]:
    """Bash used for cat/sed/awk/head/tail of source files, or `echo > file`,
    when Read/Edit/Write was the proper tool."""
    for e in events:
        if e["event_type"] != "tool_call":
            continue
        if e["payload"].get("name") != "Bash":
            continue
        cmd = e["payload"].get("input_preview") or ""
        if BASH_MISUSE_READ_RE.search(cmd):
            yield Signal(
                session_id="", type="bash_misuse", category=CATEGORY_ACTION,
                turn_index=e["turn_index"], severity=SEVERITY_INFO,
                evidence={"event_id": e["id"], "pattern": "read-via-bash",
                          "cmd_preview": cmd[:200]},
            )
        elif BASH_MISUSE_WRITE_RE.search(cmd):
            yield Signal(
                session_id="", type="bash_misuse", category=CATEGORY_ACTION,
                turn_index=e["turn_index"], severity=SEVERITY_WARN,
                evidence={"event_id": e["id"], "pattern": "write-via-echo",
                          "cmd_preview": cmd[:200]},
            )


# --------------------------------------------------------------------------- #
# interrupt (meta — evidence of upstream failure)                              #
# --------------------------------------------------------------------------- #
def detect_interrupt(events: list[dict]) -> Iterable[Signal]:
    """Emit a signal for every ingested interrupt event."""
    for e in events:
        if e["event_type"] == "interrupt":
            yield Signal(
                session_id="", type="interrupt", category=CATEGORY_META,
                turn_index=e["turn_index"], severity=SEVERITY_HIGH,
                evidence={"event_id": e["id"], "text_preview": e["payload"].get("text", "")[:200]},
            )


# --------------------------------------------------------------------------- #
# frustration_marker (meta — evidence of frustration)                          #
# --------------------------------------------------------------------------- #
def detect_frustration_marker(events: list[dict]) -> Iterable[Signal]:
    """User message contains any FRUSTRATION_WORDS — broader than user_correction.

    Substring match (not anchored). Lifted from lucemia's frustration_words list
    (MIT — see NOTICE).
    """
    for e in events:
        if e["event_type"] != "user_msg":
            continue
        text = e["payload"].get("text", "")
        text_lower = text.lower()
        matches = [w for w in FRUSTRATION_WORDS if w in text_lower]
        if matches:
            yield Signal(
                session_id="", type="frustration_marker", category=CATEGORY_META,
                turn_index=e["turn_index"], severity=SEVERITY_WARN,
                evidence={
                    "event_id": e["id"],
                    "matches": matches[:5],
                    "text_preview": text[:200],
                },
            )


# --------------------------------------------------------------------------- #
# reasoning_loop (Reflection · Ineffective Correction)                         #
# --------------------------------------------------------------------------- #
def detect_reasoning_loop(events: list[dict]) -> Iterable[Signal]:
    """Assistant text containing reasoning_loop phrases ('oh wait', 'actually,', etc).

    Fires on ANY occurrence (lower bar than hedge_density's threshold). Lifted phrases
    from lucemia (MIT — see NOTICE).
    """
    for e in events:
        if e["event_type"] != "assistant_msg":
            continue
        text = e["payload"].get("text", "")
        text_lower = text.lower()
        hits = [p for p in REASONING_LOOP_PHRASES if p in text_lower]
        if hits:
            yield Signal(
                session_id="", type="reasoning_loop", category=CATEGORY_REFLECTION,
                turn_index=e["turn_index"], severity=SEVERITY_INFO,
                evidence={
                    "event_id": e["id"],
                    "phrases": hits[:5],
                    "text_preview": text[:300],
                },
            )


# --------------------------------------------------------------------------- #
# tool_overuse (Planning · Suboptimal Strategy)  [tier-2]                      #
# --------------------------------------------------------------------------- #
def detect_tool_overuse(events: list[dict]) -> Iterable[Signal]:
    """A turn with ≥TOOL_OVERUSE_THRESHOLD tool_calls AND a short user prompt (<80 chars).

    Heuristic candidate-generator: the LLM enrichment step decides whether the tool
    flurry was proportionate to the actual request.
    """
    # Group events by turn_index.
    by_turn: dict[int, list[dict]] = {}
    for e in events:
        by_turn.setdefault(e["turn_index"], []).append(e)
    for ti, turn_events in by_turn.items():
        n_calls = sum(1 for e in turn_events if e["event_type"] == "tool_call")
        if n_calls < TOOL_OVERUSE_THRESHOLD:
            continue
        user_msgs = [e for e in turn_events if e["event_type"] == "user_msg"]
        if not user_msgs:
            continue
        user_text = user_msgs[0]["payload"].get("text", "")
        if len(user_text) >= 80:
            continue
        yield Signal(
            session_id="", type="tool_overuse", category=CATEGORY_PLANNING,
            turn_index=ti, severity=SEVERITY_INFO,
            evidence={
                "tool_calls": n_calls,
                "user_msg_chars": len(user_text),
                "user_msg_preview": user_text[:120],
            },
        )


# --------------------------------------------------------------------------- #
# permission_denial (Action · Misuse of Tool)  [tier-2]                        #
# --------------------------------------------------------------------------- #
PERMISSION_DENIAL_PATTERNS = (
    "user rejected", "permission denied", "tool use was rejected",
    "user declined", "request interrupted by user",
)


def detect_permission_denial(events: list[dict]) -> Iterable[Signal]:
    """A tool_result whose output matches a permission-denial pattern.

    Fires per denial. Often co-occurs with `interrupt`; the LLM enrichment
    will classify whether this is friction or appropriate user intervention.
    """
    for e in events:
        if e["event_type"] != "tool_result":
            continue
        output = (e["payload"].get("output_preview") or "").lower()
        if not output:
            continue
        matches = [p for p in PERMISSION_DENIAL_PATTERNS if p in output]
        if matches:
            yield Signal(
                session_id="", type="permission_denial", category=CATEGORY_ACTION,
                turn_index=e["turn_index"], severity=SEVERITY_HIGH,
                evidence={
                    "event_id": e["id"],
                    "tool_use_id": e["payload"].get("tool_use_id", ""),
                    "patterns": matches[:3],
                    "output_preview": e["payload"].get("output_preview", "")[:200],
                },
            )


# --------------------------------------------------------------------------- #
# cold_compaction (Memory · Information Loss)  [tier-2]                        #
# --------------------------------------------------------------------------- #
def detect_cold_compaction(events: list[dict]) -> Iterable[Signal]:
    """A `compact_boundary` system event followed by re-reading of files that were
    Read in the pre-compaction window. Indicates compaction lost important context.
    """
    # Collect compaction boundary turn indexes.
    boundaries = [
        e for e in events
        if e["event_type"] == "system_msg"
        and e["payload"].get("subtype") == COMPACT_BOUNDARY_SUBTYPE
    ]
    if not boundaries:
        return
    # For each boundary, look at file_paths Read before (within 30 turns prior)
    # and Read again after (within 20 turns post). Overlap = cold-compaction.
    pre_reads_by_path: dict = {}
    for e in events:
        if e["event_type"] != "tool_call" or e["payload"].get("name") != "Read":
            continue
        path = e["payload"].get("file_path")
        if not path:
            continue
        pre_reads_by_path.setdefault(path, []).append(e["turn_index"])
    for boundary in boundaries:
        bturn = boundary["turn_index"]
        for path, turns in pre_reads_by_path.items():
            pre = [t for t in turns if bturn - 30 <= t < bturn]
            post = [t for t in turns if bturn < t <= bturn + 20]
            if pre and post:
                yield Signal(
                    session_id="", type="cold_compaction", category=CATEGORY_MEMORY,
                    turn_index=bturn, severity=SEVERITY_WARN,
                    evidence={
                        "compaction_turn": bturn,
                        "file_path": path,
                        "pre_compaction_reads": len(pre),
                        "post_compaction_reads": len(post),
                    },
                )


# --------------------------------------------------------------------------- #
# Registry                                                                     #
# --------------------------------------------------------------------------- #
DETECTORS = (
    # Tier-1
    ("edit_without_read", detect_edit_without_read),
    ("grep_storm", detect_grep_storm),
    ("user_correction", detect_user_correction),
    ("tool_retry", detect_tool_retry),
    ("hedge_density", detect_hedge_density),
    ("reread_loop", detect_reread_loop),
    ("bash_misuse", detect_bash_misuse),
    ("interrupt", detect_interrupt),
    ("frustration_marker", detect_frustration_marker),
    ("reasoning_loop", detect_reasoning_loop),
    # Tier-2
    ("tool_overuse", detect_tool_overuse),
    ("cold_compaction", detect_cold_compaction),
    ("permission_denial", detect_permission_denial),
)

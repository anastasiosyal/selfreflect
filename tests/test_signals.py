"""Unit tests for the five tier-1 signal detectors."""
from __future__ import annotations

from selfreflect.signals.detectors import (
    DETECTORS,
    detect_bash_misuse,
    detect_cold_compaction,
    detect_edit_without_read,
    detect_frustration_marker,
    detect_grep_storm,
    detect_hedge_density,
    detect_interrupt,
    detect_permission_denial,
    detect_reasoning_loop,
    detect_reread_loop,
    detect_tool_overuse,
    detect_tool_retry,
    detect_user_correction,
)


def mk(event_type, turn_index, payload, event_id=None):
    return {
        "id": event_id if event_id is not None else turn_index * 1000,
        "ts": "2026-01-01T00:00:00Z",
        "turn_index": turn_index,
        "event_type": event_type,
        "payload": payload,
    }


# --------------------------------------------------------------------------- #
# edit_without_read                                                            #
# --------------------------------------------------------------------------- #
def test_edit_without_read_fires_when_no_prior_read():
    events = [
        mk("tool_call", 1, {"name": "Edit", "file_path": "/x.py"}, event_id=1),
    ]
    sigs = list(detect_edit_without_read(events))
    assert len(sigs) == 1
    assert sigs[0].type == "edit_without_read"
    assert sigs[0].evidence["file_path"] == "/x.py"


def test_edit_without_read_silent_when_read_precedes():
    events = [
        mk("tool_call", 1, {"name": "Read", "file_path": "/x.py"}, event_id=1),
        mk("tool_call", 1, {"name": "Edit", "file_path": "/x.py"}, event_id=2),
    ]
    sigs = list(detect_edit_without_read(events))
    assert sigs == []


def test_edit_without_read_silent_for_other_paths():
    events = [
        mk("tool_call", 1, {"name": "Read", "file_path": "/other.py"}, event_id=1),
        mk("tool_call", 1, {"name": "Edit", "file_path": "/x.py"}, event_id=2),
    ]
    sigs = list(detect_edit_without_read(events))
    assert len(sigs) == 1


def test_edit_without_read_window_is_10():
    # 11 intervening Bash calls — Read should fall outside window.
    events = [mk("tool_call", 1, {"name": "Read", "file_path": "/x.py"}, event_id=1)]
    for i in range(11):
        events.append(mk("tool_call", 1, {"name": "Bash", "file_path": None}, event_id=10 + i))
    events.append(mk("tool_call", 1, {"name": "Edit", "file_path": "/x.py"}, event_id=100))
    sigs = list(detect_edit_without_read(events))
    assert len(sigs) == 1  # Read fell outside the 10-call window


# --------------------------------------------------------------------------- #
# grep_storm                                                                   #
# --------------------------------------------------------------------------- #
def test_grep_storm_fires_on_three_distinct_greps():
    events = [
        mk("tool_call", 1, {"name": "Grep", "input_hash": "h1"}, event_id=1),
        mk("tool_call", 1, {"name": "Grep", "input_hash": "h2"}, event_id=2),
        mk("tool_call", 2, {"name": "Grep", "input_hash": "h3"}, event_id=3),
    ]
    sigs = list(detect_grep_storm(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["count"] == 3


def test_grep_storm_silent_on_same_pattern_repeated():
    events = [
        mk("tool_call", 1, {"name": "Grep", "input_hash": "h1"}, event_id=1),
        mk("tool_call", 1, {"name": "Grep", "input_hash": "h1"}, event_id=2),
        mk("tool_call", 2, {"name": "Grep", "input_hash": "h1"}, event_id=3),
    ]
    sigs = list(detect_grep_storm(events))
    assert sigs == []


def test_grep_storm_silent_when_read_intervenes():
    events = [
        mk("tool_call", 1, {"name": "Grep", "input_hash": "h1"}, event_id=1),
        mk("tool_call", 1, {"name": "Read", "file_path": "/x"}, event_id=2),
        mk("tool_call", 2, {"name": "Grep", "input_hash": "h2"}, event_id=3),
        mk("tool_call", 2, {"name": "Grep", "input_hash": "h3"}, event_id=4),
    ]
    sigs = list(detect_grep_storm(events))
    assert sigs == []


# --------------------------------------------------------------------------- #
# user_correction                                                              #
# --------------------------------------------------------------------------- #
def test_user_correction_fires_on_negation_starters():
    for prefix in ("no, that's wrong", "Stop doing that", "Don't change", "Wrong file", "Actually use foo", "Instead try bar", "That's not right"):
        events = [mk("user_msg", 1, {"text": prefix})]
        sigs = list(detect_user_correction(events))
        assert len(sigs) == 1, f"failed on prefix: {prefix!r}"


def test_user_correction_silent_on_mid_sentence_negation():
    # Anchored — shouldn't fire when "no" appears mid-sentence.
    events = [mk("user_msg", 1, {"text": "yes, I want no errors at all"})]
    sigs = list(detect_user_correction(events))
    assert sigs == []


def test_user_correction_silent_on_assistant_msg():
    events = [mk("assistant_msg", 1, {"text": "No, that's wrong"})]
    sigs = list(detect_user_correction(events))
    assert sigs == []


# --------------------------------------------------------------------------- #
# tool_retry                                                                   #
# --------------------------------------------------------------------------- #
def test_tool_retry_fires_when_same_args_both_error():
    events = [
        mk("tool_call", 1, {"name": "Bash", "input_hash": "h1", "tool_use_id": "a"}, event_id=1),
        mk("tool_result", 1, {"tool_use_id": "a", "is_error": True}, event_id=2),
        mk("tool_call", 1, {"name": "Bash", "input_hash": "h1", "tool_use_id": "b"}, event_id=3),
        mk("tool_result", 1, {"tool_use_id": "b", "is_error": True}, event_id=4),
    ]
    sigs = list(detect_tool_retry(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["tool"] == "Bash"


def test_tool_retry_silent_when_args_differ():
    events = [
        mk("tool_call", 1, {"name": "Bash", "input_hash": "h1", "tool_use_id": "a"}, event_id=1),
        mk("tool_result", 1, {"tool_use_id": "a", "is_error": True}, event_id=2),
        mk("tool_call", 1, {"name": "Bash", "input_hash": "h2", "tool_use_id": "b"}, event_id=3),
        mk("tool_result", 1, {"tool_use_id": "b", "is_error": True}, event_id=4),
    ]
    sigs = list(detect_tool_retry(events))
    assert sigs == []


def test_tool_retry_silent_when_one_succeeds():
    events = [
        mk("tool_call", 1, {"name": "Bash", "input_hash": "h1", "tool_use_id": "a"}, event_id=1),
        mk("tool_result", 1, {"tool_use_id": "a", "is_error": False}, event_id=2),
        mk("tool_call", 1, {"name": "Bash", "input_hash": "h1", "tool_use_id": "b"}, event_id=3),
        mk("tool_result", 1, {"tool_use_id": "b", "is_error": True}, event_id=4),
    ]
    sigs = list(detect_tool_retry(events))
    assert sigs == []


# --------------------------------------------------------------------------- #
# hedge_density                                                                #
# --------------------------------------------------------------------------- #
def test_hedge_density_fires_above_threshold():
    text = (
        "Let me reconsider this approach. "
        "Actually, I think the simplest fix would work here. "
        "Hmm, actually, let me reconsider — "
    ) * 3  # repeat to make it long enough
    # Pad to ≥50 words.
    text += " word " * 100
    events = [mk("assistant_msg", 1, {"text": text})]
    sigs = list(detect_hedge_density(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["density_per_100"] > 0


def test_hedge_density_silent_on_short_message():
    events = [mk("assistant_msg", 1, {"text": "actually, let me reconsider"})]
    sigs = list(detect_hedge_density(events))
    assert sigs == []


def test_hedge_density_silent_on_clean_long_message():
    text = " ".join(["clean"] * 200)
    events = [mk("assistant_msg", 1, {"text": text})]
    sigs = list(detect_hedge_density(events))
    assert sigs == []


# --------------------------------------------------------------------------- #
# reread_loop                                                                  #
# --------------------------------------------------------------------------- #
def test_reread_loop_fires_on_three_reads_same_path():
    events = [
        mk("tool_call", 1, {"name": "Read", "file_path": "/x.py"}, event_id=1),
        mk("tool_call", 5, {"name": "Read", "file_path": "/x.py"}, event_id=2),
        mk("tool_call", 8, {"name": "Read", "file_path": "/x.py"}, event_id=3),
    ]
    sigs = list(detect_reread_loop(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["file_path"] == "/x.py"
    assert sigs[0].evidence["count"] == 3


def test_reread_loop_silent_on_distant_reads():
    events = [
        mk("tool_call", 1, {"name": "Read", "file_path": "/x.py"}, event_id=1),
        mk("tool_call", 25, {"name": "Read", "file_path": "/x.py"}, event_id=2),
        mk("tool_call", 50, {"name": "Read", "file_path": "/x.py"}, event_id=3),
    ]
    sigs = list(detect_reread_loop(events))
    assert sigs == []  # outside 20-turn window


def test_reread_loop_one_signal_per_path():
    """Even when many windows overlap, emit one signal per file."""
    events = [
        mk("tool_call", t, {"name": "Read", "file_path": "/x.py"}, event_id=t)
        for t in range(1, 8)
    ]
    sigs = list(detect_reread_loop(events))
    assert len(sigs) == 1


# --------------------------------------------------------------------------- #
# bash_misuse                                                                  #
# --------------------------------------------------------------------------- #
def test_bash_misuse_cat_source_file():
    events = [mk("tool_call", 1, {"name": "Bash", "input_preview": "cat foo.py"})]
    sigs = list(detect_bash_misuse(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["pattern"] == "read-via-bash"


def test_bash_misuse_echo_redirect():
    events = [mk("tool_call", 1, {"name": "Bash",
                                  "input_preview": 'echo "def hello(): pass" > foo.py'})]
    sigs = list(detect_bash_misuse(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["pattern"] == "write-via-echo"


def test_bash_misuse_silent_on_legitimate_bash():
    for cmd in (
        "ls -la", "git status", "npm install", "python script.py",
        # False-positive regressions: multi-line scripts with stderr redirects.
        'echo "===" ; ls $HOME 2>/dev/null',
        "echo header; command 2>&1 | grep error",
        "podman version 2>&1 ; echo done",
        "command 2>/dev/null > /dev/null",
    ):
        events = [mk("tool_call", 1, {"name": "Bash", "input_preview": cmd})]
        assert list(detect_bash_misuse(events)) == [], f"false positive on: {cmd!r}"


def test_bash_misuse_silent_on_non_bash():
    events = [mk("tool_call", 1, {"name": "Read", "input_preview": "cat foo.py"})]
    assert list(detect_bash_misuse(events)) == []


# --------------------------------------------------------------------------- #
# interrupt                                                                    #
# --------------------------------------------------------------------------- #
def test_interrupt_fires_on_interrupt_event():
    events = [mk("interrupt", 3, {"text": "[Request interrupted]"})]
    sigs = list(detect_interrupt(events))
    assert len(sigs) == 1
    assert sigs[0].turn_index == 3


def test_interrupt_silent_on_other_events():
    events = [mk("user_msg", 1, {"text": "[Request interrupted]"})]
    assert list(detect_interrupt(events)) == []


# --------------------------------------------------------------------------- #
# frustration_marker                                                           #
# --------------------------------------------------------------------------- #
def test_frustration_marker_fires_on_frustration_word():
    events = [mk("user_msg", 1, {"text": "this is terrible, broken everywhere"})]
    sigs = list(detect_frustration_marker(events))
    assert len(sigs) == 1
    assert "terrible" in sigs[0].evidence["matches"]
    assert "broken" in sigs[0].evidence["matches"]


def test_frustration_marker_silent_on_neutral_text():
    events = [mk("user_msg", 1, {"text": "please add a hello function"})]
    assert list(detect_frustration_marker(events)) == []


# --------------------------------------------------------------------------- #
# reasoning_loop                                                               #
# --------------------------------------------------------------------------- #
def test_reasoning_loop_fires_on_reasoning_phrase():
    events = [mk("assistant_msg", 1, {"text": "Let me try this... oh wait, that's wrong."})]
    sigs = list(detect_reasoning_loop(events))
    assert len(sigs) == 1
    assert "oh wait" in sigs[0].evidence["phrases"]


def test_reasoning_loop_silent_on_clean_text():
    events = [mk("assistant_msg", 1, {"text": "I'll add the function as requested."})]
    assert list(detect_reasoning_loop(events)) == []


# --------------------------------------------------------------------------- #
# tool_overuse                                                                 #
# --------------------------------------------------------------------------- #
def test_tool_overuse_fires_on_short_prompt_with_many_calls():
    events = [mk("user_msg", 1, {"text": "fix it"})]
    events.extend(
        mk("tool_call", 1, {"name": "Bash", "input_preview": "ls"}, event_id=10 + i)
        for i in range(12)
    )
    sigs = list(detect_tool_overuse(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["tool_calls"] == 12


def test_tool_overuse_silent_on_long_prompt():
    events = [mk("user_msg", 1, {"text": "x" * 200})]
    events.extend(
        mk("tool_call", 1, {"name": "Bash", "input_preview": "ls"}, event_id=10 + i)
        for i in range(12)
    )
    assert list(detect_tool_overuse(events)) == []


def test_tool_overuse_silent_under_threshold():
    events = [mk("user_msg", 1, {"text": "fix it"})]
    events.extend(
        mk("tool_call", 1, {"name": "Bash", "input_preview": "ls"}, event_id=10 + i)
        for i in range(5)
    )
    assert list(detect_tool_overuse(events)) == []


# --------------------------------------------------------------------------- #
# cold_compaction                                                              #
# --------------------------------------------------------------------------- #
def test_cold_compaction_fires_on_read_before_and_after_boundary():
    events = [
        mk("tool_call", 5, {"name": "Read", "file_path": "/x.py"}, event_id=1),
        mk("system_msg", 10, {"subtype": "compact_boundary"}, event_id=2),
        mk("tool_call", 15, {"name": "Read", "file_path": "/x.py"}, event_id=3),
    ]
    sigs = list(detect_cold_compaction(events))
    assert len(sigs) == 1
    assert sigs[0].evidence["file_path"] == "/x.py"


def test_cold_compaction_silent_no_boundary():
    events = [
        mk("tool_call", 5, {"name": "Read", "file_path": "/x.py"}, event_id=1),
        mk("tool_call", 15, {"name": "Read", "file_path": "/x.py"}, event_id=2),
    ]
    assert list(detect_cold_compaction(events)) == []


# --------------------------------------------------------------------------- #
# Registry                                                                     #
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# permission_denial                                                            #
# --------------------------------------------------------------------------- #
def test_permission_denial_fires_on_rejection_text():
    events = [mk("tool_result", 1, {
        "output_preview": "User rejected the tool use",
        "is_error": True, "tool_use_id": "t1",
    })]
    sigs = list(detect_permission_denial(events))
    assert len(sigs) == 1
    assert "user rejected" in sigs[0].evidence["patterns"]


def test_permission_denial_silent_on_neutral_output():
    events = [mk("tool_result", 1, {
        "output_preview": "File modified", "tool_use_id": "t1",
    })]
    assert list(detect_permission_denial(events)) == []


def test_registry_lists_all_detectors():
    names = [n for n, _ in DETECTORS]
    assert set(names) == {
        "edit_without_read", "grep_storm", "user_correction",
        "tool_retry", "hedge_density",
        "reread_loop", "bash_misuse", "interrupt",
        "frustration_marker", "reasoning_loop",
        "tool_overuse", "cold_compaction", "permission_denial",
    }

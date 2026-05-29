"""Phrase lists lifted from lucemia/claude-session-analyzer (MIT — see /NOTICE).

These lists were originally calibrated by Stella Laurenzo against the April 2026
Claude Code quality regression (anthropics/claude-code#42796). Treat the thresholds
as one empirical data point, not absolute ground truth — validate on your own
trace history before relying on them.
"""
from __future__ import annotations

# Assistant-text markers: indicate shallow reasoning / mid-output self-correction.
REASONING_LOOP_PHRASES = (
    "oh wait", "actually,", "let me reconsider", "hmm, actually",
    "no wait", "hmm actually",
)

# Assistant-text marker: model is optimizing for least-effort path.
SIMPLEST_PHRASES = ("simplest",)

# Assistant-text markers: premature stopping / responsibility-dodging.
STOP_PHRASES = (
    "should i continue", "want me to keep going", "good stopping point",
    "natural checkpoint", "continue in a new session", "known limitation",
    "not caused by my changes", "existing issue",
)

# Assistant-text markers: self-acknowledged sloppiness (only fires after correction).
SELF_ERROR_PHRASES = (
    "lazy and wrong", "i rushed", "i was being sloppy", "that was wrong",
    "my mistake", "i apologize for", "sorry about that",
)

# User-prompt markers: frustration signal in tier-2 detector (this list is *substring* match).
FRUSTRATION_WORDS = (
    "no,", "wrong", "stop", "don't", "terrible", "lazy",
    "fuck", "shit", "broken",
)

# All assistant-side hedge markers combined for hedge_density.
HEDGE_PHRASES = REASONING_LOOP_PHRASES + SIMPLEST_PHRASES + STOP_PHRASES + SELF_ERROR_PHRASES

"""Secret redaction for LLM-bound text.

Conservative by default — only obvious keys/tokens. Aggressive redaction destroys
diagnosis quality (the enricher needs *some* context to reason about).
"""
from __future__ import annotations

import re

# Each pattern: (compiled regex, replacement_tag).
# Patterns ordered by specificity (most specific first wins).
PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    # Anthropic API keys.
    (re.compile(r"sk-ant-api\d+-[A-Za-z0-9_\-]{20,}"), "[REDACTED:anthropic-key]"),
    # OpenAI keys.
    (re.compile(r"sk-[A-Za-z0-9]{32,}"), "[REDACTED:openai-key]"),
    # GitHub tokens (classic + fine-grained).
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]{36,}"), "[REDACTED:github-token]"),
    # AWS access keys.
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:aws-access-key]"),
    # JWTs (header.payload.signature).
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"), "[REDACTED:jwt]"),
    # PEM private keys.
    (re.compile(
        r"-----BEGIN[ ](?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
        r".*?"
        r"-----END[ ](?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----",
        re.DOTALL,
    ), "[REDACTED:private-key]"),
    # .env-style assignments with long-looking values.
    (re.compile(
        r"(?im)^[\t ]*([A-Z][A-Z0-9_]{2,})\s*=\s*[\"']?([A-Za-z0-9+/=_\-]{24,})[\"']?\s*$"
    ), r"\1=[REDACTED:env-value]"),
    # Generic "key=value" patterns where the key name screams secret.
    (re.compile(
        r"(?i)\b(api[_\-]?key|secret|password|passwd|token|auth[_\-]?token)\s*[:=]\s*[\"']?([A-Za-z0-9+/=_\-]{16,})[\"']?"
    ), r"\1=[REDACTED:credential]"),
)


def redact(text: str) -> str:
    """Apply all redaction patterns to text. Order matters; first match wins per region."""
    if not text:
        return text
    out = text
    for pat, repl in PATTERNS:
        out = pat.sub(repl, out)
    return out


def redact_event_text(event: dict) -> dict:
    """Redact the text-bearing fields of a normalized event in place; return the dict."""
    p = event.get("payload", {})
    if not isinstance(p, dict):
        return event
    for k in ("text", "input_preview", "output_preview", "text_preview", "content"):
        v = p.get(k)
        if isinstance(v, str):
            p[k] = redact(v)
    return event

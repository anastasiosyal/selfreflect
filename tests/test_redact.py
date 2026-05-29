"""Redaction pattern tests."""
from __future__ import annotations

from selfreflect.redact import redact, redact_event_text


def test_redacts_anthropic_key():
    s = "use sk-ant-api03-AbCdEf012345_-XyZ_AbCdEf012345_-XyZ12345abc to call"
    out = redact(s)
    assert "[REDACTED:anthropic-key]" in out
    assert "sk-ant-api" not in out


def test_redacts_openai_key():
    s = "key sk-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    out = redact(s)
    assert "[REDACTED:openai-key]" in out


def test_redacts_aws_access_key():
    s = "AKIAIOSFODNN7EXAMPLE in config"
    out = redact(s)
    assert "[REDACTED:aws-access-key]" in out


def test_redacts_jwt():
    s = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ0ZXN0In0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    out = redact(s)
    assert "[REDACTED:jwt]" in out


def test_redacts_pem_private_key_multiline():
    s = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIB...AABAA\n-----END RSA PRIVATE KEY-----"
    out = redact(s)
    assert "[REDACTED:private-key]" in out


def test_redacts_env_assignment():
    s = "DATABASE_URL=postgresql_password_abcdef1234567890XYZ"
    out = redact(s)
    assert "[REDACTED:env-value]" in out


def test_redacts_credential_kv():
    s = 'api_key: "AbCdEfGhIjKlMnOpQrStUv"'
    out = redact(s)
    assert "[REDACTED:credential]" in out


def test_preserves_normal_code():
    s = "def hello(x): return x + 1"
    assert redact(s) == s


def test_preserves_short_uppercase_constants():
    # Constants shorter than 24 chars should NOT trip env-value pattern.
    s = "MAX_RETRIES=10\nDEBUG=true"
    assert redact(s) == s


def test_redact_event_text_handles_dict_payload():
    e = {"event_type": "tool_call", "payload": {
        "input_preview": "AKIAIOSFODNN7EXAMPLE",
        "name": "Bash",  # untouched
    }}
    out = redact_event_text(e)
    assert "[REDACTED:aws-access-key]" in out["payload"]["input_preview"]
    assert out["payload"]["name"] == "Bash"


def test_redact_event_text_handles_empty_payload():
    e = {"event_type": "user_msg", "payload": {}}
    out = redact_event_text(e)
    assert out["payload"] == {}

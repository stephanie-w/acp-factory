"""Tests for redacting secrets before run artifacts are persisted."""

from __future__ import annotations

import json
from typing import Any

import pytest

from acp_factory.runner.redact import (
    DEFAULT_MIN_ENV_VALUE_LEN,
    REDACTED_PLACEHOLDER,
    redact_json_value,
    redact_secrets,
)

LONG_SECRET = "supersecretvalue123"


@pytest.mark.parametrize(
    ("text", "env", "expected"),
    [
        (
            f"token={LONG_SECRET}",
            {"MY_API_TOKEN": LONG_SECRET},
            f"token={REDACTED_PLACEHOLDER}",
        ),
        (
            f"token={LONG_SECRET[: DEFAULT_MIN_ENV_VALUE_LEN - 1]}",
            {"MY_API_TOKEN": LONG_SECRET[: DEFAULT_MIN_ENV_VALUE_LEN - 1]},
            f"token={LONG_SECRET[: DEFAULT_MIN_ENV_VALUE_LEN - 1]}",
        ),
        ("value=home-directory", {"HOME": "home-directory"}, "value=home-directory"),
        (
            "abcdefghij and abcdefgh",
            {"LONGER_TOKEN": "abcdefghij", "SHORTER_TOKEN": "abcdefgh"},
            f"{REDACTED_PLACEHOLDER} and {REDACTED_PLACEHOLDER}",
        ),
        (
            "abcdefghij",
            {"LONGER_TOKEN": "abcdefghij", "SHORTER_TOKEN": "abcdefgh"},
            REDACTED_PLACEHOLDER,
        ),
        (
            "        ",
            {"MY_API_TOKEN": "        "},
            "        ",
        ),
        ("", {"MY_API_TOKEN": LONG_SECRET}, ""),
    ],
)
def test_redact_secrets_masks_sensitive_env_values(
    text: str, env: dict[str, str], expected: str
) -> None:
    """AC-1: sensitive env values at/above the length guard are masked longest-first."""
    assert redact_secrets(text, env=env) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"token=ghp_{'a' * 24} done",
            f"token={REDACTED_PLACEHOLDER} done",
        ),
        (
            f"token=gho_{'b' * 24} done",
            f"token={REDACTED_PLACEHOLDER} done",
        ),
        (
            f"token=github_pat_{'c' * 24} done",
            f"token={REDACTED_PLACEHOLDER} done",
        ),
        (
            f"key=sk-{'d' * 24} done",
            f"key={REDACTED_PLACEHOLDER} done",
        ),
        (
            f"key=sk-proj-{'e' * 24} done",
            f"key={REDACTED_PLACEHOLDER} done",
        ),
        (
            f"key=sk-ant-api03-{'f' * 24} done",
            f"key={REDACTED_PLACEHOLDER} done",
        ),
        (
            "key=AKIAABCDEFGHIJKLMNOP done",
            f"key={REDACTED_PLACEHOLDER} done",
        ),
        (
            "key=ASIAABCDEFGHIJKLMNOP done",
            f"key={REDACTED_PLACEHOLDER} done",
        ),
        (
            f"key=xoxb-{'1' * 12} done",
            f"key={REDACTED_PLACEHOLDER} done",
        ),
        (
            f"key=AIza{'2' * 35} done",
            f"key={REDACTED_PLACEHOLDER} done",
        ),
        (
            "Authorization: Bearer abcdefghijklmnop",
            f"Authorization: Bearer {REDACTED_PLACEHOLDER}",
        ),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----",
            REDACTED_PLACEHOLDER,
        ),
    ],
)
def test_redact_secrets_masks_known_token_patterns(text: str, expected: str) -> None:
    """AC-2: common token and private-key formats are masked."""
    assert redact_secrets(text, env={}) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Bearer token",
        "ghp_",
        "sk-123",
        "nothing sensitive here",
        "AKIA1234",
    ],
)
def test_redact_secrets_leaves_normal_text_unchanged(text: str) -> None:
    """AC-2: short or normal text is not mangled."""
    assert redact_secrets(text, env={}) == text


def test_redact_json_value_recurses_and_preserves_shape() -> None:
    """AC-3: nested string leaves are redacted while keys and primitives survive."""
    secret = 'pa"ss\\word\nnext'
    payload: dict[str, Any] = {
        "DB_PASSWORD": secret,
        "nested": [f"value {secret}", {"text": secret, "count": 3, "ok": True}],
        "tuple": (secret, 1.5, None),
    }

    redacted = redact_json_value(payload, env={"DB_PASSWORD": secret})
    dumped = json.dumps(redacted)

    assert "DB_PASSWORD" in redacted
    assert secret not in dumped
    assert dumped.count(REDACTED_PLACEHOLDER) == 4
    assert redacted["nested"][1]["count"] == 3
    assert redacted["nested"][1]["ok"] is True
    assert redacted["tuple"][1:] == (1.5, None)
    assert json.loads(dumped)["nested"][0] == f"value {REDACTED_PLACEHOLDER}"


@pytest.mark.parametrize(
    ("text", "env", "expected"),
    [
        (
            "region=us-east-1 default=eu-central-1 profile=my-dev-profile",
            {
                "AWS_REGION": "us-east-1",
                "AWS_DEFAULT_REGION": "eu-central-1",
                "AWS_PROFILE": "my-dev-profile",
            },
            "region=us-east-1 default=eu-central-1 profile=my-dev-profile",
        ),
        (
            f"region=us-east-1 secret={LONG_SECRET}",
            {
                "aws_region": "us-east-1",
                "AWS_SECRET_ACCESS_KEY": LONG_SECRET,
            },
            f"region=us-east-1 secret={REDACTED_PLACEHOLDER}",
        ),
        (
            f"trimmed={LONG_SECRET}",
            {"MY_API_TOKEN": f"  {LONG_SECRET}  "},
            f"trimmed={REDACTED_PLACEHOLDER}",
        ),
        (
            "short=abc123",
            {"MY_API_TOKEN": "   abc123   "},
            "short=abc123",
        ),
    ],
)
def test_redact_secrets_aws_allowlist_and_stripped_env_values(
    text: str, env: dict[str, str], expected: str
) -> None:
    """Non-secret AWS vars stay readable; padded secrets redact trimmed form with length guard on stripped length."""
    assert redact_secrets(text, env=env) == expected

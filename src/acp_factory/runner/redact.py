"""Redact credentials from run artifacts before they are persisted to disk."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import cast

from ..env import is_sensitive_env

REDACTED_PLACEHOLDER = "[REDACTED]"
DEFAULT_MIN_ENV_VALUE_LEN = 8
# Known non-secret AWS configuration vars matched by the broad `^AWS_` pattern.
_NON_SECRET_ENV_NAMES: frozenset[str] = frozenset(
    {"AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE"}
)

# Ordered token formats observed in agent output, shell checks, and tool logs.
_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-[a-z0-9-]+-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
    r"-----END [A-Z0-9 ]*PRIVATE KEY-----"
)


def _sensitive_env_values(env: Mapping[str, str] | None, min_env_len: int) -> list[str]:
    """Return distinct sensitive environment values, longest first."""
    source = os.environ if env is None else env
    values: set[str] = set()
    for key, value in source.items():
        if key.upper() in _NON_SECRET_ENV_NAMES or not is_sensitive_env(key):
            continue
        stripped = value.strip()
        if len(stripped) >= min_env_len:
            values.add(stripped)
    return sorted(values, key=len, reverse=True)


def _redact_with_values(text: str, sensitive_values: list[str]) -> str:
    """Mask known sensitive values and token formats in ``text``."""
    for value in sensitive_values:
        text = text.replace(value, REDACTED_PLACEHOLDER)
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED_PLACEHOLDER, text)
    text = _BEARER_RE.sub(lambda match: f"{match.group(1)}{REDACTED_PLACEHOLDER}", text)
    return _PEM_PRIVATE_KEY_RE.sub(REDACTED_PLACEHOLDER, text)


def redact_secrets(
    text: str,
    *,
    env: Mapping[str, str] | None = None,
    min_env_len: int = DEFAULT_MIN_ENV_VALUE_LEN,
) -> str:
    """Return ``text`` with sensitive environment values and tokens masked.

    Args:
        text: Text about to be persisted or exported.
        env: Environment mapping to inspect; defaults to ``os.environ``.
        min_env_len: Minimum sensitive value length to redact, so short values
            such as ``"1"`` or ``"true"`` are left alone.

    Returns:
        The redacted text; empty input is returned unchanged.
    """
    if not text:
        return text
    return _redact_with_values(text, _sensitive_env_values(env, min_env_len))


def redact_json_value[T](
    value: T,
    *,
    env: Mapping[str, str] | None = None,
    min_env_len: int = DEFAULT_MIN_ENV_VALUE_LEN,
) -> T:
    """Recursively redact string leaves in JSON-like data.

    Dictionary keys are preserved so persisted JSON schemas stay intact. Lists
    and tuples are walked element by element, while non-string primitives are
    returned untouched.
    """
    sensitive_values = _sensitive_env_values(env, min_env_len)

    def _walk(item: object) -> object:
        if isinstance(item, str):
            return _redact_with_values(item, sensitive_values)
        if isinstance(item, dict):
            return {key: _walk(inner) for key, inner in item.items()}
        if isinstance(item, list):
            return [_walk(inner) for inner in item]
        if isinstance(item, tuple):
            return tuple(_walk(inner) for inner in item)
        return item

    return cast(T, _walk(value))

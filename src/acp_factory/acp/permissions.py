"""Shared ACP permission-stream observation and denial diagnostics.

The audit engine (``acp_factory.audit``) and ``FactoryACPClient`` both inspect
``session/request_permission`` round-trips. This module owns the shared event
model, a streaming observer that can report the first denial to a caller, and
the redacted diagnostic rendered by ``--stop-on-denial``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

RAW_INPUT_DIAGNOSTIC_MAX_CHARS = 300
_DENY_OPTION_TOKENS: tuple[str, ...] = ("reject", "deny", "block")
_DENIED_OUTCOMES: frozenset[str] = frozenset({"denied", "cancelled"})
_REDACTED = "[REDACTED]"
# Diagnostic-only defence in depth: value-denylist redaction cannot catch
# arbitrary credentials, so also mask secret-shaped keys and inline forms.
_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "credential",
    "authorization",
)
_USERINFO_SECRET_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:)[^/\s@]+(?=@)"
)
_INLINE_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key"
    r"|private[_-]?key|credential)\b(\s*[:=]\s*)([^\s,;&]+)"
)
_PASSWORD_FLAG_RE = re.compile(r"(?i)(--password(?:=|\s+))([^\s'\"]+)")
_MYSQL_PASSWORD_FLAG_RE = re.compile(
    r"(?i)\b(mysql|mariadb|mysqldump)\b([^\n]*?)\s-p([^\s'\"]+)"
)


@dataclass
class PermissionEvent:
    """One observed ``session/request_permission`` round-trip."""

    request_id: Any
    tool_call_id: str
    kind: str
    title: str
    locations: list[str] = field(default_factory=list)
    raw_input: dict[str, Any] = field(default_factory=dict)
    outcome: str = "unknown"
    option_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this permission event to a JSON-compatible dictionary."""
        # Imported lazily: ``runner`` re-exports the orchestrator, which imports
        # this client module during package initialization.
        from ..runner.redact import redact_json_value, redact_secrets

        return {
            "request_id": self.request_id,
            "tool_call_id": self.tool_call_id,
            "kind": self.kind,
            "title": redact_secrets(self.title),
            "locations": [redact_secrets(loc) for loc in self.locations],
            "raw_input": redact_json_value(dict(self.raw_input)),
            "outcome": self.outcome,
            "option_id": self.option_id,
        }


@dataclass
class _ToolCallMetadata:
    """Cached ``session/update`` tool-call fields used to enrich permissions."""

    kind: str = ""
    title: str = ""
    locations: list[str] = field(default_factory=list)
    raw_input: dict[str, Any] = field(default_factory=dict)


def extract_locations(raw_locations: Any) -> list[str]:
    """Return non-empty path strings from an ACP ``locations`` array."""
    if not isinstance(raw_locations, list):
        return []
    locations: list[str] = []
    for location in raw_locations:
        path: Any = (
            location.get("path")
            if isinstance(location, Mapping)
            else (location if isinstance(location, str) else None)
        )
        if isinstance(path, str) and path.strip():
            locations.append(path)
    return locations


def extract_option_kinds(raw_options: Any) -> dict[str, str]:
    """Map advertised ``optionId`` values to their ACP option kinds."""
    option_kinds: dict[str, str] = {}
    if not isinstance(raw_options, list):
        return option_kinds
    for option in raw_options:
        if not isinstance(option, Mapping):
            continue
        option_id = option.get("optionId")
        option_kind = option.get("kind")
        if isinstance(option_id, str) and isinstance(option_kind, str):
            option_kinds[option_id] = option_kind
    return option_kinds


def classify_permission_response(
    msg: Mapping[str, Any], option_kinds: Mapping[str, str]
) -> tuple[str, str | None]:
    """Classify a permission response as allowed, denied, cancelled, or unknown."""
    if "error" in msg:
        return "denied", None
    result = msg.get("result")
    if not isinstance(result, Mapping):
        return "unknown", None
    outcome_obj = result.get("outcome")
    if not isinstance(outcome_obj, Mapping):
        return "unknown", None
    outcome_type = str(outcome_obj.get("outcome", "")).lower()
    option_id_raw = outcome_obj.get("optionId")
    option_id = str(option_id_raw) if option_id_raw is not None else None
    if outcome_type == "cancelled":
        return "cancelled", option_id
    if outcome_type != "selected" or option_id is None:
        return "unknown", option_id
    lowered_option = option_id.lower()
    option_kind = option_kinds.get(option_id, "").lower()
    if option_kind.startswith("allow") or "allow" in lowered_option:
        return "allowed", option_id
    if option_kind.startswith("reject") or any(
        token in lowered_option for token in _DENY_OPTION_TOKENS
    ):
        return "denied", option_id
    return "unknown", option_id


class PermissionDenialObserver:
    """Observe ACP stream frames and report the first permission denial.

    The observer mirrors the frame handling used by the audit collector:
    ``session/update`` tool calls are cached by ``toolCallId`` so a permission
    request that omits ``kind``/``title``/``locations``/``rawInput`` can be
    enriched, and outgoing responses are matched to pending request IDs.

    Call :meth:`set_denial_callback` to arm a one-shot callback; it fires only
    for denied or cancelled permission outcomes while armed and is reset on the
    next arm, so one observer can serve successive turns.
    """

    def __init__(self) -> None:
        self._pending: dict[Any, tuple[PermissionEvent, dict[str, str]]] = {}
        self._tool_calls: dict[str, _ToolCallMetadata] = {}
        self._callback: Callable[[PermissionEvent], None] | None = None
        self._notified = False

    def set_denial_callback(
        self, callback: Callable[[PermissionEvent], None] | None
    ) -> None:
        """Arm the one-shot denial callback, or disarm it with ``None``."""
        self._callback = callback
        self._notified = False

    def __call__(self, event: Any) -> None:
        """Process one ACP stream event without breaking the transport on junk."""
        try:
            self._process(event)
        except Exception as exc:  # Malformed frames must never kill the stream.
            logger.debug("Ignoring malformed permission stream event: %s", exc)

    def _process(self, event: Any) -> None:
        msg = getattr(event, "message", None)
        if not isinstance(msg, Mapping):
            return
        direction_raw = getattr(event, "direction", "")
        direction = str(getattr(direction_raw, "value", direction_raw)).lower()
        method = msg.get("method")
        msg_id = msg.get("id")

        if "outgoing" in direction:
            if not isinstance(method, str) and msg_id is not None:
                self._record_response(msg_id, msg)
            return

        if isinstance(method, str) and msg_id is not None:
            if method == "session/request_permission":
                self._record_request(msg_id, msg.get("params"))
            return
        if isinstance(method, str) and method == "session/update":
            self._record_session_update(msg.get("params"))

    def _record_request(self, request_id: Any, params: Any) -> None:
        if not isinstance(params, Mapping):
            return
        tool_call = params.get("toolCall")
        tc = tool_call if isinstance(tool_call, Mapping) else {}
        tool_call_id = str(tc.get("toolCallId", ""))
        cached = self._tool_calls.get(tool_call_id)

        kind = str(tc.get("kind") or "")
        title = str(tc.get("title") or "")
        locations = extract_locations(tc.get("locations"))
        raw_input_raw = tc.get("rawInput")
        raw_input = dict(raw_input_raw) if isinstance(raw_input_raw, Mapping) else {}
        if cached is not None:
            kind = kind or cached.kind
            title = title or cached.title
            locations = locations or list(cached.locations)
            raw_input = raw_input or dict(cached.raw_input)

        event = PermissionEvent(
            request_id=request_id,
            tool_call_id=tool_call_id,
            kind=kind,
            title=title,
            locations=locations,
            raw_input=raw_input,
        )
        self._pending[request_id] = (
            event,
            extract_option_kinds(params.get("options")),
        )

    def _record_response(self, request_id: Any, msg: Mapping[str, Any]) -> None:
        pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        event, option_kinds = pending
        event.outcome, event.option_id = classify_permission_response(msg, option_kinds)
        if event.outcome in _DENIED_OUTCOMES:
            self._notify(event)

    def _record_session_update(self, params: Any) -> None:
        if not isinstance(params, Mapping):
            return
        update = params.get("update", params)
        if not isinstance(update, Mapping):
            return
        if update.get("sessionUpdate") not in ("tool_call", "tool_call_update"):
            return
        tool_call_id = str(update.get("toolCallId", ""))
        if not tool_call_id:
            return
        cached = self._tool_calls.get(tool_call_id)
        if cached is None:
            cached = _ToolCallMetadata()
            self._tool_calls[tool_call_id] = cached
        if isinstance(update.get("kind"), str) and update["kind"]:
            cached.kind = update["kind"]
        if isinstance(update.get("title"), str) and update["title"]:
            cached.title = update["title"]
        raw_input = update.get("rawInput")
        if isinstance(raw_input, Mapping) and raw_input:
            cached.raw_input.update(dict(raw_input))
        for path in extract_locations(update.get("locations")):
            if path not in cached.locations:
                cached.locations.append(path)

    def _notify(self, event: PermissionEvent) -> None:
        callback = self._callback
        if callback is None or self._notified:
            return
        self._notified = True
        try:
            callback(event)
        except Exception as exc:
            logger.debug("Permission denial callback failed: %s", exc)


def _is_sensitive_key(key: Any) -> bool:
    """Return whether a rawInput key name conventionally holds a secret."""
    return isinstance(key, str) and any(
        token in key.lower() for token in _SENSITIVE_KEY_TOKENS
    )


def _redact_inline_secrets(text: str) -> str:
    """Mask secret-shaped inline values that the token denylist misses."""
    text = _USERINFO_SECRET_RE.sub(
        lambda match: f"{match.group('scheme')}{_REDACTED}", text
    )
    text = _INLINE_SECRET_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{_REDACTED}", text
    )
    text = _PASSWORD_FLAG_RE.sub(lambda match: f"{match.group(1)}{_REDACTED}", text)
    return _MYSQL_PASSWORD_FLAG_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)} -p{_REDACTED}", text
    )


def _redact_diagnostic_raw_input(value: Any) -> Any:
    """Redact secret-shaped keys and inline credentials in a JSON-like value."""
    if isinstance(value, Mapping):
        return {
            key: (
                _REDACTED
                if _is_sensitive_key(key)
                else _redact_diagnostic_raw_input(inner)
            )
            for key, inner in value.items()
        }
    if isinstance(value, list):
        return [_redact_diagnostic_raw_input(inner) for inner in value]
    if isinstance(value, tuple):
        return tuple(_redact_diagnostic_raw_input(inner) for inner in value)
    if isinstance(value, str):
        return _redact_inline_secrets(value)
    return value


def _truncate_json_serialized(serialized: str, max_chars: int) -> str:
    """Truncate serialized JSON without splitting an escape sequence."""
    if len(serialized) <= max_chars:
        return serialized
    limit = max_chars - 3
    cut = 0
    index = 0
    while index < limit:
        if serialized[index] == "\\":
            width = 6 if serialized[index + 1 : index + 2] == "u" else 2
        else:
            width = 1
        if index + width > limit:
            break
        index += width
        cut = index
    return f"{serialized[:cut]}..." if cut else "..."


def _format_raw_input(raw_input: Any) -> str:
    """Render redacted ``rawInput`` as compact, truncated JSON."""
    from ..runner.redact import redact_json_value

    data = dict(raw_input) if isinstance(raw_input, Mapping) else {}
    try:
        serialized = json.dumps(
            _redact_diagnostic_raw_input(redact_json_value(data)),
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError) as exc:
        logger.debug("Could not serialize permission rawInput: %s", exc)
        return "{}"
    return _truncate_json_serialized(serialized, RAW_INPUT_DIAGNOSTIC_MAX_CHARS)


def format_permission_denial_diagnostic(
    event: PermissionEvent,
    *,
    agent: str,
    read_only: bool,
    guardrails_enabled: bool,
    stage: str | None = None,
) -> str:
    """Render a redacted pinpoint diagnostic for a denied tool call.

    Args:
        event: The denied permission round-trip to describe.
        agent: Effective ACP agent name for the stage.
        read_only: Effective read-only flag for the stage.
        guardrails_enabled: Whether factory guardrails are enabled.
        stage: Active stage name, when the run is stage-scoped.

    Returns:
        A multi-line, human-readable diagnostic safe to print and persist.
    """
    from ..runner.redact import redact_secrets

    title = (
        redact_secrets(event.title)
        if isinstance(event.title, str) and event.title
        else "unknown"
    )
    locations = [
        redact_secrets(location)
        for location in event.locations
        if isinstance(location, str) and location.strip()
    ]
    lines = [
        "Permission denied during agent turn (--stop-on-denial):",
        f"  tool: {event.kind or 'unknown'} ({title})",
        f"  locations: {', '.join(locations) if locations else 'none'}",
        f"  rawInput: {_format_raw_input(event.raw_input)}",
    ]
    if stage:
        lines.append(f"  stage: {stage}")
    lines.extend(
        [
            f"  agent: {agent}",
            f"  read_only: {'true' if read_only else 'false'}",
            f"  guardrails.enabled: {'true' if guardrails_enabled else 'false'}",
        ]
    )
    return "\n".join(lines)

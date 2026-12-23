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
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import acpterm.acp_agent as acpterm_agent
from acp.connection import StreamEvent

if TYPE_CHECKING:
    from ..runner.guardrails import GuardrailDecision

logger = logging.getLogger(__name__)

RAW_INPUT_DIAGNOSTIC_MAX_CHARS = 300
_GH_POLICY_MARKER = "[acp-factory policy]"
_GH_COMMAND_RE = re.compile(r"(?:^|[\s;&|(`])gh(?:\s|$)")
_TERMINAL_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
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
# Local fallback mirroring acpterm's read-only classifier
# (stephanie-w/acpterm#108, commit 3495809). Parity with
# ``acpterm.acp_agent._is_read_only_safe_request`` is guarded by
# ``tests/test_stop_on_denial.py::test_read_only_safe_fallback_matches_acpterm``.
_READ_ONLY_SAFE_KINDS_FALLBACK: frozenset[str] = frozenset({"read", "search"})
_READ_ONLY_LEADING_WORDS_FALLBACK: frozenset[str] = frozenset(
    {"read", "view", "list", "search", "grep", "glob", "find", "inspect"}
)
_READ_ONLY_TRAILING_DENY_WORDS_FALLBACK: frozenset[str] = frozenset(
    {
        "write",
        "edit",
        "delete",
        "remove",
        "rm",
        "del",
        "exec",
        "execute",
        "run",
        "bash",
        "shell",
        "sh",
        "patch",
        "apply",
        "create",
        "update",
        "modify",
        "replace",
        "append",
        "insert",
        "truncate",
        "overwrite",
        "move",
        "mv",
        "rename",
        "copy",
        "chmod",
        "chown",
        "kill",
        "drop",
        "commit",
    }
)


@dataclass
class PermissionEvent:
    """One observed ``session/request_permission`` round-trip."""

    request_id: int | str | None
    tool_call_id: str
    kind: str
    title: str
    name: str = ""
    locations: list[str] = field(default_factory=list)
    raw_input: dict[str, Any] = field(default_factory=dict)
    outcome: str = "unknown"
    option_id: str | None = None
    denial_source: str | None = None
    denial_reason: str | None = None
    denial_category: str | None = None
    is_nudge: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this permission event to a JSON-compatible dictionary."""
        # Imported lazily: ``runner`` re-exports the orchestrator, which imports
        # this client module during package initialization.
        from ..runner.redact import redact_json_value, redact_secrets

        data: dict[str, Any] = {
            "request_id": self.request_id,
            "tool_call_id": self.tool_call_id,
            "kind": self.kind,
            "title": redact_secrets(self.title),
            "locations": [redact_secrets(loc) for loc in self.locations],
            "raw_input": redact_json_value(dict(self.raw_input)),
            "outcome": self.outcome,
            "option_id": self.option_id,
        }
        if self.denial_source is not None:
            data["denial_source"] = self.denial_source
            if self.denial_category is not None:
                data["denial_category"] = self.denial_category
            data["denial_reason"] = (
                _redact_inline_secrets(redact_secrets(self.denial_reason))
                if self.denial_reason
                else None
            )
            data["is_nudge"] = self.is_nudge
        return data

    def to_transcript_permission(self) -> dict[str, Any]:
        """Serialize this event as a compact, redacted transcript permission entry."""
        from ..runner.redact import redact_secrets

        entry: dict[str, Any] = {
            "title": _redact_inline_secrets(redact_secrets(self.title)),
            "kind": self.kind or "unknown",
            "outcome": self.outcome,
        }
        if self.denial_source is not None:
            entry["denial_source"] = self.denial_source
            if self.denial_category is not None:
                entry["denial_category"] = self.denial_category
            if self.denial_reason:
                entry["denial_reason"] = _redact_inline_secrets(
                    redact_secrets(self.denial_reason)
                )
            entry["is_nudge"] = self.is_nudge
        elif self.denial_reason:
            entry["denial_reason"] = _redact_inline_secrets(
                redact_secrets(self.denial_reason)
            )
        return entry


@dataclass
class _ToolCallMetadata:
    """Cached ``session/update`` tool-call fields used to enrich permissions."""

    kind: str = ""
    title: str = ""
    name: str = ""
    locations: list[str] = field(default_factory=list)
    raw_input: dict[str, Any] = field(default_factory=dict)


def _trailing_words(text: str) -> set[str]:
    """Split trailing text into lowercase word tokens on separators and camelCase."""
    tokens: set[str] = set()
    start = 0
    for index, char in enumerate(text):
        if not char.isalnum():
            if index > start:
                tokens.add(text[start:index].casefold())
            start = index + 1
        elif (
            index > start
            and char.isupper()
            and (text[index - 1].islower() or text[index - 1].isdigit())
        ):
            tokens.add(text[start:index].casefold())
            start = index
    if start < len(text):
        tokens.add(text[start:].casefold())
    return tokens


def _has_safe_leading_word(text: str | None) -> bool:
    """Return whether *text* begins with a conservative read/search verb."""
    if not text:
        return False
    lowered = text.casefold()
    for word in _READ_ONLY_LEADING_WORDS_FALLBACK:
        if not lowered.startswith(word):
            continue
        index = len(word)
        if index == len(text):
            return True
        next_char = text[index]
        if not (
            next_char.isspace()
            or next_char in "_-/:"
            or (
                index + 1 < len(text)
                and next_char.isupper()
                and text[index + 1].islower()
            )
        ):
            continue
        trailing = _trailing_words(text[index:])
        if trailing & _READ_ONLY_TRAILING_DENY_WORDS_FALLBACK:
            return False
        return True
    return False


def _is_read_only_safe_fallback(
    raw_kind: str | None,
    *,
    title: str | None = None,
    name: str | None = None,
) -> bool:
    """Classify a permission request as read/search-safe without acpterm.

    Mirrors ``acpterm.acp_agent._is_read_only_safe_request``
    (``stephanie-w/acpterm#108``, commit ``3495809``) for environments where
    the private upstream helper is absent.
    """
    if raw_kind:
        return raw_kind in _READ_ONLY_SAFE_KINDS_FALLBACK
    if title and name:
        return _has_safe_leading_word(title) and _has_safe_leading_word(name)
    if title:
        return _has_safe_leading_word(title)
    if name:
        return _has_safe_leading_word(name)
    return False


def _is_read_only_safe_request(
    raw_kind: str | None,
    *,
    title: str | None = None,
    name: str | None = None,
) -> bool:
    """Delegate to acpterm's read-only classifier, with a local fallback."""
    upstream = getattr(acpterm_agent, "_is_read_only_safe_request", None)
    if callable(upstream):
        return bool(upstream(raw_kind, title=title, name=name))
    return _is_read_only_safe_fallback(raw_kind, title=title, name=name)


def extract_locations(raw_locations: object) -> list[str]:
    """Return non-empty path strings from an ACP ``locations`` array."""
    if not isinstance(raw_locations, list):
        return []
    locations: list[str] = []
    for location in raw_locations:
        path: object = (
            location.get("path")
            if isinstance(location, Mapping)
            else (location if isinstance(location, str) else None)
        )
        if isinstance(path, str) and path.strip():
            locations.append(path)
    return locations


def extract_option_kinds(raw_options: object) -> dict[str, str]:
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


def classify_permission_denial(
    event: PermissionEvent,
    *,
    read_only: bool = False,
    guardrails_enabled: bool = False,
    guardrail_evaluator: Callable[[PermissionEvent], GuardrailDecision] | None = None,
) -> None:
    """Attribute a permission denial to the layer that actually blocked it."""
    raw_kind = (event.kind or "").strip().lower() or None
    title = event.title or None
    name = event.name or None
    if read_only and not _is_read_only_safe_request(raw_kind, title=title, name=name):
        event.denial_source = "acpterm read_only"
        event.denial_reason = (
            "read_only = true hard-denies non-read/search tool kind "
            f"'{event.kind or 'unknown'}' before permission hooks run"
        )
        event.is_nudge = False
        return

    if not guardrails_enabled:
        event.denial_source = None
        event.is_nudge = False
        return

    event.denial_source = "factory-guardrails"
    decision: GuardrailDecision | None = None
    if guardrail_evaluator is not None:
        try:
            decision = guardrail_evaluator(event)
        except Exception as exc:  # Attribution must never break the stream.
            logger.debug("In-process guardrail evaluation failed: %s", exc)
            decision = None
    if decision is not None and not decision.allowed:
        event.denial_reason = f"[guardrails] DENIED: {decision.reason}"
        event.denial_category = decision.category
        event.is_nudge = decision.is_nudge
        return
    event.denial_reason = "[guardrails] DENIED: blocked by factory-guardrails hook"
    event.denial_category = None
    event.is_nudge = False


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

    def __init__(
        self,
        *,
        read_only: bool = False,
        guardrails_enabled: bool = False,
        guardrail_evaluator: Callable[[PermissionEvent], GuardrailDecision]
        | None = None,
        strict_denials: bool = False,
    ) -> None:
        self._read_only = read_only
        self._guardrails_enabled = guardrails_enabled
        self._guardrail_evaluator = guardrail_evaluator
        self._strict_denials = strict_denials
        self._pending: dict[int | str, tuple[PermissionEvent, dict[str, str]]] = {}
        self._tool_calls: dict[str, _ToolCallMetadata] = {}
        self._callback: Callable[[PermissionEvent], None] | None = None
        self._notified = False
        self._denials: list[PermissionEvent] = []
        self._seen_gh_denials: set[str] = set()

    @property
    def denials(self) -> list[PermissionEvent]:
        """Return a snapshot of all denials observed during the current turn."""
        return list(self._denials)

    def clear_turn_denials(self) -> None:
        """Reset per-turn denial tracking before dispatching a new prompt."""
        self._denials.clear()
        self._seen_gh_denials.clear()

    def set_denial_callback(
        self, callback: Callable[[PermissionEvent], None] | None
    ) -> None:
        """Arm the one-shot denial callback, or disarm it with ``None``."""
        self._callback = callback
        self._notified = False

    def __call__(self, event: StreamEvent) -> None:
        """Process one ACP stream event without breaking the transport on junk."""
        try:
            self._process(event)
        except Exception as exc:  # Malformed frames must never kill the stream.
            logger.debug("Ignoring malformed permission stream event: %s", exc)

    def _process(self, event: StreamEvent) -> None:
        msg = event.message
        if not isinstance(msg, Mapping):
            return
        direction_raw = event.direction
        direction = str(getattr(direction_raw, "value", direction_raw)).lower()
        method = msg.get("method")
        msg_id = msg.get("id")

        if "outgoing" in direction:
            if not isinstance(method, str) and isinstance(msg_id, (int, str)):
                self._record_response(msg_id, msg)
            return

        if isinstance(method, str) and isinstance(msg_id, (int, str)):
            if method == "session/request_permission":
                self._record_request(msg_id, msg.get("params"))
            return
        if isinstance(method, str) and method == "session/update":
            self._record_session_update(msg.get("params"))

    def _record_request(self, request_id: int | str, params: object) -> None:
        if not isinstance(params, Mapping):
            return
        tool_call = params.get("toolCall")
        tc = tool_call if isinstance(tool_call, Mapping) else {}
        tool_call_id = str(tc.get("toolCallId", ""))
        cached = self._tool_calls.get(tool_call_id)

        kind = str(tc.get("kind") or "")
        title = str(tc.get("title") or "")
        name = str(tc.get("name") or "")
        locations = extract_locations(tc.get("locations"))
        raw_input_raw = tc.get("rawInput")
        raw_input = dict(raw_input_raw) if isinstance(raw_input_raw, Mapping) else {}
        if cached is not None:
            kind = kind or cached.kind
            title = title or cached.title
            name = name or cached.name
            locations = locations or list(cached.locations)
            raw_input = raw_input or dict(cached.raw_input)

        event = PermissionEvent(
            request_id=request_id,
            tool_call_id=tool_call_id,
            kind=kind,
            title=title,
            name=name,
            locations=locations,
            raw_input=raw_input,
        )
        self._pending[request_id] = (
            event,
            extract_option_kinds(params.get("options")),
        )

    def _record_response(self, request_id: int | str, msg: Mapping[str, Any]) -> None:
        pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        event, option_kinds = pending
        event.outcome, event.option_id = classify_permission_response(msg, option_kinds)
        if event.outcome in _DENIED_OUTCOMES:
            self._classify_denial(event)
            self._denials.append(event)
            self._handle_denial(event)

    def _classify_denial(self, event: PermissionEvent) -> None:
        """Attribute a permission denial to the layer that actually blocked it."""
        classify_permission_denial(
            event,
            read_only=self._read_only,
            guardrails_enabled=self._guardrails_enabled,
            guardrail_evaluator=self._guardrail_evaluator,
        )

    def _handle_denial(self, event: PermissionEvent) -> None:
        """Exempt intentional redirect nudges unless strict denial handling is on."""
        if event.is_nudge and not self._strict_denials:
            logger.debug(
                "Exempting guardrail redirect nudge (%s): %s",
                event.denial_category or "nudge",
                event.denial_reason or "no reason",
            )
            return
        self._notify(event)

    def _record_session_update(self, params: object) -> None:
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
        if isinstance(update.get("name"), str) and update["name"]:
            cached.name = update["name"]
        raw_input = update.get("rawInput")
        if isinstance(raw_input, Mapping) and raw_input:
            cached.raw_input.update(dict(raw_input))
        for path in extract_locations(update.get("locations")):
            if path not in cached.locations:
                cached.locations.append(path)

        # ``rawInput`` is intentionally excluded: command text mentioning the
        # policy marker is agent-supplied and must not self-trigger a denial.
        # Restrict detection to failed ``gh`` tool calls so ordinary file
        # content or successful ``gh issue view`` / ``gh pr view`` bodies
        # mentioning the marker cannot abort the turn.
        if not _is_gh_tool_call(cached) or not _is_failed_tool_call_update(update):
            return
        policy_line = _find_policy_line(update.get("content")) or _find_policy_line(
            update.get("rawOutput")
        )
        if policy_line is not None:
            gh_event = PermissionEvent(
                request_id=None,
                tool_call_id=tool_call_id,
                kind=cached.kind or "execute",
                title=cached.title or "gh",
                locations=list(cached.locations),
                raw_input=dict(cached.raw_input),
                outcome="denied",
                denial_source="gh read-only shim",
                denial_reason=policy_line,
                is_nudge=False,
            )
            if tool_call_id not in self._seen_gh_denials:
                self._seen_gh_denials.add(tool_call_id)
                self._denials.append(gh_event)
            self._notify(gh_event)

    def _notify(self, event: PermissionEvent) -> None:
        callback = self._callback
        if callback is None or self._notified:
            return
        self._notified = True
        try:
            callback(event)
        except Exception as exc:
            logger.debug("Permission denial callback failed: %s", exc)


def _is_gh_tool_call(metadata: _ToolCallMetadata) -> bool:
    """Return whether cached tool-call metadata describes a ``gh`` invocation."""
    command = metadata.raw_input.get("command")
    if isinstance(command, str) and _GH_COMMAND_RE.search(command):
        return True
    title = metadata.title.strip().lower()
    return title == "gh" or title.startswith("gh ") or " gh " in f" {title} "


def _iter_text_values(value: object) -> Iterator[str]:
    """Yield every string nested in a JSON-like tool-call payload."""
    if isinstance(value, str):
        yield value
        return
    if isinstance(value, Mapping):
        for inner in value.values():
            yield from _iter_text_values(inner)
        return
    if isinstance(value, (list, tuple)):
        for inner in value:
            yield from _iter_text_values(inner)


def _strip_terminal_escapes(text: str) -> str:
    """Remove ANSI escape sequences and C0/C1 control characters."""
    return _CONTROL_CHARS_RE.sub("", _TERMINAL_ESCAPE_RE.sub("", text))


_EXIT_CODE_KEYS: tuple[str, ...] = (
    "exitCode",
    "exit_code",
    "returnCode",
    "return_code",
    "returncode",
)


def _extract_exit_code(payload: object) -> int | None:
    """Return an integer exit code from a ``rawOutput`` mapping, if present."""
    if not isinstance(payload, Mapping):
        return None
    for key in _EXIT_CODE_KEYS:
        val = payload.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    metadata = payload.get("metadata")
    if isinstance(metadata, Mapping):
        for key in _EXIT_CODE_KEYS:
            val = metadata.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val
    return None


def _is_failed_tool_call_update(update: Mapping[str, Any]) -> bool:
    """Return whether a ``tool_call`` / ``tool_call_update`` indicates failure."""
    status = update.get("status")
    if isinstance(status, str) and status.strip().lower() == "failed":
        return True
    exit_code = _extract_exit_code(update.get("rawOutput"))
    return exit_code is not None and exit_code != 0


def _find_policy_line(value: object) -> str | None:
    """Return a line starting with ``[acp-factory policy]`` in *value*, if any."""
    for text in _iter_text_values(value):
        for line in text.splitlines():
            cleaned = _strip_terminal_escapes(line).strip()
            if cleaned.startswith(_GH_POLICY_MARKER):
                return cleaned
    return None


def _is_sensitive_key(key: object) -> bool:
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


def redact_denial_text(text: str) -> str:
    """Mask both token-denylist and inline credential patterns in denial text."""
    from ..runner.redact import redact_secrets

    return _redact_inline_secrets(redact_secrets(text))


def _redact_diagnostic_raw_input(value: object) -> object:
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


def _format_raw_input(raw_input: object) -> str:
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


def format_denial_fix_hint(
    event: PermissionEvent,
    *,
    read_only: bool,
    guardrails_enabled: bool,
    stage: str | None = None,
) -> str:
    """Return a concrete configuration fix hint for the blocking layer.

    Args:
        event: The denied permission round-trip.
        read_only: Effective read-only flag for the stage.
        guardrails_enabled: Whether factory guardrails are enabled.
        stage: Active stage name, when the run is stage-scoped.

    Returns:
        A single-line, actionable hint tailored to the denial source/category.
    """
    source = event.denial_source
    category = event.denial_category

    if source == "acpterm read_only":
        return (
            "Set read_only = false (or --no-read-only) with [guardrails] enabled = true "
            "so factory-guardrails governs tool calls instead of acpterm's hard "
            "read-only gate; keep the clean worktree / --deny-writes policy for "
            "non-editing stages if writes must stay blocked."
        )

    if source == "factory-guardrails":
        if category == "outside_workspace":
            return (
                "Add the path to [guardrails] allowed_paths (external directories) or "
                "resource_dirs (read-only skills/prompts/instructions)."
            )
        if category == "blocked_path":
            return (
                "Remove or narrow the matching entry in [guardrails] blocked_paths "
                "so the intended path is readable."
            )
        if category == "custom_denied":
            return (
                "Remove or narrow the matching pattern in [guardrails] "
                "denied_commands so the intended command is allowed."
            )
        if category == "deny_writes":
            stage_note = f" Stage '{stage}' is read-only." if stage else ""
            return (
                f"Run an editing stage (e.g. build) or disable clean-worktree write "
                f"denial instead of mutating files in a read-only stage.{stage_note}"
            )
        if category == "runs_dir":
            return (
                "Avoid reading .factory/runs / runs_dir from isolated stages, or run "
                "under a stage with run-artifact read access (e.g. retro)."
            )
        if category in {"lockfile_redirect", "grep_redirect", "find_redirect"}:
            return (
                "Omit --strict-denials to let intentional redirect nudges "
                "self-correct, or follow the redirect to the declared manifest, "
                "'rg', or 'fd'."
            )
        return (
            "Review the [guardrails] DENIED reason above and adjust [guardrails] "
            "settings (allowed_paths, blocked_paths, denied_commands) or the agent "
            "prompt/command."
        )

    if source == "gh read-only shim":
        return (
            "Mutating gh commands are intentionally blocked for agents by the "
            "read-only gh shim; have the agent report findings and STATUS in its "
            "final response so the orchestrator or a human applies GitHub updates."
        )

    return (
        "Inspect agent permissions and the effective read_only / [guardrails] "
        "enabled settings for this stage."
    )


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

    kind = (
        _strip_terminal_escapes(event.kind).strip()
        if isinstance(event.kind, str) and event.kind
        else ""
    ) or "unknown"
    title = (
        _strip_terminal_escapes(redact_secrets(event.title)).strip()
        if isinstance(event.title, str) and event.title
        else ""
    ) or "unknown"
    locations = [
        cleaned
        for location in event.locations
        if isinstance(location, str)
        and (cleaned := _strip_terminal_escapes(redact_secrets(location)).strip())
    ]
    lines = [
        "Permission denied during agent turn (--stop-on-denial):",
        f"  tool: {kind} ({title})",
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
            f"  source: {event.denial_source or 'unknown'}",
        ]
    )
    if event.denial_reason:
        reason = _strip_terminal_escapes(
            _redact_inline_secrets(redact_secrets(event.denial_reason))
        ).strip()
        if reason:
            lines.append(f"  reason: {reason}")
    lines.append(
        "  hint: "
        + format_denial_fix_hint(
            event,
            read_only=read_only,
            guardrails_enabled=guardrails_enabled,
            stage=stage,
        )
    )
    return "\n".join(lines)

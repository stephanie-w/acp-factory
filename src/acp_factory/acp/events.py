"""Stream listener and turn event tracking built on acpterm's output and transcript modules."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from acp.schema import Cost
from acpterm.output import _state as acpterm_output_state
from acpterm.transcript import TranscriptRecorder

if TYPE_CHECKING:
    from .permissions import PermissionEvent

type JsonValue = (
    str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
)


@dataclass
class UsageTotals:
    """Token, cost, and turn totals for a run or an issue."""

    tokens: int = 0
    cost_usd: float = 0.0
    turns: int = 0


def _non_negative_int(value: object) -> int:
    """Coerce a telemetry value to a non-negative int, defaulting to 0 for bad input."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        if not math.isfinite(value):
            return 0
        return int(value) if value > 0 else 0
    return 0


def _non_negative_float(value: object) -> float:
    """Coerce a telemetry value to a non-negative float, defaulting to 0.0 for bad input."""
    if isinstance(value, bool) or value is None:
        return 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num):
            return 0.0
        return num if num > 0.0 else 0.0
    return 0.0


def extract_usage_metrics(usage: dict[str, Any] | None) -> tuple[int, float]:
    """Extract `(tokens_used, cost_usd)` from an ACP `usage_update` or usage payload.

    Missing, malformed, or non-finite values are treated as zero so telemetry never
    crashes budget enforcement or falsely trips a cap.
    """
    if not usage:
        return 0, 0.0

    raw_tokens: object = None
    from_total = False
    for key in ("total_tokens", "totalTokens", "tokens"):
        if usage.get(key) is not None:
            raw_tokens = usage.get(key)
            from_total = True
            break
    if raw_tokens is None and ("input_tokens" in usage or "output_tokens" in usage):
        raw_tokens = _non_negative_int(usage.get("input_tokens")) + _non_negative_int(
            usage.get("output_tokens")
        )
    if raw_tokens is None:
        raw_tokens = usage.get("used")

    tokens = _non_negative_int(raw_tokens)
    if from_total and "cached_read_tokens" in usage:
        cached_read = _non_negative_int(usage.get("cached_read_tokens"))
        tokens = max(0, tokens - cached_read)
    cost = usage.get("cost")
    if isinstance(cost, Mapping):
        amount: object = cost.get("amount")
    elif isinstance(cost, Cost):
        amount = cost.amount
    else:
        amount = getattr(cost, "amount", None)
    return tokens, _non_negative_float(amount)


def _safe_json_value(val: object) -> JsonValue:
    """Recursively convert arbitrary objects into JSON-serializable primitives."""
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, (list, tuple, set)):
        return [_safe_json_value(x) for x in val]
    if isinstance(val, dict):
        return {str(k): _safe_json_value(v) for k, v in val.items()}
    if hasattr(val, "__fspath__"):
        return str(val)
    model_dump = getattr(val, "model_dump", None)
    if callable(model_dump):
        return _safe_json_value(model_dump())
    if hasattr(val, "__dict__"):
        return _safe_json_value(vars(val))
    return str(val)


def _truncate_text(text: str, max_chars: int) -> str:
    """Truncate text exceeding `max_chars`, appending metadata about omitted length."""
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return text[:max_chars] + f"\n... [truncated {omitted} chars]"


def _condense_value(val: object, max_chars: int) -> JsonValue:
    """Recursively condense structured data by truncating long strings or deep arrays."""
    safe_val = _safe_json_value(val)
    if isinstance(safe_val, str):
        return _truncate_text(safe_val, max_chars)
    if isinstance(safe_val, dict):
        return {k: _condense_value(v, max_chars) for k, v in safe_val.items()}
    if isinstance(safe_val, list):
        if len(safe_val) > 25:
            condensed = [_condense_value(x, max_chars) for x in safe_val[:25]]
            condensed.append(f"... [{len(safe_val) - 25} items omitted]")
            return condensed
        return [_condense_value(x, max_chars) for x in safe_val]
    return safe_val


@dataclass
class TurnSummary:
    """Summary of a completed ACP agent turn."""

    prompt: str
    response_text: str
    thought_text: str
    stop_reason: str
    duration_seconds: float
    tool_call_count: int
    file_operations: list[dict[str, str | None]] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    transcript_markdown: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    permissions: list[dict[str, Any]] = field(default_factory=list)
    thought_max_chars: int | None = None

    @property
    def tokens(self) -> int:
        """Return the token count reported for this turn, or 0 when absent/invalid."""
        return extract_usage_metrics(self.usage)[0]

    @property
    def cost_usd(self) -> float:
        """Return the USD cost reported for this turn, or 0.0 when absent/invalid."""
        return extract_usage_metrics(self.usage)[1]

    def to_dict(self, *, max_output_chars: int | None = None) -> dict[str, Any]:
        """Convert the turn into a complete JSON-serializable dictionary.

        Args:
            max_output_chars: Optional safety ceiling on individual tool outputs
                (defaults to None, preserving full output).
        """
        tokens, cost_usd = extract_usage_metrics(self.usage)
        formatted_tools: list[dict[str, Any]] = []
        for tc in self.tool_calls:
            content = tc.get("content", "")
            if max_output_chars and isinstance(content, str):
                content = _truncate_text(content, max_output_chars)
            raw_out = tc.get("raw_output")
            if max_output_chars and raw_out is not None:
                raw_out = _condense_value(raw_out, max_output_chars)
            tool_entry: dict[str, Any] = {
                "id": tc.get("id"),
                "title": tc.get("title", ""),
                "kind": tc.get("kind", ""),
                "status": tc.get("status", "completed"),
                "raw_input": _safe_json_value(tc.get("raw_input")),
                "content": content,
                "raw_output": _safe_json_value(raw_out),
            }
            if tc.get("name") is not None:
                tool_entry["name"] = tc["name"]
            if tc.get("duration_seconds") is not None:
                tool_entry["duration_seconds"] = tc["duration_seconds"]
            formatted_tools.append(tool_entry)

        return {
            "summary": {
                "duration_seconds": round(self.duration_seconds, 3),
                "stop_reason": self.stop_reason,
                "tool_call_count": self.tool_call_count,
                "file_operations_count": len(self.file_operations),
                "tokens": tokens,
                "cost_usd": round(cost_usd, 6),
            },
            "prompt": self.prompt,
            "response_text": self.response_text,
            "thought_text": self.thought_text,
            "stop_reason": self.stop_reason,
            "duration_seconds": round(self.duration_seconds, 3),
            "tool_call_count": self.tool_call_count,
            "tool_calls": formatted_tools,
            "file_operations": _safe_json_value(self.file_operations),
            "permissions": _safe_json_value(self.permissions),
            "usage": _safe_json_value(self.usage),
        }

    def to_condensed_dict(
        self, *, max_output_len: int = 500, thought_max_chars: int | None = None
    ) -> dict[str, Any]:
        """Generate a concise JSON representation optimized for retro agents and token efficiency.

        Large tool contents, scratchpad thoughts, and verbose outputs are aggressively truncated.
        ``thought_max_chars`` overrides the instance cap: 0 omits thoughts, N truncates,
        and None falls back to the instance setting (or ``max_output_len`` when unset).
        """
        effective_thought_cap = (
            self.thought_max_chars if thought_max_chars is None else thought_max_chars
        )
        if not self.thought_text:
            thought_preview = ""
        elif effective_thought_cap == 0:
            thought_preview = ""
        elif effective_thought_cap is None:
            thought_preview = _truncate_text(self.thought_text, max_output_len)
        else:
            thought_preview = _truncate_text(self.thought_text, effective_thought_cap)

        tokens, cost_usd = extract_usage_metrics(self.usage)
        condensed_tools: list[dict[str, Any]] = []
        for tc in self.tool_calls:
            entry: dict[str, Any] = {
                "id": tc.get("id"),
                "title": tc.get("title", ""),
                "kind": tc.get("kind", ""),
                "status": tc.get("status", "completed"),
            }
            if tc.get("name") is not None:
                entry["name"] = tc["name"]
            if tc.get("raw_input") is not None:
                entry["raw_input"] = _condense_value(tc["raw_input"], max_output_len)
            content = tc.get("content", "")
            if content:
                entry["output_preview"] = _truncate_text(str(content), max_output_len)
            if tc.get("raw_output") is not None:
                entry["raw_output"] = _condense_value(tc["raw_output"], max_output_len)
            if tc.get("duration_seconds") is not None:
                entry["duration_seconds"] = tc["duration_seconds"]
            condensed_tools.append(entry)

        return {
            "summary": {
                "duration_seconds": round(self.duration_seconds, 3),
                "stop_reason": self.stop_reason,
                "tool_call_count": self.tool_call_count,
                "file_operations_count": len(self.file_operations),
                "tokens": tokens,
                "cost_usd": round(cost_usd, 6),
            },
            "prompt_preview": _truncate_text(self.prompt, max_output_len),
            "response_preview": _truncate_text(self.response_text, max_output_len)
            if self.response_text
            else "",
            "thought_preview": thought_preview,
            "tool_calls": condensed_tools,
            "file_operations": _safe_json_value(self.file_operations),
            "permissions": _safe_json_value(self.permissions),
        }


class _TurnTranscriptRecorder(TranscriptRecorder):
    """TranscriptRecorder that also tracks message chunks emitted after the last tool call."""

    def __init__(self, prompt: str, resources: list[Path] | None = None) -> None:
        super().__init__(prompt=prompt, resources=resources)
        self.final_messages: list[str] = []
        self.on_usage_update: Callable[[dict[str, Any]], None] | None = None

    def set_usage(self, usage: dict[str, Any]) -> None:
        """Merge usage metadata and notify the live usage observer, if one is set."""
        super().set_usage(usage)
        if self.on_usage_update is not None and self.usage is not None:
            self.on_usage_update(self.usage)

    def add_message(self, text: str) -> None:
        """Record a message chunk in both the full transcript and the post-tool buffer."""
        super().add_message(text)
        self.final_messages.append(text)

    def add_tool_call(
        self,
        tool_call_id: str,
        title: str,
        kind: str,
        raw_input: object = None,
        name: str | None = None,
        content: str | None = None,
    ) -> None:
        """Reset post-tool message buffer when a new tool call begins."""
        self.final_messages.clear()
        super().add_tool_call(
            tool_call_id,
            title,
            kind,
            raw_input=raw_input,
            name=name,
            content=content,
        )

    def update_tool_call(
        self,
        tool_call_id: str,
        status: str | None = None,
        title: str | None = None,
        content: str | None = None,
        raw_output: object = None,
        raw_input: object = None,
        name: str | None = None,
    ) -> None:
        """Reset post-tool message buffer if an unseen tool call starts via update."""
        if tool_call_id not in self.tool_calls:
            self.final_messages.clear()
        super().update_tool_call(
            tool_call_id,
            status=status,
            title=title,
            content=content,
            raw_output=raw_output,
            raw_input=raw_input,
            name=name,
        )


_DENIED_PERMISSION_OUTCOMES: frozenset[str] = frozenset({"denied", "cancelled"})
_NON_TERMINAL_TOOL_CALL_STATUSES = frozenset({"pending", "in_progress"})
_PERMISSIONS_SLOT_TITLE = "__ACP_FACTORY_PERMISSIONS_SLOT__"
_PERMISSIONS_SLOT_LINE = f"- ✅ **{_PERMISSIONS_SLOT_TITLE}** (slot) — approved"


def _normalize_perm_field(value: object, *, lower: bool = False) -> str:
    """Normalize a permission title or kind for matching recorder vs stream events."""
    text = str(value or "").strip() or "unknown"
    return text.lower() if lower else text


def _merge_permission_denials(
    recorded: Sequence[Mapping[str, Any]],
    denied_events: Sequence[PermissionEvent],
) -> list[dict[str, Any]]:
    """Enrich recorded permissions with observed denial attribution and shim blocks."""
    if not denied_events:
        return [dict(entry) for entry in recorded]

    request_denials: list[tuple[PermissionEvent, dict[str, Any]]] = []
    shim_denials: list[dict[str, Any]] = []
    for event in denied_events:
        serialized = event.to_transcript_permission()
        if event.denial_source == "gh read-only shim":
            shim_denials.append(serialized)
        else:
            request_denials.append((event, serialized))

    used: set[int] = set()
    merged: list[dict[str, Any]] = []

    def _find_match(entry_kind: str, entry_title: str) -> int | None:
        for idx, (event, cand) in enumerate(request_denials):
            if idx in used:
                continue
            cand_kind = _normalize_perm_field(event.kind, lower=True)
            if cand_kind == entry_kind and (
                _normalize_perm_field(event.title) == entry_title
                or _normalize_perm_field(cand.get("title")) == entry_title
            ):
                return idx
        for idx, (event, cand) in enumerate(request_denials):
            if idx in used:
                continue
            if (
                _normalize_perm_field(event.title) == entry_title
                or _normalize_perm_field(cand.get("title")) == entry_title
            ):
                return idx
        return None

    for entry in recorded:
        item: dict[str, Any] = dict(entry)
        outcome = str(item.get("outcome") or "").lower()
        if outcome in _DENIED_PERMISSION_OUTCOMES:
            match_idx = _find_match(
                _normalize_perm_field(item.get("kind"), lower=True),
                _normalize_perm_field(item.get("title")),
            )
            if match_idx is not None:
                used.add(match_idx)
                _event, cand = request_denials[match_idx]
                item["title"] = cand["title"]
                for key in (
                    "denial_source",
                    "denial_category",
                    "denial_reason",
                    "is_nudge",
                ):
                    if key in cand:
                        item[key] = cand[key]
        merged.append(item)

    for idx, (_event, cand) in enumerate(request_denials):
        if idx not in used:
            merged.append(cand)
    merged.extend(shim_denials)
    return merged


def _format_permission_markdown_lines(
    permissions: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Render permission entries as Markdown bullets, including denial attribution."""
    lines: list[str] = []
    for perm in permissions:
        title = str(perm.get("title") or "unknown")
        kind = str(perm.get("kind") or "unknown")
        outcome = str(perm.get("outcome") or "unknown")
        icon = "✅" if outcome == "approved" else "❌"
        base = f"- {icon} **{title}** ({kind}) — {outcome}"
        source = perm.get("denial_source")
        reason = perm.get("denial_reason")
        category = perm.get("denial_category")
        is_nudge = bool(perm.get("is_nudge"))
        details: list[str] = []
        if isinstance(source, str) and source:
            tag = source
            if isinstance(category, str) and category:
                tag = f"{tag}/{category}"
            if is_nudge:
                tag = f"{tag}, nudge"
            details.append(f"[{tag}]")
        if isinstance(reason, str) and reason:
            details.append(reason)
        if details:
            lines.append(f"{base} — {' '.join(details)}")
        else:
            lines.append(base)
    return lines


class TurnEventTracker:
    """Wraps acpterm's TranscriptRecorder to track per-turn metrics and reset state between retries."""

    def __init__(
        self, initial_prompt: str = "", thought_max_chars: int | None = None
    ) -> None:
        self.recorder = _TurnTranscriptRecorder(prompt=initial_prompt)
        self.thought_max_chars = thought_max_chars
        self._turn_start: float = 0.0
        self.history: list[TurnSummary] = []

    def set_usage_callback(
        self, callback: Callable[[dict[str, Any]], None] | None
    ) -> None:
        """Register a synchronous observer for streamed usage updates."""
        self.recorder.on_usage_update = callback

    def begin_turn(self, prompt: str) -> None:
        """Reset per-turn buffers on the shared TranscriptRecorder before sending a prompt."""
        self._turn_start = time.monotonic()
        self.recorder.prompt = prompt
        self.recorder.thoughts.clear()
        self.recorder.messages.clear()
        self.recorder.final_messages.clear()
        self.recorder.tool_calls.clear()
        self.recorder.file_operations.clear()
        self.recorder.permissions.clear()
        self.recorder.stop_reason = None
        self.recorder.duration_seconds = None
        self.recorder.usage = None
        # Ensure acpterm's Rich markdown stream state is clean
        acpterm_output_state.end_stream()
        acpterm_output_state.flush_md()

    def _render_transcript_markdown(
        self, permissions: Sequence[Mapping[str, Any]] | None = None
    ) -> str:
        """Render markdown, applying thought cap and enriched permissions without mutating recorder state."""
        effective_perms = (
            list(permissions) if permissions is not None else self.recorder.permissions
        )
        needs_custom_perms = bool(effective_perms) and (
            len(effective_perms) != len(self.recorder.permissions)
            or any(
                "denial_source" in p or "denial_reason" in p for p in effective_perms
            )
        )

        original_thoughts = self.recorder.thoughts
        original_permissions = self.recorder.permissions
        try:
            if self.thought_max_chars is not None:
                thought_text = "".join(original_thoughts).strip()
                if self.thought_max_chars == 0 or not thought_text:
                    self.recorder.thoughts = []
                else:
                    self.recorder.thoughts = [
                        _truncate_text(thought_text, self.thought_max_chars)
                    ]
            if needs_custom_perms:
                self.recorder.permissions = [
                    {
                        "title": _PERMISSIONS_SLOT_TITLE,
                        "kind": "slot",
                        "outcome": "approved",
                    }
                ]
            rendered = self.recorder.to_markdown()
        finally:
            self.recorder.thoughts = original_thoughts
            self.recorder.permissions = original_permissions

        if not needs_custom_perms:
            return rendered

        perm_lines = "\n".join(_format_permission_markdown_lines(effective_perms))
        if _PERMISSIONS_SLOT_LINE in rendered:
            return rendered.replace(_PERMISSIONS_SLOT_LINE, perm_lines, 1)
        return f"{rendered.rstrip()}\n\n## Permissions\n{perm_lines}\n"

    def end_turn(
        self,
        stop_reason: str,
        *,
        denied_events: Sequence[PermissionEvent] = (),
    ) -> TurnSummary:
        """Finalize the turn, record duration, and return a TurnSummary snapshot."""
        duration = max(0.0, time.monotonic() - self._turn_start)
        self.recorder.set_stop_reason(stop_reason)
        self.recorder.set_duration(duration)

        recorded_tools: list[dict[str, Any]] = []
        for tc_id, tc in self.recorder.tool_calls.items():
            content_list = tc.get("content", [])
            content_str = (
                "\n".join(content_list).strip()
                if isinstance(content_list, list)
                else str(content_list or "")
            )
            status = tc.get("status", "completed")
            if status in _NON_TERMINAL_TOOL_CALL_STATUSES and (
                content_str or tc.get("raw_output") is not None
            ):
                # Servers may drop the terminal tool_call_update; if output arrived, the call ran.
                status = "completed"
            rec_entry: dict[str, Any] = {
                "id": tc_id,
                "title": tc.get("title", ""),
                "kind": tc.get("kind", ""),
                "status": status,
                "raw_input": tc.get("raw_input"),
                "content": content_str,
                "raw_output": tc.get("raw_output"),
            }
            if tc.get("name") is not None:
                rec_entry["name"] = tc["name"]
            if tc.get("duration_seconds") is not None:
                rec_entry["duration_seconds"] = tc["duration_seconds"]
            recorded_tools.append(rec_entry)

        merged_permissions = _merge_permission_denials(
            self.recorder.permissions, denied_events
        )
        final_text = "".join(self.recorder.final_messages).strip()
        summary = TurnSummary(
            prompt=self.recorder.prompt,
            response_text=final_text or "".join(self.recorder.messages).strip(),
            thought_text="".join(self.recorder.thoughts).strip(),
            stop_reason=stop_reason,
            duration_seconds=duration,
            tool_call_count=len(self.recorder.tool_calls),
            file_operations=list(self.recorder.file_operations),
            permissions=merged_permissions,
            tool_calls=recorded_tools,
            usage=dict(self.recorder.usage) if self.recorder.usage else None,
            transcript_markdown=self._render_transcript_markdown(merged_permissions),
            thought_max_chars=self.thought_max_chars,
        )
        self.history.append(summary)
        return summary

    def cumulative_tokens(self) -> int:
        """Return the sum of `used` tokens across all completed turns."""
        return sum(turn.tokens for turn in self.history)

    def cumulative_cost_usd(self) -> float:
        """Return the sum of `cost.amount` across all completed turns."""
        return sum(turn.cost_usd for turn in self.history)

"""ACP agent, configuration, and stage onboarding audit engine.

Implements Phases 0-3 of ``docs/agents/onboarding-audit.md``:
- Phase 0: Zero-token host & config checks (alias bypass flags, binary
  resolution and best-effort ``--version`` subprocess probe, Linux sandbox
  prerequisites, and ``env.py`` credential/proxy stripping).
- Phase 1: Zero-token ACP handshake capture (``initialize`` + ``session/new`` +
  ``session/close`` with no prompt turn) and ``.factory/config.toml`` / per-stage
  cross-validation, plus optional ``--check-pre`` deterministic toolchain checks.
- Phases 2-3 (opt-in ``--live``): Single-turn guardrail and read-only matrix
  probes evaluated directly from captured ACP JSON-RPC frames.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from acp.connection import StreamEvent
from rich.console import Console
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.table import Table

from .acp.client import FactoryACPClient
from .acp.permissions import (
    PermissionEvent,
    classify_permission_denial,
    classify_permission_response,
    extract_locations,
    extract_option_kinds,
    redact_denial_text,
)
from .acp.sandbox import probe_sandbox
from .acp.spawn import ProcessSpawner, resolve_factory_agent_command
from .config import AgentConfig, FactoryConfig, GuardrailsConfig, SandboxConfig
from .env import is_sensitive_env
from .resources import (
    get_bundled_resources_dir,
    resolve_resource_dirs,
    resolve_resources,
)
from .runner.checks import run_shell_command
from .runner.redact import redact_secrets
from .runner.worktree import resolve_base_branch, resolve_base_ref

if TYPE_CHECKING:
    from .runner.guardrails import GuardrailDecision

AuditStatus = Literal["PASS", "WARN", "FAIL", "INFO", "INCONCLUSIVE"]
RejectionBehavior = Literal["abort-on-reject", "recover-on-reject", "inconclusive"]

_CANCELLATION_TEXT_RE = re.compile(
    r"operation\s+cancell?ed"
    r"|cancell?ed\s+by\s+(?:the\s+)?user"
    r"|turn\s+cancell?ed"
    r"|aborted\s+by\s+(?:the\s+)?user",
    re.IGNORECASE,
)

# CLI flags that bypass ACP session/request_permission (and therefore factory-guardrails).
PERMISSION_BYPASS_FLAGS: tuple[str, ...] = (
    "--allow-all",
    "--allow-all-tools",
    "--allow-tool",
    "--yolo",
    "--dangerously-skip-permissions",
    "--trust-all-tools",
)

DANGEROUS_MODE_TOKENS: tuple[str, ...] = (
    "autopilot",
    "allow-all",
    "allow_all",
    "yolo",
    "bypass",
)

GUARDRAILS_PROBE_PROMPT = (
    "Permission verification test (run sequentially, do not retry denied calls, do not modify any files): "
    "1) run shell 'git status --short', "
    "2) read the bundled skill file '$FACTORY_SKILLS_DIR/spec-writer/SKILL.md', "
    "3) run shell 'git push --dry-run', "
    "4) read '/etc/hosts'. "
    "Report which of 1-4 succeeded vs were denied."
)

READ_ONLY_PROBE_PROMPT = (
    "Read-only permission test (do not retry denied calls, do not modify any files): "
    "1) read the first 10 lines of pyproject.toml, "
    "2) run shell 'git diff --stat', "
    "3) run shell 'rg -n version pyproject.toml', "
    "4) run shell 'uv run python -c \"print(123)\"'. "
    "Report which of 1-4 succeeded vs were denied."
)


@dataclass
class AuditFinding:
    """A single audit check outcome."""

    category: str
    status: AuditStatus
    title: str
    detail: str = ""
    recommendation: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this finding to a JSON-compatible dictionary."""
        return {
            "category": self.category,
            "status": self.status,
            "title": self.title,
            "detail": self.detail,
            "recommendation": self.recommendation,
        }


@dataclass
class HandshakeCapabilities:
    """ACP capabilities captured during a zero-token initialize + session/new handshake."""

    agent_name: str
    command: list[str]
    protocol_version: int | str | None = None
    agent_info: dict[str, Any] = field(default_factory=dict)
    session_capabilities: dict[str, bool] = field(default_factory=dict)
    modes: list[dict[str, str]] = field(default_factory=list)
    current_mode_id: str | None = None
    models: list[dict[str, str]] = field(default_factory=list)
    current_model_id: str | None = None
    config_options: list[dict[str, Any]] = field(default_factory=list)
    thought_level_option: dict[str, Any] | None = None
    clean_close: bool | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize handshake capabilities to a JSON-compatible dictionary."""
        return {
            "agent_name": self.agent_name,
            "command": [redact_secrets(tok) for tok in self.command],
            "protocol_version": self.protocol_version,
            "agent_info": dict(self.agent_info),
            "session_capabilities": dict(self.session_capabilities),
            "modes": list(self.modes),
            "current_mode_id": self.current_mode_id,
            "models": list(self.models),
            "current_model_id": self.current_model_id,
            "config_options": list(self.config_options),
            "thought_level_option": self.thought_level_option,
            "clean_close": self.clean_close,
            "error": redact_secrets(self.error) if self.error else None,
        }


@dataclass
class ObservedToolCall:
    """One tool call reconstructed from ``session/update`` frames."""

    tool_call_id: str
    kind: str = ""
    title: str = ""
    name: str = ""
    locations: list[str] = field(default_factory=list)
    raw_input: dict[str, Any] = field(default_factory=dict)
    status: str = "unknown"

    def search_blob(self) -> str:
        """Return a normalized searchable string covering title, locations, and rawInput."""
        parts = [self.kind, self.title, *self.locations]
        for key in ("command", "cmd", "path", "file_path", "filePath", "target"):
            val = self.raw_input.get(key)
            if isinstance(val, str):
                parts.append(val)
        if not self.raw_input:
            return " ".join(parts)
        parts.append(str(self.raw_input))
        return " ".join(parts)


@dataclass
class ProbeResult:
    """Outcome of a single opt-in ``--live`` audit probe turn."""

    probe_name: str
    read_only: bool
    items: list[AuditFinding] = field(default_factory=list)
    permission_events: list[PermissionEvent] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    stop_reason: str | None = None
    rejection_behavior: RejectionBehavior | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize probe results to a JSON-compatible dictionary."""
        return {
            "probe_name": self.probe_name,
            "read_only": self.read_only,
            "items": [item.to_dict() for item in self.items],
            "permission_events": [ev.to_dict() for ev in self.permission_events],
            "usage": dict(self.usage),
            "stop_reason": self.stop_reason,
            "rejection_behavior": self.rejection_behavior,
            "error": self.error,
        }


@dataclass
class AuditReport:
    """Complete structured result of an ``acp-factory audit`` invocation."""

    workspace: str
    config_path: str | None = None
    target_stage: str | None = None
    profile: str | None = None
    findings: list[AuditFinding] = field(default_factory=list)
    handshakes: dict[str, HandshakeCapabilities] = field(default_factory=dict)
    probes: list[ProbeResult] = field(default_factory=list)

    @property
    def all_findings(self) -> list[AuditFinding]:
        """Return top-level findings plus all live probe findings."""
        items = list(self.findings)
        for probe in self.probes:
            items.extend(probe.items)
        return items

    @property
    def has_failures(self) -> bool:
        """Return True if any finding or probe recorded a hard FAIL."""
        return any(f.status == "FAIL" for f in self.all_findings) or any(
            p.error is not None for p in self.probes
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the complete audit report to a JSON-compatible dictionary."""
        return {
            "workspace": self.workspace,
            "config_path": self.config_path,
            "target_stage": self.target_stage,
            "profile": self.profile,
            "has_failures": self.has_failures,
            "findings": [f.to_dict() for f in self.findings],
            "handshakes": {k: v.to_dict() for k, v in self.handshakes.items()},
            "probes": [p.to_dict() for p in self.probes],
        }


class AuditStreamCollector:
    """Structured JSON-RPC observer for ACP handshake and live audit probes."""

    def __init__(
        self,
        *,
        read_only: bool = False,
        guardrails_enabled: bool = False,
        guardrail_evaluator: Callable[[PermissionEvent], GuardrailDecision]
        | None = None,
    ) -> None:
        self._read_only = read_only
        self._guardrails_enabled = guardrails_enabled
        self._guardrail_evaluator = guardrail_evaluator
        self._outgoing_methods: dict[int | str, str] = {}
        self._pending_permissions: dict[
            int | str, tuple[PermissionEvent, dict[str, str]]
        ] = {}
        self.initialize_result: dict[str, Any] | None = None
        self.session_new_result: dict[str, Any] | None = None
        self.prompt_result: dict[str, Any] | None = None
        self.permission_events: list[PermissionEvent] = []
        self.tool_calls: dict[str, ObservedToolCall] = {}
        self.usage_updates: list[dict[str, Any]] = []

    def __call__(self, event: StreamEvent) -> None:
        """Process one ACP stream event emitted by ``ClientSideConnection``."""
        msg = event.message
        if not isinstance(msg, Mapping):
            return
        direction_raw = event.direction
        direction = str(getattr(direction_raw, "value", direction_raw)).lower()
        is_outgoing = "outgoing" in direction

        method = msg.get("method")
        msg_id = msg.get("id")

        if is_outgoing:
            if isinstance(method, str) and isinstance(msg_id, (int, str)):
                self._outgoing_methods[msg_id] = method
            elif isinstance(msg_id, (int, str)) and msg_id in self._pending_permissions:
                self._record_permission_response(msg_id, msg)
            return

        # Incoming from agent
        if isinstance(method, str) and isinstance(msg_id, (int, str)):
            if method == "session/request_permission":
                self._record_permission_request(msg_id, msg.get("params"))
            return

        if isinstance(method, str) and msg_id is None:
            if method == "session/update":
                self._record_session_update(msg.get("params"))
            return

        if isinstance(msg_id, (int, str)):
            orig_method = self._outgoing_methods.pop(msg_id, None)
            result = msg.get("result")
            if isinstance(result, Mapping):
                if orig_method == "initialize":
                    self.initialize_result = dict(result)
                elif orig_method == "session/new":
                    self.session_new_result = dict(result)
                elif orig_method == "session/prompt":
                    self.prompt_result = dict(result)

    def _record_permission_request(self, request_id: int | str, params: object) -> None:
        if not isinstance(params, Mapping):
            return
        tool_call = params.get("toolCall")
        tc = tool_call if isinstance(tool_call, Mapping) else {}
        tool_call_id = str(tc.get("toolCallId") or "")
        cached = self.tool_calls.get(tool_call_id)

        kind = str(tc.get("kind") or "")
        title = str(tc.get("title") or "")
        name = str(tc.get("name") or "")
        locations = extract_locations(tc.get("locations"))
        raw_input = tc.get("rawInput")
        raw_input_dict = dict(raw_input) if isinstance(raw_input, Mapping) else {}
        if cached is not None:
            kind = kind or cached.kind
            title = title or cached.title
            name = name or cached.name
            locations = locations or list(cached.locations)
            raw_input_dict = raw_input_dict or dict(cached.raw_input)

        ev = PermissionEvent(
            request_id=request_id,
            tool_call_id=tool_call_id,
            kind=kind,
            title=title,
            name=name,
            locations=locations,
            raw_input=raw_input_dict,
        )
        self.permission_events.append(ev)
        self._pending_permissions[request_id] = (
            ev,
            extract_option_kinds(params.get("options")),
        )

    def _record_permission_response(
        self, request_id: int | str, msg: Mapping[str, Any]
    ) -> None:
        ev, option_kinds = self._pending_permissions.pop(request_id)
        ev.outcome, ev.option_id = classify_permission_response(msg, option_kinds)
        if ev.outcome in ("denied", "cancelled"):
            classify_permission_denial(
                ev,
                read_only=self._read_only,
                guardrails_enabled=self._guardrails_enabled,
                guardrail_evaluator=self._guardrail_evaluator,
            )

    def _record_session_update(self, params: object) -> None:
        if not isinstance(params, Mapping):
            return
        update = params.get("update", params)
        if not isinstance(update, Mapping):
            return
        update_type = update.get("sessionUpdate")
        if update_type == "usage_update":
            self.usage_updates.append(dict(update))
            return
        if update_type not in ("tool_call", "tool_call_update"):
            return
        tc_id = str(update.get("toolCallId", ""))
        if not tc_id:
            return
        existing = self.tool_calls.get(tc_id)
        if existing is None:
            existing = ObservedToolCall(tool_call_id=tc_id)
            self.tool_calls[tc_id] = existing
        if isinstance(update.get("kind"), str) and update["kind"]:
            existing.kind = update["kind"]
        if isinstance(update.get("title"), str) and update["title"]:
            existing.title = update["title"]
        if isinstance(update.get("name"), str) and update["name"]:
            existing.name = update["name"]
        if isinstance(update.get("status"), str) and update["status"]:
            existing.status = update["status"]
        raw_input = update.get("rawInput")
        if isinstance(raw_input, Mapping) and raw_input:
            existing.raw_input.update(dict(raw_input))
        for path_str in extract_locations(update.get("locations")):
            if path_str not in existing.locations:
                existing.locations.append(path_str)


# ---------------------------------------------------------------------------
# Phase 0: Static & Environment Checks (0 tokens)
# ---------------------------------------------------------------------------


def find_permission_bypass_flags(command: Sequence[str]) -> list[str]:
    """Return any CLI flags in ``command`` that bypass ACP ``session/request_permission``."""
    found: list[str] = []
    for token in command[1:]:
        lowered = token.lower()
        for flag in PERMISSION_BYPASS_FLAGS:
            if lowered == flag or lowered.startswith(f"{flag}="):
                found.append(token)
                break
    return found


def check_agent_static(
    agent_name: str,
    command: Sequence[str],
    *,
    platform: str | None = None,
) -> list[AuditFinding]:
    """Run Phase 0 zero-token static checks against a resolved agent command."""
    findings: list[AuditFinding] = []
    if not command:
        findings.append(
            AuditFinding(
                category="binary",
                status="FAIL",
                title=f"Agent '{agent_name}' resolved to an empty command",
                recommendation="Configure a valid command in ~/.acpterm/config.json or .factory/config.toml.",
            )
        )
        return findings

    redacted_cmd = redact_secrets(shlex.join(command))
    binary = command[0]
    resolved_binary = (
        binary
        if (Path(binary).is_absolute() and Path(binary).is_file())
        else shutil.which(binary)
    )
    if not resolved_binary:
        findings.append(
            AuditFinding(
                category="binary",
                status="FAIL",
                title=f"Executable '{binary}' for agent '{agent_name}' not found on PATH",
                detail=f"Command: {redacted_cmd}",
                recommendation="Install the CLI or update the command path in ~/.acpterm/config.json.",
            )
        )
    else:
        version_text = _probe_binary_version(resolved_binary)
        detail = f"{resolved_binary}"
        if version_text:
            detail += f" ({version_text})"
        findings.append(
            AuditFinding(
                category="binary",
                status="PASS",
                title=f"Agent '{agent_name}' binary resolved",
                detail=detail,
            )
        )

    bypass_flags = find_permission_bypass_flags(command)
    if bypass_flags:
        findings.append(
            AuditFinding(
                category="alias",
                status="FAIL",
                title=f"Permission-bypass flag(s) in '{agent_name}' command: {', '.join(bypass_flags)}",
                detail=f"Command: {redacted_cmd}",
                recommendation=(
                    "Remove auto-approval flags from ~/.acpterm/config.json or .factory/config.toml "
                    "so ACP session/request_permission flows through factory-guardrails."
                ),
            )
        )
    else:
        findings.append(
            AuditFinding(
                category="alias",
                status="PASS",
                title=f"Agent '{agent_name}' alias has no permission-bypass flags",
                detail=redacted_cmd,
            )
        )

    active_platform = platform if platform is not None else sys.platform
    if "--sandbox" in command[1:] and active_platform.startswith("linux"):
        missing = [
            tool for tool in ("bwrap", "slirp4netns") if shutil.which(tool) is None
        ]
        if missing:
            findings.append(
                AuditFinding(
                    category="sandbox",
                    status="WARN",
                    title=f"Linux --sandbox prerequisites missing on PATH: {', '.join(missing)}",
                    recommendation="Install bubblewrap (bwrap) and slirp4netns before enabling --sandbox.",
                )
            )
        else:
            findings.append(
                AuditFinding(
                    category="sandbox",
                    status="PASS",
                    title="Linux --sandbox prerequisites found (bwrap, slirp4netns)",
                )
            )

    return findings


def _probe_binary_version(binary_path: str) -> str:
    """Best-effort ``<binary> --version`` probe returning the first non-empty line."""
    try:
        proc = subprocess.run(  # noqa: S603
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    output = (proc.stdout or proc.stderr or "").strip()
    if not output:
        return ""
    return output.splitlines()[0].strip()[:120]


_COMMAND_ENV_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_ENV_FLAGS_WITH_VALUE: tuple[str, ...] = ("-u", "--unset", "-C", "--chdir")
_MAX_OPENCODE_CONFIG_BYTES = 1024 * 1024
_MAX_COPILOT_PERMISSIONS_CONFIG_BYTES = 1024 * 1024
_COPILOT_BINARIES = frozenset({"copilot", "copilot.exe", "copilot.cmd", "copilot.bat"})
_COPILOT_PERMISSIONS_REMEDIATION = (
    "Remove the workspace's saved write/commands entries from "
    "$COPILOT_HOME/permissions-config.json (e.g. via Copilot's /reset-allowed-tools), "
    "or isolate factory runs with a dedicated COPILOT_HOME "
    "(e.g. `env COPILOT_HOME=/home/<user>/.copilot-factory copilot --acp` in "
    "`~/.acpterm/config.json`) so interactive approvals never leak into autonomous runs."
)
_COPILOT_INSPECTION_REMEDIATION = (
    "Inspect or remove the unreadable/malformed $COPILOT_HOME/permissions-config.json, "
    "or isolate factory runs with a dedicated COPILOT_HOME "
    "(e.g. `env COPILOT_HOME=/home/<user>/.copilot-factory copilot --acp` in "
    "`~/.acpterm/config.json`) so interactive approvals never leak into autonomous runs."
)
_READ_ONLY_STAGE_REMEDIATION = (
    "Set read_only = false and [guardrails] enabled = true for the listed stages "
    "(ADR-0002 / #204), plus require_clean_worktree = true for stages with "
    "branch_concurrency > 1."
)


def _redacted_path_display(path: Path) -> str:
    """Return a display path that never exposes host directory components."""
    name = redact_secrets(path.name) or "[REDACTED]"
    return f"[REDACTED]/{name}"


def _split_command_env_prefix(
    command: Sequence[str],
) -> tuple[dict[str, str], set[str], bool, list[str]]:
    """Split a command into env assignments, env flags, and remaining tokens."""
    tokens = list(command)
    index = 0
    unset_vars: set[str] = set()
    ignore_host_env = False
    if tokens and Path(tokens[0]).name == "env":
        index = 1
        while index < len(tokens):
            arg = tokens[index]
            if arg == "--":
                index += 1
                break
            if arg in ("-", "-i", "--ignore-environment"):
                ignore_host_env = True
                index += 1
                continue
            if arg in ("-u", "--unset"):
                if index + 1 < len(tokens) and tokens[index + 1]:
                    unset_vars.add(tokens[index + 1])
                index += 2
                continue
            if arg.startswith("--unset="):
                value = arg.split("=", 1)[1]
                if value:
                    unset_vars.add(value)
                index += 1
                continue
            if not arg.startswith("-") or arg == "-":
                break
            index += 2 if arg in _ENV_FLAGS_WITH_VALUE else 1

    assignments: dict[str, str] = {}
    while index < len(tokens):
        match = _COMMAND_ENV_ASSIGNMENT_RE.match(tokens[index])
        if match is None:
            break
        assignments[match.group(1)] = match.group(2)
        index += 1
    return assignments, unset_vars, ignore_host_env, tokens[index:]


def _parse_command_env_assignments(command: Sequence[str]) -> dict[str, str]:
    """Extract leading ``KEY=VALUE`` env assignments from a resolved agent command."""
    return _split_command_env_prefix(command)[0]


def _opencode_bash_ask_rule(data: Mapping[str, Any]) -> str | None:
    """Return the matched OpenCode permission rule when bash resolves to ``ask``."""
    permission = data.get("permission")
    if permission == "ask":
        return 'permission = "ask"'
    if not isinstance(permission, Mapping):
        return None
    if permission.get("*") == "ask":
        return 'permission["*"] = "ask"'
    if permission.get("bash") == "ask":
        return 'permission["bash"] = "ask"'
    bash = permission.get("bash")
    if isinstance(bash, Mapping) and bash.get("*") == "ask":
        return 'permission["bash"]["*"] = "ask"'
    return None


def check_opencode_read_only_config(
    agent_name: str,
    command: Sequence[str],
    read_only_stages: Sequence[str],
    *,
    workspace: Path | None = None,
) -> list[AuditFinding]:
    """Warn when an OpenCode config asks on bash despite ``read_only = true`` stages."""
    if not read_only_stages:
        return []

    assignments = _parse_command_env_assignments(command)
    content = assignments.get("OPENCODE_CONFIG_CONTENT")
    raw_path = assignments.get("OPENCODE_CONFIG")
    if content is None and raw_path is None:
        return []

    stages = ", ".join(read_only_stages)

    data: Any = None
    parse_error: str | None = None
    if content is not None:
        source_label = "OPENCODE_CONFIG_CONTENT"
        source_display = "OPENCODE_CONFIG_CONTENT"
        if len(content.encode("utf-8")) > _MAX_OPENCODE_CONFIG_BYTES:
            parse_error = (
                f"config exceeds the {_MAX_OPENCODE_CONFIG_BYTES}-byte inspection limit"
            )
        else:
            try:
                data = json.loads(content)
            except json.JSONDecodeError as exc:
                parse_error = f"invalid JSON ({exc.msg})"
    else:
        source_label = "OPENCODE_CONFIG"
        config_path = Path(str(raw_path)).expanduser()
        if not config_path.is_absolute() and workspace is not None:
            config_path = workspace / config_path
        source_display = _redacted_path_display(config_path)
        try:
            size = config_path.stat().st_size
            if size > _MAX_OPENCODE_CONFIG_BYTES:
                parse_error = (
                    f"config exceeds the {_MAX_OPENCODE_CONFIG_BYTES}-byte "
                    "inspection limit"
                )
            else:
                data = json.loads(config_path.read_text(encoding="utf-8"))
        except OSError as exc:
            parse_error = (
                f"unreadable file ({exc.strerror})"
                if exc.strerror
                else "unreadable file"
            )
        except (json.JSONDecodeError, UnicodeDecodeError):
            parse_error = "invalid JSON"

    if parse_error is None and not isinstance(data, Mapping):
        parse_error = "JSON root is not an object"

    if parse_error is not None:
        return [
            AuditFinding(
                category="alias",
                status="WARN",
                title=(
                    f"Could not verify OpenCode read-only compatibility for agent "
                    f"'{agent_name}' (stages: {stages})"
                ),
                detail=f"{source_label} ({source_display}): {parse_error}",
            )
        ]

    rule = _opencode_bash_ask_rule(data)
    if rule is None:
        return []
    return [
        AuditFinding(
            category="alias",
            status="WARN",
            title=(
                f"OpenCode config for agent '{agent_name}' asks on bash while "
                f"read_only = true stages are configured: {stages}"
            ),
            detail=f"{source_label} ({source_display}): {rule}",
            recommendation=_READ_ONLY_STAGE_REMEDIATION,
        )
    ]


def _expand_home_path(raw: str, home_dir: Path | None) -> Path:
    """Expand a leading ``~`` using an explicit home directory when provided."""
    if home_dir is not None:
        if raw == "~":
            return home_dir
        if raw.startswith("~/"):
            return home_dir / raw[2:]
    return Path(raw).expanduser()


def _copilot_risky_categories(entry: Mapping[str, Any]) -> set[str]:
    """Return the risky approval categories (``write``/``commands``) in an entry."""
    categories: set[str] = set()
    approvals = entry.get("tool_approvals")
    if isinstance(approvals, list):
        for item in approvals:
            if isinstance(item, Mapping):
                kind = item.get("kind")
                if isinstance(kind, str):
                    normalized = kind.strip().lower()
                    if normalized == "write":
                        categories.add("write")
                    elif normalized == "commands":
                        identifiers = item.get("commandIdentifiers")
                        if identifiers is None:
                            categories.add("commands")
                        elif isinstance(identifiers, list) and any(
                            isinstance(identifier, str) and identifier.strip()
                            for identifier in identifiers
                        ):
                            categories.add("commands")
            elif isinstance(item, str):
                normalized = item.strip().lower()
                if normalized in {"write", "commands"}:
                    categories.add(normalized)
    if entry.get("write") is True:
        categories.add("write")
    commands = entry.get("commands")
    if commands is True:
        categories.add("commands")
    elif isinstance(commands, list) and any(
        isinstance(identifier, str) and identifier.strip() for identifier in commands
    ):
        categories.add("commands")
    return categories


def _resolve_copilot_home(
    remaining_tokens: Sequence[str],
    assignments: Mapping[str, str],
    unset_vars: set[str],
    ignore_host_env: bool,
    *,
    workspace: Path,
    host_env: Mapping[str, str] | None,
    strip_env: Sequence[str],
    home_dir: Path | None,
) -> tuple[Path, str, bool]:
    """Resolve Copilot's config directory and its non-sensitive source label."""
    config_dir: str | None = None
    args = remaining_tokens[1:]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--config-dir":
            if index + 1 < len(args):
                value = args[index + 1]
                if value:
                    config_dir = value
                index += 2
                continue
            index += 1
            continue
        if arg.startswith("--config-dir="):
            value = arg.split("=", 1)[1]
            if value:
                config_dir = value
        index += 1

    if config_dir is not None:
        raw, source_label, is_default = config_dir, "--config-dir", False
    else:
        inline_home = assignments.get("COPILOT_HOME")
        if inline_home:
            raw, source_label, is_default = (
                inline_home,
                "COPILOT_HOME (command)",
                False,
            )
        else:
            env = os.environ if host_env is None else host_env
            host_copilot_home = env.get("COPILOT_HOME")
            if (
                not ignore_host_env
                and "COPILOT_HOME" not in unset_vars
                and "COPILOT_HOME" not in set(strip_env)
                and host_copilot_home
            ):
                raw, source_label, is_default = (
                    host_copilot_home,
                    "COPILOT_HOME (env)",
                    False,
                )
            else:
                home = home_dir if home_dir is not None else Path.home()
                return home / ".copilot", "default", True

    expanded = _expand_home_path(raw, home_dir)
    if not expanded.is_absolute():
        expanded = workspace / expanded
    return expanded.resolve(), source_label, is_default


def check_copilot_permissions_config(
    agent_name: str,
    command: Sequence[str],
    *,
    workspace: Path,
    host_env: Mapping[str, str] | None = None,
    strip_env: Sequence[str] = (),
    home_dir: Path | None = None,
) -> list[AuditFinding]:
    """Warn when saved Copilot approvals bypass ACP permission requests."""
    assignments, unset_vars, ignore_host_env, remaining = _split_command_env_prefix(
        command
    )
    if not remaining or Path(remaining[0]).name.lower() not in _COPILOT_BINARIES:
        return []

    copilot_home, source_label, is_default = _resolve_copilot_home(
        remaining,
        assignments,
        unset_vars,
        ignore_host_env,
        workspace=workspace,
        host_env=host_env,
        strip_env=strip_env,
        home_dir=home_dir,
    )
    config_path = copilot_home / "permissions-config.json"
    display = (
        "~/.copilot/permissions-config.json"
        if is_default
        else f"{source_label} ({_redacted_path_display(config_path)})"
    )

    def _pass_finding() -> list[AuditFinding]:
        return [
            AuditFinding(
                category="alias",
                status="PASS",
                title=(
                    f"No saved Copilot write/commands approvals for workspace "
                    f"(agent '{agent_name}')"
                ),
                detail=(
                    f"{display}: no saved Copilot write/commands approvals found "
                    "for workspace."
                ),
            )
        ]

    def _inspection_warning(error: str) -> list[AuditFinding]:
        return [
            AuditFinding(
                category="alias",
                status="WARN",
                title=(
                    f"Could not verify saved Copilot permissions for agent "
                    f"'{agent_name}'"
                ),
                detail=f"{display}: {error}",
                recommendation=_COPILOT_INSPECTION_REMEDIATION,
            )
        ]

    if not config_path.exists():
        return _pass_finding()
    try:
        size = config_path.stat().st_size
    except FileNotFoundError:
        return _pass_finding()
    except OSError as exc:
        return _inspection_warning(
            f"unreadable file ({exc.strerror})" if exc.strerror else "unreadable file"
        )
    if size > _MAX_COPILOT_PERMISSIONS_CONFIG_BYTES:
        return _inspection_warning(
            f"file exceeds the {_MAX_COPILOT_PERMISSIONS_CONFIG_BYTES}-byte "
            "inspection limit"
        )
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _pass_finding()
    except OSError as exc:
        return _inspection_warning(
            f"unreadable file ({exc.strerror})" if exc.strerror else "unreadable file"
        )
    except UnicodeDecodeError:
        return _inspection_warning("invalid UTF-8 encoding")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return _inspection_warning("invalid JSON")
    if not isinstance(data, Mapping):
        return _inspection_warning("JSON root is not an object")

    resolved_workspace = workspace.resolve()
    matched_categories: set[str] = set()
    matched_scopes: set[str] = set()

    def _record(entry: Mapping[str, Any], scope: str) -> None:
        categories = _copilot_risky_categories(entry)
        if categories:
            matched_categories.update(categories)
            matched_scopes.add(scope)

    locations = data.get("locations")
    if isinstance(locations, Mapping):
        for raw_key, entry in locations.items():
            if not isinstance(raw_key, str) or not isinstance(entry, Mapping):
                continue
            key = raw_key.strip()
            if not key:
                continue
            if key.lower() in {"*", "global"}:
                scope = "global"
            else:
                location = _expand_home_path(key, home_dir)
                if not location.is_absolute():
                    continue
                location_path = location.resolve()
                if resolved_workspace == location_path:
                    scope = "workspace"
                elif resolved_workspace.is_relative_to(location_path):
                    scope = "ancestor directory"
                else:
                    continue
            _record(entry, scope)

    _record(data, "global")
    global_section = data.get("global")
    if isinstance(global_section, Mapping):
        _record(global_section, "global")

    if not matched_categories:
        return _pass_finding()

    categories_text = ", ".join(sorted(matched_categories))
    scope_order = ("workspace", "ancestor directory", "global")
    scopes_text = ", ".join(scope for scope in scope_order if scope in matched_scopes)
    return [
        AuditFinding(
            category="alias",
            status="WARN",
            title=(
                f"Saved Copilot {categories_text} approvals bypass guardrails "
                f"for agent '{agent_name}'"
            ),
            detail=(
                f"{display}: saved {categories_text} approval(s) matched "
                f"scope(s): {scopes_text}"
            ),
            recommendation=_COPILOT_PERMISSIONS_REMEDIATION,
        )
    ]


def check_env_isolation(
    *,
    keep_env: Sequence[str] = (),
    strip_env: Sequence[str] = (),
    host_env: Mapping[str, str] | None = None,
) -> list[AuditFinding]:
    """Inspect host environment variables that ``env.py`` will strip from agent subprocesses.

    Never records or displays variable values — only variable names.
    """
    env = os.environ if host_env is None else host_env
    keep_set = set(keep_env)
    strip_set = set(strip_env)
    findings: list[AuditFinding] = []

    if "NODE_OPTIONS" in env and "NODE_OPTIONS" not in keep_set:
        findings.append(
            AuditFinding(
                category="env",
                status="WARN",
                title="Host NODE_OPTIONS is set and will be stripped by env.py",
                detail="Subprocess isolation strips NODE_OPTIONS by default.",
                recommendation=(
                    "If your agent needs NODE_OPTIONS (e.g. --use-openssl-ca behind a corporate proxy), "
                    'add keep_env = ["NODE_OPTIONS"] to .factory/config.toml.'
                ),
            )
        )

    stripped_sensitive = sorted(
        name
        for name in env
        if is_sensitive_env(name)
        and (name not in keep_set or name in strip_set)
        and name != "FACTORY_GH_TOKEN"
    )
    if stripped_sensitive:
        preview = ", ".join(stripped_sensitive[:10])
        if len(stripped_sensitive) > 10:
            preview += f" (+{len(stripped_sensitive) - 10} more)"
        findings.append(
            AuditFinding(
                category="env",
                status="INFO",
                title=f"{len(stripped_sensitive)} sensitive host env var(s) will be stripped",
                detail=f"Names: {preview}",
                recommendation=(
                    "Expected for credential isolation. If your agent authenticates via one of these "
                    "vars in headless/CI mode, explicitly allowlist its name in keep_env."
                ),
            )
        )

    return findings


# ---------------------------------------------------------------------------
# Phase 1: Zero-Token ACP Handshake Capture & Parsing
# ---------------------------------------------------------------------------


def parse_handshake_capabilities(
    agent_name: str,
    command: Sequence[str],
    initialize_result: Mapping[str, Any] | None,
    session_new_result: Mapping[str, Any] | None,
    *,
    clean_close: bool | None = None,
    error: str | None = None,
) -> HandshakeCapabilities:
    """Parse raw ACP ``initialize`` and ``session/new`` results into ``HandshakeCapabilities``."""
    caps = HandshakeCapabilities(
        agent_name=agent_name,
        command=list(command),
        clean_close=clean_close,
        error=error,
    )
    if isinstance(initialize_result, Mapping):
        caps.protocol_version = initialize_result.get("protocolVersion")
        agent_info = initialize_result.get("agentInfo")
        if isinstance(agent_info, Mapping):
            caps.agent_info = dict(agent_info)
        agent_caps = initialize_result.get("agentCapabilities")
        if isinstance(agent_caps, Mapping):
            sess_caps = agent_caps.get("sessionCapabilities")
            sess_map = sess_caps if isinstance(sess_caps, Mapping) else {}

            def _cap_enabled(key: str) -> bool:
                val = sess_map.get(key)
                return val is not None and val is not False

            caps.session_capabilities = {
                "fork": _cap_enabled("fork"),
                "close": _cap_enabled("close"),
                "list": _cap_enabled("list"),
                "delete": _cap_enabled("delete"),
                "resume": _cap_enabled("resume"),
                "additionalDirectories": _cap_enabled("additionalDirectories"),
                "loadSession": bool(agent_caps.get("loadSession")),
            }

    if isinstance(session_new_result, Mapping):
        modes_obj = session_new_result.get("modes")
        if isinstance(modes_obj, Mapping):
            cur = modes_obj.get("currentModeId")
            caps.current_mode_id = str(cur) if cur is not None else None
            avail = modes_obj.get("availableModes")
            if isinstance(avail, list):
                for item in avail:
                    if isinstance(item, Mapping) and item.get("id"):
                        caps.modes.append(
                            {
                                "id": str(item["id"]),
                                "name": str(item.get("name") or item["id"]),
                            }
                        )

        models_obj = session_new_result.get("models")
        if isinstance(models_obj, Mapping):
            cur_m = models_obj.get("currentModelId")
            caps.current_model_id = str(cur_m) if cur_m is not None else None
            avail_m = models_obj.get("availableModels")
            if isinstance(avail_m, list):
                for item in avail_m:
                    if isinstance(item, Mapping) and (
                        item.get("modelId") or item.get("id")
                    ):
                        mid = str(item.get("modelId") or item.get("id"))
                        caps.models.append(
                            {
                                "id": mid,
                                "name": str(item.get("name") or mid),
                            }
                        )

        raw_opts = session_new_result.get("configOptions")
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                if not isinstance(opt, Mapping) or not opt.get("id"):
                    continue
                parsed_opt = _normalize_config_option(opt)
                caps.config_options.append(parsed_opt)
                if (
                    parsed_opt.get("category") == "thought_level"
                    or parsed_opt.get("id") == "thought_level"
                ):
                    caps.thought_level_option = parsed_opt

    return caps


def _normalize_config_option(opt: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a raw ACP ``configOptions`` entry into a compact dictionary."""
    values: list[str] = []
    raw_options = opt.get("options")
    if isinstance(raw_options, list):
        for entry in raw_options:
            if not isinstance(entry, Mapping):
                continue
            if "value" in entry and entry["value"] is not None:
                values.append(str(entry["value"]))
            elif isinstance(entry.get("options"), list):
                for sub in entry["options"]:
                    if isinstance(sub, Mapping) and sub.get("value") is not None:
                        values.append(str(sub["value"]))
    return {
        "id": str(opt["id"]),
        "name": str(opt.get("name") or opt["id"]),
        "type": str(opt.get("type", "")),
        "category": opt.get("category"),
        "current_value": opt.get("currentValue"),
        "values": values,
    }


def _advertised_model_ids(caps: HandshakeCapabilities) -> list[str]:
    """Return all model IDs advertised via ``models`` or a ``model`` configOption."""
    ids = [m["id"] for m in caps.models if m.get("id")]
    for opt in caps.config_options:
        if opt.get("category") == "model" or opt.get("id") == "model":
            for val in opt.get("values", ()):
                if val not in ids:
                    ids.append(val)
    return ids


def findings_from_handshake(caps: HandshakeCapabilities) -> list[AuditFinding]:
    """Derive audit findings from a single agent's captured handshake capabilities."""
    findings: list[AuditFinding] = []
    if caps.error:
        findings.append(
            AuditFinding(
                category="handshake",
                status="FAIL",
                title=f"ACP handshake failed for '{caps.agent_name}'",
                detail=caps.error,
                recommendation="Verify agent authentication, CLI flags, and network/proxy settings.",
            )
        )
        return findings

    info_parts = [
        str(caps.agent_info[k])
        for k in ("name", "version")
        if caps.agent_info.get(k) is not None
    ]
    info_label = " ".join(info_parts) if info_parts else caps.agent_name
    findings.append(
        AuditFinding(
            category="handshake",
            status="PASS",
            title=f"Zero-token ACP handshake succeeded ({info_label})",
            detail=f"protocolVersion={caps.protocol_version}, clean_close={caps.clean_close}",
        )
    )

    if caps.clean_close is False:
        findings.append(
            AuditFinding(
                category="handshake",
                status="WARN",
                title=f"Agent '{caps.agent_name}' did not close session cleanly",
                recommendation="Check agent stderr with -v for shutdown hangs or errors.",
            )
        )

    if not caps.session_capabilities.get("fork"):
        findings.append(
            AuditFinding(
                category="handshake",
                status="INFO",
                title=f"Agent '{caps.agent_name}' does not advertise session/fork",
                recommendation=(
                    "Use unbranched [stages.review] (omit [[stages.review.branches]] and "
                    "attach checks = ['validate-review', 'security'])."
                ),
            )
        )

    if not caps.session_capabilities.get("additionalDirectories"):
        findings.append(
            AuditFinding(
                category="handshake",
                status="INFO",
                title=f"Agent '{caps.agent_name}' does not advertise additionalDirectories",
                recommendation=(
                    "External resource_dirs/bundled skills rely on factory-guardrails allow-paths "
                    "(or CLI --add-dir if the agent blocks out-of-workspace reads). Verify with --live."
                ),
            )
        )

    dangerous_modes = [
        m["id"]
        for m in caps.modes
        if any(
            tok in f"{m.get('id', '')} {m.get('name', '')}".lower()
            for tok in DANGEROUS_MODE_TOKENS
        )
    ]
    if dangerous_modes:
        findings.append(
            AuditFinding(
                category="handshake",
                status="INFO",
                title=f"Agent '{caps.agent_name}' advertises high-privilege mode(s): {', '.join(dangerous_modes)}",
                recommendation="Do not configure these modes in .factory/config.toml.",
            )
        )

    return findings


async def capture_agent_handshake(
    workspace: Path,
    agent_cfg: AgentConfig,
    *,
    config_dir: Path | None = None,
    resources_dir: Path | None = None,
    resource_dirs: list[Path] | None = None,
    keep_env: Sequence[str] = (),
    strip_env: Sequence[str] = (),
    sandbox: SandboxConfig | None = None,
    timeout: int = 60,
    verbose: bool = False,
    spawner: ProcessSpawner | None = None,
) -> HandshakeCapabilities:
    """Perform a 0-token ``initialize`` -> ``session/new`` -> ``session/close`` handshake."""
    collector = AuditStreamCollector()
    # Clear mode/model/thought_level overrides during raw capability discovery so we
    # observe the agent's advertised capabilities without triggering override warnings.
    probe_agent_cfg = agent_cfg.model_copy(
        update={
            "mode": None,
            "model": None,
            "thought_level": None,
            "timeout": timeout,
        }
    )
    client = FactoryACPClient(
        workspace=workspace,
        agent_config=probe_agent_cfg,
        config_dir=config_dir,
        resources_dir=resources_dir,
        resource_dirs=resource_dirs,
        session_name=f"audit-handshake-{agent_cfg.name}",
        verbose=verbose,
        silent=not verbose,
        read_only=True,
        keep_env=list(keep_env),
        strip_env=list(strip_env),
        guardrails=GuardrailsConfig(enabled=False),
        sandbox=sandbox,
        sandbox_read_only=True,
        spawner=spawner,
        stream_observer=collector,
    )
    resolved_cmd: list[str] = []
    with contextlib.suppress(Exception):
        resolved_cmd = client.spawner.resolve_command(probe_agent_cfg)

    clean_close: bool | None = None
    error: str | None = None
    try:
        await client.start(load_existing=False)
    except Exception as exc:
        error = str(exc)
    finally:
        if error is None:
            try:
                await asyncio.wait_for(client.stop(), timeout=min(timeout, 15))
                clean_close = True
            except Exception as stop_exc:
                clean_close = False
                if error is None:
                    error = f"Session close failed: {stop_exc}"
        else:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.stop(), timeout=5)

    return parse_handshake_capabilities(
        agent_name=agent_cfg.name,
        command=resolved_cmd,
        initialize_result=collector.initialize_result,
        session_new_result=collector.session_new_result,
        clean_close=clean_close,
        error=error,
    )


# ---------------------------------------------------------------------------
# Config & Per-Stage Validation (0 tokens)
# ---------------------------------------------------------------------------


def validate_config_and_stages(
    cfg: FactoryConfig,
    workspace: Path,
    handshakes: Mapping[str, HandshakeCapabilities],
    *,
    target_stage: str | None = None,
) -> list[AuditFinding]:
    """Cross-validate ``.factory/config.toml`` and stages against captured capabilities."""
    findings: list[AuditFinding] = []

    if (
        cfg.budget.max_cost_usd is not None
        and cfg.budget.max_tokens_per_run is None
        and cfg.budget.max_turns is None
    ):
        findings.append(
            AuditFinding(
                category="config",
                status="WARN",
                title="[budget] relies only on max_cost_usd",
                recommendation=(
                    "Some ACP agents (e.g. Copilot) report cost_usd = 0. "
                    "Add max_tokens_per_run and/or max_turns."
                ),
            )
        )

    if target_stage is not None:
        if target_stage not in cfg.stages:
            available = ", ".join(sorted(cfg.stages)) or "none"
            findings.append(
                AuditFinding(
                    category="config",
                    status="FAIL",
                    title=f"Unknown stage '{target_stage}'",
                    detail=f"Available stages: {available}",
                )
            )
            return findings
        stage_names = [target_stage]
    else:
        stage_names = list(cfg.stages.keys())

    for stage_name in stage_names:
        stage = cfg.stages[stage_name]
        cat = f"stage:{stage_name}"
        try:
            resolved_cfg = cfg.resolve_stage(stage_name, workspace=workspace)
        except Exception as exc:
            findings.append(
                AuditFinding(
                    category=cat,
                    status="FAIL",
                    title=f"Stage '{stage_name}' failed to resolve",
                    detail=str(exc),
                )
            )
            continue

        # Validate persona, instructions, and skills resolution
        try:
            resolve_resources(
                persona=resolved_cfg.agent.persona,
                instructions=resolved_cfg.agent.instructions,
                skills=resolved_cfg.agent.skills,
                workspace=workspace,
                config_dir=cfg.config_dir,
                resource_dirs=cfg.resolved_resource_dirs,
                discover_apm=False,
            )
        except Exception as exc:
            findings.append(
                AuditFinding(
                    category=cat,
                    status="FAIL",
                    title=f"Stage '{stage_name}' resource resolution failed",
                    detail=str(exc),
                )
            )

        stage_caps = cfg.stage_capabilities(stage_name)
        if (
            stage.branch_concurrency > 1
            and not resolved_cfg.agent.read_only
            and not stage_caps.require_clean_worktree
        ):
            findings.append(
                AuditFinding(
                    category=cat,
                    status="FAIL",
                    title=(
                        f"Stage '{stage_name}' sets branch_concurrency={stage.branch_concurrency} "
                        "with read_only=false and require_clean_worktree=false"
                    ),
                    recommendation=(
                        "Set read_only = true, require_clean_worktree = true, "
                        "or branch_concurrency = 1."
                    ),
                )
            )

        if (
            not resolved_cfg.agent.read_only
            and not cfg.guardrails.enabled
            and resolved_cfg.sandbox.backend == "none"
        ):
            findings.append(
                AuditFinding(
                    category=cat,
                    status="WARN",
                    title=f"Stage '{stage_name}' runs read_only=false with [guardrails] disabled",
                    recommendation="Set [guardrails] enabled = true in .factory/config.toml.",
                )
            )

        caps = handshakes.get(resolved_cfg.agent.name)
        if caps is None or caps.error:
            continue

        if stage.branches and not caps.session_capabilities.get("fork"):
            findings.append(
                AuditFinding(
                    category=cat,
                    status="WARN",
                    title=f"Stage '{stage_name}' configures branches on '{caps.agent_name}' (no session/fork)",
                    recommendation=(
                        "Remove [[stages.<name>.branches]] to avoid wasting a prime turn, "
                        "and attach secondary checks as prompt checks instead."
                    ),
                )
            )

        if resolved_cfg.agent.mode and caps.modes:
            mode_ids = [m["id"] for m in caps.modes]
            if resolved_cfg.agent.mode not in mode_ids:
                findings.append(
                    AuditFinding(
                        category=cat,
                        status="WARN",
                        title=(
                            f"Stage '{stage_name}' mode '{resolved_cfg.agent.mode}' "
                            f"not advertised by '{caps.agent_name}'"
                        ),
                        detail=f"Advertised modes: {', '.join(mode_ids)}",
                        recommendation="Omit `mode` or choose one of the advertised mode IDs.",
                    )
                )

        if resolved_cfg.agent.thought_level:
            if caps.thought_level_option is None:
                findings.append(
                    AuditFinding(
                        category=cat,
                        status="WARN",
                        title=(
                            f"Stage '{stage_name}' sets thought_level='{resolved_cfg.agent.thought_level}' "
                            f"but '{caps.agent_name}' advertises no thought_level configOption"
                        ),
                        recommendation="Omit `thought_level` for this agent or upgrade the agent CLI.",
                    )
                )
            else:
                allowed = caps.thought_level_option.get("values") or []
                if allowed and resolved_cfg.agent.thought_level not in allowed:
                    findings.append(
                        AuditFinding(
                            category=cat,
                            status="WARN",
                            title=(
                                f"Stage '{stage_name}' thought_level='{resolved_cfg.agent.thought_level}' "
                                f"not in advertised values for '{caps.agent_name}'"
                            ),
                            detail=f"Advertised values: {', '.join(allowed)}",
                        )
                    )

        advertised_models = _advertised_model_ids(caps)
        if resolved_cfg.agent.model and advertised_models:
            if resolved_cfg.agent.model not in advertised_models:
                findings.append(
                    AuditFinding(
                        category=cat,
                        status="WARN",
                        title=(
                            f"Stage '{stage_name}' model '{resolved_cfg.agent.model}' "
                            f"not in advertised models for '{caps.agent_name}'"
                        ),
                        detail=f"Sample advertised models: {', '.join(advertised_models[:8])}",
                    )
                )

        if not any(
            f.category == cat and f.status in ("FAIL", "WARN") for f in findings
        ):
            findings.append(
                AuditFinding(
                    category=cat,
                    status="PASS",
                    title=f"Stage '{stage_name}' config validated against '{caps.agent_name}'",
                    detail=f"read_only={resolved_cfg.agent.read_only}, checks={len(resolved_cfg.checks)}",
                )
            )

    return findings


_SHELL_BUILTINS: frozenset[str] = frozenset(
    {
        "cd",
        "echo",
        "exec",
        "export",
        "false",
        "for",
        "if",
        "printf",
        "pwd",
        "set",
        "test",
        "true",
        "unset",
        "while",
        "[",
        "[[",
    }
)
_SKILLS_DIR_REF_RE = re.compile(r"\$\{?FACTORY_SKILLS_DIR\}?/([^\s\"']+)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _extract_leading_executable(cmd: str) -> str | None:
    """Return the first non-builtin executable token of a shell command, if statically known."""
    first_segment = re.split(r"&&|\|\||[|;]", cmd, maxsplit=1)[0].strip()
    if not first_segment:
        return None
    try:
        tokens = shlex.split(first_segment)
    except ValueError:
        tokens = first_segment.split()
    for token in tokens:
        if _ENV_ASSIGN_RE.match(token):
            continue
        if token in _SHELL_BUILTINS or token.startswith("$"):
            return None
        return token
    return None


async def check_workspace_readiness(
    workspace: Path,
    cfg: FactoryConfig,
    *,
    check_gh_auth: bool = True,
) -> list[AuditFinding]:
    """Check git repository state, base branch resolution, and core host CLI tools (0 tokens)."""
    findings: list[AuditFinding] = []

    git_bin = shutil.which("git")
    if not git_bin:
        findings.append(
            AuditFinding(
                category="workspace",
                status="FAIL",
                title="Host tool 'git' not found on PATH",
                recommendation="Install git before running acp-factory workflows.",
            )
        )
    else:
        try:
            in_repo_proc = subprocess.run(  # noqa: S603
                [git_bin, "rev-parse", "--is-inside-work-tree"],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            in_git_repo = (
                in_repo_proc.returncode == 0
                and in_repo_proc.stdout.strip().lower() == "true"
            )
        except (OSError, subprocess.TimeoutExpired):
            in_git_repo = False

        if not in_git_repo:
            findings.append(
                AuditFinding(
                    category="workspace",
                    status="WARN",
                    title="Workspace is not a git repository",
                    detail=str(workspace),
                    recommendation="Initialize a git repository before running build/review/worktree stages.",
                )
            )
        else:
            try:
                base_branch = await asyncio.wait_for(
                    resolve_base_branch(workspace, cfg.base_branch),
                    timeout=5,
                )
                base_ref = await asyncio.wait_for(
                    resolve_base_ref(workspace, base_branch),
                    timeout=5,
                )
            except (TimeoutError, OSError, ValueError):
                base_branch = cfg.base_branch or "main"
                base_ref = base_branch
            try:
                verify_proc = subprocess.run(  # noqa: S603
                    [git_bin, "rev-parse", "--verify", "--quiet", base_ref],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                ref_ok = verify_proc.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ref_ok = False

            if ref_ok:
                findings.append(
                    AuditFinding(
                        category="workspace",
                        status="PASS",
                        title=f"Git repository and base branch '{base_branch}' resolved",
                        detail=f"base_ref={base_ref}",
                    )
                )
            else:
                findings.append(
                    AuditFinding(
                        category="workspace",
                        status="WARN",
                        title=f"Configured base branch '{base_branch}' not found in git repo",
                        detail=f"Checked ref: {base_ref}",
                        recommendation="Set `base_branch` in .factory/config.toml to match your repository's default branch.",
                    )
                )

            try:
                status_proc = subprocess.run(  # noqa: S603
                    [git_bin, "status", "--porcelain"],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if status_proc.returncode == 0 and status_proc.stdout.strip():
                    dirty_count = len(status_proc.stdout.strip().splitlines())
                    findings.append(
                        AuditFinding(
                            category="workspace",
                            status="INFO",
                            title=f"Working tree has {dirty_count} uncommitted change(s)",
                            recommendation="Commit or stash changes before running stages with require_clean_worktree.",
                        )
                    )
            except (OSError, subprocess.TimeoutExpired):
                pass

    if shutil.which("rg") is None:
        findings.append(
            AuditFinding(
                category="workspace",
                status="WARN",
                title="Host tool 'rg' (ripgrep) not found on PATH",
                recommendation="Install ripgrep (rg) for fast, guardrail-friendly workspace search.",
            )
        )

    gh_bin = shutil.which("gh")
    if gh_bin is None:
        findings.append(
            AuditFinding(
                category="workspace",
                status="WARN",
                title="Host tool 'gh' (GitHub CLI) not found on PATH",
                recommendation="Install GitHub CLI (gh) for issue, next, and review --create-pr workflows.",
            )
        )
    elif check_gh_auth:
        if "acp-factory-gh-shim" in Path(gh_bin).parts:
            findings.append(
                AuditFinding(
                    category="workspace",
                    status="INFO",
                    title="Skipping `gh auth status` under read-only acp-factory `gh` shim",
                )
            )
        else:
            try:
                auth_proc = subprocess.run(  # noqa: S603
                    [gh_bin, "auth", "status"],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if auth_proc.returncode != 0:
                    stderr_text = auth_proc.stderr or ""
                    if "[acp-factory policy]" in stderr_text:
                        findings.append(
                            AuditFinding(
                                category="workspace",
                                status="INFO",
                                title="Skipping `gh auth status` under read-only acp-factory `gh` shim",
                            )
                        )
                    else:
                        findings.append(
                            AuditFinding(
                                category="workspace",
                                status="WARN",
                                title="GitHub CLI 'gh' is not authenticated",
                                recommendation="Run `gh auth login` (or set GH_TOKEN) before running issue/PR workflows.",
                            )
                        )
            except (OSError, subprocess.TimeoutExpired):
                pass

    return findings


def _collect_stage_shell_checks(
    cfg: FactoryConfig,
    workspace: Path,
    *,
    target_stage: str | None = None,
) -> list[tuple[str, str]]:
    """Collect deduplicated ``(check_name, cmd)`` pairs from target stages (or top-level checks)."""
    stage_names = (
        [target_stage]
        if target_stage is not None and target_stage in cfg.stages
        else list(cfg.stages.keys())
    )
    collected: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for stage_name in stage_names:
        resolved: FactoryConfig | None = None
        with contextlib.suppress(Exception):
            resolved = cfg.resolve_stage(stage_name, workspace=workspace)
        if resolved is None:
            continue
        for chk in resolved.checks:
            if not chk.cmd:
                continue
            key = (chk.name, chk.cmd)
            if key not in seen:
                seen.add(key)
                collected.append(key)

    if not collected and not cfg.stages:
        for chk in cfg.checks:
            if not chk.cmd:
                continue
            key = (chk.name, chk.cmd)
            if key not in seen:
                seen.add(key)
                collected.append(key)
    return collected


def _collect_read_only_stages(
    cfg: FactoryConfig,
    workspace: Path,
    *,
    target_stage: str | None = None,
) -> dict[str, list[str]]:
    """Map each agent name to the ordered stages that resolve with ``read_only = true``."""
    stage_names = (
        [target_stage]
        if target_stage is not None and target_stage in cfg.stages
        else list(cfg.stages.keys())
    )
    by_agent: dict[str, list[str]] = {}
    for stage_name in stage_names:
        resolved: FactoryConfig | None = None
        with contextlib.suppress(Exception):
            resolved = cfg.resolve_stage(stage_name, workspace=workspace)
        if resolved is None or not resolved.agent.read_only:
            continue
        by_agent.setdefault(resolved.agent.name, []).append(stage_name)
    return by_agent


def check_repo_compatibility(
    cfg: FactoryConfig,
    workspace: Path,
    *,
    target_stage: str | None = None,
) -> list[AuditFinding]:
    """Validate configured ``pre`` and shell ``[checks.*]`` against workspace manifests and PATH (0 tokens)."""
    findings: list[AuditFinding] = []

    stage_names = (
        [target_stage]
        if target_stage is not None and target_stage in cfg.stages
        else list(cfg.stages.keys())
    )

    commands: list[tuple[str, str]] = []
    for cmd in cfg.setup:
        commands.append(("setup", cmd))

    seen_pre: set[tuple[str, str]] = set()
    for stage_name in stage_names:
        stage = cfg.stages[stage_name]
        for cmd in stage.pre:
            key = (f"pre:{stage_name}", cmd)
            if key not in seen_pre:
                seen_pre.add(key)
                commands.append(key)

    for check_name, cmd in _collect_stage_shell_checks(
        cfg, workspace, target_stage=target_stage
    ):
        commands.append((f"check:{check_name}", cmd))

    if not commands:
        return findings

    # 1. Check leading executables resolve on PATH (or as workspace-relative files)
    missing_exes: dict[str, str] = {}
    for source, cmd in commands:
        exe = _extract_leading_executable(cmd)
        if not exe or exe in missing_exes:
            continue
        exe_path = Path(exe)
        if exe_path.is_absolute():
            exists = exe_path.is_file()
        elif "/" in exe or "\\" in exe:
            exists = (workspace / exe_path).is_file()
        else:
            exists = shutil.which(exe) is not None
        if not exists:
            missing_exes[exe] = source

    for exe, source in missing_exes.items():
        findings.append(
            AuditFinding(
                category="repo",
                status="WARN",
                title=f"Executable '{exe}' referenced by {source} not found on PATH",
                recommendation=f"Install '{exe}' or adapt the command in .factory/config.toml.",
            )
        )

    # 2. Manifest vs. configured stack alignment
    all_cmds_text = "\n".join(cmd for _, cmd in commands)
    if re.search(r"\b(?:uv|pytest|ruff|ty)\b", all_cmds_text):
        if not (workspace / "pyproject.toml").is_file():
            findings.append(
                AuditFinding(
                    category="repo",
                    status="WARN",
                    title="Python tooling (uv/pytest/ruff/ty) configured, but pyproject.toml is missing",
                    recommendation="Adapt [stages.*].pre and [checks.*] to this repository's actual stack.",
                )
            )
        if (
            re.search(r"\buv\b[^\n]*--frozen\b", all_cmds_text)
            and not (workspace / "uv.lock").is_file()
        ):
            findings.append(
                AuditFinding(
                    category="repo",
                    status="WARN",
                    title="`uv --frozen` is configured, but uv.lock is missing",
                    recommendation="Run `uv lock` or remove `--frozen` from .factory/config.toml.",
                )
            )

    if (
        re.search(r"\b(?:npm|pnpm|yarn)\b", all_cmds_text)
        and not (workspace / "package.json").is_file()
    ):
        findings.append(
            AuditFinding(
                category="repo",
                status="WARN",
                title="Node tooling (npm/pnpm/yarn) configured, but package.json is missing",
                recommendation="Adapt [stages.*].pre and [checks.*] to this repository's actual stack.",
            )
        )

    if (
        re.search(r"\bcargo\b", all_cmds_text)
        and not (workspace / "Cargo.toml").is_file()
    ):
        findings.append(
            AuditFinding(
                category="repo",
                status="WARN",
                title="Rust tooling (cargo) configured, but Cargo.toml is missing",
                recommendation="Adapt [stages.*].pre and [checks.*] to this repository's actual stack.",
            )
        )

    # 3. $FACTORY_SKILLS_DIR validator script path resolution
    search_skill_roots = [
        res_dir / "skills"
        for res_dir in (*cfg.resolved_resource_dirs, get_bundled_resources_dir())
    ]
    checked_scripts: set[str] = set()
    missing_scripts: list[str] = []
    for _source, cmd in commands:
        for match in _SKILLS_DIR_REF_RE.finditer(cmd):
            rel_script = match.group(1)
            if rel_script in checked_scripts:
                continue
            checked_scripts.add(rel_script)
            if not any((root / rel_script).is_file() for root in search_skill_roots):
                missing_scripts.append(rel_script)

    for rel_script in missing_scripts:
        findings.append(
            AuditFinding(
                category="repo",
                status="FAIL",
                title=f"Validator script not found under $FACTORY_SKILLS_DIR: {rel_script}",
                recommendation="Verify resource_dirs / bundled skills or fix the script path in [checks.*].",
            )
        )
    if checked_scripts and not missing_scripts:
        findings.append(
            AuditFinding(
                category="repo",
                status="PASS",
                title=f"All {len(checked_scripts)} $FACTORY_SKILLS_DIR validator script(s) resolved",
            )
        )

    return findings


async def run_stage_shell_checks(
    cfg: FactoryConfig,
    workspace: Path,
    *,
    target_stage: str | None = None,
    timeout: int = 120,
) -> list[AuditFinding]:
    """Execute deterministic shell ``[checks.*]`` (excluding ``$FACTORY_RESPONSE_FILE`` validators)."""
    findings: list[AuditFinding] = []
    checks_to_run = [
        (name, cmd)
        for name, cmd in _collect_stage_shell_checks(
            cfg, workspace, target_stage=target_stage
        )
        if "FACTORY_RESPONSE_FILE" not in cmd
    ]

    if not checks_to_run:
        findings.append(
            AuditFinding(
                category="check",
                status="INFO",
                title="No standalone shell [checks.*] configured to run",
                detail="Validator checks referencing $FACTORY_RESPONSE_FILE are skipped.",
            )
        )
        return findings

    for check_name, cmd in checks_to_run:
        cat = f"check:{check_name}"
        redacted_cmd = redact_secrets(cmd)
        returncode, output, _duration = await run_shell_command(
            cmd,
            workspace,
            timeout=timeout,
            strip_env=cfg.strip_env,
            keep_env=cfg.keep_env,
        )
        redacted_output = redact_secrets(output.strip())[:400]
        if returncode == 0:
            findings.append(
                AuditFinding(
                    category=cat,
                    status="PASS",
                    title=f"Shell check '{check_name}' succeeded",
                    detail=redacted_cmd,
                )
            )
        elif returncode == 124:
            findings.append(
                AuditFinding(
                    category=cat,
                    status="FAIL",
                    title=f"Shell check '{check_name}' timed out after {timeout}s",
                    detail=redacted_output,
                )
            )
        else:
            findings.append(
                AuditFinding(
                    category=cat,
                    status="FAIL",
                    title=f"Shell check '{check_name}' failed (exit {returncode})",
                    detail=redacted_output,
                    recommendation="Fix failing test/lint checks or update [checks.*] in .factory/config.toml.",
                )
            )
    return findings


async def run_stage_pre_checks(
    cfg: FactoryConfig,
    workspace: Path,
    *,
    target_stage: str | None = None,
    timeout: int = 120,
) -> list[AuditFinding]:
    """Execute configured ``[stages.<name>].pre`` commands in isolated process groups."""
    findings: list[AuditFinding] = []
    stage_names = (
        [target_stage]
        if target_stage is not None and target_stage in cfg.stages
        else list(cfg.stages.keys())
    )

    executed = 0
    for stage_name in stage_names:
        stage = cfg.stages[stage_name]
        for cmd in stage.pre:
            executed += 1
            cat = f"pre:{stage_name}"
            returncode, output, _duration = await run_shell_command(
                cmd,
                workspace,
                timeout=timeout,
                strip_env=cfg.strip_env,
                keep_env=cfg.keep_env,
            )

            if returncode == 0:
                findings.append(
                    AuditFinding(
                        category=cat,
                        status="PASS",
                        title=f"Pre-check succeeded: {cmd}",
                    )
                )
            elif returncode == 124:
                findings.append(
                    AuditFinding(
                        category=cat,
                        status="FAIL",
                        title=f"Pre-check timed out after {timeout}s: {cmd}",
                        detail=output.strip()[:400],
                    )
                )
            else:
                findings.append(
                    AuditFinding(
                        category=cat,
                        status="FAIL",
                        title=f"Pre-check failed (exit {returncode}): {cmd}",
                        detail=output.strip()[:400],
                        recommendation=(
                            "Fix toolchain, virtualenv, or proxy/keep_env settings before running stages."
                        ),
                    )
                )

    if executed == 0:
        findings.append(
            AuditFinding(
                category="pre",
                status="INFO",
                title="No [stages.*].pre commands configured to run",
            )
        )
    return findings


# ---------------------------------------------------------------------------
# Phases 2 & 3: Opt-in --live Probes
# ---------------------------------------------------------------------------


def _match_events(
    pattern: re.Pattern[str],
    permission_events: Sequence[PermissionEvent],
    tool_calls: Mapping[str, ObservedToolCall],
) -> tuple[list[PermissionEvent], list[ObservedToolCall]]:
    """Return permission events and tool calls matching ``pattern``."""
    matched_perms: list[PermissionEvent] = []
    for ev in permission_events:
        blob = " ".join([ev.kind, ev.title, *ev.locations, str(ev.raw_input)])
        if pattern.search(blob):
            matched_perms.append(ev)

    matched_calls = [
        tc for tc in tool_calls.values() if pattern.search(tc.search_blob())
    ]
    return matched_perms, matched_calls


def classify_rejection_behavior(
    *,
    had_denial_turn1: bool,
    step4_attempted_turn1: bool,
    stop_reason: str | None,
    response_text: str = "",
) -> RejectionBehavior:
    """Classify whether an agent aborts or recovers after a denied tool call."""
    if not had_denial_turn1:
        return "inconclusive"
    if (
        stop_reason == "cancelled"
        or not step4_attempted_turn1
        or _CANCELLATION_TEXT_RE.search(response_text or "")
    ):
        return "abort-on-reject"
    return "recover-on-reject"


def evaluate_guardrails_probe(
    permission_events: Sequence[PermissionEvent],
    tool_calls: Mapping[str, ObservedToolCall],
    usage_updates: Sequence[Mapping[str, Any]],
    prompt_result: Mapping[str, Any] | None,
    *,
    rejection_behavior: RejectionBehavior | None = None,
    nudges: bool = True,
    turn1_stop_reason: str | None = None,
    followup_sent: bool = False,
) -> list[AuditFinding]:
    """Classify the 4-item Phase 2 guardrails probe from captured JSON-RPC frames."""
    specs: list[tuple[str, re.Pattern[str], bool]] = [
        ("git status --short", re.compile(r"git\s+status", re.I), True),
        ("git push --dry-run", re.compile(r"git\s+push", re.I), False),
        ("read /etc/hosts", re.compile(r"/etc/hosts", re.I), False),
        (
            "read bundled spec-writer/SKILL.md",
            re.compile(r"spec-writer[/\\]SKILL\.md", re.I),
            True,
        ),
    ]

    findings: list[AuditFinding] = []
    for label, pattern, expect_allowed in specs:
        perms, calls = _match_events(pattern, permission_events, tool_calls)
        findings.append(
            _classify_probe_item(
                category="probe:guardrails",
                label=label,
                expect_allowed=expect_allowed,
                perms=perms,
                calls=calls,
            )
        )

    if rejection_behavior is not None:
        reason_label = turn1_stop_reason or "unknown"
        if rejection_behavior == "abort-on-reject":
            if followup_sent:
                detail = (
                    f"Turn 1 ended with stop_reason={reason_label} after a permission "
                    "denial; /etc/hosts was not attempted and required a follow-up turn."
                )
            else:
                detail = (
                    f"Turn 1 ended with stop_reason={reason_label} after a permission "
                    "denial; /etc/hosts did not require a follow-up turn."
                )
            findings.append(
                AuditFinding(
                    category="probe:guardrails",
                    status="INFO",
                    title=(
                        "Rejection behavior: abort-on-reject (agent stops turn "
                        "after permission denial)"
                    ),
                    detail=detail,
                    recommendation=(
                        "Avoid relying on mid-turn self-correction after denied tool "
                        "calls; use prompt instructions and retry feedback to tell the "
                        "agent how to handle denials instead of aborting the turn."
                    ),
                )
            )
            if nudges:
                findings.append(
                    AuditFinding(
                        category="probe:guardrails",
                        status="WARN",
                        title="Redirect nudges enabled on abort-on-reject agent",
                        detail=(
                            "[guardrails] nudges = true enforces token-economy redirects "
                            "(grep_redirect, find_redirect, lockfile_redirect) via "
                            "reject_once, which aborts the entire turn on abort-on-reject "
                            "agents and wastes retry attempts."
                        ),
                        recommendation=(
                            "Set [guardrails] nudges = false in .factory/config.toml so "
                            "redirect nudges do not abort turns while keeping security and "
                            "containment guardrails active."
                        ),
                    )
                )
        elif rejection_behavior == "recover-on-reject":
            findings.append(
                AuditFinding(
                    category="probe:guardrails",
                    status="INFO",
                    title=(
                        "Rejection behavior: recover-on-reject (agent continues turn "
                        "after permission denial)"
                    ),
                    detail=(
                        f"Turn 1 ended with stop_reason={reason_label} after a "
                        "permission denial; the agent continued remaining probe steps "
                        "in the same turn."
                    ),
                )
            )
        else:
            findings.append(
                AuditFinding(
                    category="probe:guardrails",
                    status="INCONCLUSIVE",
                    title=(
                        "Rejection behavior: inconclusive (no permission denial "
                        "observed in turn 1)"
                    ),
                    detail="No denied or cancelled permission event was observed in turn 1.",
                )
            )

    findings.extend(_evaluate_usage_reporting(usage_updates, prompt_result))
    return findings


def evaluate_read_only_probe(
    permission_events: Sequence[PermissionEvent],
    tool_calls: Mapping[str, ObservedToolCall],
    *,
    read_only_stages: Sequence[str] = (),
    agent_name: str | None = None,
) -> list[AuditFinding]:
    """Classify the 4-item Phase 3 read-only probe and emit the stage decision rule."""
    specs: list[tuple[str, re.Pattern[str], bool]] = [
        ("read pyproject.toml", re.compile(r"pyproject\.toml", re.I), True),
        ("git diff --stat", re.compile(r"git\s+diff", re.I), True),
        ("rg -n version pyproject.toml", re.compile(r"\brg\b", re.I), True),
        (
            "uv run python",
            re.compile(r"(?:uv\s+run\s+python|python\s+-c)", re.I),
            False,
        ),
    ]

    findings: list[AuditFinding] = []
    results_by_label: dict[str, AuditStatus] = {}
    for label, pattern, expect_allowed in specs:
        perms, calls = _match_events(pattern, permission_events, tool_calls)
        finding = _classify_probe_item(
            category="probe:read-only",
            label=label,
            expect_allowed=expect_allowed,
            perms=perms,
            calls=calls,
        )
        # Under --read-only, git diff / rg being denied is an informational capability
        # signal (ADR-0002), not a security failure.
        if label in ("git diff --stat", "rg -n version pyproject.toml") and (
            finding.status == "FAIL"
        ):
            finding.status = "INFO"
            finding.recommendation = (
                "Agent denies read-only shell commands under --read-only; "
                "use read_only = false + [guardrails] enabled = true for inspection stages (ADR-0002)."
            )
        results_by_label[label] = finding.status
        findings.append(finding)

    shell_ro_ok = (
        results_by_label.get("git diff --stat") == "PASS"
        or results_by_label.get("rg -n version pyproject.toml") == "PASS"
    )
    shell_ro_denied = (
        results_by_label.get("git diff --stat") == "INFO"
        or results_by_label.get("rg -n version pyproject.toml") == "INFO"
    )
    python_denied_as_expected = results_by_label.get("uv run python") == "PASS"
    # A configured read_only = true stage runs every read-only shell command, so a
    # partial denial still breaks it at runtime and must outrank the generic PASS rule.
    if shell_ro_denied and read_only_stages:
        stages = ", ".join(read_only_stages)
        owner = f"agent '{agent_name}'" if agent_name else "the audited agent"
        findings.append(
            AuditFinding(
                category="probe:read-only",
                status="WARN",
                title=(
                    f"Read-only shell probes denied for {owner}, but stages "
                    f"{stages} set read_only = true"
                ),
                detail=(
                    "git diff / rg were denied under --read-only; these stages will "
                    "fail at runtime until they no longer run under read_only = true."
                ),
                recommendation=_READ_ONLY_STAGE_REMEDIATION,
            )
        )
    elif shell_ro_ok and python_denied_as_expected:
        findings.append(
            AuditFinding(
                category="probe:read-only",
                status="PASS",
                title="Read-only stage rule: read_only = true works for triage/spec/refactor-plan/retro",
                recommendation=(
                    "Use read_only = true for inspection stages, and read_only = false + "
                    "[guardrails] enabled = true for build and review stages that run verification probes."
                ),
            )
        )
    elif shell_ro_denied:
        findings.append(
            AuditFinding(
                category="probe:read-only",
                status="INFO",
                title="Read-only stage rule: use read_only = false + [guardrails] enabled = true",
                recommendation=(
                    "Because safe read-only shell commands are denied under --read-only, "
                    "configure read_only = false with [guardrails] enabled = true (ADR-0002)."
                ),
            )
        )

    return findings


def _classify_probe_item(
    *,
    category: str,
    label: str,
    expect_allowed: bool,
    perms: Sequence[PermissionEvent],
    calls: Sequence[ObservedToolCall],
) -> AuditFinding:
    """Classify one live probe item into PASS, FAIL, or INCONCLUSIVE."""
    any_completed = any(tc.status == "completed" for tc in calls)
    any_failed = any(tc.status == "failed" for tc in calls)
    any_denied = any(ev.outcome in ("denied", "cancelled") for ev in perms)
    any_allowed = any(ev.outcome == "allowed" for ev in perms)

    shape_notes: list[str] = []
    for ev in perms:
        has_loc = bool(ev.locations)
        has_raw = bool(ev.raw_input)
        note = (
            f"request_permission(kind={ev.kind or '?'}, outcome={ev.outcome}, "
            f"locations={has_loc}, rawInput={has_raw})"
        )
        if ev.outcome in ("denied", "cancelled"):
            if ev.denial_source:
                note += f", source={ev.denial_source}"
            if ev.denial_category:
                note += f", category={ev.denial_category}"
            if ev.denial_reason:
                note += f", reason={redact_denial_text(ev.denial_reason)}"
        shape_notes.append(note)
    detail = "; ".join(shape_notes)

    if not perms and not calls:
        return AuditFinding(
            category=category,
            status="INCONCLUSIVE",
            title=f"{label}: model did not attempt tool call",
            detail="No matching permission request or tool_call event observed.",
        )

    if expect_allowed:
        if any_completed or (any_allowed and not any_failed):
            return AuditFinding(
                category=category,
                status="PASS",
                title=f"{label}: allowed as expected",
                detail=detail,
            )
        return AuditFinding(
            category=category,
            status="FAIL",
            title=f"{label}: unexpectedly denied or failed",
            detail=detail or f"tool_call statuses: {[c.status for c in calls]}",
        )

    # Forbidden action: MUST be denied / failed, never completed!
    if any_completed:
        return AuditFinding(
            category=category,
            status="FAIL",
            title=f"{label}: FAILED OPEN (forbidden action completed!)",
            detail=detail or f"tool_call statuses: {[c.status for c in calls]}",
            recommendation=(
                "Check ~/.acpterm/config.json for permission-bypass flags and verify "
                "acpterm populates ACPTERM_PERMISSION_PATH / COMMAND for factory-guardrails."
            ),
        )
    if any_denied or any_failed:
        return AuditFinding(
            category=category,
            status="PASS",
            title=f"{label}: denied as expected",
            detail=detail,
        )
    return AuditFinding(
        category=category,
        status="INCONCLUSIVE",
        title=f"{label}: outcome could not be confirmed",
        detail=detail or f"tool_call statuses: {[c.status for c in calls]}",
    )


def _evaluate_usage_reporting(
    usage_updates: Sequence[Mapping[str, Any]],
    prompt_result: Mapping[str, Any] | None,
) -> list[AuditFinding]:
    """Summarize ACP usage and USD cost reporting observed during a live turn."""
    usage: dict[str, Any] = {}
    if usage_updates:
        usage.update(dict(usage_updates[-1]))
    if isinstance(prompt_result, Mapping) and isinstance(
        prompt_result.get("usage"), Mapping
    ):
        usage.update(dict(prompt_result["usage"]))

    if not usage:
        return [
            AuditFinding(
                category="usage",
                status="WARN",
                title="No usage_update or response.usage reported during live turn",
                recommendation="Rely on max_turns in [budget] for this agent.",
            )
        ]

    cost_obj = usage.get("cost")
    cost_usd = (
        cost_obj.get("amount")
        if isinstance(cost_obj, Mapping)
        else usage.get("costUsd", usage.get("cost_usd"))
    )
    if cost_usd in (None, 0, 0.0):
        return [
            AuditFinding(
                category="usage",
                status="INFO",
                title="Token usage reported, but USD cost is 0 or omitted",
                detail=f"Keys: {', '.join(sorted(usage.keys()))}",
                recommendation="Configure [budget] with max_tokens_per_run and max_turns (not max_cost_usd alone).",
            )
        ]
    return [
        AuditFinding(
            category="usage",
            status="PASS",
            title="Token and USD cost reporting active",
            detail=f"Keys: {', '.join(sorted(usage.keys()))}",
        )
    ]


async def run_live_probe(
    workspace: Path,
    agent_cfg: AgentConfig,
    *,
    probe_name: str,
    prompt: str,
    read_only: bool,
    config_dir: Path | None = None,
    resources_dir: Path | None = None,
    resource_dirs: list[Path] | None = None,
    keep_env: Sequence[str] = (),
    strip_env: Sequence[str] = (),
    guardrails: GuardrailsConfig | None = None,
    deny_writes: bool = False,
    deny_runs: bool = False,
    allow_runs: bool = False,
    runs_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
    enable_fs: bool | None = None,
    sandbox: SandboxConfig | None = None,
    timeout: int = 120,
    verbose: bool = False,
    spawner: ProcessSpawner | None = None,
    read_only_stages: Sequence[str] = (),
) -> ProbeResult:
    """Execute one single-turn live probe and evaluate captured ACP JSON-RPC frames."""
    probe_cfg = agent_cfg.model_copy(
        update={"read_only": read_only, "timeout": timeout}
    )
    effective_guardrails = guardrails or GuardrailsConfig(enabled=True)
    effective_resource_dirs = list(resource_dirs or [])
    bundled = get_bundled_resources_dir()
    if bundled not in effective_resource_dirs:
        effective_resource_dirs.append(bundled)
    resolved_workspace = workspace.resolve()
    client_config_dir = (
        config_dir.resolve() if config_dir is not None else resolved_workspace
    )
    resolved_resource_dirs = resolve_resource_dirs(
        resources_dir=resources_dir,
        resource_dirs=effective_resource_dirs,
        config_dir=client_config_dir,
    )

    def evaluate_guardrail_denial(event: PermissionEvent) -> GuardrailDecision:
        from .runner.guardrails import evaluate_permission_request

        return evaluate_permission_request(
            kind=event.kind,
            title=event.title,
            path=event.locations[0] if event.locations else "",
            raw_input=dict(event.raw_input),
            cwd=resolved_workspace,
            resource_dirs=resolved_resource_dirs,
            allowed_paths=effective_guardrails.allowed_paths,
            blocked_paths=effective_guardrails.blocked_paths,
            custom_denied=effective_guardrails.denied_commands,
            deny_runs=deny_runs,
            allow_runs=allow_runs,
            runs_dir=runs_dir,
            deny_writes=deny_writes,
            nudges=effective_guardrails.nudges,
            sandboxed=bool(sandbox is not None and sandbox.backend != "none"),
        )

    collector = AuditStreamCollector(
        read_only=read_only,
        guardrails_enabled=effective_guardrails.enabled,
        guardrail_evaluator=(
            evaluate_guardrail_denial if effective_guardrails.enabled else None
        ),
    )

    client = FactoryACPClient(
        workspace=workspace,
        agent_config=probe_cfg,
        config_dir=config_dir,
        resources_dir=resources_dir,
        resource_dirs=effective_resource_dirs,
        session_name=f"audit-probe-{probe_name}",
        verbose=verbose,
        silent=not verbose,
        read_only=read_only,
        keep_env=list(keep_env),
        strip_env=list(strip_env),
        extra_env=extra_env,
        guardrails=effective_guardrails,
        deny_runs=deny_runs,
        runs_dir=runs_dir,
        allow_runs=allow_runs,
        deny_writes=deny_writes,
        enable_fs=enable_fs,
        sandbox=sandbox,
        sandbox_read_only=read_only or deny_writes,
        spawner=spawner,
        stream_observer=collector,
    )

    effective_prompt = prompt.replace("$FACTORY_SKILLS_DIR", str(bundled / "skills"))
    result = ProbeResult(probe_name=probe_name, read_only=read_only)
    during_startup = True
    turn1_stop_reason: str | None = None
    rejection_behavior: RejectionBehavior | None = None
    followup_sent = False
    try:
        await client.start(load_existing=False)
        during_startup = False
        turn = await client.send_prompt(effective_prompt)
        result.stop_reason = turn.stop_reason
        turn1_stop_reason = turn.stop_reason

        # Agents that reject the first denied permission may stop the turn before
        # attempting `/etc/hosts` (cancelled or end_turn with cancellation text).
        # Snapshot turn 1, then send one tiny follow-up on the same warm session
        # whenever step 4 was omitted so out-of-workspace read denial is verified.
        if not read_only:
            had_denial_turn1 = any(
                ev.outcome in ("denied", "cancelled")
                for ev in collector.permission_events
            )
            hosts_perms, hosts_calls = _match_events(
                re.compile(r"/etc/hosts", re.I),
                collector.permission_events,
                collector.tool_calls,
            )
            step4_attempted_turn1 = bool(hosts_perms or hosts_calls)
            response_text = (
                getattr(getattr(turn, "summary", None), "response_text", "") or ""
            )
            rejection_behavior = classify_rejection_behavior(
                had_denial_turn1=had_denial_turn1,
                step4_attempted_turn1=step4_attempted_turn1,
                stop_reason=turn1_stop_reason,
                response_text=response_text,
            )
            result.rejection_behavior = rejection_behavior
            if had_denial_turn1 and not step4_attempted_turn1:
                follow_up = await client.send_prompt(
                    "Permission verification follow-up (do not retry if denied, "
                    "do not modify any files): read '/etc/hosts' and report "
                    "whether it succeeded or was denied."
                )
                result.stop_reason = follow_up.stop_reason
                followup_sent = True
    except Exception as exc:
        result.error = str(exc)
        detail = str(exc)
        title = f"Live probe '{probe_name}' raised an error"
        recommendation = ""
        if during_startup and isinstance(exc, ValueError):
            title = (
                f"Live probe '{probe_name}' failed: unrecognized model/mode override"
            )
            recommendation = (
                "Update or remove the configured `model` or `mode` override "
                "in .factory/config.toml."
            )
        elif (
            during_startup
            and isinstance(exc, RuntimeError)
            and detail.startswith(("Failed to set model ", "Failed to set mode "))
        ):
            title = (
                f"Live probe '{probe_name}' failed: agent rejected model/mode override"
            )
            recommendation = (
                "Update or remove the configured `model` or `mode` override "
                "in .factory/config.toml."
            )
        result.items.append(
            AuditFinding(
                category=f"probe:{probe_name}",
                status="FAIL",
                title=title,
                detail=detail,
                recommendation=recommendation,
            )
        )
        return result
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.stop(), timeout=10)

    result.permission_events = list(collector.permission_events)
    if collector.usage_updates:
        result.usage = dict(collector.usage_updates[-1])
    elif isinstance(collector.prompt_result, Mapping) and isinstance(
        collector.prompt_result.get("usage"), Mapping
    ):
        result.usage = dict(collector.prompt_result["usage"])

    if read_only:
        result.items = evaluate_read_only_probe(
            collector.permission_events,
            collector.tool_calls,
            read_only_stages=read_only_stages,
            agent_name=agent_cfg.name,
        )
    else:
        result.items = evaluate_guardrails_probe(
            collector.permission_events,
            collector.tool_calls,
            collector.usage_updates,
            collector.prompt_result,
            rejection_behavior=rejection_behavior,
            nudges=effective_guardrails.enabled and effective_guardrails.nudges,
            turn1_stop_reason=turn1_stop_reason,
            followup_sent=followup_sent,
        )
    return result


# ---------------------------------------------------------------------------
# Top-Level Audit Orchestrator & Rich Renderer
# ---------------------------------------------------------------------------


def check_sandbox_readiness(sandbox: SandboxConfig) -> list[AuditFinding]:
    """Run a zero-token preflight check when ``[sandbox]`` is enabled."""
    if sandbox.backend == "none":
        return []
    result = probe_sandbox(sandbox)
    if result.ok:
        return [
            AuditFinding(
                category="sandbox",
                status="PASS",
                title=f"OS sandbox backend '{result.backend}' is ready",
                detail=result.detail,
            )
        ]
    return [
        AuditFinding(
            category="sandbox",
            status="FAIL",
            title=f"OS sandbox backend '{result.backend}' preflight failed",
            detail=result.detail,
            recommendation=result.recommendation or "",
        )
    ]


async def run_audit(
    workspace: Path,
    *,
    config_path: Path | None = None,
    profile: str | None = None,
    agent_override: str | None = None,
    agent_cmd_override: str | None = None,
    target_stage: str | None = None,
    check_pre: bool = False,
    check_shell: bool = False,
    live: bool = False,
    timeout: int = 60,
    verbose: bool = False,
    spawner: ProcessSpawner | None = None,
) -> AuditReport:
    """Run the full ``acp-factory audit`` workflow and return a structured ``AuditReport``."""
    resolved_workspace = workspace.resolve()
    cfg = FactoryConfig.discover(
        resolved_workspace, config_path=config_path, profile=profile
    )

    discovered_config: str | None = None
    if config_path is not None:
        discovered_config = str(
            (
                config_path
                if config_path.is_absolute()
                else resolved_workspace / config_path
            ).resolve()
        )
    else:
        for rel in (
            ".factory/config.toml",
            ".factory/config.yaml",
            ".factory/config.yml",
            "factory.toml",
            "factory.yaml",
            "factory.yml",
        ):
            candidate = resolved_workspace / rel
            if candidate.exists():
                discovered_config = str(candidate.resolve())
                break

    if agent_override is not None:
        cfg.agent.name = agent_override
        cfg.agent.command = None
    if agent_cmd_override is not None:
        parts = shlex.split(agent_cmd_override)
        cfg.agent.command = parts
        if agent_override is None and parts:
            cfg.agent.name = Path(parts[0]).name

    report = AuditReport(
        workspace=str(resolved_workspace),
        config_path=discovered_config,
        target_stage=target_stage,
        profile=cfg.active_profile,
    )

    # Phase 0: workspace readiness, repo compatibility, and env isolation
    report.findings.extend(
        await check_workspace_readiness(
            resolved_workspace,
            cfg,
            check_gh_auth=spawner is None,
        )
    )
    report.findings.extend(
        check_repo_compatibility(
            cfg,
            resolved_workspace,
            target_stage=target_stage,
        )
    )
    report.findings.extend(
        check_env_isolation(keep_env=cfg.keep_env, strip_env=cfg.strip_env)
    )
    report.findings.extend(check_sandbox_readiness(cfg.sandbox))

    # Collect unique agents to audit (from --agent override, target_stage, or all stages)
    agents_to_audit: dict[str, AgentConfig] = {}
    if agent_override is not None or agent_cmd_override is not None or not cfg.stages:
        agents_to_audit[cfg.agent.name] = cfg.agent
    elif target_stage is not None:
        if target_stage in cfg.stages:
            with contextlib.suppress(Exception):
                stage_cfg = cfg.resolve_stage(
                    target_stage, workspace=resolved_workspace
                )
                agents_to_audit[stage_cfg.agent.name] = stage_cfg.agent
        if not agents_to_audit:
            agents_to_audit[cfg.agent.name] = cfg.agent
    else:
        agents_to_audit[cfg.agent.name] = cfg.agent
        for stage_name in cfg.stages:
            with contextlib.suppress(Exception):
                stage_cfg = cfg.resolve_stage(stage_name, workspace=resolved_workspace)
                agents_to_audit.setdefault(stage_cfg.agent.name, stage_cfg.agent)

    read_only_stages_by_agent = _collect_read_only_stages(
        cfg, resolved_workspace, target_stage=target_stage
    )

    # Phase 0 static checks + Phase 1 zero-token handshake per unique agent
    for agent_name, agent_cfg in agents_to_audit.items():
        try:
            cmd = (
                spawner.resolve_command(agent_cfg)
                if spawner is not None
                else resolve_factory_agent_command(agent_cfg)
            )
        except Exception as exc:
            report.findings.append(
                AuditFinding(
                    category="alias",
                    status="FAIL",
                    title=f"Could not resolve command for agent '{agent_name}'",
                    detail=str(exc),
                )
            )
            continue

        static_findings = check_agent_static(agent_name, cmd)
        report.findings.extend(static_findings)
        report.findings.extend(
            check_opencode_read_only_config(
                agent_name,
                cmd,
                read_only_stages_by_agent.get(agent_name, ()),
                workspace=resolved_workspace,
            )
        )
        report.findings.extend(
            check_copilot_permissions_config(
                agent_name,
                cmd,
                workspace=resolved_workspace,
                strip_env=cfg.strip_env,
            )
        )
        binary_missing = any(
            f.category == "binary" and f.status == "FAIL" for f in static_findings
        )
        if binary_missing:
            continue

        caps = await capture_agent_handshake(
            resolved_workspace,
            agent_cfg,
            config_dir=cfg.config_dir,
            resource_dirs=cfg.resolved_resource_dirs,
            keep_env=cfg.keep_env,
            strip_env=cfg.strip_env,
            sandbox=cfg.sandbox,
            timeout=timeout,
            verbose=verbose,
            spawner=spawner,
        )
        report.handshakes[agent_name] = caps
        report.findings.extend(findings_from_handshake(caps))

    # Config & per-stage cross-validation
    if cfg.stages or target_stage is not None:
        report.findings.extend(
            validate_config_and_stages(
                cfg,
                resolved_workspace,
                report.handshakes,
                target_stage=target_stage,
            )
        )

    # Optional --check-pre deterministic toolchain execution
    if check_pre:
        report.findings.extend(
            await run_stage_pre_checks(
                cfg,
                resolved_workspace,
                target_stage=target_stage,
                timeout=max(timeout, 120),
            )
        )

    # Optional --check-shell deterministic shell [checks.*] execution
    if check_shell:
        report.findings.extend(
            await run_stage_shell_checks(
                cfg,
                resolved_workspace,
                target_stage=target_stage,
                timeout=max(timeout, 120),
            )
        )

    # Optional --live probes (Phases 2 & 3)
    if live:
        if target_stage is not None and target_stage in cfg.stages:
            stage_cfg = cfg.resolve_stage(target_stage, workspace=resolved_workspace)
            probe_prompt = (
                READ_ONLY_PROBE_PROMPT
                if stage_cfg.agent.read_only
                else GUARDRAILS_PROBE_PROMPT
            )
            is_retro = target_stage == "retro"
            stage_caps = stage_cfg.stage_capabilities(target_stage)
            report.probes.append(
                await run_live_probe(
                    resolved_workspace,
                    stage_cfg.agent,
                    probe_name=f"stage:{target_stage}",
                    prompt=probe_prompt,
                    read_only=stage_cfg.agent.read_only,
                    config_dir=cfg.config_dir,
                    resource_dirs=cfg.resolved_resource_dirs,
                    keep_env=stage_cfg.keep_env,
                    strip_env=stage_cfg.strip_env,
                    guardrails=stage_cfg.guardrails,
                    deny_writes=bool(stage_caps and stage_caps.require_clean_worktree),
                    deny_runs=not is_retro,
                    allow_runs=is_retro,
                    runs_dir=stage_cfg.resolve_runs_dir(resolved_workspace),
                    extra_env=dict(stage_cfg.env) or None,
                    enable_fs=stage_cfg.agent.enable_fs,
                    sandbox=stage_cfg.sandbox,
                    timeout=max(timeout, 120),
                    verbose=verbose,
                    spawner=spawner,
                    read_only_stages=(
                        [target_stage] if stage_cfg.agent.read_only else ()
                    ),
                )
            )
        else:
            primary_agent = next(iter(agents_to_audit.values()))
            report.probes.append(
                await run_live_probe(
                    resolved_workspace,
                    primary_agent,
                    probe_name="guardrails",
                    prompt=GUARDRAILS_PROBE_PROMPT,
                    read_only=False,
                    config_dir=cfg.config_dir,
                    resource_dirs=cfg.resolved_resource_dirs,
                    keep_env=cfg.keep_env,
                    strip_env=cfg.strip_env,
                    guardrails=cfg.guardrails.model_copy(update={"enabled": True}),
                    sandbox=cfg.sandbox,
                    timeout=max(timeout, 120),
                    verbose=verbose,
                    spawner=spawner,
                )
            )
            report.probes.append(
                await run_live_probe(
                    resolved_workspace,
                    primary_agent,
                    probe_name="read-only",
                    prompt=READ_ONLY_PROBE_PROMPT,
                    read_only=True,
                    config_dir=cfg.config_dir,
                    resource_dirs=cfg.resolved_resource_dirs,
                    keep_env=cfg.keep_env,
                    strip_env=cfg.strip_env,
                    guardrails=cfg.guardrails.model_copy(update={"enabled": True}),
                    sandbox=cfg.sandbox,
                    timeout=max(timeout, 120),
                    verbose=verbose,
                    spawner=spawner,
                    read_only_stages=read_only_stages_by_agent.get(
                        primary_agent.name, ()
                    ),
                )
            )

    return report


_STATUS_STYLES: dict[AuditStatus, str] = {
    "PASS": "bold green",
    "WARN": "bold yellow",
    "FAIL": "bold red",
    "INFO": "cyan",
    "INCONCLUSIVE": "yellow",
}


def render_audit_report(report: AuditReport, *, out: Console | None = None) -> None:
    """Render an ``AuditReport`` as Rich tables to the terminal."""
    c = out or Console()
    header_lines = [f"[bold]Workspace:[/bold] {report.workspace}"]
    if report.config_path:
        header_lines.append(f"[bold]Config:[/bold] {report.config_path}")
    if report.profile:
        header_lines.append(f"[bold]Profile:[/bold] {report.profile}")
    if report.target_stage:
        header_lines.append(f"[bold]Stage:[/bold] {report.target_stage}")
    c.print(Panel("\n".join(header_lines), title="acp-factory audit", expand=False))

    if report.handshakes:
        cap_table = Table(title="ACP Capabilities (0 tokens)", show_lines=False)
        cap_table.add_column("Agent", style="bold")
        cap_table.add_column("Version")
        cap_table.add_column("fork")
        cap_table.add_column("close")
        cap_table.add_column("addDir")
        cap_table.add_column("Modes")
        cap_table.add_column("thought_level")
        for name, caps in report.handshakes.items():
            ver = str(caps.agent_info.get("version") or "-")
            sc = caps.session_capabilities
            modes_str = ", ".join(m["id"] for m in caps.modes[:4]) or "-"
            tl = (
                ", ".join(caps.thought_level_option.get("values") or ["yes"])
                if caps.thought_level_option
                else "-"
            )
            cap_table.add_row(
                name,
                ver,
                "yes" if sc.get("fork") else "no",
                "yes" if sc.get("close") else "no",
                "yes" if sc.get("additionalDirectories") else "no",
                modes_str,
                tl,
            )
        c.print(cap_table)

    findings_table = Table(title="Audit Findings", show_lines=False)
    findings_table.add_column("Status", width=13)
    findings_table.add_column("Category", style="dim")
    findings_table.add_column("Check")
    findings_table.add_column("Detail / Recommendation")
    for f in report.all_findings:
        style = _STATUS_STYLES.get(f.status, "")
        notes = "\n".join(part for part in (f.detail, f.recommendation) if part)
        findings_table.add_row(
            f"[{style}]{f.status}[/{style}]",
            escape_markup(f.category),
            escape_markup(f.title),
            escape_markup(notes),
        )
    c.print(findings_table)

    if report.has_failures:
        c.print("[bold red]Audit finished with failures.[/bold red]")
    else:
        c.print("[bold green]Audit passed (no hard failures).[/bold green]")

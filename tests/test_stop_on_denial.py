"""Unit tests for the opt-in ``--stop-on-denial`` permission fail-fast path.

All agent interaction is mocked at the spawner/agent boundary, so these tests
never contact a live ACP agent or GitHub.
"""

from __future__ import annotations

import asyncio
import re
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from acp.connection import StreamDirection, StreamEvent
from rich.console import Console
from typer.testing import CliRunner

from acp_factory.acp.client import FactoryACPClient
from acp_factory.acp.permissions import (
    PermissionDenialObserver,
    PermissionEvent,
    format_denial_fix_hint,
    format_permission_denial_diagnostic,
)
from acp_factory.acp.spawn import ProcessSpawner, SpawnHandshake, SpawnSpec
from acp_factory.cli import app
from acp_factory.config import (
    AgentConfig,
    CheckConfig,
    FactoryConfig,
    GuardrailsConfig,
    RetryConfig,
)
from acp_factory.runner.guardrails import (
    evaluate_permission_request,
)
from acp_factory.runner.guardrails import (
    main as guardrails_main,
)
from acp_factory.runner.orchestrator import FactoryRunOutcome, run_factory
from acp_factory.ui.display import FactoryDisplay

_OPTIONS = [
    {"optionId": "allow-once", "kind": "allow_once"},
    {"optionId": "reject-once", "kind": "reject_once"},
]
_TOOL_CALL = {
    "toolCallId": "tc-1",
    "kind": "edit",
    "title": "Write probe.txt",
    "locations": [{"path": "probe.txt"}],
    "rawInput": {"path": "probe.txt"},
}


def _frame(direction: str, message: dict[str, Any]) -> StreamEvent:
    return StreamEvent(direction=StreamDirection(direction), message=message)


def _permission_request(
    request_id: int = 1, tool_call: dict[str, Any] | None = None
) -> Any:
    return _frame(
        "incoming",
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/request_permission",
            "params": {"toolCall": tool_call or {}, "options": _OPTIONS},
        },
    )


def _permission_response(request_id: int, result: dict[str, Any] | None) -> Any:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if result is None:
        message["error"] = {"code": -32000, "message": "denied"}
    else:
        message["result"] = result
    return _frame("outgoing", message)


def _session_update(session_update: str, update: dict[str, Any]) -> Any:
    return _frame(
        "incoming",
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": session_update, **update}},
        },
    )


def _tool_call_update(tool_call: dict[str, Any]) -> Any:
    return _session_update("tool_call", tool_call)


_DENIAL_RESPONSES = [
    pytest.param(None, id="error-response"),
    pytest.param({"outcome": {"outcome": "cancelled"}}, id="cancelled"),
    pytest.param(
        {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        id="selected-reject-kind",
    ),
    pytest.param(
        {"outcome": {"outcome": "selected", "optionId": "deny-always"}},
        id="selected-deny-option-id",
    ),
]


@pytest.mark.parametrize("response", _DENIAL_RESPONSES)
def test_observer_fires_once_on_denial(response: dict[str, Any] | None) -> None:
    """AC-1: denied and cancelled outcomes notify the armed callback exactly once."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(_permission_request(1, _TOOL_CALL))
    observer(_permission_response(1, response))
    observer(_permission_request(2, _TOOL_CALL))
    observer(_permission_response(2, response))

    assert len(observed) == 1
    assert observed[0].outcome in {"denied", "cancelled"}
    assert observed[0].kind == "edit"


@pytest.mark.parametrize(
    "result",
    [
        {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        {"outcome": {"outcome": "selected", "optionId": "allow-always"}},
        {"outcome": {"outcome": "selected", "optionId": "unknown-option"}},
        {"outcome": {"outcome": "mystery"}},
    ],
)
def test_observer_ignores_allowed_and_unknown_outcomes(
    result: dict[str, Any],
) -> None:
    """AC-1: allowed and unrecognized permission outcomes never cancel a turn."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(_permission_request(1, _TOOL_CALL))
    observer(_permission_response(1, result))

    assert observed == []


def test_observer_disarmed_callback_never_fires() -> None:
    """A disarmed observer ignores denials from a completed turn."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)
    observer.set_denial_callback(None)

    observer(_permission_request(1, _TOOL_CALL))
    observer(_permission_response(1, None))

    assert observed == []


def test_observer_enriches_request_from_cached_tool_call() -> None:
    """AC-1: metadata from prior session/update frames fills missing request fields."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(_tool_call_update(_TOOL_CALL))
    observer(_permission_request(7, {"toolCallId": "tc-1"}))
    observer(_permission_response(7, None))

    assert len(observed) == 1
    event = observed[0]
    assert event.kind == "edit"
    assert event.title == "Write probe.txt"
    assert event.locations == ["probe.txt"]
    assert event.raw_input == {"path": "probe.txt"}


@pytest.mark.parametrize(
    "event",
    [
        SimpleNamespace(message=None),
        SimpleNamespace(message="not-a-mapping"),
        _frame("incoming", {}),
        _frame("incoming", {"id": 1, "method": "session/request_permission"}),
        _frame(
            "incoming",
            {
                "method": "session/update",
                "params": {"update": {"sessionUpdate": "tool_call"}},
            },
        ),
        _frame("outgoing", {"id": 999, "result": {}}),
        _frame("outgoing", {"id": 1, "method": "session/prompt"}),
    ],
)
def test_observer_ignores_malformed_frames(event: Any) -> None:
    """Malformed or unrelated JSON-RPC frames are ignored without raising."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(event)

    assert observed == []


def test_diagnostic_redacts_secrets_and_lists_effective_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-3: diagnostic shows the denied tool call plus redacted stage config."""
    secret = "sk-live-supersecretvalue123456"
    monkeypatch.setenv("FACTORY_TEST_API_KEY", secret)
    token = "ghp_" + "A" * 36
    event = PermissionEvent(
        request_id=1,
        tool_call_id="tc-1",
        kind="edit",
        title=f"Write {secret}",
        locations=[f"src/{secret}.txt"],
        raw_input={"command": f"curl -H 'Authorization: Bearer {token}'"},
    )

    text = format_permission_denial_diagnostic(
        event,
        agent="opencode",
        read_only=True,
        guardrails_enabled=True,
        stage="build",
    )

    assert "tool: edit (Write " in text
    assert "src/" in text
    assert secret not in text
    assert token not in text
    assert "[REDACTED]" in text
    assert "stage: build" in text
    assert "agent: opencode" in text
    assert "read_only: true" in text
    assert "guardrails.enabled: true" in text
    assert 'rawInput: {"command":' in text


def test_diagnostic_handles_missing_fields_and_truncates_raw_input() -> None:
    """AC-3: empty metadata renders 'none'/'unknown' and oversized rawInput truncates."""
    event = PermissionEvent(
        request_id=1,
        tool_call_id="",
        kind="",
        title="",
        raw_input={"blob": "x" * 1000},
    )

    text = format_permission_denial_diagnostic(
        event, agent="kiro", read_only=False, guardrails_enabled=False
    )

    assert "tool: unknown (unknown)" in text
    assert "locations: none" in text
    assert "stage:" not in text
    assert "read_only: false" in text
    assert "guardrails.enabled: false" in text
    raw_line = next(line for line in text.splitlines() if "rawInput:" in line)
    assert len(raw_line.removeprefix("  rawInput: ")) == 300
    assert raw_line.endswith("...")


def test_diagnostic_redacts_sensitive_raw_input_keys_and_inline_credentials() -> None:
    """AC-3: secret-shaped keys and inline credentials are masked in rawInput."""
    event = PermissionEvent(
        request_id=1,
        tool_call_id="tc-1",
        kind="execute",
        title="Run database probe",
        raw_input={
            "password": "S3cr3t!",
            "command": "mysql -u admin -pS3cr3t! -h db.internal",
            "url": "postgres://user:hunter2@db.internal:5432/app",
            "endpoint": "https://api.example.com/v1?token=S3cr3t!",
        },
    )

    text = format_permission_denial_diagnostic(
        event, agent="opencode", read_only=True, guardrails_enabled=False
    )

    assert "S3cr3t!" not in text
    assert "hunter2" not in text
    assert "[REDACTED]" in text
    assert "db.internal" in text


def test_diagnostic_truncation_never_splits_json_escape_sequences() -> None:
    """AC-3: truncation cuts on escape boundaries, not mid ``\\uXXXX``."""
    event = PermissionEvent(
        request_id=1,
        tool_call_id="",
        kind="",
        title="",
        raw_input={"blob": "a" * 285 + "\x01" + "b" * 500},
    )

    text = format_permission_denial_diagnostic(
        event, agent="kiro", read_only=False, guardrails_enabled=False
    )

    raw_line = next(line for line in text.splitlines() if "rawInput:" in line)
    assert len(raw_line.removeprefix("  rawInput: ")) <= 300
    assert raw_line.endswith("...")
    body = raw_line.removeprefix("  rawInput: ")[:-3]
    assert not body.endswith("\\")
    assert re.search(r"\\u[0-9a-fA-F]{0,3}$", body) is None


class _BlockingAgent:
    """Fake ACP agent that emits configured frames, then waits for cancellation."""

    def __init__(self, frames: list[Any], *, block: bool) -> None:
        self.session_id = "session-1"
        self._frames = frames
        self._block = block
        self._observer: Any = None
        self._cancelled = asyncio.Event()
        self.cancel_calls = 0
        self.recorder: Any = None

    async def start(self, *, fork_from: str | None = None, **_kwargs: Any) -> None:
        _ = fork_from

    async def send_prompt(self, prompt: str, *, resources: Any = None) -> str:
        _ = (prompt, resources)
        if self._observer is not None:
            for frame in self._frames:
                self._observer(frame)
        if self._block:
            await self._cancelled.wait()
            stop_reason = "cancelled"
        else:
            stop_reason = "end_turn"
        self.recorder.add_message("done")
        self.recorder.usage = {"total_tokens": 3}
        return stop_reason

    async def cancel(self) -> None:
        self.cancel_calls += 1
        self._cancelled.set()

    async def close_session(self) -> None:
        return None

    async def delete_session(self, session_id: str | None = None) -> bool:
        _ = session_id
        return True

    async def stop(self) -> None:
        return None


class _ObservingSpawner:
    """Spawner fake that wires the client's stream observer into the fake agent."""

    def __init__(self, agent: _BlockingAgent) -> None:
        self.agent = agent
        self.create_agent_kwargs: list[dict[str, Any]] = []

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        return ["fake-agent", agent_cfg.name]

    def create_agent(self, **kwargs: Any) -> _BlockingAgent:
        self.create_agent_kwargs.append(kwargs)
        self.agent.recorder = kwargs["transcript_recorder"]
        self.agent._observer = kwargs.get("stream_observer")
        return self.agent

    def build_env(self, spec: SpawnSpec) -> dict[str, str]:
        _ = spec
        return {}

    async def start(self, agent: _BlockingAgent, spec: SpawnSpec) -> SpawnHandshake:
        await agent.start(fork_from=spec.fork_from)
        return SpawnHandshake()


def _denial_frames() -> list[Any]:
    return [
        _tool_call_update(_TOOL_CALL),
        _permission_request(1, {"toolCallId": "tc-1"}),
        _permission_response(1, None),
    ]


async def test_client_cancels_turn_on_first_denial(tmp_path: Path) -> None:
    """AC-1: stop_on_denial cancels the in-flight turn and returns the event."""
    agent = _BlockingAgent(_denial_frames(), block=True)
    spawner = _ObservingSpawner(agent)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=cast(ProcessSpawner, spawner),
        stop_on_denial=True,
    )
    await client.start()

    result = await client.send_prompt("do work", timeout=5, cancel_grace_seconds=1)

    assert result.permission_denial is not None
    assert result.permission_denial.outcome == "denied"
    assert result.permission_denial.kind == "edit"
    assert result.stop_reason == "cancelled"
    assert agent.cancel_calls == 1


async def test_client_does_not_cancel_on_allowed_permission(tmp_path: Path) -> None:
    """AC-1: an allowed permission leaves the turn and result untouched."""
    frames = [
        _permission_request(1, _TOOL_CALL),
        _permission_response(
            1, {"outcome": {"outcome": "selected", "optionId": "allow-once"}}
        ),
    ]
    agent = _BlockingAgent(frames, block=False)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=cast(ProcessSpawner, _ObservingSpawner(agent)),
        stop_on_denial=True,
    )
    await client.start()

    result = await client.send_prompt("do work", timeout=5)

    assert result.permission_denial is None
    assert agent.cancel_calls == 0


async def test_default_mode_records_denial_attribution_without_cancelling(
    tmp_path: Path,
) -> None:
    """Default mode observes and records denial attribution without cancelling turns."""
    agent = _BlockingAgent(_denial_frames(), block=False)
    spawner = _ObservingSpawner(agent)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=cast(ProcessSpawner, spawner),
    )
    await client.start()

    result = await client.send_prompt("do work", timeout=5)

    assert isinstance(
        spawner.create_agent_kwargs[0]["stream_observer"], PermissionDenialObserver
    )
    assert result.permission_denial is None
    assert agent.cancel_calls == 0
    assert len(result.summary.permissions) == 1
    perm = result.summary.permissions[0]
    assert perm["outcome"] == "denied"
    assert perm["denial_source"] == "factory-guardrails"
    assert "denial_reason" in perm
    assert "## Permissions" in result.summary.transcript_markdown
    assert "factory-guardrails" in result.summary.transcript_markdown


async def test_stop_on_denial_composes_caller_stream_observer(
    tmp_path: Path,
) -> None:
    """AC-1: a caller observer still receives every stream event when composed."""
    seen: list[Any] = []
    agent = _BlockingAgent(_denial_frames(), block=True)
    spawner = _ObservingSpawner(agent)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=cast(ProcessSpawner, spawner),
        stream_observer=seen.append,
        stop_on_denial=True,
    )
    await client.start()

    result = await client.send_prompt("do work", timeout=5, cancel_grace_seconds=1)

    assert result.permission_denial is not None
    assert len(seen) == len(_denial_frames())


def _denial_config() -> FactoryConfig:
    return FactoryConfig(
        task="Attempt a write.",
        agent=AgentConfig(name="opencode"),
        checks=[
            CheckConfig(
                name="must-not-run",
                cmd="printf ran > must-not-run-marker.txt",
            )
        ],
        retry=RetryConfig(max_attempts=3),
        guardrails=GuardrailsConfig(enabled=False),
    )


async def test_run_factory_halts_after_first_denial(tmp_path: Path) -> None:
    """AC-2: denial halts retries and checks, exits non-zero with a diagnostic."""
    agent = _BlockingAgent(_denial_frames(), block=True)
    spawner = _ObservingSpawner(agent)

    outcome = await run_factory(
        _denial_config(),
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
        stop_on_denial=True,
    )

    assert outcome.attempts_used == 1
    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.permission_denial is not None
    assert outcome.permission_denial.kind == "edit"
    assert outcome.failure_reason is not None
    assert "tool: edit" in outcome.failure_reason
    assert "agent: opencode" in outcome.failure_reason
    assert "read_only: false" in outcome.failure_reason
    assert "guardrails.enabled: false" in outcome.failure_reason
    assert not (tmp_path / "must-not-run-marker.txt").exists()


async def test_run_factory_default_keeps_retry_behavior(tmp_path: Path) -> None:
    """Regression: without stop_on_denial, denials are recorded but do not stop the run."""
    agent = _BlockingAgent(_denial_frames(), block=False)
    spawner = _ObservingSpawner(agent)

    outcome = await run_factory(
        _denial_config(),
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
    )

    assert outcome.succeeded is True
    assert outcome.exit_code == 0
    assert outcome.permission_denial is None
    assert isinstance(
        spawner.create_agent_kwargs[0]["stream_observer"], PermissionDenialObserver
    )
    assert (tmp_path / "must-not-run-marker.txt").exists()


def test_final_summary_renders_bracketed_failure_reason_literally() -> None:
    """Regression: bracketed rawInput JSON cannot corrupt Rich markup."""
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    display.show_final_summary(
        succeeded=False,
        attempts_used=1,
        max_attempts=3,
        total_duration=0.1,
        failure_reason='Permission denied: rawInput {"path": "[red]probe"}',
    )

    output = buffer.getvalue()
    assert '{"path": "[red]probe"}' in output
    assert "Permission denied" in output


def _failure_outcome() -> FactoryRunOutcome:
    return FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=1,
        total_duration_seconds=0.1,
        failure_reason="Permission denied: [denied] tool edit",
        permission_denial=PermissionEvent(
            request_id=1,
            tool_call_id="tc-1",
            kind="edit",
            title="Write probe.txt",
        ),
    )


@pytest.mark.parametrize(
    ("args", "patch_target"),
    [
        (["run", "do work", "--offline"], "acp_factory.cli.run_factory"),
        (["issue", "42", "--offline"], "acp_factory.cli.run_issue_stage"),
    ],
)
def test_cli_stop_on_denial_threads_flag_and_exits_nonzero(
    args: list[str],
    patch_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-5: both commands forward stop_on_denial and print the escaped diagnostic."""
    calls: list[dict[str, Any]] = []

    async def fake_stage(*_args: Any, **kwargs: Any) -> FactoryRunOutcome:
        calls.append(kwargs)
        return _failure_outcome()

    monkeypatch.setattr(patch_target, fake_stage)

    result = CliRunner().invoke(
        app, [*args, "--workspace", str(tmp_path), "--stop-on-denial"]
    )

    assert result.exit_code == 1
    assert calls[0]["stop_on_denial"] is True
    if patch_target.endswith("run_issue_stage"):
        assert "Permission denied: [denied] tool edit" in result.output


@pytest.mark.parametrize("command", ["run", "issue"])
def test_cli_help_documents_stop_on_denial(command: str) -> None:
    """AC-5: both commands advertise the flag in --help."""
    result = CliRunner().invoke(app, [command, "--help"])

    assert result.exit_code == 0
    assert "--stop-on-denial" in result.output


def test_issue_cli_strips_terminal_control_sequences_from_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: the issue failure line cannot inject ANSI/OSC control sequences."""
    outcome = _failure_outcome()
    outcome.failure_reason = (
        "Permission denied: \x1b]52;c;cHduZWQ=\x07 tool [red]edit[/red]"
    )

    async def fake_stage(*_args: Any, **_kwargs: Any) -> FactoryRunOutcome:
        return outcome

    monkeypatch.setattr("acp_factory.cli.run_issue_stage", fake_stage)

    result = CliRunner().invoke(
        app,
        ["issue", "42", "--offline", "--workspace", str(tmp_path), "--stop-on-denial"],
    )

    assert result.exit_code == 1
    assert "\x1b" not in result.output
    assert "\x07" not in result.output
    assert "]52;c;cHduZWQ=" in result.output
    assert "[red]edit[/red]" in result.output


def _guardrail_evaluator(tmp_path: Path, **overrides: Any) -> Any:
    """Return an in-process evaluator bound to *tmp_path* as the workspace."""

    def evaluate(event: PermissionEvent) -> Any:
        params: dict[str, Any] = {
            "kind": event.kind,
            "title": event.title,
            "path": event.locations[0] if event.locations else "",
            "raw_input": dict(event.raw_input),
            "cwd": tmp_path,
            "rg_available": True,
            "fd_available": True,
        }
        params.update(overrides)
        return evaluate_permission_request(**params)

    return evaluate


def _guarded_observer(
    tmp_path: Path,
    *,
    read_only: bool = False,
    strict_denials: bool = False,
    **overrides: Any,
) -> tuple[PermissionDenialObserver, list[PermissionEvent]]:
    observer = PermissionDenialObserver(
        read_only=read_only,
        guardrails_enabled=True,
        guardrail_evaluator=_guardrail_evaluator(tmp_path, **overrides),
        strict_denials=strict_denials,
    )
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)
    return observer, observed


def _deny(
    observer: PermissionDenialObserver,
    request_id: int,
    tool_call: dict[str, Any],
) -> None:
    observer(_permission_request(request_id, tool_call))
    observer(_permission_response(request_id, None))


def test_read_only_source_attribution_and_fix_hint() -> None:
    """AC-1: a non-read denial under read_only is attributed to acpterm."""
    observer = PermissionDenialObserver(read_only=True, guardrails_enabled=True)
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    _deny(observer, 1, _TOOL_CALL)

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_source == "acpterm read_only"
    assert event.denial_reason is not None
    assert "read_only = true" in event.denial_reason
    assert event.is_nudge is False

    text = format_permission_denial_diagnostic(
        event, agent="opencode", read_only=True, guardrails_enabled=True
    )
    assert "source: acpterm read_only" in text
    assert "reason: read_only = true" in text
    assert "hint: Set read_only = false" in text
    assert "[guardrails] enabled = true" in text


def test_guardrails_source_read_only_read_denial(tmp_path: Path) -> None:
    """AC-2: read calls under read_only route through guardrails, not acpterm."""
    blocked = tmp_path / "secret.txt"
    blocked.write_text("classified")
    observer, observed = _guarded_observer(
        tmp_path, read_only=True, blocked_paths=[str(blocked)]
    )

    _deny(
        observer,
        1,
        {
            "toolCallId": "tc-1",
            "kind": "read",
            "title": "Read secret.txt",
            "rawInput": {"path": str(blocked)},
        },
    )

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_source == "factory-guardrails"
    assert event.denial_category == "blocked_path"
    assert event.denial_reason is not None
    assert event.denial_reason.startswith("[guardrails] DENIED: ")
    assert event.is_nudge is False
    text = format_permission_denial_diagnostic(
        event, agent="opencode", read_only=True, guardrails_enabled=True
    )
    assert "source: factory-guardrails" in text
    assert "blocked_paths" in text


@pytest.mark.parametrize(
    "tool_call",
    [
        pytest.param(
            {
                "toolCallId": "tc-1",
                "kind": "search",
                "title": "Search project",
                "rawInput": {"path": "blocked.txt"},
            },
            id="search-kind",
        ),
    ],
)
def test_guardrails_source_search_denial(
    tmp_path: Path, tool_call: dict[str, Any]
) -> None:
    """AC-2: search calls under read_only route through guardrails, not acpterm."""
    blocked = tmp_path / "blocked.txt"
    blocked.write_text("classified")
    tool_call = {**tool_call, "rawInput": {"path": str(blocked)}}
    observer, observed = _guarded_observer(
        tmp_path, read_only=True, blocked_paths=[str(blocked)]
    )

    _deny(observer, 1, tool_call)

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_source == "factory-guardrails"
    assert event.denial_category == "blocked_path"
    assert event.denial_reason is not None
    assert event.denial_reason.startswith("[guardrails] DENIED: ")
    assert event.is_nudge is False


@pytest.mark.parametrize(
    ("tool_call", "use_update_cache"),
    [
        pytest.param(
            {"toolCallId": "tc-1", "title": "Grep pattern"}, False, id="safe-title"
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "Read file", "name": "read_file"},
            False,
            id="safe-title-and-name",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "name": "read_file"}, False, id="safe-name-only"
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "View file"}, False, id="view-title"
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "ReadFile"}, False, id="camelCase-read"
        ),
        pytest.param({"toolCallId": "tc-1"}, True, id="cached-session-update-name"),
    ],
)
def test_guardrails_source_omitted_kind_read_safe_denial(
    tmp_path: Path, tool_call: dict[str, Any], use_update_cache: bool
) -> None:
    """AC-3: omitted-kind read-safe calls route through guardrails."""
    blocked = tmp_path / "blocked.txt"
    blocked.write_text("classified")
    observer, observed = _guarded_observer(
        tmp_path, read_only=True, blocked_paths=[str(blocked)]
    )
    if use_update_cache:
        observer(
            _tool_call_update(
                {
                    "toolCallId": "tc-1",
                    "title": "Grep pattern",
                    "name": "read_file",
                    "rawInput": {"path": str(blocked)},
                }
            )
        )
    else:
        tool_call = {**tool_call, "rawInput": {"path": str(blocked)}}

    _deny(observer, 1, tool_call)

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_source == "factory-guardrails"
    assert event.denial_category == "blocked_path"
    assert event.denial_reason is not None
    assert event.denial_reason.startswith("[guardrails] DENIED: ")
    assert event.is_nudge is False


@pytest.mark.parametrize(
    "tool_call",
    [
        pytest.param(
            {"toolCallId": "tc-1", "kind": "execute", "title": "Run"},
            id="explicit-execute",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "kind": "edit", "title": "Write"},
            id="explicit-edit",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "Execute command"},
            id="omitted-kind-unsafe-title",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "Read and write file"},
            id="omitted-kind-trailing-deny-word",
        ),
        pytest.param(
            {
                "toolCallId": "tc-1",
                "title": "Read file",
                "name": "write_file",
            },
            id="safe-title-unsafe-name",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "Read/write"},
            id="omitted-kind-slash-deny-word",
        ),
        pytest.param({"toolCallId": "tc-1"}, id="omitted-kind-no-metadata"),
    ],
)
def test_read_only_denial_attribution_for_unsafe_requests(
    tool_call: dict[str, Any],
) -> None:
    """AC-4: unsafe read_only denials are attributed to acpterm."""
    observer = PermissionDenialObserver(read_only=True, guardrails_enabled=True)
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    _deny(observer, 1, tool_call)

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_source == "acpterm read_only"
    assert event.denial_reason is not None
    assert (
        "read_only = true hard-denies non-read/search tool kind" in event.denial_reason
    )
    assert event.is_nudge is False


@pytest.mark.parametrize(
    ("tool_call", "expected_source"),
    [
        pytest.param(
            {"toolCallId": "tc-1", "kind": "read", "title": "Read"},
            "factory-guardrails",
            id="explicit-read",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "kind": "search", "title": "Search"},
            "factory-guardrails",
            id="explicit-search",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "kind": "execute", "title": "Run"},
            "acpterm read_only",
            id="explicit-execute",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "Grep pattern", "name": "read_file"},
            "factory-guardrails",
            id="omitted-safe-title-and-name",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "Read and write file"},
            "acpterm read_only",
            id="omitted-trailing-deny-word",
        ),
        pytest.param(
            {"toolCallId": "tc-1", "title": "Read file", "name": "write_file"},
            "acpterm read_only",
            id="omitted-safe-title-unsafe-name",
        ),
        pytest.param(
            {"toolCallId": "tc-1"},
            "acpterm read_only",
            id="omitted-empty",
        ),
    ],
)
def test_read_only_fallback_matches_upstream_classification(
    monkeypatch: pytest.MonkeyPatch,
    tool_call: dict[str, Any],
    expected_source: str,
) -> None:
    """AC-5: local fallback classifies requests when acpterm helper is missing."""
    monkeypatch.delattr("acpterm.acp_agent._is_read_only_safe_request")
    observer = PermissionDenialObserver(read_only=True, guardrails_enabled=True)
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    _deny(observer, 1, tool_call)

    assert len(observed) == 1
    assert observed[0].denial_source == expected_source


def test_guardrails_source_writable_path_denial(tmp_path: Path) -> None:
    """AC-2: a writable-stage path block is attributed to factory-guardrails."""
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("secret")
    observer, observed = _guarded_observer(tmp_path)

    _deny(
        observer,
        1,
        {
            "toolCallId": "tc-outside",
            "kind": "read",
            "title": "Read outside.txt",
            "rawInput": {"path": str(outside)},
        },
    )

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_source == "factory-guardrails"
    assert event.denial_category == "outside_workspace"
    assert event.is_nudge is False
    text = format_permission_denial_diagnostic(
        event, agent="opencode", read_only=False, guardrails_enabled=True
    )
    assert "source: factory-guardrails" in text
    assert "allowed_paths" in text


def test_guardrails_source_command_reason_is_redacted_in_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: inline credentials in a guardrail reason never reach the diagnostic."""
    secret = "S3cr3t!"
    monkeypatch.setenv("FACTORY_TEST_API_KEY", secret)
    observer, observed = _guarded_observer(tmp_path, custom_denied=["mysql"])

    _deny(
        observer,
        1,
        {
            "toolCallId": "tc-1",
            "kind": "execute",
            "title": "Run mysql",
            "rawInput": {"command": f"mysql --password={secret} -e 'select 1'"},
        },
    )

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_category == "custom_denied"
    text = format_permission_denial_diagnostic(
        event, agent="opencode", read_only=False, guardrails_enabled=True
    )
    assert secret not in text
    assert "[REDACTED]" in text
    assert "denied_commands" in text
    serialized = event.to_dict()
    assert serialized["denial_category"] == "custom_denied"
    serialized_reason = serialized["denial_reason"]
    assert isinstance(serialized_reason, str)
    assert secret not in serialized_reason
    assert "[REDACTED]" in serialized_reason


@pytest.mark.parametrize(
    ("category", "fragment"),
    [
        ("outside_workspace", "allowed_paths"),
        ("blocked_path", "blocked_paths"),
        ("custom_denied", "denied_commands"),
        ("deny_writes", "editing stage"),
        ("runs_dir", "retro"),
        ("lockfile_redirect", "--strict-denials"),
        ("grep_redirect", "--strict-denials"),
        ("find_redirect", "--strict-denials"),
        ("env_secret", "Review the [guardrails] DENIED reason"),
        ("missing_path", "Review the [guardrails] DENIED reason"),
        ("dangerous_command", "Review the [guardrails] DENIED reason"),
        (None, "Review the [guardrails] DENIED reason"),
    ],
)
def test_fix_hint_for_guardrail_categories(category: str | None, fragment: str) -> None:
    """AC-2: each guardrail category maps to a concrete configuration fix."""
    event = PermissionEvent(
        request_id=1,
        tool_call_id="tc-1",
        kind="read",
        title="Read",
        denial_source="factory-guardrails",
        denial_category=category,
    )

    hint = format_denial_fix_hint(
        event, read_only=False, guardrails_enabled=True, stage="build"
    )

    assert fragment in hint


@pytest.mark.parametrize(
    ("source", "fragment"),
    [
        ("acpterm read_only", "read_only = false"),
        ("gh read-only shim", "read-only gh shim"),
        (None, "effective read_only"),
    ],
)
def test_fix_hint_for_sources(source: str | None, fragment: str) -> None:
    """AC-1/AC-3: source-level hints name the actual blocking layer."""
    event = PermissionEvent(
        request_id=1,
        tool_call_id="tc-1",
        kind="execute",
        title="Run",
        denial_source=source,
    )

    hint = format_denial_fix_hint(event, read_only=True, guardrails_enabled=False)

    assert fragment in hint


_GH_TOOL_CALL: dict[str, Any] = {
    "toolCallId": "gh-1",
    "kind": "execute",
    "title": "gh pr create",
    "status": "failed",
    "rawInput": {"command": "gh pr create --title probe --body body"},
}
_GH_POLICY_LINE = "[acp-factory policy] Mutating 'gh' commands are disabled for agents."


@pytest.mark.parametrize(
    ("field", "payload"),
    [
        pytest.param(
            "content",
            [
                {
                    "type": "content",
                    "content": {"type": "text", "text": f"error:\n{_GH_POLICY_LINE}\n"},
                }
            ],
            id="content",
        ),
        pytest.param(
            "rawOutput",
            {"stderr": f"\x1b[31m{_GH_POLICY_LINE}\x1b[0m"},
            id="raw-output",
        ),
    ],
)
@pytest.mark.parametrize("session_update", ["tool_call", "tool_call_update"])
def test_gh_shim_policy_output_aborts_turn(
    field: str, payload: Any, session_update: str
) -> None:
    """AC-3: gh shim policy output is attributed and aborts the active turn."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(_session_update(session_update, {**_GH_TOOL_CALL, field: payload}))

    assert len(observed) == 1
    event = observed[0]
    assert event.denial_source == "gh read-only shim"
    assert event.denial_reason == _GH_POLICY_LINE
    assert event.outcome == "denied"
    assert event.is_nudge is False

    text = format_permission_denial_diagnostic(
        event, agent="opencode", read_only=False, guardrails_enabled=False
    )
    assert "source: gh read-only shim" in text
    assert f"reason: {_GH_POLICY_LINE}" in text
    assert "read-only gh shim" in text
    assert "\x1b" not in text


@pytest.mark.parametrize(
    "tool_call",
    [
        pytest.param(
            {
                **_GH_TOOL_CALL,
                "rawInput": {
                    "command": 'gh pr list --search "[acp-factory policy] probe"'
                },
            },
            id="marker-only-in-raw-input",
        ),
        pytest.param(
            {
                "toolCallId": "read-1",
                "kind": "read",
                "title": "Read notes.txt",
                "rawInput": {"path": "notes.txt"},
                "content": [
                    {
                        "type": "content",
                        "content": {"type": "text", "text": _GH_POLICY_LINE},
                    }
                ],
            },
            id="non-gh-tool-output",
        ),
    ],
)
def test_policy_marker_requires_gh_tool_output(tool_call: dict[str, Any]) -> None:
    """AC-3: agent-supplied commands and unrelated file content cannot self-trigger."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(_tool_call_update(tool_call))

    assert observed == []


_NUDGE_TOOL_CALLS = [
    pytest.param(
        {
            "toolCallId": "nudge-lock",
            "kind": "read",
            "title": "Read uv.lock",
            "rawInput": {"path": "uv.lock"},
        },
        id="lockfile_redirect",
    ),
    pytest.param(
        {
            "toolCallId": "nudge-grep",
            "kind": "execute",
            "title": "Search recursively",
            "rawInput": {"command": "grep -r foo ."},
        },
        id="grep_redirect",
    ),
    pytest.param(
        {
            "toolCallId": "nudge-find",
            "kind": "execute",
            "title": "Find Python files",
            "rawInput": {"command": "find . -name '*.py'"},
        },
        id="find_redirect",
    ),
]


@pytest.mark.parametrize("tool_call", _NUDGE_TOOL_CALLS)
def test_nudge_exempt_by_default(tmp_path: Path, tool_call: dict[str, Any]) -> None:
    """AC-4: intentional redirect nudges do not abort under default strictness."""
    observer, observed = _guarded_observer(tmp_path)

    _deny(observer, 1, tool_call)

    assert observed == []


def test_nudge_exempt_then_hard_denial_still_aborts(tmp_path: Path) -> None:
    """AC-4: a hard denial after an exempted nudge still aborts immediately."""
    blocked = tmp_path / "secret.txt"
    blocked.write_text("classified")
    observer, observed = _guarded_observer(tmp_path, blocked_paths=[str(blocked)])

    _deny(
        observer,
        1,
        {
            "toolCallId": "nudge-lock",
            "kind": "read",
            "title": "Read uv.lock",
            "rawInput": {"path": "uv.lock"},
        },
    )
    assert observed == []

    _deny(
        observer,
        2,
        {
            "toolCallId": "tc-hard",
            "kind": "read",
            "title": "Read secret.txt",
            "rawInput": {"path": str(blocked)},
        },
    )
    assert len(observed) == 1
    assert observed[0].denial_category == "blocked_path"
    assert observed[0].is_nudge is False


@pytest.mark.parametrize("tool_call", _NUDGE_TOOL_CALLS)
def test_strict_denials_aborts_on_nudges(
    tmp_path: Path, tool_call: dict[str, Any]
) -> None:
    """AC-5: strict mode aborts on intentional redirect nudges."""
    observer, observed = _guarded_observer(tmp_path, strict_denials=True)

    _deny(observer, 1, tool_call)

    assert len(observed) == 1
    assert observed[0].is_nudge is True


@pytest.mark.parametrize(
    ("args", "patch_target"),
    [
        (["run", "do work", "--offline"], "acp_factory.cli.run_factory"),
        (["issue", "42", "--offline"], "acp_factory.cli.run_issue_stage"),
    ],
)
def test_cli_strict_denials_implies_stop_on_denial(
    args: list[str],
    patch_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-5: --strict-denials forwards strict mode and implies fail-fast."""
    calls: list[dict[str, Any]] = []

    async def fake_stage(*_args: Any, **kwargs: Any) -> FactoryRunOutcome:
        calls.append(kwargs)
        return _failure_outcome()

    monkeypatch.setattr(patch_target, fake_stage)

    result = CliRunner().invoke(
        app, [*args, "--workspace", str(tmp_path), "--strict-denials"]
    )

    assert result.exit_code == 1
    assert calls[0]["strict_denials"] is True
    assert calls[0]["stop_on_denial"] is True


@pytest.mark.parametrize("command", ["run", "issue"])
def test_cli_help_documents_strict_denials(command: str) -> None:
    """AC-5: both commands advertise --strict-denials in --help."""
    result = CliRunner().invoke(app, [command, "--help"])

    assert result.exit_code == 0
    assert "--strict-denials" in result.output


def test_guardrail_hook_and_client_agree_on_locations_only_target(
    tmp_path: Path,
) -> None:
    """AC-2: hook and in-process attribution agree on a locations-only target."""
    inside = tmp_path / "allowed.txt"
    inside.write_text("ok")
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("secret")

    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        guardrails=GuardrailsConfig(enabled=True),
    )
    event = PermissionEvent(
        request_id=1,
        tool_call_id="tc-1",
        kind="read",
        title="Read allowed.txt",
        locations=[str(inside), str(outside)],
    )

    decision = client._evaluate_guardrail_denial(event)
    assert decision.allowed is True

    env = {
        "ACPTERM_PERMISSION_KIND": "read",
        "ACPTERM_PERMISSION_PATH": str(inside),
        "ACPTERM_CWD": str(tmp_path),
    }
    with patch.dict("os.environ", env, clear=True), pytest.raises(SystemExit) as exc:
        guardrails_main([])
    assert exc.value.code == 0


async def test_client_cancels_turn_on_gh_shim_policy_output(tmp_path: Path) -> None:
    """AC-3: a gh shim policy block cancels the in-flight turn like a denial."""
    gh_frames = [
        _session_update(
            "tool_call",
            {
                **_GH_TOOL_CALL,
                "content": [
                    {
                        "type": "content",
                        "content": {"type": "text", "text": _GH_POLICY_LINE},
                    }
                ],
            },
        )
    ]
    agent = _BlockingAgent(gh_frames, block=True)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=cast(ProcessSpawner, _ObservingSpawner(agent)),
        stop_on_denial=True,
    )
    await client.start()

    result = await client.send_prompt("do work", timeout=5, cancel_grace_seconds=1)

    assert result.permission_denial is not None
    assert result.permission_denial.denial_source == "gh read-only shim"
    assert result.stop_reason == "cancelled"
    assert agent.cancel_calls == 1


def test_gh_shim_policy_output_accepts_nonzero_exit_code_when_completed() -> None:
    """A gh call reporting status=completed with non-zero exitCode still triggers."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(
        _session_update(
            "tool_call_update",
            {
                **_GH_TOOL_CALL,
                "status": "completed",
                "rawOutput": {
                    "exitCode": 1,
                    "stderr": f"\x1b[31m{_GH_POLICY_LINE}\x1b[0m",
                },
            },
        )
    )

    assert len(observed) == 1
    assert observed[0].denial_source == "gh read-only shim"
    assert observed[0].denial_reason == _GH_POLICY_LINE


@pytest.mark.parametrize(
    "tool_call",
    [
        pytest.param(
            {
                "toolCallId": "gh-view-1",
                "kind": "execute",
                "title": "gh issue view 118",
                "status": "completed",
                "rawInput": {"command": "gh issue view 118"},
                "content": [
                    {
                        "type": "content",
                        "content": {
                            "type": "text",
                            "text": f"Issue body quoting:\n{_GH_POLICY_LINE}\n",
                        },
                    }
                ],
                "rawOutput": {"exitCode": 0},
            },
            id="successful-gh-issue-view",
        ),
        pytest.param(
            {
                "toolCallId": "gh-view-2",
                "kind": "execute",
                "title": "gh pr view 199",
                "status": "completed",
                "rawInput": {"command": "gh pr view 199"},
                "content": [
                    {
                        "type": "content",
                        "content": {
                            "type": "text",
                            "text": "Review notes mention [acp-factory policy] marker.",
                        },
                    }
                ],
            },
            id="completed-gh-pr-view-no-exit-code",
        ),
        pytest.param(
            {
                **_GH_TOOL_CALL,
                "content": [
                    {
                        "type": "content",
                        "content": {
                            "type": "text",
                            "text": "Mid-line mention of [acp-factory policy] in output.",
                        },
                    }
                ],
            },
            id="failed-gh-midline-mention",
        ),
    ],
)
def test_gh_shim_policy_output_ignores_successful_or_inline_marker(
    tool_call: dict[str, Any],
) -> None:
    """Successful gh reads or mid-line marker mentions must not abort the turn."""
    observer = PermissionDenialObserver()
    observed: list[PermissionEvent] = []
    observer.set_denial_callback(observed.append)

    observer(_session_update("tool_call_update", tool_call))

    assert observed == []


def test_format_permission_denial_diagnostic_strips_control_chars() -> None:
    """Source-level sanitization strips ANSI/OSC escapes and C0/C1 control chars."""
    event = PermissionEvent(
        request_id="req-esc",
        tool_call_id="tc-esc",
        kind="\x1b[31mexecute\x1b[0m\x07",
        title="\x1b]0;pwn\x07Run\x1b[32m cmd\x1b[0m\r\n",
        locations=["\x1b[33m/tmp/foo\x9bbar\x00.txt\x1b[0m"],
        raw_input={"command": "echo ok"},
        outcome="denied",
        denial_source="factory-guardrails",
        denial_reason="\x1b[31m[guardrails] DENIED: bad\x1b[0m\x07",
    )

    text = format_permission_denial_diagnostic(
        event, agent="opencode", read_only=False, guardrails_enabled=True
    )

    assert "\x1b" not in text
    assert "\x07" not in text
    assert "\x00" not in text
    assert "\x9b" not in text
    assert "tool: execute (Run cmd)" in text
    assert "locations: /tmp/foobar.txt" in text
    assert "reason: [guardrails] DENIED: bad" in text


async def test_run_factory_branched_denial_surfaces_unwrapped_diagnostic(
    tmp_path: Path,
) -> None:
    """Branched --stop-on-denial must surface denial_diagnostic unwrapped."""
    from acp_factory.config import StageBranchConfig

    prime_agent = _BlockingAgent([], block=False)
    branch_agent = _BlockingAgent(_denial_frames(), block=True)
    agents = iter([prime_agent, branch_agent])

    class _SequenceSpawner(_ObservingSpawner):
        def __init__(self) -> None:
            super().__init__(prime_agent)

        def create_agent(self, **kwargs: Any) -> _BlockingAgent:
            self.create_agent_kwargs.append(kwargs)
            current = next(agents)
            current.recorder = kwargs["transcript_recorder"]
            current._observer = kwargs.get("stream_observer")
            return current

    cfg = FactoryConfig(
        task="Prime inspection",
        agent=AgentConfig(name="opencode", read_only=False, timeout=5),
        branches=[
            StageBranchConfig(
                name="review",
                title="Code Review",
                checks=[],
            )
        ],
    )

    outcome = await run_factory(
        cfg,
        tmp_path,
        spawner=cast(ProcessSpawner, _SequenceSpawner()),
        stop_on_denial=True,
    )

    assert outcome.succeeded is False
    assert outcome.permission_denial is not None
    assert outcome.failure_reason is not None
    assert outcome.failure_reason.startswith(
        "Permission denied during agent turn (--stop-on-denial):"
    )
    assert not outcome.failure_reason.startswith("Branch 'review' failed:")


@pytest.mark.parametrize(
    ("raw_kind", "title", "name"),
    [
        ("read", None, None),
        ("search", None, None),
        ("edit", "Read File", "read_file"),
        ("execute", "Read File", "read_file"),
        (None, "Read File", None),
        (None, "readFile", None),
        (None, "search_code", None),
        (None, "read_and_write", None),
        (None, "viewAndEdit", None),
        (None, "Read File", "write_file"),
        (None, "Write File", "read_file"),
        (None, "Read File", "read_file"),
        (None, "list_directory", "list_dir"),
        (None, "run_command", "bash"),
        (None, "reader", None),
        (None, "", ""),
        ("", None, None),
    ],
)
def test_read_only_safe_fallback_matches_acpterm(
    raw_kind: str | None,
    title: str | None,
    name: str | None,
) -> None:
    """Local fallback stays in parity with acpterm#108's read-only classifier."""
    import acpterm.acp_agent as acpterm_agent

    from acp_factory.acp.permissions import _is_read_only_safe_fallback

    upstream = getattr(acpterm_agent, "_is_read_only_safe_request", None)
    if not callable(upstream):
        pytest.skip("installed acpterm does not expose _is_read_only_safe_request")

    assert _is_read_only_safe_fallback(raw_kind, title=title, name=name) == bool(
        upstream(raw_kind, title=title, name=name)
    )


async def test_default_mode_records_nudge_reason_in_transcript_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default mode preserves guardrail nudge category/reason in JSON and Markdown."""
    monkeypatch.setattr(
        "acp_factory.runner.guardrails.shutil.which",
        lambda binary: f"/usr/bin/{binary}" if binary == "rg" else None,
    )
    grep_tc = {
        "toolCallId": "tc-grep",
        "kind": "execute",
        "title": "grep -rn foo .",
        "rawInput": {"command": "grep -rn foo ."},
    }
    frames = [
        _tool_call_update(grep_tc),
        _permission_request(1, {"toolCallId": "tc-grep"}),
        _permission_response(
            1, {"outcome": {"outcome": "selected", "optionId": "reject-once"}}
        ),
    ]

    class _RecordingAgent(_BlockingAgent):
        async def send_prompt(self, prompt: str, *, resources: Any = None) -> str:
            self.recorder.add_permission("git status", "execute", "approved")
            self.recorder.add_permission("grep -rn foo .", "execute", "denied")
            return await super().send_prompt(prompt, resources=resources)

    agent = _RecordingAgent(frames, block=False)
    spawner = _ObservingSpawner(agent)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="copilot", read_only=False),
        guardrails=GuardrailsConfig(enabled=True),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=cast(ProcessSpawner, spawner),
    )
    await client.start()

    result = await client.send_prompt("search code", timeout=5)

    assert result.permission_denial is None
    assert agent.cancel_calls == 0
    assert len(result.summary.permissions) == 2
    assert result.summary.permissions[0] == {
        "title": "git status",
        "kind": "execute",
        "outcome": "approved",
    }
    denied = result.summary.permissions[1]
    assert denied["title"] == "grep -rn foo ."
    assert denied["outcome"] == "denied"
    assert denied["denial_source"] == "factory-guardrails"
    assert denied["denial_category"] == "grep_redirect"
    assert denied["is_nudge"] is True
    assert "use 'rg' instead" in denied["denial_reason"]

    full_json = result.summary.to_dict()
    condensed_json = result.summary.to_condensed_dict()
    assert full_json["permissions"][1]["denial_category"] == "grep_redirect"
    assert condensed_json["permissions"][1]["denial_source"] == "factory-guardrails"
    assert (
        "factory-guardrails/grep_redirect, nudge" in result.summary.transcript_markdown
    )
    assert "use 'rg' instead" in result.summary.transcript_markdown


async def test_default_mode_merges_redacted_title_and_deduped_gh_shim_and_resets_per_turn(
    tmp_path: Path,
) -> None:
    """Recorded permissions merge with inline-redacted titles, append gh shim once, and reset per turn."""
    secret = "hunter2secretpass"
    mysql_title = f"mysql --password={secret} -e 'select 1'"
    mysql_tc = {
        "toolCallId": "tc-mysql",
        "kind": "execute",
        "title": mysql_title,
        "rawInput": {"command": mysql_title},
    }
    gh_start = {
        "toolCallId": "tc-gh",
        "kind": "execute",
        "title": "gh issue comment 1 --body hi",
        "rawInput": {"command": "gh issue comment 1 --body hi"},
    }
    gh_fail_update = {
        "toolCallId": "tc-gh",
        "status": "failed",
        "content": "[acp-factory policy] Mutating 'gh' commands are disabled for agents.",
        "rawOutput": {"exitCode": 1},
    }
    turn1_frames = [
        _tool_call_update(mysql_tc),
        _permission_request(1, {"toolCallId": "tc-mysql"}),
        _permission_response(
            1, {"outcome": {"outcome": "selected", "optionId": "reject-once"}}
        ),
        _tool_call_update(gh_start),
        _session_update("tool_call_update", gh_fail_update),
        _session_update("tool_call_update", gh_fail_update),
    ]

    class _MultiTurnAgent(_BlockingAgent):
        def __init__(self) -> None:
            super().__init__(turn1_frames, block=False)
            self.turn_index = 0

        async def send_prompt(self, prompt: str, *, resources: Any = None) -> str:
            self.turn_index += 1
            if self.turn_index == 1:
                self.recorder.add_permission(mysql_title, "execute", "denied")
                return await super().send_prompt(prompt, resources=resources)
            self.recorder.add_message("clean turn 2")
            self.recorder.usage = {"total_tokens": 2}
            return "end_turn"

    agent = _MultiTurnAgent()
    spawner = _ObservingSpawner(agent)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode", read_only=False),
        guardrails=GuardrailsConfig(enabled=True, denied_commands=["mysql"]),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=cast(ProcessSpawner, spawner),
    )
    await client.start()

    turn1 = await client.send_prompt("turn 1", timeout=5)
    turn2 = await client.send_prompt("turn 2", timeout=5)

    assert len(turn1.summary.permissions) == 2
    mysql_perm, gh_perm = turn1.summary.permissions
    assert secret not in mysql_perm["title"]
    assert "[REDACTED]" in mysql_perm["title"]
    assert mysql_perm["denial_source"] == "factory-guardrails"
    assert mysql_perm["denial_category"] == "custom_denied"
    assert secret not in mysql_perm["denial_reason"]
    assert secret not in turn1.summary.transcript_markdown

    assert gh_perm["denial_source"] == "gh read-only shim"
    assert gh_perm["outcome"] == "denied"
    assert "[acp-factory policy]" in gh_perm["denial_reason"]
    assert "gh read-only shim" in turn1.summary.transcript_markdown

    assert turn2.summary.permissions == []


async def test_run_factory_retry_prompt_includes_exact_denial_source_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default run_factory forwards attributed denial reason to the retry prompt."""
    monkeypatch.setattr(
        "acp_factory.runner.guardrails.shutil.which",
        lambda binary: f"/usr/bin/{binary}" if binary == "rg" else None,
    )
    grep_tc = {
        "toolCallId": "tc-grep",
        "kind": "execute",
        "title": "grep -rn needle .",
        "rawInput": {"command": "grep -rn needle ."},
    }
    grep_frames = [
        _tool_call_update(grep_tc),
        _permission_request(1, {"toolCallId": "tc-grep"}),
        _permission_response(
            1, {"outcome": {"outcome": "selected", "optionId": "reject-once"}}
        ),
    ]
    seen_prompts: list[str] = []
    marker = tmp_path / "pass.flag"

    class _RetryAgent(_BlockingAgent):
        def __init__(self) -> None:
            super().__init__(grep_frames, block=False)
            self.attempt = 0

        async def send_prompt(self, prompt: str, *, resources: Any = None) -> str:
            seen_prompts.append(prompt)
            self.attempt += 1
            if self.attempt == 1:
                self.recorder.add_permission("grep -rn needle .", "execute", "denied")
                return await super().send_prompt(prompt, resources=resources)
            marker.write_text("ok", encoding="utf-8")
            self.recorder.add_message("fixed with rg")
            self.recorder.usage = {"total_tokens": 4}
            return "end_turn"

    agent = _RetryAgent()
    spawner = _ObservingSpawner(agent)
    cfg = FactoryConfig(
        task="Find needle",
        agent=AgentConfig(name="copilot", read_only=False, timeout=5),
        guardrails=GuardrailsConfig(enabled=True),
        checks=[
            CheckConfig(
                name="flag-check",
                cmd="test -f pass.flag",
            )
        ],
        retry=RetryConfig(max_attempts=2),
    )

    outcome = await run_factory(
        cfg,
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
    )

    assert outcome.succeeded is True
    assert outcome.attempts_used == 2
    assert len(seen_prompts) == 2
    retry_prompt = seen_prompts[1]
    assert "## Denied Tool Calls from Previous Attempt" in retry_prompt
    assert "denied by `factory-guardrails`" in retry_prompt
    assert "use 'rg' instead" in retry_prompt
    assert "never copy a parent-repository path prefix" not in retry_prompt


def _grep_denial_frames() -> list[Any]:
    grep_tc = {
        "toolCallId": "tc-grep",
        "kind": "execute",
        "title": "grep -rn needle .",
        "rawInput": {"command": "grep -rn needle ."},
    }
    return [
        _tool_call_update(grep_tc),
        _permission_request(1, {"toolCallId": "tc-grep"}),
        _permission_response(
            1, {"outcome": {"outcome": "selected", "optionId": "reject-once"}}
        ),
    ]


def _allow_rg_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "acp_factory.runner.guardrails.shutil.which",
        lambda binary: f"/usr/bin/{binary}" if binary == "rg" else None,
    )


class _AbortOnRejectAgent(_BlockingAgent):
    """Emits denial frames then aborted/empty attempts before a successful retry."""

    def __init__(
        self,
        frames: list[Any],
        *,
        responses: list[str],
        stop_reasons: list[str],
        on_success: Any,
        seen_prompts: list[str] | None = None,
    ) -> None:
        super().__init__(frames, block=False)
        self._responses = responses
        self._stop_reasons = stop_reasons
        self._on_success = on_success
        self._seen_prompts = seen_prompts
        self._turn = 0

    async def send_prompt(self, prompt: str, *, resources: Any = None) -> str:
        _ = resources
        if self._seen_prompts is not None:
            self._seen_prompts.append(prompt)
        self._turn += 1
        if self._turn <= len(self._responses):
            if self._observer is not None:
                for frame in self._frames:
                    self._observer(frame)
            response = self._responses[self._turn - 1]
            if response:
                self.recorder.add_message(response)
            self.recorder.usage = {"total_tokens": 3}
            return self._stop_reasons[self._turn - 1]
        self._on_success()
        self.recorder.add_message("fixed with rg")
        self.recorder.usage = {"total_tokens": 2}
        return "end_turn"


def _abort_retry_config(tmp_path: Path, *, max_attempts: int = 2) -> FactoryConfig:
    return FactoryConfig(
        task="Find needle and update it",
        agent=AgentConfig(name="copilot", read_only=False, timeout=5),
        guardrails=GuardrailsConfig(enabled=True),
        checks=[
            CheckConfig(
                name="flag-check",
                cmd="test -f pass.flag",
            )
        ],
        retry=RetryConfig(max_attempts=max_attempts),
    )


async def test_run_factory_copilot_abort_on_reject_skips_checks_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: Copilot-style end_turn cancellation boilerplate skips checks and retries."""
    _allow_rg_lookup(monkeypatch)
    seen_prompts: list[str] = []
    marker = tmp_path / "pass.flag"
    agent = _AbortOnRejectAgent(
        _grep_denial_frames(),
        responses=["Operation canceled by the user"],
        stop_reasons=["end_turn"],
        on_success=lambda: marker.write_text("ok", encoding="utf-8"),
        seen_prompts=seen_prompts,
    )
    spawner = _ObservingSpawner(agent)

    outcome = await run_factory(
        _abort_retry_config(tmp_path),
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
    )

    assert outcome.succeeded is True
    assert outcome.attempts_used == 2
    assert len(outcome.check_history) == 1
    assert len(seen_prompts) == 2
    retry_prompt = seen_prompts[1]
    assert (
        "# Previous Turn Aborted After Permission Denial — Retry Attempt 2 of 2"
        in retry_prompt
    )
    assert "`stop_reason`: `end_turn`" in retry_prompt
    assert "Operation canceled by the user" in retry_prompt
    assert "## Denied Tool Calls from Previous Attempt" in retry_prompt
    assert "denied by `factory-guardrails`" in retry_prompt
    assert "use 'rg' instead" in retry_prompt
    assert "## Failing Check Details" not in retry_prompt
    assert "### Error Output / Trace" not in retry_prompt


async def test_run_factory_opencode_cancelled_abort_on_reject_skips_checks_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: OpenCode-style cancelled empty turn skips checks and retries with denial context."""
    _allow_rg_lookup(monkeypatch)
    seen_prompts: list[str] = []
    marker = tmp_path / "pass.flag"
    agent = _AbortOnRejectAgent(
        _grep_denial_frames(),
        responses=[""],
        stop_reasons=["cancelled"],
        on_success=lambda: marker.write_text("ok", encoding="utf-8"),
        seen_prompts=seen_prompts,
    )
    spawner = _ObservingSpawner(agent)

    outcome = await run_factory(
        _abort_retry_config(tmp_path),
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
    )

    assert outcome.succeeded is True
    assert outcome.attempts_used == 2
    assert len(outcome.check_history) == 1
    assert len(seen_prompts) == 2
    retry_prompt = seen_prompts[1]
    assert (
        "# Previous Turn Aborted After Permission Denial — Retry Attempt 2 of 2"
        in retry_prompt
    )
    assert "`stop_reason`: `cancelled`" in retry_prompt
    assert "## Denied Tool Calls from Previous Attempt" in retry_prompt
    assert "use 'rg' instead" in retry_prompt
    assert "## Failing Check Details" not in retry_prompt


async def test_run_factory_final_attempt_denial_abort_reports_failure_without_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: final-attempt denial abort skips checks and reports denial-aware failure."""
    _allow_rg_lookup(monkeypatch)
    marker = tmp_path / "must-not-run.txt"
    cfg = _abort_retry_config(tmp_path, max_attempts=1)
    cfg.checks = [
        CheckConfig(
            name="must-not-run",
            cmd="printf ran > must-not-run.txt",
        )
    ]
    agent = _AbortOnRejectAgent(
        _grep_denial_frames(),
        responses=["Operation canceled by the user"],
        stop_reasons=["end_turn"],
        on_success=lambda: None,
    )
    spawner = _ObservingSpawner(agent)

    outcome = await run_factory(
        cfg,
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
    )

    assert outcome.succeeded is False
    assert outcome.attempts_used == 1
    assert outcome.check_history == []
    assert not marker.exists()
    reason = outcome.failure_reason or ""
    assert "Denial-aborted turn on attempt 1" in reason
    assert "stop_reason: end_turn" in reason
    assert "denied by" not in reason
    assert "factory-guardrails" in reason
    assert "use 'rg' instead" in reason
    assert "EMPTY_OUTPUT" not in reason
    assert "Check '" not in reason


async def test_run_factory_no_checks_denial_abort_retries_instead_of_succeeding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1 assumption: unchecked stages retry denial-aborted turns instead of succeeding."""
    _allow_rg_lookup(monkeypatch)
    seen_prompts: list[str] = []
    cfg = _abort_retry_config(tmp_path)
    cfg.checks = []
    agent = _AbortOnRejectAgent(
        _grep_denial_frames(),
        responses=["Operation canceled by the user"],
        stop_reasons=["end_turn"],
        on_success=lambda: None,
        seen_prompts=seen_prompts,
    )
    spawner = _ObservingSpawner(agent)

    outcome = await run_factory(
        cfg,
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
    )

    assert outcome.succeeded is True
    assert outcome.attempts_used == 2
    assert outcome.check_history == []
    assert len(seen_prompts) == 2
    assert "## Denied Tool Calls from Previous Attempt" in seen_prompts[1]
    assert "## Failing Check Details" not in seen_prompts[1]


@pytest.mark.parametrize(
    "response_text",
    [
        "Fixed the issue successfully after the denial.",
        "## Summary\nDenied grep replaced with rg.\nSTATUS: READY",
        "Completed work.\nVERDICT: PASS",
    ],
)
async def test_run_factory_recover_on_reject_still_runs_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response_text: str,
) -> None:
    """AC-4: recovered turns with a denial still execute configured stage checks."""
    _allow_rg_lookup(monkeypatch)
    cfg = _abort_retry_config(tmp_path, max_attempts=1)
    cfg.checks = [
        CheckConfig(
            name="checks-ran",
            cmd="printf ran > checks-ran.txt",
        )
    ]
    agent = _AbortOnRejectAgent(
        _grep_denial_frames(),
        responses=[response_text],
        stop_reasons=["end_turn"],
        on_success=lambda: None,
    )
    spawner = _ObservingSpawner(agent)

    outcome = await run_factory(
        cfg,
        tmp_path,
        spawner=cast(ProcessSpawner, spawner),
    )

    assert outcome.succeeded is True
    assert outcome.attempts_used == 1
    assert len(outcome.check_history) == 1
    assert (tmp_path / "checks-ran.txt").read_text(encoding="utf-8") == "ran"


async def test_client_guardrails_nudges_hook_and_evaluator(tmp_path: Path) -> None:
    """AC-4: hook flag and in-process evaluator both honor guardrails.nudges."""
    event = PermissionEvent(
        request_id=1,
        tool_call_id="tc-lock",
        kind="execute",
        title="cat uv.lock",
        raw_input={"command": "cat uv.lock"},
    )

    spawner_no_nudges = _ObservingSpawner(_BlockingAgent([], block=False))
    client_no_nudges = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        guardrails=GuardrailsConfig(enabled=True, nudges=False),
        spawner=cast(ProcessSpawner, spawner_no_nudges),
    )
    await client_no_nudges.start()
    hook = spawner_no_nudges.create_agent_kwargs[-1]["permission_hooks"][0]
    assert "--no-nudges" in hook.run
    decision = client_no_nudges._evaluate_guardrail_denial(event)
    assert decision.allowed is True
    assert decision.is_nudge is False

    spawner_default = _ObservingSpawner(_BlockingAgent([], block=False))
    client_default = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        guardrails=GuardrailsConfig(enabled=True),
        spawner=cast(ProcessSpawner, spawner_default),
    )
    await client_default.start()
    default_hook = spawner_default.create_agent_kwargs[-1]["permission_hooks"][0]
    assert "--no-nudges" not in default_hook.run
    default_decision = client_default._evaluate_guardrail_denial(event)
    assert default_decision.allowed is False
    assert default_decision.category == "lockfile_redirect"
    assert default_decision.is_nudge is True

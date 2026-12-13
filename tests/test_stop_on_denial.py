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

import pytest
from rich.console import Console
from typer.testing import CliRunner

from acp_factory.acp.client import FactoryACPClient
from acp_factory.acp.permissions import (
    PermissionDenialObserver,
    PermissionEvent,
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


def _frame(direction: str, message: dict[str, Any]) -> Any:
    return SimpleNamespace(direction=direction, message=message)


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


def _tool_call_update(tool_call: dict[str, Any]) -> Any:
    return _frame(
        "incoming",
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "tool_call", **tool_call}},
        },
    )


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
        SimpleNamespace(message={}, direction="incoming"),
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

    async def delete_session(self) -> bool:
        return True

    async def stop(self) -> None:
        return None


class _ObservingSpawner:
    """Spawner fake that wires the client's stream observer into the fake agent."""

    def __init__(self, agent: _BlockingAgent) -> None:
        self.agent = agent
        self.specs: list[SpawnSpec] = []

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        return ["fake-agent", agent_cfg.name]

    def create_agent(self, **kwargs: Any) -> _BlockingAgent:
        self.agent.recorder = kwargs["transcript_recorder"]
        return self.agent

    def build_env(self, spec: SpawnSpec) -> dict[str, str]:
        _ = spec
        return {}

    async def start(self, agent: _BlockingAgent, spec: SpawnSpec) -> SpawnHandshake:
        self.specs.append(spec)
        agent._observer = spec.stream_observer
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


async def test_default_mode_installs_no_observer_and_does_not_cancel(
    tmp_path: Path,
) -> None:
    """AC-4: stop_on_denial=False leaves streams unobserved and turns running."""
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

    assert spawner.specs[0].stream_observer is None
    assert result.permission_denial is None
    assert agent.cancel_calls == 0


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
    """AC-4: without the flag, denial frames do not stop the run or install hooks."""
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
    assert spawner.specs[0].stream_observer is None
    assert (tmp_path / "must-not-run-marker.txt").exists()


def test_final_summary_renders_bracketed_failure_reason_literally() -> None:
    """AC-3: bracketed rawInput JSON in the diagnostic cannot corrupt Rich markup."""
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
    """AC-4: both commands forward stop_on_denial and print the escaped diagnostic."""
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
    """AC-6: both commands advertise the new flag in --help."""
    result = CliRunner().invoke(app, [command, "--help"])

    assert result.exit_code == 0
    assert "--stop-on-denial" in result.output


def test_issue_cli_strips_terminal_control_sequences_from_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: the issue failure line cannot inject ANSI/OSC control sequences."""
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

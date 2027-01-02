"""Unit tests for turn event tracking, transcript serialization, and condensed JSON output."""

from __future__ import annotations

import json
import os
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, patch

import pytest
from _fakes import FakeACPSpawner
from rich.console import Console

from acp_factory.acp.client import FactoryACPClient
from acp_factory.acp.events import (
    TurnEventTracker,
    TurnSummary,
    _condense_value,
    _safe_json_value,
    _truncate_text,
)
from acp_factory.acp.spawn import SpawnHandshake
from acp_factory.config import (
    AgentConfig,
    CheckConfig,
    FactoryConfig,
    StageBranchConfig,
    StageConfig,
    resolve_runs_dir,
)
from acp_factory.history import IssueLifecycleSummary, StageLifecycleStats
from acp_factory.runner import RunArtifactStore, RunMetadata
from acp_factory.runner.artifacts import detect_used_skills
from acp_factory.runner.loop import run_branch_review, run_issue_stage
from acp_factory.runner.orchestrator import (
    FactoryRunOutcome,
    _format_session_title,
    run_factory,
)
from acp_factory.task import TaskContext
from acp_factory.ui.display import FactoryDisplay
from acp_factory.verdict import StageVerdict


def _runs_dir(workspace: Path) -> Path:
    return resolve_runs_dir(workspace)


def test_turn_summary_to_dict_basic() -> None:
    summary = TurnSummary(
        prompt="Write a function in src/util.py",
        response_text="Created util.py successfully.",
        thought_text="Let me inspect the directory first.",
        stop_reason="end_turn",
        duration_seconds=1.25,
        tool_call_count=1,
        file_operations=[{"operation": "write", "path": "src/util.py"}],
        permissions=[{"title": "write_file", "kind": "fs", "outcome": "approved"}],
        usage={"used": 1500, "cost": {"amount": 0.003}},
        tool_calls=[
            {
                "id": "tc-1",
                "title": "write_file",
                "kind": "fs",
                "status": "completed",
                "raw_input": {
                    "path": "src/util.py",
                    "content": "def add(a, b): return a + b\n",
                },
                "content": "File written: 32 bytes",
                "raw_output": {"bytes_written": 32},
            }
        ],
    )

    data = summary.to_dict()
    # Ensure serializable to standard JSON
    serialized = json.dumps(data)
    loaded = json.loads(serialized)

    assert loaded["summary"]["duration_seconds"] == 1.25
    assert loaded["summary"]["stop_reason"] == "end_turn"
    assert loaded["summary"]["tool_call_count"] == 1
    assert loaded["summary"]["file_operations_count"] == 1
    assert loaded["summary"]["tokens"] == 1500
    assert loaded["summary"]["cost_usd"] == 0.003

    assert loaded["prompt"] == "Write a function in src/util.py"
    assert loaded["response_text"] == "Created util.py successfully."
    assert len(loaded["tool_calls"]) == 1
    assert loaded["tool_calls"][0]["title"] == "write_file"
    assert loaded["tool_calls"][0]["status"] == "completed"
    assert loaded["tool_calls"][0]["content"] == "File written: 32 bytes"


def test_turn_summary_to_condensed_dict_truncation() -> None:
    huge_output = "Line of output\n" * 500  # ~7500 chars
    summary = TurnSummary(
        prompt="Run tests and inspect errors",
        response_text="Tests executed.",
        thought_text="Thinking process " * 100,
        stop_reason="end_turn",
        duration_seconds=5.0,
        tool_call_count=1,
        tool_calls=[
            {
                "id": "tc-huge",
                "title": "run_command",
                "kind": "shell",
                "status": "completed",
                "raw_input": {"CommandLine": "pytest -v", "big_data": "x" * 2000},
                "content": huge_output,
                "raw_output": {"log": huge_output},
            }
        ],
    )

    condensed = summary.to_condensed_dict(max_output_len=200)
    serialized = json.dumps(condensed)
    loaded = json.loads(serialized)

    assert "[truncated" in loaded["thought_preview"]
    assert len(loaded["tool_calls"]) == 1
    tc = loaded["tool_calls"][0]
    assert tc["title"] == "run_command"
    assert "[truncated" in tc["output_preview"]
    assert len(tc["output_preview"]) < 300
    assert "[truncated" in tc["raw_input"]["big_data"]
    assert "[truncated" in tc["raw_output"]["log"]


@pytest.mark.parametrize(
    (
        "thought",
        "thought_max_chars",
        "expect_thinking_section",
        "expected_md_substrings",
        "unexpected_md_substrings",
        "expected_preview_prefix",
        "expected_preview_suffix",
    ),
    [
        (
            "Internal reasoning that must not leak into output artifacts.",
            0,
            False,
            [],
            [],
            "",
            "",
        ),
        (
            "A" * 40 + "B" * 40,
            50,
            True,
            ["A" * 40 + "B" * 10, "[truncated 30 chars]"],
            ["B" * 40],
            "A" * 40 + "B" * 10,
            "[truncated 30 chars]",
        ),
        (
            "T" * 600,
            None,
            True,
            ["T" * 600],
            ["[truncated"],
            "T" * 500,
            "[truncated 100 chars]",
        ),
    ],
    ids=["zero", "truncated", "none_default"],
)
def test_thought_max_chars(
    thought: str,
    thought_max_chars: int | None,
    expect_thinking_section: bool,
    expected_md_substrings: list[str],
    unexpected_md_substrings: list[str],
    expected_preview_prefix: str,
    expected_preview_suffix: str,
) -> None:
    """thought_max_chars controls markdown/summary truncation while keeping transcript.json full."""
    tracker = TurnEventTracker(
        initial_prompt="Initial prompt", thought_max_chars=thought_max_chars
    )
    tracker.begin_turn("Turn 1")
    tracker.recorder.add_thought(thought)
    tracker.recorder.add_message("Done.")

    summary = tracker.end_turn("end_turn")
    markdown = summary.transcript_markdown

    assert ("## Thinking" in markdown) is expect_thinking_section
    for sub in expected_md_substrings:
        assert sub in markdown
    for sub in unexpected_md_substrings:
        assert sub not in markdown

    assert summary.to_dict()["thought_text"] == thought
    assert summary.thought_text == thought
    assert tracker.recorder.thoughts == [thought]

    preview = summary.to_condensed_dict()["thought_preview"]
    if expected_preview_prefix:
        assert preview.startswith(expected_preview_prefix)
        assert expected_preview_suffix in preview
    else:
        assert preview == ""


def test_turn_event_tracker_lifecycle() -> None:
    tracker = TurnEventTracker(initial_prompt="Initial prompt")
    tracker.begin_turn("Turn 1 prompt")

    # Simulate acpterm recording events
    tracker.recorder.add_thought("Investigating repository...")
    tracker.recorder.add_tool_call(
        "tc-1", "read_file", "fs", raw_input={"Path": "README.md"}
    )
    tracker.recorder.update_tool_call(
        "tc-1", status="completed", content="Readme contents"
    )
    tracker.recorder.add_file_operation("read", "README.md", line=1, limit=50)
    tracker.recorder.add_permission("read_file", "fs", "approved")
    tracker.recorder.add_message("Found the instructions in README.")
    tracker.recorder.set_usage({"used": 500, "cost": {"amount": 0.001}})

    summary = tracker.end_turn("end_turn")

    assert summary.prompt == "Turn 1 prompt"
    assert summary.thought_text == "Investigating repository..."
    assert summary.response_text == "Found the instructions in README."
    assert summary.tool_call_count == 1
    assert len(summary.tool_calls) == 1
    assert summary.tool_calls[0]["title"] == "read_file"
    assert summary.tool_calls[0]["content"] == "Readme contents"
    assert len(summary.file_operations) == 1
    assert summary.file_operations[0]["path"] == "README.md"
    assert len(summary.permissions) == 1
    assert summary.tokens == 500
    assert summary.cost_usd == 0.001

    # Verify history
    assert len(tracker.history) == 1
    assert tracker.cumulative_tokens() == 500
    assert tracker.cumulative_cost_usd() == 0.001


def test_turn_event_tracker_excludes_pre_tool_narration_from_response_text() -> None:
    """Pre-tool-call narration is omitted from response_text while preserved in transcript."""
    tracker = TurnEventTracker(initial_prompt="Triage issue")
    tracker.begin_turn("Triage issue")

    tracker.recorder.add_message(
        "I'll start by reading the skill template and validator, then inspect the code."
    )
    tracker.recorder.add_tool_call("tc-1", "read_file", "read")
    tracker.recorder.update_tool_call("tc-1", status="completed", content="template")
    tracker.recorder.add_message("Now checking the spawn module.")
    tracker.recorder.update_tool_call(
        "tc-2", status="in_progress", title="rg", content=""
    )
    tracker.recorder.update_tool_call("tc-2", status="completed", content="matches")
    tracker.recorder.add_message("### Codebase Inspection\n")
    tracker.recorder.add_message("- Touched Area: `src/acp_factory/acp/events.py`")

    summary = tracker.end_turn("end_turn")

    assert summary.response_text == (
        "### Codebase Inspection\n- Touched Area: `src/acp_factory/acp/events.py`"
    )
    assert "I'll start by reading" not in summary.response_text
    assert "Now checking the spawn module." not in summary.response_text
    assert "I'll start by reading" in summary.transcript_markdown


def test_turn_event_tracker_falls_back_to_all_messages_when_no_post_tool_text() -> None:
    """If no non-whitespace message follows the last tool call, fall back to all messages."""
    tracker = TurnEventTracker(initial_prompt="Check status")
    tracker.begin_turn("Check status")

    tracker.recorder.add_message("Only pre-tool message.")
    tracker.recorder.add_tool_call("tc-1", "run_command", "execute")
    tracker.recorder.update_tool_call("tc-1", status="completed", content="ok")
    tracker.recorder.add_message("   \n  ")

    summary = tracker.end_turn("end_turn")

    assert summary.response_text == "Only pre-tool message."


def test_turn_event_tracker_begin_turn_resets_final_messages() -> None:
    """begin_turn clears final_messages so prior turn text never leaks into a tool-less next turn."""
    tracker = TurnEventTracker(initial_prompt="Attempt 1")
    tracker.begin_turn("Attempt 1")
    tracker.recorder.add_message("Attempt 1 report")
    first = tracker.end_turn("end_turn")
    assert first.response_text == "Attempt 1 report"

    # Follow-up turn with no tool calls: would retain Attempt 1 text if begin_turn forgot to clear.
    tracker.begin_turn("Attempt 2")
    tracker.recorder.add_message("Attempt 2 report")
    second = tracker.end_turn("end_turn")
    assert second.response_text == "Attempt 2 report"

    # Follow-up turn with no messages at all: must stay empty rather than leaking Attempt 2.
    tracker.begin_turn("Attempt 3")
    third = tracker.end_turn("end_turn")
    assert third.response_text == ""


def test_turn_event_tracker_preserves_tool_name() -> None:
    """AC-1: a stable ACP tool name recorded by acpterm survives `end_turn`."""
    tracker = TurnEventTracker(initial_prompt="Initial prompt")
    tracker.begin_turn("Turn 1")
    tracker.recorder.add_tool_call(
        "tc-named", "Run pytest", "execute", name="run_command"
    )
    tracker.recorder.update_tool_call(
        "tc-named", status="completed", content="1 passed"
    )
    tracker.recorder.add_tool_call("tc-unnamed", "Read file", "read")
    tracker.recorder.update_tool_call("tc-unnamed", status="completed")

    summary = tracker.end_turn("end_turn")

    by_id = {tc["id"]: tc for tc in summary.tool_calls}
    assert by_id["tc-named"]["name"] == "run_command"
    assert "name" not in by_id["tc-unnamed"]


@pytest.mark.parametrize("status", ["pending", "in_progress"])
def test_turn_event_tracker_reconciles_non_terminal_status_with_content(
    status: str,
) -> None:
    """AC-1: non-terminal calls with content are reconciled to completed at end_turn."""
    tracker = TurnEventTracker(initial_prompt="Initial prompt")
    tracker.begin_turn("Turn 1")
    tracker.recorder.add_tool_call("tc-1", "Read file", "read")
    tracker.recorder.update_tool_call("tc-1", status=status, content="file contents")

    summary = tracker.end_turn("end_turn")

    assert summary.tool_calls[0]["status"] == "completed"
    assert summary.tool_calls[0]["content"] == "file contents"


@pytest.mark.parametrize("status", ["pending", "in_progress"])
def test_turn_event_tracker_reconciles_non_terminal_status_with_raw_output(
    status: str,
) -> None:
    """AC-1: non-terminal calls with raw_output (even empty) reconcile to completed."""
    tracker = TurnEventTracker(initial_prompt="Initial prompt")
    tracker.begin_turn("Turn 1")
    tracker.recorder.add_tool_call("tc-1", "Read file", "read")
    tracker.recorder.update_tool_call("tc-1", status=status, raw_output={})

    summary = tracker.end_turn("end_turn")

    assert summary.tool_calls[0]["status"] == "completed"


@pytest.mark.parametrize("status", ["failed", "error", "cancelled"])
def test_turn_event_tracker_preserves_terminal_failure_with_output(
    status: str,
) -> None:
    """AC-2: terminal failure statuses are never masked even with output present."""
    tracker = TurnEventTracker(initial_prompt="Initial prompt")
    tracker.begin_turn("Turn 1")
    tracker.recorder.add_tool_call("tc-1", "Run command", "execute")
    tracker.recorder.update_tool_call(
        "tc-1", status=status, content="stderr text", raw_output={"exit": 1}
    )

    summary = tracker.end_turn("end_turn")

    assert summary.tool_calls[0]["status"] == status
    assert summary.tool_calls[0]["content"] == "stderr text"
    assert summary.tool_calls[0]["raw_output"] == {"exit": 1}


@pytest.mark.parametrize("status", ["pending", "in_progress"])
def test_turn_event_tracker_keeps_non_terminal_without_output(status: str) -> None:
    """AC-3: non-terminal calls with neither content nor raw_output stay non-terminal."""
    tracker = TurnEventTracker(initial_prompt="Initial prompt")
    tracker.begin_turn("Turn 1")
    tracker.recorder.add_tool_call("tc-1", "Read file", "read")
    tracker.recorder.update_tool_call("tc-1", status=status, content="   ")

    summary = tracker.end_turn("end_turn")

    assert summary.tool_calls[0]["status"] == status


@pytest.mark.parametrize(
    "tool_call",
    [
        {"id": "tc-1", "name": "run_command"},
        {"id": "tc-1", "name": None},
        {"id": "tc-1"},
    ],
    ids=["named", "explicit_none", "missing"],
)
def test_turn_summary_name_serialization(tool_call: dict[str, object]) -> None:
    """AC-2: both serializers emit `name` only when it is set."""
    summary = TurnSummary(
        prompt="Run tests",
        response_text="Done",
        thought_text="",
        stop_reason="end_turn",
        duration_seconds=1.0,
        tool_call_count=1,
        tool_calls=[
            {
                "title": "Run pytest",
                "kind": "execute",
                "status": "completed",
                **tool_call,
            }
        ],
    )

    full_tc = summary.to_dict()["tool_calls"][0]
    condensed_tc = summary.to_condensed_dict()["tool_calls"][0]

    if tool_call.get("name") is None:
        assert "name" not in full_tc
        assert "name" not in condensed_tc
    else:
        assert full_tc["name"] == "run_command"
        assert condensed_tc["name"] == "run_command"


def test_turn_event_tracker_resets_usage_between_turns() -> None:
    tracker = TurnEventTracker(initial_prompt="Initial prompt")
    tracker.begin_turn("Turn 1")
    tracker.recorder.set_usage({"used": 500, "cost": {"amount": 0.001}})
    turn1 = tracker.end_turn("end_turn")
    assert turn1.tokens == 500
    assert turn1.cost_usd == 0.001

    tracker.begin_turn("Turn 2")
    turn2 = tracker.end_turn("end_turn")
    assert turn2.usage is None
    assert turn2.tokens == 0
    assert turn2.cost_usd == 0.0
    assert tracker.cumulative_tokens() == 500
    assert tracker.cumulative_cost_usd() == 0.001


@pytest.mark.parametrize(
    ("reported_title", "expected"),
    [
        ("ACP Session e61e0ea7", "ACP Session e61e0ea7"),
        ("  Padded Title  ", "Padded Title"),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
async def test_factory_acp_client_get_session_title(
    tmp_path: Path, reported_title: str | None, expected: str | None
) -> None:
    """AC-5: return the matching session's trimmed title, normalizing blanks to None."""
    from acp.schema import ListSessionsResponse, SessionInfo

    client = FactoryACPClient(
        workspace=tmp_path, agent_config=AgentConfig(discover_apm_resources=False)
    )
    sessions = [
        SessionInfo(sessionId="ses_other", cwd=str(tmp_path), title="Other"),
        SessionInfo(sessionId="ses_abc", cwd=str(tmp_path), title=reported_title),
    ]
    list_sessions = AsyncMock(return_value=ListSessionsResponse(sessions=sessions))
    client._agent = cast(
        Any, SimpleNamespace(session_id="ses_abc", list_sessions=list_sessions)
    )

    assert await client.get_session_title() == expected
    list_sessions.assert_awaited_once_with(cwd=str(client.workspace))


@pytest.mark.parametrize(
    "agent",
    [
        None,
        SimpleNamespace(session_id="ses_abc"),
        SimpleNamespace(
            session_id="ses_abc", list_sessions=AsyncMock(return_value=None)
        ),
        SimpleNamespace(
            session_id="ses_abc",
            list_sessions=AsyncMock(side_effect=RuntimeError("transport failed")),
        ),
    ],
    ids=["unstarted", "missing-list-sessions", "unsupported", "exception"],
)
async def test_get_session_title_fallback_null(
    tmp_path: Path, agent: object | None
) -> None:
    """AC-1/AC-2: None responses, unsupported agents, errors, and unknown ids yield None."""
    client = FactoryACPClient(
        workspace=tmp_path, agent_config=AgentConfig(discover_apm_resources=False)
    )
    if agent is not None:
        client._agent = cast(Any, agent)
    assert await client.get_session_title() is None

    from acp.schema import ListSessionsResponse, SessionInfo

    unmatched_list = AsyncMock(
        return_value=ListSessionsResponse(
            sessions=[SessionInfo(sessionId="ses_other", cwd=str(tmp_path))]
        )
    )
    client._agent = cast(
        Any, SimpleNamespace(session_id="ses_abc", list_sessions=unmatched_list)
    )
    assert await client.get_session_title() is None


@pytest.mark.parametrize(
    ("reported_title", "expected"),
    [("ACP Session e61e0ea7", "ACP Session e61e0ea7"), (None, None)],
)
async def test_run_factory_persists_session_title(
    tmp_path: Path, reported_title: str | None, expected: str | None
) -> None:
    """AC-1/AC-2: run.json records the resolved title or null before shutdown."""
    (tmp_path / ".factory").mkdir()
    config = FactoryConfig(task="Persist session title", active_stage="triage")

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.session_id = "ses_deadbeef"
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def get_session_title(self) -> str | None:
            return reported_title

        async def send_prompt(self, prompt: str, **kwargs: object) -> object:
            return type(
                "TurnResult",
                (),
                {
                    "stop_reason": "end_turn",
                    "summary": TurnSummary(
                        prompt=prompt,
                        response_text="done",
                        thought_text="",
                        stop_reason="end_turn",
                        duration_seconds=0.01,
                        tool_call_count=0,
                    ),
                },
            )()

    with patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeClient):
        outcome = await run_factory(config, tmp_path)

    assert outcome.succeeded is True
    assert outcome.run_dir is not None
    data = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["session_id"] == "ses_deadbeef"
    assert data["session_title"] == expected


class _TitleSpawner:
    """Minimal spawner returning a fixed agent so `start()` can be exercised."""

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.started = 0

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        return ["fake-agent", agent_cfg.name]

    def create_agent(self, **_kwargs: object) -> Any:
        return self.agent

    async def start(self, agent: Any, spec: object) -> SpawnHandshake:
        _ = agent, spec
        self.started += 1
        return SpawnHandshake()


@pytest.mark.parametrize(
    ("session_name", "session_title", "expected_call"),
    [
        ("explicit-name", None, "explicit-name"),
        (None, "  Selected title  ", "Selected title"),
        ("explicit-name", "  ", None),
        (None, "", None),
        (None, None, None),
    ],
    ids=["explicit-name", "explicit-title", "blank-title", "empty-title", "synthetic"],
)
async def test_factory_acp_client_start_sets_session_title(
    tmp_path: Path,
    session_name: str | None,
    session_title: str | None,
    expected_call: str | None,
) -> None:
    """AC-1: `start()` sets a trimmed title once when one is resolvable."""
    setter = AsyncMock(return_value=True)
    agent = SimpleNamespace(session_id="ses_abc", set_session_title=setter)
    spawner = _TitleSpawner(agent)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(discover_apm_resources=False),
        session_name=session_name,
        session_title=session_title,
        spawner=cast(Any, spawner),
    )

    await client.start()

    assert spawner.started == 1
    if expected_call is None:
        setter.assert_not_awaited()
    else:
        setter.assert_awaited_once_with(expected_call)


@pytest.mark.parametrize(
    ("title", "setter_result", "error"),
    [
        ("  Clean title  ", True, None),
        ("Rejected title", False, None),
        ("Exploding title", None, RuntimeError("session/set-title unsupported")),
    ],
    ids=["supported", "unsupported", "rpc-error"],
)
async def test_factory_acp_client_set_session_title(
    tmp_path: Path, title: str, setter_result: bool | None, error: Exception | None
) -> None:
    """AC-2: supported setters trim/forward the title; failures degrade to False."""
    setter = AsyncMock(return_value=setter_result, side_effect=error)
    client = FactoryACPClient(
        workspace=tmp_path, agent_config=AgentConfig(discover_apm_resources=False)
    )
    client._agent = cast(
        Any, SimpleNamespace(session_id="ses_abc", set_session_title=setter)
    )

    assert await client.set_session_title(title) is (setter_result is True)
    setter.assert_awaited_once_with(title.strip())


@pytest.mark.parametrize(
    ("agent", "title"),
    [
        (None, "Title"),
        (SimpleNamespace(session_id=None, set_session_title=AsyncMock()), "Title"),
        (SimpleNamespace(session_id="ses_abc"), "Title"),
        (SimpleNamespace(session_id="ses_abc", set_session_title="nope"), "Title"),
        (SimpleNamespace(session_id="ses_abc", set_session_title=AsyncMock()), "  "),
        (SimpleNamespace(session_id="ses_abc", set_session_title=AsyncMock()), ""),
    ],
    ids=["unstarted", "no-session", "missing-setter", "non-callable", "blank", "empty"],
)
async def test_factory_acp_client_set_session_title_noop(
    tmp_path: Path, agent: object | None, title: str
) -> None:
    """AC-2: unsupported agents and blank titles are rejected without an RPC call."""
    client = FactoryACPClient(
        workspace=tmp_path, agent_config=AgentConfig(discover_apm_resources=False)
    )
    if agent is not None:
        client._agent = cast(Any, agent)

    assert await client.set_session_title(title) is False
    setter = getattr(agent, "set_session_title", None)
    if isinstance(setter, AsyncMock):
        setter.assert_not_awaited()


async def test_start_without_title_support_keeps_list_title(tmp_path: Path) -> None:
    """AC-2: unsupported title capability still completes and preserves `session/list`."""
    from acp.schema import ListSessionsResponse, SessionInfo

    list_sessions = AsyncMock(
        return_value=ListSessionsResponse(
            sessions=[
                SessionInfo(sessionId="ses_abc", cwd=str(tmp_path), title="List Title")
            ]
        )
    )
    agent = SimpleNamespace(session_id="ses_abc", list_sessions=list_sessions)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(discover_apm_resources=False),
        session_title="Requested title",
        spawner=cast(Any, _TitleSpawner(agent)),
    )

    await client.start()

    assert await client.get_session_title() == "List Title"


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"issue_number": 42, "stage": "spec"}, "issue-#42: spec"),
        ({"issue_number": 42}, "issue-#42"),
        ({"issue_number": 42, "stage": "   "}, "issue-#42"),
        ({"stage": "review", "branch": "feat/my-branch"}, "review: feat/my-branch"),
        ({"branch": "feat/my-branch"}, "feat/my-branch"),
        ({"stage": "build"}, "build"),
        (
            {"issue_number": 42, "stage": "review", "stage_branch": "security"},
            "issue-#42: review (security)",
        ),
        ({"stage_branch": "security"}, "security"),
        ({"stage": "  ", "branch": "  ", "stage_branch": "  "}, None),
        ({}, None),
    ],
    ids=[
        "issue-stage",
        "issue",
        "blank-stage",
        "stage-branch",
        "branch",
        "stage",
        "issue-stage-branch",
        "stage-branch-only",
        "all-blank",
        "none",
    ],
)
def test_format_session_title(kwargs: dict[str, Any], expected: str | None) -> None:
    """AC-3: titles stay concise across issue, branch, and configured stages."""
    assert _format_session_title(**kwargs) == expected


async def test_run_factory_passes_session_title(tmp_path: Path) -> None:
    """AC-4: single, prime, and branched runs receive concise session titles."""
    captured: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, *args: object, **kwargs: Any) -> None:
            _ = args
            captured.append(kwargs)
            self.session_id = f"ses_{len(captured)}"
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            _ = args

        async def get_session_title(self) -> str | None:
            return "Agent Title"

        async def send_prompt(self, prompt: str, **kwargs: object) -> object:
            _ = kwargs
            return type(
                "TurnResult",
                (),
                {
                    "stop_reason": "end_turn",
                    "summary": TurnSummary(
                        prompt=prompt,
                        response_text="done",
                        thought_text="",
                        stop_reason="end_turn",
                        duration_seconds=0.01,
                        tool_call_count=0,
                    ),
                },
            )()

    with patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeClient):
        single = await run_factory(
            FactoryConfig(task="Run spec", active_stage="spec"),
            tmp_path,
            issue_number=42,
        )
        branch_config = FactoryConfig(
            task="Run review",
            active_stage="review",
            branches=[StageBranchConfig(name="security", prompt="Audit security.")],
        )
        await run_factory(branch_config, tmp_path, issue_number=42)
        await run_factory(branch_config, tmp_path, branch="feat/my-branch")

    titles = [kwargs.get("session_title") for kwargs in captured]
    assert titles == [
        "issue-#42: spec",
        "issue-#42: review",
        "issue-#42: review (security)",
        "review: feat/my-branch",
        "review: feat/my-branch (security)",
    ]
    assert all("session_name" not in kwargs for kwargs in captured)
    assert single.run_dir is not None
    data = json.loads((single.run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["session_title"] == "Agent Title"


def test_persist_run_artifacts_json(tmp_path: Path) -> None:
    config = FactoryConfig(task="Test task")
    summary = TurnSummary(
        prompt="Task prompt",
        response_text="Done",
        thought_text="Think",
        stop_reason="end_turn",
        duration_seconds=2.5,
        tool_call_count=1,
        tool_calls=[
            {
                "id": "tc-1",
                "title": "run_command",
                "status": "completed",
                "content": "output text",
            }
        ],
    )

    run_dir = RunArtifactStore(tmp_path, config).persist(
        "run-123",
        succeeded=True,
        attempts_used=1,
        total_duration=2.5,
        setup_logs=[],
        turn_transcripts=["# Attempt 1 Markdown"],
        check_history=[],
        failure_reason=None,
        turn_summaries=[summary.to_dict()],
        turn_condensed=[summary.to_condensed_dict()],
        metadata=RunMetadata(head_sha="deadbeefcafe"),
    )

    assert run_dir is not None
    assert run_dir.parent == _runs_dir(tmp_path)
    metadata = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert metadata["head_sha"] == "deadbeefcafe"
    attempt_dir = run_dir / "attempt-1"
    assert (attempt_dir / "transcript.md").exists()
    assert (attempt_dir / "transcript.json").exists()
    assert (attempt_dir / "transcript.summary.json").exists()

    # Verify JSON content is valid and structured
    full_json = json.loads(
        (attempt_dir / "transcript.json").read_text(encoding="utf-8")
    )
    assert full_json["summary"]["stop_reason"] == "end_turn"
    assert full_json["tool_calls"][0]["title"] == "run_command"

    summary_json = json.loads(
        (attempt_dir / "transcript.summary.json").read_text(encoding="utf-8")
    )
    assert summary_json["summary"]["duration_seconds"] == 2.5
    assert summary_json["tool_calls"][0]["output_preview"] == "output text"


def test_helpers_safe_json_and_condense() -> None:
    # Test Path conversion
    path_val = Path("/tmp/some/file.txt")
    assert _safe_json_value(path_val) == "/tmp/some/file.txt"

    # Test list truncation
    long_list = list(range(50))
    condensed_list = _condense_value(long_list, 100)
    assert isinstance(condensed_list, list)
    assert len(condensed_list) < len(long_list)  # truncated
    last = condensed_list[-1]
    assert isinstance(last, str)
    assert "omitted" in last

    # Test text truncation
    short = _truncate_text("hello", 10)
    assert short == "hello"
    long_txt = _truncate_text("hello world long text", 5)
    assert long_txt.startswith("hello")
    assert "truncated" in long_txt
    assert len(long_txt) > 5  # notice appended beyond the cap


def _persist(
    workspace: Path,
    *,
    config: FactoryConfig,
    run_id: str,
    response_text: str = "",
    succeeded: bool = True,
    attempts_used: int = 1,
    turn_transcripts: list[str] | None = None,
) -> Path | None:
    if turn_transcripts is None:
        turn_transcripts = ["# Attempt 1 Markdown"] if attempts_used > 0 else []
    return RunArtifactStore(workspace, config).persist(
        run_id,
        succeeded=succeeded,
        attempts_used=attempts_used,
        total_duration=0.5,
        setup_logs=[],
        turn_transcripts=turn_transcripts,
        check_history=[],
        failure_reason=None,
        last_response_text=response_text,
    )


def test_persist_run_artifacts_review_report(tmp_path: Path) -> None:
    """AC-1: review responses are persisted as a clean standalone report with the verdict."""
    (tmp_path / ".factory").mkdir()
    config = FactoryConfig(task="Review changes", active_stage="review")
    response = (
        "Sure, let me walk you through it.\n\n"
        "# Review Report\n\n"
        "## Acceptance Criteria\n- AC-1: pass\n\n"
        "## Findings\n- None.\n\n"
        "VERDICT: ACCEPTED\n"
    )

    run_dir = _persist(
        tmp_path, config=config, run_id="run-review", response_text=response
    )

    assert run_dir is not None
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert report.startswith("# Review Report")
    assert "## Acceptance Criteria" in report
    assert "## Findings" in report
    assert "VERDICT: ACCEPTED" in report
    assert "Sure, let me walk you through it." not in report

    # A verdict-only response still produces a non-empty report retaining the token.
    verdict_only_dir = _persist(
        tmp_path,
        config=config,
        run_id="run-verdict-only",
        response_text="VERDICT: REVISION_NEEDED",
    )
    assert verdict_only_dir is not None
    verdict_report = (verdict_only_dir / "report.md").read_text(encoding="utf-8")
    assert verdict_report.strip() == "VERDICT: REVISION_NEEDED"

    # Whitespace-only review output must not create a report.
    blank_dir = _persist(
        tmp_path, config=config, run_id="run-blank", response_text="  \n\t "
    )
    assert blank_dir is not None
    assert not (blank_dir / "report.md").exists()


@pytest.mark.parametrize(
    ("stage", "artifact_name", "pointer_name", "response_text"),
    [
        (
            "review",
            "report.md",
            "latest-report.md",
            "# Review Report\n\n## Findings\n- None.\n\nVERDICT: ACCEPTED\n",
        ),
        (
            "build",
            "implementation-notes.md",
            "latest-build-notes.md",
            "Sure, here is a walkthrough of my work.\n\n"
            "### Implementation Summary\n"
            "- **Files Modified**: `src/app.py`\n"
            "### Verification\n"
            "- **After**: `1 passed`\n"
            "STATUS: DONE\n",
        ),
    ],
    ids=["review_report", "build_notes"],
)
def test_latest_artifact_pointer_symlink_and_fallback(
    tmp_path: Path,
    stage: str,
    artifact_name: str,
    pointer_name: str,
    response_text: str,
) -> None:
    """Latest artifact pointers are relative symlinks that fall back to a copy on OSError."""
    (tmp_path / ".factory").mkdir()
    config = FactoryConfig(task=f"Run {stage}", active_stage=stage)

    run_dir = _persist(
        tmp_path, config=config, run_id="run-abc", response_text=response_text
    )
    assert run_dir is not None

    runs_dir = _runs_dir(tmp_path)
    latest_run = runs_dir / "latest"
    latest_pointer = runs_dir / pointer_name
    assert latest_run.is_symlink()
    assert os.readlink(latest_run) == "run-abc"
    assert latest_pointer.is_symlink()
    assert os.readlink(latest_pointer) == str(Path("run-abc") / artifact_name)
    assert latest_pointer.read_text(encoding="utf-8") == (
        run_dir / artifact_name
    ).read_text(encoding="utf-8")

    with patch.object(Path, "symlink_to", side_effect=OSError("symlinks disabled")):
        fallback_dir = _persist(
            tmp_path, config=config, run_id="run-def", response_text=response_text
        )
    assert fallback_dir is not None
    assert latest_pointer.exists()
    assert not latest_pointer.is_symlink()
    assert latest_pointer.read_text(encoding="utf-8") == (
        fallback_dir / artifact_name
    ).read_text(encoding="utf-8")


def test_persist_run_artifacts_non_review_stage(tmp_path: Path) -> None:
    """AC-1: non-review stages never write a report, even without `.factory/`."""
    config = FactoryConfig(task="Build it", active_stage="build")

    run_dir = _persist(
        tmp_path,
        config=config,
        run_id="run-build",
        response_text="# Build report\nSTATUS: DONE",
    )
    assert run_dir is not None
    assert run_dir.parent == _runs_dir(tmp_path)
    assert not (run_dir / "report.md").exists()
    assert not (_runs_dir(tmp_path) / "latest-report.md").exists()
    assert os.readlink(_runs_dir(tmp_path) / "latest") == "run-build"

    # A workspace without `.factory/` is still persisted, not silently dropped.
    bare_workspace = tmp_path / "bare"
    bare_workspace.mkdir()
    bare_run_dir = _persist(
        bare_workspace,
        config=FactoryConfig(task="Review", active_stage="review"),
        run_id="run-bare",
        response_text="# Review\nVERDICT: ACCEPTED",
    )
    assert bare_run_dir is not None
    assert bare_run_dir.parent == _runs_dir(bare_workspace)
    assert not (bare_workspace / ".factory").exists()
    assert (bare_run_dir / "report.md").is_file()
    assert (bare_run_dir / "run.json").is_file()


@pytest.mark.parametrize(
    "stage",
    ["triage", "spec", "build", "review", "retro", None],
    ids=["triage", "spec", "build", "review", "retro", "ad_hoc"],
)
def test_persist_run_artifacts_updates_latest_symlink_for_all_stages(
    tmp_path: Path, stage: str | None
) -> None:
    """AC-1: every completed run refreshes `runs_dir/latest`."""
    config = FactoryConfig(task="Run stage", active_stage=stage)

    run_dir = _persist(tmp_path, config=config, run_id="run-newest")

    assert run_dir is not None
    latest = _runs_dir(tmp_path) / "latest"
    assert latest.is_symlink()
    assert os.readlink(latest) == "run-newest"


@pytest.mark.parametrize(
    ("dry_run", "attempts_used"),
    [(True, 1), (False, 0)],
    ids=["dry_run", "setup_failure"],
)
def test_persist_run_artifacts_dry_run_or_setup_failure(
    tmp_path: Path, dry_run: bool, attempts_used: int
) -> None:
    """AC-3: dry runs and setup failures leave any existing latest pointer untouched."""
    (tmp_path / ".factory").mkdir()
    config = FactoryConfig(task="Run stage", active_stage="triage", dry_run=dry_run)

    run_dir = _persist(
        tmp_path, config=config, run_id="run-skipped", attempts_used=attempts_used
    )

    assert run_dir is not None
    assert not (_runs_dir(tmp_path) / "latest").exists()


def test_persist_run_artifacts_keeps_latest_when_first_turn_produced_no_transcript(
    tmp_path: Path,
) -> None:
    """AC-3: a first-turn timeout (attempts_used=1, no transcript) leaves latest intact."""
    runs_dir = _runs_dir(tmp_path)
    (runs_dir / "run-old").mkdir(parents=True)
    latest = runs_dir / "latest"
    latest.symlink_to("run-old", target_is_directory=True)
    config = FactoryConfig(task="Run stage", active_stage="triage")

    run_dir = _persist(
        tmp_path,
        config=config,
        run_id="run-timeout",
        attempts_used=1,
        turn_transcripts=[],
    )

    assert run_dir is not None
    assert os.readlink(latest) == "run-old"


@pytest.mark.parametrize(
    ("stage", "attr_name", "filename", "expected_text", "response_text"),
    [
        (
            "review",
            "report_path",
            "report.md",
            "VERDICT: ACCEPTED",
            "# Review Report\n\nAll good.\n\nVERDICT: ACCEPTED",
        ),
        (
            "build",
            "build_notes_path",
            "implementation-notes.md",
            "### Implementation Summary",
            "Sure, here is a walkthrough of my work.\n\n"
            "### Implementation Summary\n"
            "- **Files Modified**: `src/app.py`\n"
            "### Verification\n"
            "- **After**: `1 passed`\n"
            "STATUS: DONE\n",
        ),
    ],
    ids=["review_report", "build_notes"],
)
async def test_factory_run_outcome_artifact_path(
    tmp_path: Path,
    stage: str,
    attr_name: str,
    filename: str,
    expected_text: str,
    response_text: str,
) -> None:
    """`run_factory` exposes the persisted stage artifact path on the outcome."""
    (tmp_path / ".factory").mkdir()
    config = FactoryConfig(task=f"Run {stage}", active_stage=stage)

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> object:
            from acp_factory.acp.events import TurnSummary

            return type(
                "TurnResult",
                (),
                {
                    "stop_reason": "end_turn",
                    "summary": TurnSummary(
                        prompt=prompt,
                        response_text=response_text,
                        thought_text="",
                        stop_reason="end_turn",
                        duration_seconds=0.01,
                        tool_call_count=0,
                    ),
                },
            )()

    with patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeClient):
        outcome = await run_factory(config, tmp_path)

    assert outcome.succeeded is True
    run_dir = outcome.run_dir
    assert run_dir is not None
    artifact_path = getattr(outcome, attr_name)
    assert artifact_path == run_dir / filename
    assert artifact_path.is_file()
    assert expected_text in artifact_path.read_text(encoding="utf-8")

    # The field defaults to None for callers that construct outcomes directly.
    default_outcome = FactoryRunOutcome(
        succeeded=True, exit_code=0, attempts_used=1, total_duration_seconds=0.0
    )
    assert getattr(default_outcome, attr_name) is None


async def test_run_factory_records_tracked_head_sha(tmp_path: Path) -> None:
    """AC-1: `run.json` records the working-tree HEAD captured before worktree cleanup."""
    config = FactoryConfig(task="Snapshot HEAD", active_stage="triage")

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> object:
            from acp_factory.acp.events import TurnSummary

            return type(
                "TurnResult",
                (),
                {
                    "stop_reason": "end_turn",
                    "summary": TurnSummary(
                        prompt=prompt,
                        response_text="done",
                        thought_text="",
                        stop_reason="end_turn",
                        duration_seconds=0.01,
                        tool_call_count=0,
                    ),
                },
            )()

    with (
        patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeClient),
        patch(
            "acp_factory.runner.orchestrator.get_head_sha",
            new=AsyncMock(return_value="feedface1234"),
        ),
    ):
        outcome = await run_factory(config, tmp_path)

    assert outcome.run_dir is not None
    metadata = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert metadata["head_sha"] == "feedface1234"


@pytest.mark.parametrize(
    ("kwarg_name", "label", "rel_path"),
    [
        ("report_path", "Report:", Path(".factory/runs/run-1/report.md")),
        (
            "build_notes_path",
            "Build Notes:",
            Path(".factory/runs/run-1/implementation-notes.md"),
        ),
    ],
    ids=["report_path", "build_notes_path"],
)
def test_show_final_summary_displays_artifact_path(
    kwarg_name: str, label: str, rel_path: Path
) -> None:
    """The final summary grid surfaces report_path and build_notes_path."""
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    display.show_final_summary(
        succeeded=True,
        attempts_used=1,
        max_attempts=1,
        total_duration=0.1,
        report_path=rel_path if kwarg_name == "report_path" else None,
        build_notes_path=rel_path if kwarg_name == "build_notes_path" else None,
    )

    output = buffer.getvalue()
    assert label in output
    assert str(rel_path) in output
    assert "[cyan]" not in output


@pytest.mark.parametrize(
    ("stage", "kwarg_name", "filename", "label", "include_review_cmd"),
    [
        ("review", "report_path", "report.md", "Review Report:", True),
        (
            "build",
            "build_notes_path",
            "implementation-notes.md",
            "Build Notes:",
            False,
        ),
    ],
    ids=["review_report", "build_notes"],
)
def test_cli_completion_prints_artifact_path(
    tmp_path: Path,
    stage: str,
    kwarg_name: str,
    filename: str,
    label: str,
    include_review_cmd: bool,
) -> None:
    """CLI commands print the artifact path when present on the outcome."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    artifact_path = tmp_path / ".factory" / "runs" / "run-1" / filename
    verdict = (
        StageVerdict(
            stage="review",
            status="accepted",
            target_label="factory:pr-ready",
            updated_factory_block="",
            summary="ok",
        )
        if stage == "review"
        else None
    )
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.0,
        stage_verdict=verdict,
        report_path=artifact_path if kwarg_name == "report_path" else None,
        build_notes_path=artifact_path if kwarg_name == "build_notes_path" else None,
    )
    runner = CliRunner()

    with patch("acp_factory.cli.run_issue_stage", new=AsyncMock(return_value=outcome)):
        issue_res = runner.invoke(app, ["issue", "5", "--workspace", str(tmp_path)])
    assert issue_res.exit_code == 0
    assert label in issue_res.output
    assert str(artifact_path) in issue_res.output.replace("\n", "")

    if include_review_cmd:
        with patch(
            "acp_factory.cli.run_branch_review", new=AsyncMock(return_value=outcome)
        ):
            review_res = runner.invoke(app, ["review", "--workspace", str(tmp_path)])
        assert review_res.exit_code == 0
        assert label in review_res.output
        assert str(artifact_path) in review_res.output.replace("\n", "")

    task = TaskContext(issue_number=5, title="Task", labels=[f"factory:{stage}"])
    with (
        patch(
            "acp_factory.cli.FactoryConfig.discover",
            return_value=FactoryConfig(task=f"Run {stage}", active_stage=stage),
        ),
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=[task]),
        ),
        patch("acp_factory.cli.run_issue_stage", new=AsyncMock(return_value=outcome)),
    ):
        next_res = runner.invoke(app, ["next", "--workspace", str(tmp_path)])
    assert next_res.exit_code == 0
    assert label in next_res.output
    assert str(artifact_path) in next_res.output.replace("\n", "")


def _build_summary_response() -> str:
    return (
        "Sure, here is a walkthrough of my work.\n\n"
        "### Implementation Summary\n"
        "- **Files Modified**: `src/app.py`\n"
        "- **Door & Blast Radius**: Two-way — Isolated\n"
        "- **Evidence**:\n"
        "  - **Before**: `1 failed`\n"
        "  - **After**: `1 passed`\n\n"
        "STATUS: DONE\n"
    )


def _factory_workspace(root: Path, name: str) -> Path:
    workspace = root / name
    (workspace / ".factory").mkdir(parents=True)
    return workspace


def test_persist_run_artifacts_build_notes(tmp_path: Path) -> None:
    """AC-1: build summaries persist cleanly and other stages/responses stay silent."""
    build_ws = _factory_workspace(tmp_path, "build")
    build_config = FactoryConfig(task="Build it", active_stage="build")
    run_dir = _persist(
        build_ws,
        config=build_config,
        run_id="run-build-notes",
        response_text=_build_summary_response(),
    )

    assert run_dir is not None
    notes = (run_dir / "implementation-notes.md").read_text(encoding="utf-8")
    assert notes.startswith("### Implementation Summary")
    assert "- **Files Modified**: `src/app.py`" in notes
    assert "- **After**: `1 passed`" in notes
    assert "Sure, here is a walkthrough" not in notes
    assert "STATUS: DONE" not in notes

    review_ws = _factory_workspace(tmp_path, "review")
    review_dir = _persist(
        review_ws,
        config=FactoryConfig(task="Review it", active_stage="review"),
        run_id="run-review-notes",
        response_text=_build_summary_response(),
    )
    assert review_dir is not None
    assert not (review_dir / "implementation-notes.md").exists()
    assert not (_runs_dir(review_ws) / "latest-build-notes.md").exists()

    plain_ws = _factory_workspace(tmp_path, "plain")
    plain_dir = _persist(
        plain_ws,
        config=FactoryConfig(task="Build it", active_stage="build"),
        run_id="run-build-plain",
        response_text="# Build complete\n\nSTATUS: DONE",
    )
    assert plain_dir is not None
    assert not (plain_dir / "implementation-notes.md").exists()
    assert not (_runs_dir(plain_ws) / "latest-build-notes.md").exists()
    assert os.readlink(_runs_dir(plain_ws) / "latest") == "run-build-plain"


def _seed_build_run(
    runs_dir: Path,
    run_id: str,
    *,
    notes: str,
    issue_number: int | None = None,
    branch: str | None = None,
    head_sha: str | None = None,
) -> Path:
    """Write a build run directory holding implementation notes and metadata."""
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "implementation-notes.md").write_text(notes, encoding="utf-8")
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "timestamp": "2026-11-20T10:00:00+00:00",
                "stage": "build",
                "issue_number": issue_number,
                "branch": branch,
                "head_sha": head_sha,
            }
        ),
        encoding="utf-8",
    )
    return run_dir


def test_run_artifact_store_prior_build_notes_scoping(tmp_path: Path) -> None:
    """The store returns notes only for a build run matching the requested branch/HEAD."""
    store = RunArtifactStore(tmp_path, FactoryConfig(task="Review"))
    assert store.prior_build_notes() is None

    runs_dir = _runs_dir(tmp_path)
    notes = "### Implementation Summary\n- **Files Modified**: `src/app.py`\n"
    _seed_build_run(
        runs_dir, "run-build", notes=notes, branch="feature", head_sha="abc1234"
    )
    (runs_dir / "latest-build-notes-branch-feature.md").symlink_to(
        Path("run-build") / "implementation-notes.md"
    )

    assert (
        store.prior_build_notes(
            branch="feature", head_sha="abc1234", require_match=True
        )
        == notes.strip()
    )
    assert (
        store.prior_build_notes(
            branch="feature", head_sha="old9999", require_match=True
        )
        is None
    )
    assert (
        store.prior_build_notes(branch="other", head_sha="abc1234", require_match=True)
        is None
    )
    # Whitespace-only branch scope never falls back to an unscoped pointer.
    assert store.prior_build_notes(branch="   ", require_match=True) is None


def test_scoped_latest_artifact_pointers(tmp_path: Path) -> None:
    """AC-2: pointers are issue/branch scoped inside runs_dir, never under `.factory/`."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = _runs_dir(workspace)
    notes = "### Implementation Summary\n- **Files Modified**: `src/app.py`\n"

    build_dir = RunArtifactStore(
        workspace, FactoryConfig(task="Build it", active_stage="build")
    ).persist(
        "run-build",
        succeeded=True,
        attempts_used=1,
        total_duration=0.1,
        setup_logs=[],
        turn_transcripts=["# attempt"],
        check_history=[],
        failure_reason=None,
        metadata=RunMetadata(issue_number=12, branch="factory/issue-12"),
        last_response_text=notes + "STATUS: DONE",
    )
    assert build_dir == runs_dir / "run-build"
    assert not (workspace / ".factory").exists()

    for pointer in (
        runs_dir / "latest-build-notes-issue-12.md",
        runs_dir / "latest-build-notes-branch-factory-issue-12.md",
    ):
        assert pointer.is_symlink()
        assert os.readlink(pointer) == str(
            Path("run-build") / "implementation-notes.md"
        )
        assert "Implementation Summary" in pointer.read_text(encoding="utf-8")

    RunArtifactStore(
        workspace, FactoryConfig(task="Review it", active_stage="review")
    ).persist(
        "run-review",
        succeeded=True,
        attempts_used=1,
        total_duration=0.1,
        setup_logs=[],
        turn_transcripts=["# attempt"],
        check_history=[],
        failure_reason=None,
        metadata=RunMetadata(issue_number=12, branch="factory/issue-12"),
        last_response_text="# Review Report\n\nVERDICT: ACCEPTED\n",
    )
    report_pointer = runs_dir / "latest-report-issue-12.md"
    assert report_pointer.is_symlink()
    assert os.readlink(report_pointer) == str(Path("run-review") / "report.md")


async def test_review_stage_injects_prior_build_notes(tmp_path: Path) -> None:
    """AC-3: `run_issue_stage` feeds issue-scoped build notes into the review context."""
    runs_dir = _runs_dir(tmp_path)
    _seed_build_run(
        runs_dir,
        "run-build",
        notes="### Implementation Summary\n- **Files Modified**: `src/app.py`\n",
        issue_number=7,
        branch="factory/issue-7",
    )
    (runs_dir / "latest-build-notes-issue-7.md").symlink_to(
        Path("run-build") / "implementation-notes.md"
    )
    task = TaskContext(issue_number=7, title="Review me", labels=["factory:review"])
    captured: list[FactoryConfig] = []

    async def fake_run_factory(
        config: FactoryConfig, workspace: Path, **kwargs: object
    ) -> FactoryRunOutcome:
        captured.append(config)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=1,
            total_duration_seconds=0.0,
            failure_reason="stop",
        )

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=FactoryConfig(task="base"),
        ),
        patch("acp_factory.runner.loop.run_factory", new=fake_run_factory),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        outcome = await run_issue_stage(tmp_path, 7, stage_override="review")

    assert outcome.succeeded is False
    assert captured
    injected = captured[0].task
    assert "## Builder Implementation Notes" in injected
    assert "Treat claimed tests" in injected
    assert "- **Files Modified**: `src/app.py`" in injected


_BRANCH_REVIEW_NOTES = "### Implementation Summary\n- **Evidence**: `1 passed`\n"


@pytest.mark.parametrize(
    ("recorded_branch", "recorded_sha", "pointer_name", "expect_notes"),
    [
        ("feature", "abc1234", "latest-build-notes-branch-feature.md", True),
        ("other-branch", "abc1234", "latest-build-notes-branch-feature.md", False),
        ("feature", "old9999", "latest-build-notes-branch-feature.md", False),
    ],
    ids=["matching_branch_and_head", "stale_branch", "stale_head_sha"],
)
async def test_branch_review_injects_only_matching_build_notes(
    tmp_path: Path,
    recorded_branch: str,
    recorded_sha: str,
    pointer_name: str,
    expect_notes: bool,
) -> None:
    """AC-3: standalone review only attaches notes matching the reviewed branch/HEAD."""
    runs_dir = _runs_dir(tmp_path)
    _seed_build_run(
        runs_dir,
        "run-x",
        notes=_BRANCH_REVIEW_NOTES,
        branch=recorded_branch,
        head_sha=recorded_sha,
    )
    (runs_dir / pointer_name).symlink_to(Path("run-x") / "implementation-notes.md")
    captured: list[FactoryConfig] = []

    async def fake_run_factory(
        config: FactoryConfig, workspace: Path, **kwargs: object
    ) -> FactoryRunOutcome:
        captured.append(config)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=1,
            total_duration_seconds=0.0,
        )

    with (
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=FactoryConfig(task="base"),
        ),
        patch("acp_factory.runner.loop.run_factory", new=fake_run_factory),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="abc1234"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "subject", "")),
        ),
    ):
        outcome = await run_branch_review(tmp_path, branch="feature", description="fix")

    assert outcome.succeeded is False
    assert captured
    injected = captured[0].task
    if expect_notes:
        assert "## Builder Implementation Notes" in injected
        assert "- **Evidence**: `1 passed`" in injected
    else:
        assert "## Builder Implementation Notes" not in injected


async def test_branch_review_fallback_uses_bundled_reviewer_resources(
    tmp_path: Path,
) -> None:
    """Standalone review without a `review` stage loads its persona and prompt from the bundle."""
    from acp_factory.resources import load_bundled_text

    _runs_dir(tmp_path)
    captured: list[FactoryConfig] = []

    async def fake_run_factory(
        config: FactoryConfig, workspace: Path, **kwargs: object
    ) -> FactoryRunOutcome:
        captured.append(config)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=1,
            total_duration_seconds=0.0,
        )

    with (
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=FactoryConfig(task="base"),
        ),
        patch("acp_factory.runner.loop.run_factory", new=fake_run_factory),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="abc1234"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "subject", "")),
        ),
    ):
        await run_branch_review(tmp_path, branch="feature", description="fix")

    assert captured
    cfg = captured[0]
    prime_prompt = load_bundled_text("prompts/review-prime.md").strip()
    review_prompt = load_bundled_text("prompts/review.md").strip()
    security_prompt = load_bundled_text("prompts/security.md").strip()
    assert cfg.agent.persona == "agents/reviewer.agent.md"
    assert cfg.agent.skills == []
    assert cfg.task.startswith(prime_prompt)
    assert "## Task Context" in cfg.task
    assert [branch.name for branch in cfg.branches] == [
        "code-reviewer",
        "security-auditor",
    ]
    code_reviewer, security_auditor = cfg.branches
    assert code_reviewer.prompt is not None
    assert code_reviewer.prompt.startswith(review_prompt)
    assert [
        check.name for check in code_reviewer.checks if isinstance(check, CheckConfig)
    ] == ["validate-review"]
    assert security_auditor.persona == "agents/security.agent.md"
    assert security_auditor.prompt is not None
    assert security_auditor.prompt.startswith(security_prompt)
    assert [
        check.name
        for check in security_auditor.checks
        if isinstance(check, CheckConfig)
    ] == ["validate-security"]


async def test_branch_review_preserves_prime_skills_when_stage_declares_branches(
    tmp_path: Path,
) -> None:
    """AC-4: configured branches keep the prime turn free of combined review skills."""
    _runs_dir(tmp_path)
    captured: list[FactoryConfig] = []

    async def fake_run_factory(
        config: FactoryConfig, workspace: Path, **kwargs: object
    ) -> FactoryRunOutcome:
        captured.append(config)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=1,
            total_duration_seconds=0.0,
        )

    base = FactoryConfig(
        task="base",
        stages={
            "review": StageConfig(
                prompt="Prime the review.",
                branches=[
                    StageBranchConfig(name="code-reviewer", prompt="Review code.")
                ],
            )
        },
    )

    with (
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=base,
        ),
        patch("acp_factory.runner.loop.run_factory", new=fake_run_factory),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="abc1234"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "subject", "")),
        ),
    ):
        await run_branch_review(tmp_path, branch="feature", description="fix")

    assert captured
    cfg = captured[0]
    assert cfg.agent.skills == []
    assert [branch.name for branch in cfg.branches] == ["code-reviewer"]


async def test_review_stage_skips_notes_owned_by_another_issue(
    tmp_path: Path,
) -> None:
    """AC-3: an issue pointer whose backing run belongs to another issue is ignored."""
    runs_dir = _runs_dir(tmp_path)
    _seed_build_run(
        runs_dir,
        "run-other",
        notes=_BRANCH_REVIEW_NOTES,
        issue_number=99,
        branch="factory/issue-7",
    )
    (runs_dir / "latest-build-notes-issue-7.md").symlink_to(
        Path("run-other") / "implementation-notes.md"
    )
    task = TaskContext(issue_number=7, title="Review me", labels=["factory:review"])
    captured: list[FactoryConfig] = []

    async def fake_run_factory(
        config: FactoryConfig, workspace: Path, **kwargs: object
    ) -> FactoryRunOutcome:
        captured.append(config)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=1,
            total_duration_seconds=0.0,
            failure_reason="stop",
        )

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=FactoryConfig(task="base"),
        ),
        patch("acp_factory.runner.loop.run_factory", new=fake_run_factory),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        await run_issue_stage(tmp_path, 7, stage_override="review")

    assert captured
    assert "## Builder Implementation Notes" not in captured[0].task


async def test_branch_review_ignores_legacy_repo_wide_notes(tmp_path: Path) -> None:
    """AC-3: a repo-wide `.factory/latest-build-notes.md` never leaks into a review."""
    (tmp_path / ".factory").mkdir()
    (tmp_path / ".factory" / "latest-build-notes.md").write_text(
        _BRANCH_REVIEW_NOTES, encoding="utf-8"
    )
    captured: list[FactoryConfig] = []

    async def fake_run_factory(
        config: FactoryConfig, workspace: Path, **kwargs: object
    ) -> FactoryRunOutcome:
        captured.append(config)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=1,
            total_duration_seconds=0.0,
        )

    with (
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=FactoryConfig(task="base"),
        ),
        patch("acp_factory.runner.loop.run_factory", new=fake_run_factory),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="abc1234"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "subject", "")),
        ),
    ):
        await run_branch_review(tmp_path, branch="feature", description="fix")

    assert captured
    assert "## Builder Implementation Notes" not in captured[0].task


@pytest.mark.parametrize(
    ("stage_read_only", "expected_read_only"),
    [(None, True), (True, True), (False, False)],
)
async def test_run_branch_review_respects_stage_read_only_config(
    tmp_path: Path,
    stage_read_only: bool | None,
    expected_read_only: bool,
) -> None:
    """run_branch_review defaults to read_only=True when unset and respects [stages.review].read_only."""
    from acp_factory.config import StageConfig

    captured: list[FactoryConfig] = []

    async def fake_run_factory(cfg: FactoryConfig, *_args, **_kwargs):
        captured.append(cfg)
        return FactoryRunOutcome(
            succeeded=True,
            exit_code=0,
            attempts_used=1,
            total_duration_seconds=0.1,
        )

    review_stage = StageConfig(
        agent="copilot",
        read_only=stage_read_only,
        prompt="Review the diff.",
    )
    discovered = FactoryConfig(
        task="base",
        stages={"review": review_stage},
    )

    with (
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=discovered,
        ),
        patch("acp_factory.runner.loop.run_factory", new=fake_run_factory),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="abc1234"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "subject", "")),
        ),
    ):
        await run_branch_review(tmp_path, branch="feature", description="fix")

    assert captured
    assert captured[0].agent.read_only is expected_read_only


def test_agent_turn_status_quiet_mode_only() -> None:
    """agent_turn_status uses Status only when display.quiet is True and enabled."""
    from contextlib import nullcontext

    from rich.status import Status

    buffer = StringIO()
    normal_display = FactoryDisplay(Console(file=buffer, width=120, highlight=False))
    assert isinstance(normal_display.agent_turn_status(enabled=True), nullcontext)

    quiet_display = FactoryDisplay(
        Console(file=buffer, width=120, highlight=False), quiet=True
    )
    assert isinstance(quiet_display.agent_turn_status(enabled=False), nullcontext)

    enabled_cm = quiet_display.agent_turn_status(enabled=True, message="Working...")
    assert isinstance(enabled_cm, Status)
    with enabled_cm:
        pass


def test_show_response_preview_truncates() -> None:
    """show_response_preview renders a compact truncated panel."""
    buffer = StringIO()
    display = FactoryDisplay(
        Console(file=buffer, width=120, highlight=False), quiet=True
    )

    long_response = "\n".join(f"line {i}" for i in range(1, 25))
    display.show_response_preview(long_response, max_lines=5, max_chars=200)

    output = buffer.getvalue()
    assert "Agent Response (truncated)" in output
    assert "line 1" in output
    assert "line 5" in output
    assert "line 6" not in output
    assert "... (truncated)" in output


def test_cli_quiet_flag_passes_quiet_display(tmp_path: Path) -> None:
    """Passing -q/--quiet passes a quiet FactoryDisplay to run_issue_stage."""
    from typer.testing import CliRunner

    from acp_factory.cli import app
    from acp_factory.runner.orchestrator import FactoryRunOutcome

    captured_kwargs: list[dict[str, object]] = []

    async def fake_run_issue_stage(*args, **kwargs):
        captured_kwargs.append(kwargs)
        return FactoryRunOutcome(
            succeeded=True,
            exit_code=0,
            attempts_used=1,
            total_duration_seconds=0.1,
        )

    runner = CliRunner()
    with patch("acp_factory.cli.run_issue_stage", new=fake_run_issue_stage):
        res = runner.invoke(app, ["-q", "issue", "19", "--workspace", str(tmp_path)])

    assert res.exit_code == 0
    assert len(captured_kwargs) == 1
    disp = captured_kwargs[0].get("display")
    assert isinstance(disp, FactoryDisplay)
    assert disp.quiet is True


async def test_branch_run_persists_ordered_transcripts_and_usage(
    tmp_path: Path,
) -> None:
    """AC-8: branched runs persist the prime session ID, ordered transcripts, and summed usage."""

    config = FactoryConfig(
        task="Inspect current HEAD.\n\n## Task Context\nIssue #113 review context.",
        active_stage="review",
        branches=[
            StageBranchConfig(
                name="code-reviewer",
                prompt="Review code quality.",
                checks=["true"],
            ),
            StageBranchConfig(
                name="security-auditor",
                prompt="Audit security boundaries.",
                checks=["true"],
            ),
        ],
    )
    spawner = FakeACPSpawner(
        lambda _prompt: ("done", {"total_tokens": 10, "cost": {"amount": 0.01}})
    )

    outcome = await run_factory(config, tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert outcome.run_dir is not None
    data = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["session_id"] == "prime-session"
    assert data["attempts_used"] == 1
    assert data["usage"]["total_tokens"] == 30
    assert data["usage"]["total_turns"] == 3
    assert outcome.run_usage.tokens == 30
    assert outcome.usage.tokens == 30

    summaries = [
        json.loads(
            (outcome.run_dir / slug / "attempt-1" / "transcript.json").read_text(
                encoding="utf-8"
            )
        )
        for slug in ("prime", "code-reviewer", "security-auditor")
    ]
    assert "Inspect current HEAD." in summaries[0]["prompt"]
    assert "Review code quality." in summaries[1]["prompt"]
    assert "Audit security boundaries." in summaries[2]["prompt"]


def _skill_file(workspace: Path, name: str) -> Path:
    path = workspace / ".agents" / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {name}\n", encoding="utf-8")
    return path


def test_detect_used_skills_matches_offered_paths_only(tmp_path: Path) -> None:
    """AC-2: detect used skills from SKILL.md tool-call inputs without false positives."""
    workspace = tmp_path
    html2md = _skill_file(workspace, "html2md")
    spec_writer = _skill_file(workspace, "spec-writer")
    tdd_builder = _skill_file(workspace, "tdd-builder")
    summaries = [
        {
            "tool_calls": [
                {
                    "title": f"Read {html2md}",
                    "raw_input": {
                        "path": ".agents/skills/html2md/scripts/html2md.py",
                        "nested": [
                            "./.agents/skills/spec-writer/templates/notes.md",
                            "./.agents/skills/tdd-builder/SKILL.md",
                            {"unrelated": "src/html2md.py"},
                        ],
                    },
                    "content": str(spec_writer),
                    "raw_output": str(spec_writer),
                },
                {
                    "title": "Search unrelated paths",
                    "raw_input": {
                        "command": "rg html2md",
                        "path": ".agents/skills/html2md-v2/SKILL.md",
                    },
                    "content": str(spec_writer),
                    "raw_output": str(spec_writer),
                },
            ]
        }
    ]

    assert detect_used_skills(
        [html2md, spec_writer, tdd_builder], summaries, workspace=workspace
    ) == ["html2md", "tdd-builder"]

    # Content/raw_output are outputs, never evidence the agent used a skill.
    output_only = [
        {
            "tool_calls": [
                {
                    "title": "Read another file",
                    "raw_input": {"path": "README.md"},
                    "content": str(html2md),
                    "raw_output": str(html2md),
                }
            ]
        }
    ]
    assert detect_used_skills([html2md], output_only, workspace=workspace) == []


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        ({"path": "{abs}/SKILL.md"}, ["html2md"]),
        ({"path": "{abs}/SKILL.md:1-80"}, ["html2md"]),
        ({"path": "{rel}/SKILL.md"}, ["html2md"]),
        ({"path": "./{rel}/SKILL.md"}, ["html2md"]),
        ({"path": "{abs}/scripts/html2md.py"}, []),
        ({"path": "{rel}/templates/notes.md"}, []),
        ({"path": "./{rel}"}, []),
        ({"path": "{rel}/SKILL.md.bak"}, []),
        ({"path": "{rel}-v2/SKILL.md"}, []),
        ({"path": "src/html2md.py"}, []),
        ({"path": "my{rel}/SKILL.md"}, []),
    ],
)
def test_detect_used_skills_boundaries(
    tmp_path: Path, raw_input: dict[str, Any], expected: list[str]
) -> None:
    """AC-2: only concrete SKILL.md paths match; templates, scripts, and bare dirs do not."""
    workspace = tmp_path
    skill = _skill_file(workspace, "html2md")
    rendered = {
        key: value.format(
            abs=skill.parent.as_posix(),
            rel=skill.parent.relative_to(workspace).as_posix(),
        )
        for key, value in raw_input.items()
    }
    summaries = [{"tool_calls": [{"title": "", "raw_input": rendered}]}]

    assert detect_used_skills([skill], summaries, workspace=workspace) == expected


def test_persist_records_discovered_and_used_skills(tmp_path: Path) -> None:
    """AC-1: run.json persists sorted, deduplicated skill lists and keeps `skills`."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = FactoryConfig(task="Build", runs_dir=str(tmp_path / "runs"))

    run_dir = RunArtifactStore(workspace, config).persist(
        "run-skills",
        succeeded=True,
        attempts_used=1,
        total_duration=0.5,
        setup_logs=[],
        turn_transcripts=["# Attempt 1"],
        check_history=[],
        failure_reason=None,
        metadata=RunMetadata(
            discovered_skills=("zeta", "alpha", "alpha"),
            used_skills=("alpha", "alpha"),
        ),
    )

    data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["skills"] == config.agent.skills
    assert data["discovered_skills"] == ["alpha", "zeta"]
    assert data["used_skills"] == ["alpha"]


def test_persist_early_exit_records_empty_skill_lists(tmp_path: Path) -> None:
    """AC-1: runs that fail before an ACP session still expose empty skill lists."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = FactoryConfig(task="Build", runs_dir=str(tmp_path / "runs"))

    run_dir = RunArtifactStore(workspace, config).persist(
        "run-early-exit",
        succeeded=False,
        attempts_used=0,
        total_duration=0.1,
        setup_logs=["$ false (exit 1)"],
        turn_transcripts=[],
        check_history=[],
        failure_reason="Setup command failed",
    )

    data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["discovered_skills"] == []
    assert data["used_skills"] == []


def _lifecycle_summary(
    *,
    source: Literal["history", "meta"] = "history",
    used_skills: tuple[str, ...] = (),
    telemetry_available: bool = True,
) -> IssueLifecycleSummary:
    stages = (
        StageLifecycleStats(
            stage="build",
            runs=2,
            attempts=3,
            duration_seconds=6.5,
            turns=4,
            tokens=1234,
            cost_usd=0.0123,
            telemetry_available=telemetry_available,
            used_skills=("tdd-builder", "reviewer") if used_skills else (),
        ),
    )
    return IssueLifecycleSummary(
        issue_number=42,
        source=source,
        stages=stages if source == "history" else (),
        total_runs=2,
        total_attempts=3,
        total_duration_seconds=6.5,
        total_turns=4,
        total_tokens=1234,
        total_cost_usd=0.0123,
        telemetry_available=telemetry_available,
        used_skills=used_skills,
    )


def test_show_issue_lifecycle_summary_history_with_skills_and_telemetry() -> None:
    """AC-6: history summaries render stage rows, totals, and recorded skills."""
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    display.show_issue_lifecycle_summary(
        _lifecycle_summary(used_skills=("tdd-builder", "reviewer"))
    )

    output = buffer.getvalue()
    assert "Issue #42 Lifecycle Summary" in output
    assert "build" in output
    assert "Total" in output
    assert "6.5s" in output
    assert "1,234" in output
    assert "$0.0123" in output
    assert "tdd-builder, reviewer" in output
    assert "Skills" in output


def test_show_issue_lifecycle_summary_history_without_skills_or_telemetry() -> None:
    """AC-6: history summaries omit the skills column and mask missing telemetry."""
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    display.show_issue_lifecycle_summary(_lifecycle_summary(telemetry_available=False))

    output = buffer.getvalue()
    assert "Issue #42 Lifecycle Summary" in output
    assert "Skills" not in output
    assert "1,234" not in output
    assert "$0.0123" not in output
    assert "6.5s" in output


def test_show_issue_lifecycle_summary_meta_fallback() -> None:
    """AC-6: meta-only summaries render a compact panel with a fallback note."""
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    display.show_issue_lifecycle_summary(_lifecycle_summary(source="meta"))

    output = buffer.getvalue()
    assert "Issue #42 Lifecycle Summary (from issue metadata)" in output
    assert "Turns" in output
    assert "1,234" in output
    assert "$0.0123" in output
    assert "Local run history was unavailable" in output

"""Architecture tests for the extracted factory-run orchestrator seam."""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from typing import Any

import pytest

from acp_factory.acp.events import UsageTotals
from acp_factory.config import FactoryConfig, StageBranchConfig
from acp_factory.runner import FactoryRunOutcome, loop, orchestrator, run_factory
from acp_factory.runner.artifacts import BranchRunOutcome
from acp_factory.runner.checks import CheckResult
from acp_factory.runner.orchestrator import (
    _assemble_branch_results,
    _BranchExecutionResult,
    _execute_branch,
    _SessionLoopOutcome,
)
from acp_factory.ui.display import FactoryDisplay


def test_package_reexports_orchestrator_symbols() -> None:
    assert run_factory is orchestrator.run_factory
    assert FactoryRunOutcome is orchestrator.FactoryRunOutcome


def test_loop_reexports_orchestrator_symbols() -> None:
    """`loop` keeps re-exporting the run seam for existing callers."""
    assert loop.run_factory is orchestrator.run_factory
    assert loop.FactoryRunOutcome is orchestrator.FactoryRunOutcome


def test_orchestrator_does_not_import_loop() -> None:
    source = Path(orchestrator.__file__).read_text(encoding="utf-8")
    imported_modules = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert not any(name.endswith("runner.loop") for name in imported_modules)


def _check_result(name: str) -> CheckResult:
    return CheckResult(
        name=name,
        check_type="cmd",
        command_or_prompt="true",
        passed=True,
        exit_code=0,
        raw_output="",
        truncated_output="",
        duration_seconds=0.0,
    )


def _branch_outcome(name: str, checks: list[str]) -> BranchRunOutcome:
    return BranchRunOutcome(
        name=name,
        agent="opencode",
        succeeded=True,
        attempts_used=1,
        check_history=[[_check_result(check)] for check in checks],
    )


def test_assemble_branch_results_uses_declared_index_order() -> None:
    """Slots filled out of order still assemble in declared branch order."""
    slots: list[BranchRunOutcome | None] = [None, None, None]
    slots[2] = _branch_outcome("third", ["c2"])
    slots[0] = _branch_outcome("first", ["c0a", "c0b"])
    slots[1] = _branch_outcome("second", [])

    branch_outcomes, check_history = _assemble_branch_results(slots)

    assert [outcome.name for outcome in branch_outcomes] == [
        "first",
        "second",
        "third",
    ]
    assert [result.name for results in check_history for result in results] == [
        "c0a",
        "c0b",
        "c2",
    ]


def test_assemble_branch_results_omits_unexecuted_slots() -> None:
    """Trailing `None` slots from a budget-breach break are omitted cleanly."""
    slots: list[BranchRunOutcome | None] = [
        _branch_outcome("first", ["c0"]),
        None,
        None,
    ]

    branch_outcomes, check_history = _assemble_branch_results(slots)

    assert [outcome.name for outcome in branch_outcomes] == ["first"]
    assert [result.name for results in check_history for result in results] == ["c0"]
    assert _assemble_branch_results([None, None]) == ([], [])


def _branch_config(*branches: StageBranchConfig) -> FactoryConfig:
    return FactoryConfig(
        task="Review the change.\n\n## Task Context\nIssue #167 review context.",
        active_stage="review",
        branches=list(branches),
    )


async def _execute(
    config: FactoryConfig,
    branch: StageBranchConfig,
    workspace: Path,
    *,
    base_session_id: str | None,
) -> _BranchExecutionResult:
    return await _execute_branch(
        config=config,
        branch=branch,
        active_cwd=workspace,
        ui=FactoryDisplay(quiet=True),
        run_id="run-167",
        run_usage=UsageTotals(),
        cumulative_usage=UsageTotals(),
        turns_used=3,
        context_tag="#167 · review",
        base_session_id=base_session_id,
        verbose=False,
        spill_dir=None,
        spawner=None,
        require_clean_worktree_after=False,
    )


async def test_execute_branch_forks_from_base_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A non-overridden branch forks the prime session and maps its fields."""
    captured: dict[str, Any] = {}

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        captured.update(kwargs)
        return _SessionLoopOutcome(
            succeeded=True,
            attempts_used=2,
            last_response_text="branch done",
            turns_used=6,
            session_id="branch-session",
            forked=True,
        )

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)
    branch = StageBranchConfig(
        name="code-reviewer", title="Code Review", prompt="Review code quality."
    )

    result = await _execute(
        _branch_config(branch), branch, tmp_path, base_session_id="prime-session"
    )

    assert captured["fork_from"] == "prime-session"
    assert captured["turns_used"] == 3
    assert captured["context_tag"] == "#167 · review · code-reviewer"
    assert captured["check_env_extra"] == {"FACTORY_BRANCH": "code-reviewer"}
    assert result.turns_used == 6
    assert result.budget_breached is False
    assert result.outcome.name == "code-reviewer"
    assert result.outcome.title == "Code Review"
    assert result.outcome.attempts_used == 2
    assert result.outcome.session_id == "branch-session"
    assert result.outcome.parent_session_id == "prime-session"
    assert result.outcome.forked is True


async def test_execute_branch_agent_override_starts_fresh_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An agent override suppresses the fork and propagates budget state."""
    captured: dict[str, Any] = {}

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        captured.update(kwargs)
        return _SessionLoopOutcome(
            succeeded=False,
            attempts_used=1,
            failure_reason="budget exhausted",
            budget_breached=True,
            turns_used=9,
            forked=False,
        )

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)
    config = _branch_config(StageBranchConfig(name="auditor", agent="kiro"))
    branch = config.branches[0]

    with caplog.at_level(logging.WARNING, logger="acp_factory.runner.orchestrator"):
        result = await _execute(
            config, branch, tmp_path, base_session_id="prime-session"
        )

    assert captured["fork_from"] is None
    assert captured["agent_config"].name == "kiro"
    assert "starting a fresh session" in caplog.text
    assert result.turns_used == 9
    assert result.budget_breached is True
    assert result.outcome.agent == "kiro"
    assert result.outcome.forked is False
    assert result.outcome.parent_session_id is None
    assert result.outcome.failure_reason == "budget exhausted"

"""Architecture tests for the extracted factory-run orchestrator seam."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
from collections.abc import Sequence
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from typing import Any, cast

import pytest
from rich.console import Console

from acp_factory.acp.client import TurnResult
from acp_factory.acp.events import TurnSummary, UsageTotals
from acp_factory.config import (
    AgentConfig,
    BudgetConfig,
    CheckConfig,
    FactoryConfig,
    StageBranchConfig,
)
from acp_factory.runner import FactoryRunOutcome, loop, orchestrator, run_factory
from acp_factory.runner.artifacts import BranchRunOutcome
from acp_factory.runner.checks import CheckResult
from acp_factory.runner.orchestrator import (
    _assemble_branch_results,
    _BranchExecutionResult,
    _execute_branch,
    _extract_denied_permissions,
    _format_denial_abort_failure_reason,
    _is_denial_aborted_turn,
    _run_session_loop,
    _RunBudgetCoordinator,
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


def _concurrent_branch_config(
    *branches: StageBranchConfig, concurrency: int
) -> FactoryConfig:
    return FactoryConfig(
        task="Review the change.\n\n## Task Context\nIssue #168 review context.",
        active_stage="review",
        agent=AgentConfig(read_only=True),
        branch_concurrency=concurrency,
        branches=list(branches),
    )


def _install_branch_session_loop(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """Fake branch sessions while keeping the prime turn a simple success."""

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        context_tag = kwargs["context_tag"]
        if " · " not in context_tag:
            return _SessionLoopOutcome(
                succeeded=True,
                attempts_used=1,
                last_response_text="prime context",
                turns_used=1,
            )
        return await handler(context_tag.split(" · ", 1)[1], kwargs)

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)


def _branch_session_outcome(
    name: str,
    *,
    succeeded: bool = True,
    budget_breached: bool = False,
    failure_reason: str | None = None,
    check_names: tuple[str, ...] = (),
) -> _SessionLoopOutcome:
    return _SessionLoopOutcome(
        succeeded=succeeded,
        attempts_used=1,
        last_response_text=f"{name} report\nSTATUS: PASS",
        failure_reason=failure_reason,
        budget_breached=budget_breached,
        turns_used=1,
        check_history=[[_check_result(name) for name in check_names]]
        if check_names
        else [],
    )


async def test_branch_concurrency_bounds_parallel_branches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-1: three read-only branches with concurrency 2 never exceed 2 active."""
    branches = [
        StageBranchConfig(name=f"branch-{index}", prompt=f"Review {index}.")
        for index in range(1, 4)
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    active = 0
    max_active = 0
    overlap = asyncio.Event()

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            if active >= 2:
                overlap.set()
            await asyncio.wait_for(overlap.wait(), timeout=2)
            return _branch_session_outcome(name)
        finally:
            active -= 1

    _install_branch_session_loop(monkeypatch, handler)

    outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert [branch.name for branch in outcome.branch_outcomes] == [
        "branch-1",
        "branch-2",
        "branch-3",
    ]
    assert max_active == 2


async def test_branch_concurrency_one_stays_sequential(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-1: concurrency 1 keeps branch execution serialized."""
    branches = [
        StageBranchConfig(name=f"branch-{index}", prompt=f"Review {index}.")
        for index in range(1, 4)
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=1)
    active = 0
    max_active = 0

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            # Yielding twice would expose overlap if branches ran concurrently.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return _branch_session_outcome(name)
        finally:
            active -= 1

    _install_branch_session_loop(monkeypatch, handler)

    outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert max_active == 1


async def test_branch_concurrency_preserves_declared_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-2: branch 2 finishing first still yields declared-order outputs."""
    branches = [
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    branch_two_done = asyncio.Event()
    completion_order: list[str] = []

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        if name == "branch-1":
            await asyncio.wait_for(branch_two_done.wait(), timeout=2)
        else:
            branch_two_done.set()
        completion_order.append(name)
        return _branch_session_outcome(name, check_names=(f"check-{name}",))

    _install_branch_session_loop(monkeypatch, handler)

    outcome = await run_factory(cfg, tmp_path)

    assert completion_order == ["branch-2", "branch-1"]
    assert [branch.name for branch in outcome.branch_outcomes] == [
        "branch-1",
        "branch-2",
    ]
    assert [result.name for results in outcome.check_history for result in results] == [
        "check-branch-1",
        "check-branch-2",
    ]
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert [branch["name"] for branch in run_meta["branches"]] == [
        "branch-1",
        "branch-2",
    ]
    report = (outcome.run_dir / "report.md").read_text(encoding="utf-8")
    assert report.index("branch-1 report") < report.index("branch-2 report")


async def test_branch_concurrency_read_only_guard_falls_back_to_sequential(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """AC-3: a writable branch bypassing validation forces sequential fallback."""
    branches = [
        StageBranchConfig(name=f"branch-{index}", prompt=f"Review {index}.")
        for index in range(1, 4)
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    # Simulate a validation bypass (mutation/model_construct) on a writable stage
    # without clean-worktree enforcement.
    cfg.active_stage = "build"
    cfg.agent = cfg.agent.model_copy(update={"read_only": False})
    active = 0
    max_active = 0

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return _branch_session_outcome(name)
        finally:
            active -= 1

    _install_branch_session_loop(monkeypatch, handler)

    with caplog.at_level(logging.WARNING, logger="acp_factory.runner.orchestrator"):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert max_active == 1
    assert "falling back to sequential execution" in caplog.text


async def test_branch_concurrency_allows_clean_worktree_stage_with_read_only_false(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Clean-worktree stages (e.g. review) run branches concurrently even with read_only=False."""
    branches = [
        StageBranchConfig(name=f"branch-{index}", prompt=f"Review {index}.")
        for index in range(1, 3)
    ]
    cfg = FactoryConfig(
        agent=AgentConfig(read_only=False),
        active_stage="review",
        branch_concurrency=2,
        branches=branches,
        task="Prime.",
    )
    active = 0
    max_active = 0
    gate = asyncio.Event()

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active == 2:
            gate.set()
        try:
            await asyncio.wait_for(gate.wait(), timeout=2.0)
            return _branch_session_outcome(name)
        finally:
            active -= 1

    _install_branch_session_loop(monkeypatch, handler)

    outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert max_active == 2


async def test_prime_turn_honors_configured_read_only_false(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Prime turn inherits config.agent.read_only instead of forcing read_only=True."""
    cfg = FactoryConfig(
        agent=AgentConfig(read_only=False),
        active_stage="review",
        branch_concurrency=2,
        branches=[StageBranchConfig(name="code-reviewer", prompt="Review code.")],
        task="Prime.",
    )
    seen_prime_read_only: list[bool | None] = []

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        if " · " not in kwargs["context_tag"]:
            seen_prime_read_only.append(kwargs["read_only"])
            assert kwargs["agent_config"].read_only is False
            return _SessionLoopOutcome(
                succeeded=True,
                attempts_used=1,
                last_response_text="prime context",
                turns_used=1,
            )
        return _branch_session_outcome("code-reviewer")

    monkeypatch.setattr(
        "acp_factory.runner.orchestrator._run_session_loop",
        fake_session_loop,
    )

    outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert seen_prime_read_only == [False]


def _fake_loop_client(
    *,
    usage: dict[str, Any],
    barrier: asyncio.Event | None = None,
    counter: list[int] | None = None,
    captured: list[dict[str, Any]] | None = None,
) -> type:
    class FakeLoopClient:
        def __init__(self, **kwargs: Any) -> None:
            if captured is not None:
                captured.append(kwargs)
            self.kwargs = kwargs
            self.session_id = "fake-session"
            self.forked = False
            self.agent_config = kwargs.get("agent_config") or AgentConfig(
                name="opencode"
            )
            self.silent = bool(kwargs.get("silent", False))
            self.runs_dir = kwargs.get("runs_dir")
            self.tracker = type("Tracker", (), {"history": []})()

        async def __aenter__(self) -> FakeLoopClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def send_prompt(
            self,
            prompt: str,
            *,
            timeout: float | None = None,
            budget_check: Any = None,
        ) -> TurnResult:
            breach = budget_check and budget_check(
                *(
                    (
                        usage.get("total_tokens", 0),
                        0.0,
                    )
                    if "total_tokens" in usage
                    else (0, usage.get("cost", {}).get("amount", 0.0))
                )
            )
            if counter is not None:
                counter[0] += 1
                if barrier is not None and counter[0] >= 2:
                    barrier.set()
            if barrier is not None:
                await barrier.wait()
            effective_usage = {} if breach else usage
            summary = TurnSummary(
                prompt=prompt,
                response_text="done",
                thought_text="",
                stop_reason="cancelled" if breach else "end_turn",
                duration_seconds=0.01,
                tool_call_count=0,
                usage=effective_usage,
            )
            return TurnResult(
                stop_reason=summary.stop_reason,
                summary=summary,
                budget_breach=breach,
            )

    return FakeLoopClient


async def test_concurrent_display_isolates_branch_streams(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-1: each branch gets a quiet, isolated display and a null status spinner."""
    branches = [
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    branch_uis: dict[str, FactoryDisplay] = {}

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        branch_ui = kwargs["ui"]
        branch_uis[name] = branch_ui
        status = branch_ui.agent_turn_status(enabled=True)
        assert isinstance(status, nullcontext)
        with status:
            await asyncio.sleep(0)
        branch_ui.show_attempt_banner(1, 1)
        branch_ui.show_check_result(_check_result(f"check-{name}"))
        return _branch_session_outcome(name)

    _install_branch_session_loop(monkeypatch, handler)

    buffer = StringIO()
    parent = FactoryDisplay(Console(file=buffer, width=200), quiet=True)
    outcome = await run_factory(cfg, tmp_path, display=parent)

    assert outcome.succeeded is True
    assert set(branch_uis) == {"branch-1", "branch-2"}
    assert all(ui is not parent for ui in branch_uis.values())
    assert all(ui.quiet is True for ui in branch_uis.values())
    assert branch_uis["branch-1"] is not branch_uis["branch-2"]
    assert isinstance(
        branch_uis["branch-1"].agent_turn_status(enabled=True), nullcontext
    )

    output = buffer.getvalue()
    assert "[branch-1] attempt 1/1 started" in output
    assert "[branch-2] attempt 1/1 started" in output


async def test_concurrent_display_branch_clients_are_silent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-1: concurrent branch ACP clients inherit silent=True from quiet displays."""
    branches = [
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    captured: list[dict[str, Any]] = []
    fake_client = _fake_loop_client(
        usage={"total_tokens": 5},
        captured=captured,
    )
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)

    parent = FactoryDisplay(Console(file=StringIO(), width=200), quiet=False)
    outcome = await run_factory(cfg, tmp_path, display=parent)

    assert outcome.succeeded is True
    assert len(captured) == 3
    assert captured[0]["silent"] is False
    assert [kwargs["silent"] for kwargs in captured[1:]] == [True, True]


async def test_concurrent_declared_order_summaries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-4: declared-order summaries follow out-of-order branch completion."""
    branches = [
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    branch_two_done = asyncio.Event()

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        if name == "branch-1":
            await asyncio.wait_for(branch_two_done.wait(), timeout=2)
        else:
            branch_two_done.set()
        return _branch_session_outcome(name)

    _install_branch_session_loop(monkeypatch, handler)

    buffer = StringIO()
    parent = FactoryDisplay(Console(file=buffer, width=200), quiet=True)
    outcome = await run_factory(cfg, tmp_path, display=parent)

    assert outcome.succeeded is True
    output = buffer.getvalue()
    assert "[branch-1] ✓ passed (1 attempt)" in output
    assert "[branch-2] ✓ passed (1 attempt)" in output
    assert output.index("branch-1 report") < output.index("branch-2 report")


@pytest.mark.parametrize(
    "mode", ["concurrency-one", "single-branch", "writable-fallback"]
)
async def test_sequential_display_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    """AC-5: sequential/single-branch/fallback runs reuse the original display."""
    names = ["solo"] if mode == "single-branch" else ["branch-1", "branch-2"]
    concurrency = 1 if mode == "concurrency-one" else 2
    cfg = _concurrent_branch_config(
        *(StageBranchConfig(name=name, prompt=f"Review {name}.") for name in names),
        concurrency=concurrency,
    )
    if mode == "writable-fallback":
        cfg.active_stage = "build"
        cfg.agent = cfg.agent.model_copy(update={"read_only": False})

    captured: list[FactoryDisplay] = []

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        captured.append(kwargs["ui"])
        return _branch_session_outcome(name)

    _install_branch_session_loop(monkeypatch, handler)

    class _RecordingDisplay(FactoryDisplay):
        def __init__(self) -> None:
            super().__init__(Console(file=StringIO(), width=200))
            self.summary_calls: list[list[BranchRunOutcome]] = []

        def show_branch_summaries(self, outcomes: Sequence[BranchRunOutcome]) -> None:
            self.summary_calls.append(list(outcomes))
            super().show_branch_summaries(outcomes)

    parent = _RecordingDisplay()
    outcome = await run_factory(cfg, tmp_path, display=parent)

    assert outcome.succeeded is True
    assert captured
    assert all(ui is parent for ui in captured)
    assert parent.summary_calls == []


async def test_shared_budget_turn_reservation_is_atomic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-4: two concurrent sessions share one max_turns slot."""
    run_usage = UsageTotals()
    cumulative_usage = UsageTotals()
    coordinator = _RunBudgetCoordinator(
        BudgetConfig(max_turns=1), run_usage, cumulative_usage
    )
    fake_client = _fake_loop_client(usage={"total_tokens": 5})
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)
    config = FactoryConfig(task="review")

    async def run_one() -> _SessionLoopOutcome:
        return await _run_session_loop(
            config=config,
            agent_config=config.agent,
            task="review",
            checks=[],
            active_cwd=tmp_path,
            ui=FactoryDisplay(quiet=True),
            run_id="run-168",
            run_usage=run_usage,
            cumulative_usage=cumulative_usage,
            turns_used=coordinator.turns_reserved,
            context_tag="review",
            budget_coordinator=coordinator,
        )

    first, second = await asyncio.gather(run_one(), run_one())

    assert coordinator.turns_reserved == 1
    assert run_usage.turns == 1
    assert cumulative_usage.turns == 1
    assert [first.budget_breached, second.budget_breached] == [False, True]
    assert "max_turns" in (second.failure_reason or "")


@pytest.mark.parametrize(
    ("usage", "budget", "expected_tokens", "expected_cost", "reason_fragment"),
    [
        (
            {"total_tokens": 60},
            BudgetConfig(max_tokens_per_run=100),
            60,
            0.0,
            "max_tokens_per_run",
        ),
        (
            {"cost": {"amount": 0.6}},
            BudgetConfig(max_cost_usd=1.0),
            0,
            0.6,
            "max_cost_usd",
        ),
    ],
    ids=["tokens", "cost"],
)
async def test_shared_budget_combines_in_flight_usage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    usage: dict[str, Any],
    budget: BudgetConfig,
    expected_tokens: int,
    expected_cost: float,
    reason_fragment: str,
) -> None:
    """AC-4: concurrent in-flight turns are summed for a mid-turn usage breach."""
    run_usage = UsageTotals()
    cumulative_usage = UsageTotals()
    coordinator = _RunBudgetCoordinator(budget, run_usage, cumulative_usage)
    barrier = asyncio.Event()
    counter = [0]
    fake_client = _fake_loop_client(usage=usage, barrier=barrier, counter=counter)
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)
    config = FactoryConfig(task="review")

    async def run_one() -> _SessionLoopOutcome:
        return await _run_session_loop(
            config=config,
            agent_config=config.agent,
            task="review",
            checks=[],
            active_cwd=tmp_path,
            ui=FactoryDisplay(quiet=True),
            run_id="run-168",
            run_usage=run_usage,
            cumulative_usage=cumulative_usage,
            turns_used=coordinator.turns_reserved,
            context_tag="review",
            budget_coordinator=coordinator,
        )

    await asyncio.gather(run_one(), run_one())

    assert coordinator.in_flight_usage == {}
    assert coordinator.breach_reason is not None
    assert reason_fragment in coordinator.breach_reason
    # Only the non-breaching turn contributes completed usage; the breach itself
    # came from combining both in-flight turns.
    assert run_usage.tokens == expected_tokens
    assert run_usage.cost_usd == pytest.approx(expected_cost)


async def test_branch_concurrency_cancels_siblings_on_budget_breach(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-5: a budget breach cancels in-flight siblings and never starts queue."""
    branches = [
        StageBranchConfig(name=f"branch-{index}", prompt=f"Review {index}.")
        for index in range(1, 4)
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    started: list[str] = []
    teardown: list[str] = []
    branch_two_started = asyncio.Event()

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        started.append(name)
        if name == "branch-1":
            await asyncio.wait_for(branch_two_started.wait(), timeout=2)
            return _branch_session_outcome(
                name,
                succeeded=False,
                budget_breached=True,
                failure_reason=(
                    "Budget cap breached: run tokens 120 exceeded "
                    "max_tokens_per_run (100)"
                ),
            )
        if name == "branch-2":
            branch_two_started.set()
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=2)
            except asyncio.CancelledError:
                teardown.append(name)
                raise
        return _branch_session_outcome(name)

    _install_branch_session_loop(monkeypatch, handler)

    outcome = await run_factory(cfg, tmp_path)

    assert teardown == ["branch-2"]
    assert "branch-3" not in started
    assert outcome.succeeded is False
    assert outcome.budget_breached is True
    assert "max_tokens_per_run" in (outcome.failure_reason or "")
    assert [branch.name for branch in outcome.branch_outcomes] == ["branch-1"]


async def test_branch_concurrency_non_budget_failure_keeps_siblings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-5: a non-budget branch failure lets sibling branches finish."""
    branches = [
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    branch_two_started = asyncio.Event()
    branch_one_done = asyncio.Event()
    teardown: list[str] = []

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        try:
            if name == "branch-1":
                await asyncio.wait_for(branch_two_started.wait(), timeout=2)
                branch_one_done.set()
                return _branch_session_outcome(
                    name, succeeded=False, failure_reason="review incomplete"
                )
            branch_two_started.set()
            await asyncio.wait_for(branch_one_done.wait(), timeout=2)
            return _branch_session_outcome(name)
        except asyncio.CancelledError:
            teardown.append(name)
            raise

    _install_branch_session_loop(monkeypatch, handler)

    outcome = await run_factory(cfg, tmp_path)

    assert teardown == []
    assert [branch.name for branch in outcome.branch_outcomes] == [
        "branch-1",
        "branch-2",
    ]
    assert outcome.succeeded is False
    assert outcome.budget_breached is False
    assert "Branch 'branch-1' failed: review incomplete" in (
        outcome.failure_reason or ""
    )


async def test_branch_concurrency_external_cancel_tears_down_siblings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-5: cancelling the run tears down every in-flight branch task."""
    branches = [
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
    ]
    cfg = _concurrent_branch_config(*branches, concurrency=2)
    both_started = asyncio.Event()
    active = 0
    teardown: list[str] = []

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        nonlocal active
        active += 1
        if active >= 2:
            both_started.set()
        try:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=2)
        except asyncio.CancelledError:
            teardown.append(name)
            raise
        return _branch_session_outcome(name)

    _install_branch_session_loop(monkeypatch, handler)

    run_task = asyncio.create_task(run_factory(cfg, tmp_path))
    await asyncio.wait_for(both_started.wait(), timeout=2)
    run_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await run_task

    assert sorted(teardown) == ["branch-1", "branch-2"]


async def test_factory_base_branch_exported_to_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-7: `FACTORY_BASE_BRANCH` reaches the check subprocess environment."""
    config = FactoryConfig(task="work")
    fake_client = _fake_loop_client(usage={})
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)
    captured: dict[str, Any] = {}

    async def fake_checks(
        checks: list[CheckConfig], cwd: Path, **kwargs: Any
    ) -> tuple[bool, list[CheckResult]]:
        captured["extra_env"] = kwargs["extra_env"]
        return True, [_check_result("env")]

    monkeypatch.setattr(orchestrator, "run_checks_sequential", fake_checks)

    outcome = await _run_session_loop(
        config=config,
        agent_config=config.agent,
        task="work",
        checks=[CheckConfig(name="env", cmd="true")],
        active_cwd=tmp_path,
        ui=FactoryDisplay(quiet=True),
        run_id="run-178",
        run_usage=UsageTotals(),
        cumulative_usage=UsageTotals(),
        turns_used=0,
        context_tag="work",
        base_branch="develop",
    )

    assert outcome.succeeded is True
    assert captured["extra_env"]["FACTORY_BASE_BRANCH"] == "develop"


async def test_factory_base_ref_exported_to_session_and_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-2: sessions and checks receive the resolved ref without mutating config.env."""
    config = FactoryConfig(task="work", env={"EXISTING": "1"})
    captured_client: list[dict[str, Any]] = []
    monkeypatch.setattr(
        orchestrator,
        "FactoryACPClient",
        _fake_loop_client(usage={}, captured=captured_client),
    )
    captured_checks: dict[str, Any] = {}

    async def fake_checks(
        checks: list[CheckConfig], cwd: Path, **kwargs: Any
    ) -> tuple[bool, list[CheckResult]]:
        captured_checks["extra_env"] = kwargs["extra_env"]
        return True, [_check_result("env")]

    monkeypatch.setattr(orchestrator, "run_checks_sequential", fake_checks)

    outcome = await _run_session_loop(
        config=config,
        agent_config=config.agent,
        task="work",
        checks=[CheckConfig(name="env", cmd="true")],
        active_cwd=tmp_path,
        ui=FactoryDisplay(quiet=True),
        run_id="run-182",
        run_usage=UsageTotals(),
        cumulative_usage=UsageTotals(),
        turns_used=0,
        context_tag="work",
        base_branch="develop",
        base_ref="origin/develop",
    )

    assert outcome.succeeded is True
    assert captured_client[0]["extra_env"] == {
        "EXISTING": "1",
        "FACTORY_BASE_BRANCH": "develop",
        "FACTORY_BASE_REF": "origin/develop",
    }
    assert captured_checks["extra_env"]["FACTORY_BASE_BRANCH"] == "develop"
    assert captured_checks["extra_env"]["FACTORY_BASE_REF"] == "origin/develop"
    assert config.env == {"EXISTING": "1"}


async def test_factory_base_env_omits_blank_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-2: blank base values do not leak empty env entries into sessions or checks."""
    config = FactoryConfig(task="work", env={"EXISTING": "1"})
    captured_client: list[dict[str, Any]] = []
    monkeypatch.setattr(
        orchestrator,
        "FactoryACPClient",
        _fake_loop_client(usage={}, captured=captured_client),
    )
    captured_checks: dict[str, Any] = {}

    async def fake_checks(
        checks: list[CheckConfig], cwd: Path, **kwargs: Any
    ) -> tuple[bool, list[CheckResult]]:
        captured_checks["extra_env"] = kwargs["extra_env"]
        return True, [_check_result("env")]

    monkeypatch.setattr(orchestrator, "run_checks_sequential", fake_checks)

    await _run_session_loop(
        config=config,
        agent_config=config.agent,
        task="work",
        checks=[CheckConfig(name="env", cmd="true")],
        active_cwd=tmp_path,
        ui=FactoryDisplay(quiet=True),
        run_id="run-182",
        run_usage=UsageTotals(),
        cumulative_usage=UsageTotals(),
        turns_used=0,
        context_tag="work",
        base_branch="   ",
        base_ref="",
    )

    assert captured_client[0]["extra_env"] == {"EXISTING": "1"}
    assert "FACTORY_BASE_BRANCH" not in captured_checks["extra_env"]
    assert "FACTORY_BASE_REF" not in captured_checks["extra_env"]


async def test_execute_branch_forwards_base_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-7: branched sessions inherit the resolved base branch from the run."""
    captured: dict[str, Any] = {}

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        captured.update(kwargs)
        return _SessionLoopOutcome(
            succeeded=True,
            attempts_used=1,
            last_response_text="branch done",
            turns_used=1,
        )

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)
    branch = StageBranchConfig(name="code-reviewer", prompt="Review.")

    await _execute_branch(
        config=_branch_config(branch),
        branch=branch,
        active_cwd=tmp_path,
        ui=FactoryDisplay(quiet=True),
        run_id="run-178",
        run_usage=UsageTotals(),
        cumulative_usage=UsageTotals(),
        turns_used=0,
        context_tag="#178 · review",
        base_session_id=None,
        verbose=False,
        spill_dir=None,
        spawner=None,
        require_clean_worktree_after=False,
        base_branch="develop",
        base_ref="origin/develop",
    )

    assert captured["base_branch"] == "develop"
    assert captured["base_ref"] == "origin/develop"


async def test_run_factory_resolves_configured_base_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-7: standalone runs resolve and forward the configured base branch."""
    captured: dict[str, Any] = {}

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        captured.update(kwargs)
        return _SessionLoopOutcome(
            succeeded=True,
            attempts_used=1,
            last_response_text="done",
            turns_used=1,
        )

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)
    outcome = await run_factory(
        FactoryConfig(task="work", base_branch="develop"), tmp_path
    )

    assert outcome.succeeded is True
    assert captured["base_branch"] == "develop"
    assert captured["base_ref"] == "develop"


async def test_run_factory_forwards_base_ref_to_prime_and_branches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-3: prime and branched sessions receive the resolved branch and ref."""
    captured: list[dict[str, Any]] = []

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        captured.append(kwargs)
        return _SessionLoopOutcome(
            succeeded=True,
            attempts_used=1,
            last_response_text="done",
            turns_used=1,
        )

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)
    cfg = _concurrent_branch_config(
        StageBranchConfig(name="branch-1", prompt="Review."), concurrency=1
    ).model_copy(update={"base_branch": "develop"})

    outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert [session["base_branch"] for session in captured] == ["develop", "develop"]
    assert [session["base_ref"] for session in captured] == ["develop", "develop"]


@pytest.mark.parametrize("bad_base", ["--git-dir=/tmp/evil", "main develop"])
async def test_run_factory_rejects_unsafe_base_branch_arg(
    tmp_path: Path, bad_base: str
) -> None:
    """Direct run_factory(base_branch=...) validates refs before exporting FACTORY_BASE_BRANCH."""
    with pytest.raises(ValueError, match="base_branch"):
        await run_factory(FactoryConfig(task="work"), tmp_path, base_branch=bad_base)


async def test_send_prompt_records_cancelled_turn_in_tracker_history(
    tmp_path: Path,
) -> None:
    """Cancelling an in-flight turn finalizes partial events into tracker.history."""
    from acp_factory.acp.client import FactoryACPClient

    client = FactoryACPClient(tmp_path, AgentConfig(name="opencode"), silent=True)
    started = asyncio.Event()

    class _HangingAgent:
        session_id = "sess-cancel"

        async def send_prompt(
            self, prompt: str, *, resources: list[Path] | None = None
        ) -> str:
            _ = prompt, resources
            client.tracker.recorder.add_tool_call(
                "tc-1", "Viewing routes.py", "read", raw_input={"path": "routes.py"}
            )
            client.tracker.recorder.update_tool_call(
                "tc-1", status="completed", content="ok"
            )
            client.tracker.recorder.set_usage({"totalTokens": 1234})
            started.set()
            await asyncio.Event().wait()
            return "end_turn"

    client._agent = cast(Any, _HangingAgent())
    task = asyncio.create_task(client.send_prompt("Inspect routes.py"))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(client.tracker.history) == 1
    turn = client.tracker.history[0]
    assert turn.stop_reason == "cancelled"
    assert turn.tool_call_count == 1
    assert turn.tool_calls[0]["title"] == "Viewing routes.py"
    assert turn.tokens == 1234


@pytest.mark.parametrize(
    ("exc_cls", "expected_reason"),
    [
        (asyncio.CancelledError, "Run interrupted (CancelledError)"),
        (KeyboardInterrupt, "Run interrupted (KeyboardInterrupt)"),
    ],
)
async def test_run_factory_persists_partial_artifacts_on_interruption(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exc_cls: type[BaseException],
    expected_reason: str,
) -> None:
    """Interrupted runs persist run.json, usage, and partial transcripts before re-raising."""
    from acp_factory.acp.events import TurnEventTracker

    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    cfg = FactoryConfig(task="Review code", runs_dir=str(runs_dir))

    class _InterruptingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs
            self.session_id = "sess-int"
            self.forked = False
            self.tracker = TurnEventTracker()
            self.explicit_skill_paths: list[Path] = []
            self.discovered_skill_paths: list[Path] = []

        async def __aenter__(self) -> _InterruptingClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            _ = args

        async def send_prompt(self, prompt: str, **kwargs: Any) -> TurnResult:
            _ = kwargs
            self.tracker.begin_turn(prompt)
            self.tracker.recorder.add_tool_call(
                "tc-1", "git diff main...HEAD", "execute"
            )
            self.tracker.recorder.update_tool_call(
                "tc-1", status="completed", content="diff --git a/x.py b/x.py"
            )
            self.tracker.recorder.set_usage({"totalTokens": 2500})
            self.tracker.end_turn("cancelled")
            raise exc_cls()

    monkeypatch.setattr(orchestrator, "FactoryACPClient", _InterruptingClient)

    with pytest.raises(exc_cls):
        await run_factory(cfg, workspace)

    latest = runs_dir / "latest"
    assert latest.is_dir()
    run_meta = json.loads((latest / "run.json").read_text(encoding="utf-8"))
    assert run_meta["succeeded"] is False
    assert run_meta["attempts_used"] == 1
    assert run_meta["failure_reason"] == expected_reason
    assert run_meta["usage"]["total_tokens"] == 2500
    assert run_meta["usage"]["total_turns"] == 1
    summary = json.loads(
        (latest / "attempt-1" / "transcript.summary.json").read_text(encoding="utf-8")
    )
    assert summary["summary"]["stop_reason"] == "cancelled"
    assert summary["tool_calls"][0]["title"] == "git diff main...HEAD"
    assert (latest / "attempt-1" / "transcript.md").is_file()


async def test_run_factory_branched_persists_partial_artifacts_on_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancelling a branched stage still persists prime and partial branch artifacts."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    cfg = _concurrent_branch_config(
        StageBranchConfig(name="branch-1", prompt="Review one."),
        concurrency=1,
    ).model_copy(update={"runs_dir": str(runs_dir)})
    branch_started = asyncio.Event()

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        outcome: _SessionLoopOutcome = kwargs["outcome"]
        if kwargs.get("prime"):
            outcome.succeeded = True
            outcome.attempts_used = 1
            outcome.turns_used = 1
            outcome.session_id = "prime-sess"
            outcome.last_response_text = "prime summary"
            outcome.turn_transcripts = ["# prime md"]
            outcome.turn_summaries = [{"summary": {"stop_reason": "end_turn"}}]
            outcome.turn_condensed = [{"summary": {"stop_reason": "end_turn"}}]
            return outcome

        outcome.attempts_used = 1
        outcome.session_id = "branch-1-sess"
        outcome.turn_transcripts = ["# partial branch-1 md"]
        outcome.turn_summaries = [{"summary": {"stop_reason": "cancelled"}}]
        outcome.turn_condensed = [{"summary": {"stop_reason": "cancelled"}}]
        branch_started.set()
        await asyncio.Event().wait()
        return outcome

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)

    run_task = asyncio.create_task(run_factory(cfg, workspace))
    await asyncio.wait_for(branch_started.wait(), timeout=2)
    run_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await run_task

    latest = runs_dir / "latest"
    assert latest.is_dir()
    run_meta = json.loads((latest / "run.json").read_text(encoding="utf-8"))
    assert run_meta["succeeded"] is False
    assert run_meta["failure_reason"] == "Run interrupted (CancelledError)"
    assert run_meta["prime"]["succeeded"] is True
    assert len(run_meta["branches"]) == 1
    assert run_meta["branches"][0]["name"] == "branch-1"
    assert run_meta["branches"][0]["succeeded"] is False
    assert (latest / "branch-1" / "attempt-1" / "transcript.md").is_file()


async def test_client_aexit_skips_hanging_close_session_on_cancel(
    tmp_path: Path,
) -> None:
    """Cancellation teardown skips close_session/delete_session and stops the subprocess."""
    from acp_factory.acp.client import FactoryACPClient

    client = FactoryACPClient(tmp_path, AgentConfig(name="copilot"), silent=True)
    events: list[str] = []

    class _HangingCloseAgent:
        async def close_session(self) -> None:
            events.append("close_session")
            await asyncio.Event().wait()

        async def delete_session(self, session_id: str | None = None) -> None:
            _ = session_id
            events.append("delete_session")
            await asyncio.Event().wait()

        async def stop(self) -> None:
            events.append("stop")

    client._agent = cast(Any, _HangingCloseAgent())
    await asyncio.wait_for(
        client.__aexit__(asyncio.CancelledError, asyncio.CancelledError(), None),
        timeout=1.0,
    )
    assert events == ["stop"]
    assert client._agent is None


# --- Provider rate-limit / quota deferral (#235) ---


def test_classify_provider_failure_request_error_nested_429() -> None:
    from acp.exceptions import RequestError

    from acp_factory.runner.orchestrator import (
        FailureKind,
        classify_provider_failure,
    )

    exc = RequestError(-32000, "Internal error", {"status": 429, "retry_after": 2.5})

    result = classify_provider_failure(exc)
    assert result is not None
    kind, detail, retry_after = result

    assert kind is FailureKind.RATE_LIMITED
    assert retry_after == 2.5
    assert "Internal error" in detail
    assert "429" in detail


@pytest.mark.parametrize(
    ("exc_factory", "expected_kind", "expected_retry"),
    [
        (
            lambda: __import__(
                "acp.exceptions", fromlist=["RequestError"]
            ).RequestError(
                -32000,
                "Internal error",
                {"status": 429, "error": {"code": "insufficient_quota"}},
            ),
            "quota_exhausted",
            None,
        ),
        (
            lambda: RuntimeError(
                "Resource exhausted: rate limit exceeded; retry-after: 3"
            ),
            "rate_limited",
            3.0,
        ),
        (
            lambda: RuntimeError("credit balance is too low"),
            "quota_exhausted",
            None,
        ),
        (
            lambda: RuntimeError("HTTP 429 Too Many Requests"),
            "rate_limited",
            None,
        ),
        (
            lambda: RuntimeError("plain unrelated failure"),
            None,
            None,
        ),
    ],
    ids=[
        "quota_wins_over_429",
        "resource_exhausted_text_retry_after",
        "credit_balance",
        "http_429_text",
        "unrelated",
    ],
)
def test_classify_provider_failure_variants(
    exc_factory: Any, expected_kind: str | None, expected_retry: float | None
) -> None:
    from acp_factory.runner.orchestrator import classify_provider_failure

    result = classify_provider_failure(exc_factory())
    if expected_kind is None:
        assert result is None
        return
    assert result is not None
    kind, detail, retry_after = result
    assert kind == expected_kind
    assert retry_after == expected_retry
    assert detail


def test_classify_provider_failure_inspects_causes_and_status_data() -> None:
    from acp.exceptions import RequestError

    from acp_factory.runner.orchestrator import (
        FailureKind,
        classify_provider_failure,
    )

    nested = RequestError(
        -32000, "Internal error", {"status_code": "429", "retryAfter": "1.5"}
    )
    outer = RuntimeError("wrapper")
    outer.__cause__ = nested

    result = classify_provider_failure(outer)

    assert result is not None
    kind, detail, retry_after = result
    assert kind is FailureKind.RATE_LIMITED
    assert retry_after == 1.5
    assert "wrapper" in detail
    assert "Internal error" in detail

    bad_retry = RequestError(
        -32000, "Internal error", {"status": 429, "retry_after": -5}
    )
    bad_result = classify_provider_failure(bad_retry)
    assert bad_result is not None
    assert bad_result[2] is None


@pytest.mark.parametrize(
    ("text", "expected_kind", "expected_retry"),
    [
        ("Error: HTTP 429 Too Many Requests (retry-after: 4)", "rate_limited", 4.0),
        (
            "insufficient_quota: exceeded your current quota",
            "quota_exhausted",
            None,
        ),
        ("throttled: requests per minute limit exceeded", "rate_limited", None),
        ("", None, None),
        ("   \n\t", None, None),
        (
            "## Review\nHTTP 429 and quota exceeded handling look correct.",
            None,
            None,
        ),
        ("Handle HTTP 429 carefully.\nSTATUS: PASS", None, None),
        (
            "HTTP 429 quota exceeded details " + ("x" * 650),
            None,
            None,
        ),
    ],
    ids=[
        "rate_429_retry_after",
        "quota",
        "rpm_throttle",
        "empty",
        "whitespace",
        "markdown_heading_report",
        "status_marker",
        "too_long",
    ],
)
def test_classify_provider_failure_text(
    text: str, expected_kind: str | None, expected_retry: float | None
) -> None:
    from acp_factory.runner.orchestrator import classify_provider_failure_text

    result = classify_provider_failure_text(text)
    if expected_kind is None:
        assert result is None
        return
    assert result is not None
    kind, detail, retry_after = result
    assert kind == expected_kind
    assert retry_after == expected_retry
    assert detail


def _provider_client(
    *,
    error_factory: Any | None = None,
    responses: Sequence[str] | None = None,
) -> tuple[type, dict[str, Any]]:
    recorded: dict[str, Any] = {"prompts": [], "calls": 0}
    response_queue = list(responses or [])

    class _FakeProviderClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.session_id = "fake-session"
            self.forked = False
            self.tracker = type("Tracker", (), {"history": []})()

        async def __aenter__(self) -> _FakeProviderClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def send_prompt(
            self,
            prompt: str,
            *,
            timeout: float | None = None,
            budget_check: Any = None,
        ) -> TurnResult:
            recorded["prompts"].append(prompt)
            recorded["calls"] += 1
            if error_factory is not None:
                raise error_factory()
            text = response_queue.pop(0) if response_queue else "done"
            summary = TurnSummary(
                prompt=prompt,
                response_text=text,
                thought_text="",
                stop_reason="end_turn",
                duration_seconds=0.01,
                tool_call_count=0,
                usage={},
            )
            return TurnResult(stop_reason="end_turn", summary=summary)

    return _FakeProviderClient, recorded


@pytest.mark.parametrize("mode", ["exception", "text"])
async def test_run_factory_quota_exhausted_aborts_without_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    from acp.exceptions import RequestError

    from acp_factory.runner.orchestrator import FailureKind

    if mode == "exception":
        fake_client, recorded = _provider_client(
            error_factory=lambda: RequestError(
                -32000,
                "Internal error",
                {"status": 429, "error": {"code": "insufficient_quota"}},
            )
        )
    else:
        fake_client, recorded = _provider_client(
            responses=["insufficient_quota: exceeded your current quota"]
        )
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)

    cfg = FactoryConfig.model_validate(
        {"task": "do work", "retry": {"max_attempts": 3}}
    )
    outcome = await run_factory(cfg, tmp_path, display=FactoryDisplay(quiet=True))

    assert recorded["calls"] == 1
    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.attempts_used == 1
    assert outcome.failure_kind is FailureKind.QUOTA_EXHAUSTED
    assert outcome.is_provider_deferred is True
    assert outcome.failure_reason
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["failure_kind"] == "quota_exhausted"
    assert run_meta["failure_reason"]


async def test_run_factory_rate_limited_retries_with_backoff_and_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from acp.exceptions import RequestError

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(orchestrator.asyncio, "sleep", fake_sleep)
    calls = [0]
    prompts: list[str] = []

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            self.session_id = "s"
            self.forked = False
            self.tracker = type("Tracker", (), {"history": []})()

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def send_prompt(
            self,
            prompt: str,
            *,
            timeout: float | None = None,
            budget_check: Any = None,
        ) -> TurnResult:
            calls[0] += 1
            prompts.append(prompt)
            if calls[0] == 1:
                raise RequestError(
                    -32000,
                    "Internal error",
                    {"status": 429, "retry_after": 2.5},
                )
            summary = TurnSummary(
                prompt=prompt,
                response_text="done",
                thought_text="",
                stop_reason="end_turn",
                duration_seconds=0.01,
                tool_call_count=0,
                usage={},
            )
            return TurnResult(stop_reason="end_turn", summary=summary)

    monkeypatch.setattr(orchestrator, "FactoryACPClient", _Client)
    checks_calls: list[int] = []

    async def record_checks(
        *args: Any, **kwargs: Any
    ) -> tuple[bool, list[CheckResult]]:
        checks_calls.append(1)
        return True, [_check_result("unused")]

    monkeypatch.setattr(orchestrator, "run_checks_sequential", record_checks)
    cfg = FactoryConfig.model_validate(
        {
            "task": "do work",
            "checks": [{"name": "unused", "cmd": "true"}],
            "retry": {"max_attempts": 3, "rate_limit_max_retries": 1},
        }
    )
    outcome = await run_factory(cfg, tmp_path, display=FactoryDisplay(quiet=True))

    assert calls[0] == 2
    assert delays == [2.5]
    assert prompts[0] == prompts[1]
    assert checks_calls == [1]
    assert outcome.succeeded is True
    assert outcome.failure_kind is None
    assert outcome.attempts_used == 2
    assert outcome.is_provider_deferred is False
    assert outcome.exit_code == 0


async def test_run_factory_rate_limited_defers_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from acp_factory.runner.orchestrator import FailureKind

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(orchestrator.asyncio, "sleep", fake_sleep)
    fake_client, recorded = _provider_client(
        responses=[
            "Error: rate limit exceeded (retry-after: 999)",
            "Error: rate limit exceeded",
            "Error: rate limit exceeded",
        ]
    )
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)
    cfg = FactoryConfig.model_validate(
        {
            "task": "do work",
            "retry": {
                "max_attempts": 4,
                "rate_limit_max_retries": 2,
                "rate_limit_backoff_seconds": 5.0,
            },
        }
    )
    outcome = await run_factory(cfg, tmp_path, display=FactoryDisplay(quiet=True))

    assert recorded["calls"] == 3
    assert delays == [60.0, 10.0]
    assert outcome.succeeded is False
    assert outcome.attempts_used == 3
    assert outcome.failure_kind is FailureKind.RATE_LIMITED
    assert outcome.is_provider_deferred is True
    assert recorded["prompts"][0] == recorded["prompts"][1] == recorded["prompts"][2]
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["failure_kind"] == "rate_limited"
    assert run_meta["failure_reason"]


@pytest.mark.parametrize("kind", ["rate_limited", "quota_exhausted"])
async def test_branched_provider_deferral_in_prime_skips_branches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    from acp_factory.runner.orchestrator import FailureKind

    chosen = FailureKind(kind)
    calls: list[str] = []

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        calls.append(kwargs["context_tag"])
        return _SessionLoopOutcome(
            succeeded=False,
            attempts_used=1,
            failure_reason=f"Provider failure: {kind}",
            failure_kind=chosen,
            turns_used=1,
        )

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)
    cfg = _concurrent_branch_config(
        StageBranchConfig(name="branch-1", prompt="Review one."), concurrency=1
    )
    outcome = await run_factory(cfg, tmp_path, display=FactoryDisplay(quiet=True))

    assert len(calls) == 1
    assert outcome.succeeded is False
    assert outcome.failure_kind is chosen
    assert outcome.is_provider_deferred is True
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["failure_kind"] == kind


async def test_branched_provider_deferral_in_branch_stops_remaining_branches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from acp_factory.runner.orchestrator import FailureKind

    dispatched: list[str] = []

    async def handler(name: str, kwargs: dict[str, Any]) -> _SessionLoopOutcome:
        dispatched.append(name)
        return _SessionLoopOutcome(
            succeeded=False,
            attempts_used=1,
            failure_reason="Provider rate limit: too many requests",
            failure_kind=FailureKind.RATE_LIMITED,
            turns_used=1,
        )

    _install_branch_session_loop(monkeypatch, handler)
    cfg = _concurrent_branch_config(
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
        concurrency=1,
    )
    outcome = await run_factory(cfg, tmp_path, display=FactoryDisplay(quiet=True))

    assert dispatched == ["branch-1"]
    assert outcome.succeeded is False
    assert outcome.failure_kind is FailureKind.RATE_LIMITED
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["failure_kind"] == "rate_limited"


def _startup_failing_client(
    exc_type: type[Exception], message: str, *, fail_after: int = 0
) -> tuple[type, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    class FailingStartupClient:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(kwargs)
            self.session_id = f"fake-session-{len(calls)}"
            self.forked = False
            self.agent_config = kwargs.get("agent_config") or AgentConfig(
                name="opencode"
            )
            self.silent = bool(kwargs.get("silent", False))
            self.runs_dir = kwargs.get("runs_dir")
            self.tracker = type("Tracker", (), {"history": []})()

        async def __aenter__(self) -> FailingStartupClient:
            if len(calls) > fail_after:
                raise exc_type(message)
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def send_prompt(
            self,
            prompt: str,
            *,
            timeout: float | None = None,
            budget_check: Any = None,
        ) -> TurnResult:
            _ = timeout, budget_check
            summary = TurnSummary(
                prompt=prompt,
                response_text="done",
                thought_text="",
                stop_reason="end_turn",
                duration_seconds=0.01,
                tool_call_count=0,
            )
            return TurnResult(stop_reason=summary.stop_reason, summary=summary)

    return FailingStartupClient, calls


@pytest.mark.parametrize(
    ("exc_type", "diagnostic"),
    [
        (
            ValueError,
            "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
            "Did you mean 'gpt-5'?",
        ),
        (
            RuntimeError,
            "Failed to set mode 'plan-typo': agent rejected mode",
        ),
    ],
    ids=["unrecognized", "agent-rejected"],
)
async def test_run_factory_unbranched_override_startup_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exc_type: type[Exception],
    diagnostic: str,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    cfg = FactoryConfig(task="do work").model_copy(update={"runs_dir": str(runs_dir)})
    fake_client, calls = _startup_failing_client(exc_type, diagnostic)
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)

    outcome = await run_factory(cfg, workspace, display=FactoryDisplay(quiet=True))

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.attempts_used == 0
    assert outcome.failure_reason == diagnostic
    assert len(calls) == 1
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["succeeded"] is False
    assert run_meta["attempts_used"] == 0
    assert run_meta["failure_reason"] == diagnostic


@pytest.mark.parametrize(
    ("exc_type", "diagnostic"),
    [
        (
            ValueError,
            "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
            "Available models: gpt-4o, gpt-5",
        ),
        (
            RuntimeError,
            "Failed to set model 'gpt-5': agent rejected model",
        ),
    ],
    ids=["unrecognized", "agent-rejected"],
)
async def test_run_factory_concurrent_branch_override_startup_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exc_type: type[Exception],
    diagnostic: str,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    cfg = _concurrent_branch_config(
        StageBranchConfig(name="branch-1", prompt="Review one."),
        StageBranchConfig(name="branch-2", prompt="Review two."),
        concurrency=2,
    ).model_copy(update={"runs_dir": str(runs_dir)})
    fake_client, calls = _startup_failing_client(exc_type, diagnostic, fail_after=1)
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)

    outcome = await run_factory(cfg, workspace, display=FactoryDisplay(quiet=True))

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.attempts_used == 0
    assert diagnostic in (outcome.failure_reason or "")
    assert len(outcome.branch_outcomes) == 2
    assert len(calls) == 3
    for branch in outcome.branch_outcomes:
        assert branch.succeeded is False
        assert branch.attempts_used == 0
        assert branch.failure_reason == diagnostic
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["succeeded"] is False
    assert run_meta["attempts_used"] == 0
    assert [b["failure_reason"] for b in run_meta["branches"]] == [
        diagnostic,
        diagnostic,
    ]


async def test_run_factory_branched_prime_override_startup_fails_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    diagnostic = (
        "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
        "Did you mean 'gpt-5'?"
    )
    cfg = _concurrent_branch_config(
        StageBranchConfig(name="branch-1", prompt="Review one."),
        concurrency=1,
    ).model_copy(update={"runs_dir": str(runs_dir)})
    fake_client, calls = _startup_failing_client(ValueError, diagnostic)
    monkeypatch.setattr(orchestrator, "FactoryACPClient", fake_client)

    outcome = await run_factory(cfg, workspace, display=FactoryDisplay(quiet=True))

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.attempts_used == 0
    assert diagnostic in (outcome.failure_reason or "")
    assert len(calls) == 1
    assert outcome.run_dir is not None
    run_meta = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta["prime"]["failure_reason"] == diagnostic
    assert run_meta["branches"] == []


@pytest.mark.parametrize(
    ("exc_type", "diagnostic"),
    [
        (
            ValueError,
            "Model 'bad-model' is not recognized for agent 'opencode'. "
            "Did you mean 'good-model'?",
        ),
        (
            RuntimeError,
            "Failed to set model 'bad-model': agent rejected model",
        ),
    ],
    ids=["unrecognized", "agent-rejected"],
)
async def test_factory_prompt_check_override_startup_stops_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exc_type: type[Exception],
    diagnostic: str,
) -> None:
    counter = [0]
    main_client = _fake_loop_client(usage={"total_tokens": 1}, counter=counter)
    monkeypatch.setattr(orchestrator, "FactoryACPClient", main_client)

    class FailingReviewClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FailingReviewClient:
            raise exc_type(diagnostic)

        async def __aexit__(self, *_args: object) -> bool:
            return False

    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setattr("acp_factory.acp.client.FactoryACPClient", FailingReviewClient)
    cfg = FactoryConfig(
        task="build the change",
        checks=[
            CheckConfig(
                name="review-check", prompt="Verify the change", agent="opencode"
            )
        ],
    ).model_copy(update={"runs_dir": str(tmp_path / "runs")})

    outcome = await run_factory(cfg, workspace, display=FactoryDisplay(quiet=True))

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.attempts_used == 1
    assert counter == [1]
    assert outcome.failure_reason == f"Check 'review-check' stopped: {diagnostic}"
    assert len(outcome.check_history) == 1
    result = outcome.check_history[0][0]
    assert result.name == "review-check"
    assert result.check_type == "prompt"
    assert result.status == "stop"
    assert result.passed is False
    assert result.exit_code == 2
    assert diagnostic in result.raw_output
    assert diagnostic in result.truncated_output


async def test_prompt_check_stop_detail_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Prompt-check STOP feedback is redacted before persisting failure_reason."""
    secret = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    main_client = _fake_loop_client(usage={"total_tokens": 1})
    monkeypatch.setattr(orchestrator, "FactoryACPClient", main_client)

    class StoppingReviewClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> StoppingReviewClient:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def send_prompt(
            self, prompt: str, *, timeout: float | None = None
        ) -> TurnResult:
            _ = timeout
            summary = TurnSummary(
                prompt=prompt,
                response_text=f"Leaked token {secret}\nVERDICT: STOP",
                thought_text="",
                stop_reason="end_turn",
                duration_seconds=0.01,
                tool_call_count=0,
            )
            return TurnResult(stop_reason=summary.stop_reason, summary=summary)

    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setattr("acp_factory.acp.client.FactoryACPClient", StoppingReviewClient)
    cfg = FactoryConfig(
        task="build the change",
        checks=[
            CheckConfig(
                name="review-check", prompt="Verify the change", agent="opencode"
            )
        ],
    ).model_copy(update={"runs_dir": str(tmp_path / "runs")})

    outcome = await run_factory(cfg, workspace, display=FactoryDisplay(quiet=True))

    assert outcome.succeeded is False
    assert outcome.failure_reason == (
        "Check 'review-check' stopped: Leaked token [REDACTED]\nVERDICT: STOP"
    )
    assert secret not in (outcome.failure_reason or "")


async def test_factory_prompt_check_override_startup_redacts_diagnostic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Prompt-check startup override errors are redacted in CheckResult and outcome."""
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"
    main_client = _fake_loop_client(usage={"total_tokens": 1})
    monkeypatch.setattr(orchestrator, "FactoryACPClient", main_client)

    class FailingReviewClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FailingReviewClient:
            raise ValueError(f"Failed to set model '{secret}': rejected")

        async def __aexit__(self, *_args: object) -> bool:
            return False

    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setattr("acp_factory.acp.client.FactoryACPClient", FailingReviewClient)
    cfg = FactoryConfig(
        task="build the change",
        checks=[
            CheckConfig(
                name="review-check", prompt="Verify the change", agent="opencode"
            )
        ],
    ).model_copy(update={"runs_dir": str(tmp_path / "runs")})

    outcome = await run_factory(cfg, workspace, display=FactoryDisplay(quiet=True))

    assert outcome.succeeded is False
    assert outcome.failure_reason == (
        "Check 'review-check' stopped: Failed to set model '[REDACTED]': rejected"
    )
    result = outcome.check_history[0][0]
    assert secret not in result.raw_output
    assert secret not in result.truncated_output
    assert secret not in (outcome.failure_reason or "")


def _turn_with_permissions(
    permissions: list[Any],
    *,
    stop_reason: str = "end_turn",
    response_text: str = "",
) -> TurnResult:
    summary = TurnSummary(
        prompt="task",
        response_text=response_text,
        thought_text="",
        stop_reason=stop_reason,
        duration_seconds=0.0,
        tool_call_count=0,
        permissions=permissions,
    )
    return TurnResult(stop_reason=stop_reason, summary=summary)


_DENIED_PERMISSION = {
    "kind": "execute",
    "title": "rm -rf /tmp/x",
    "outcome": "denied",
}


@pytest.mark.parametrize(
    "response_text",
    [
        "Operation canceled by the user",
        "Operation cancelled by the user.",
        "Error: Operation canceled by the user",
        "Request cancelled",
        "Action canceled",
        "Tool call was canceled by the user",
        "Canceled by the user",
        "Aborted by user",
        "User rejected the tool call",
        "Permission denied",
        "  operation   canceled by the user  ",
    ],
)
def test_is_denial_aborted_turn_detects_cancellation_boilerplate(
    response_text: str,
) -> None:
    """AC-1/AC-4: short standalone cancellation boilerplate after denial is an abort."""
    turn_res = _turn_with_permissions([_DENIED_PERMISSION], response_text=response_text)

    assert _is_denial_aborted_turn(turn_res, response_text, [_DENIED_PERMISSION])


@pytest.mark.parametrize(
    "response_text",
    [
        "## Summary\nOperation canceled by the user",
        "STATUS: READY",
        "VERDICT: PASS",
        "Operation canceled by the user, but I completed the task.",
        "Completed successfully",
        "Operation canceled by the user\nSTATUS: DONE",
        "Operation canceled by the user. " + "x" * 240,
        "## Report\n- Fixed the bug and verified tests.",
    ],
)
def test_is_denial_aborted_turn_rejects_recovered_or_structured_text(
    response_text: str,
) -> None:
    """AC-4: structured reports and non-boilerplate responses continue normal checks."""
    turn_res = _turn_with_permissions([_DENIED_PERMISSION], response_text=response_text)

    assert not _is_denial_aborted_turn(turn_res, response_text, [_DENIED_PERMISSION])


def test_is_denial_aborted_turn_boundary_cases() -> None:
    """AC-1/AC-2/AC-4: denied-permission, cancelled, and empty-response boundaries."""
    denied = [_DENIED_PERMISSION]
    cancelled = _turn_with_permissions(denied, stop_reason="cancelled")
    end_turn = _turn_with_permissions(denied, stop_reason="end_turn")

    assert not _is_denial_aborted_turn(cancelled, "## Report\nEverything is fine", [])
    assert not _is_denial_aborted_turn(end_turn, "Operation canceled by the user", [])
    assert not _is_denial_aborted_turn(cancelled, "", [])
    assert _is_denial_aborted_turn(cancelled, "## Report\nEverything is fine", denied)
    assert _is_denial_aborted_turn(end_turn, "   \n\t ", denied)
    assert _is_denial_aborted_turn(end_turn, "Operation canceled by the user", denied)


def test_extract_denied_permissions_filters_outcomes_and_bad_entries() -> None:
    """AC-1: extraction keeps denied/cancelled entries and ignores others."""
    from types import SimpleNamespace

    turn_res = SimpleNamespace(
        summary=SimpleNamespace(
            permissions=[
                {"kind": "read", "title": "a", "outcome": "approved"},
                {"kind": "edit", "title": "b", "outcome": "DENIED"},
                {"kind": "execute", "title": "c", "outcome": "cancelled"},
                "not-a-mapping",
                {"kind": "read", "title": "d", "outcome": None},
            ]
        )
    )

    denied = _extract_denied_permissions(cast(TurnResult, turn_res))

    assert [entry["title"] for entry in denied] == ["b", "c"]
    assert _extract_denied_permissions(cast(TurnResult, SimpleNamespace())) == []


def test_format_denial_abort_failure_reason_redacts_and_deduplicates() -> None:
    """AC-3: final failure reason names abort, stop reason, and up to 3 redacted denials."""
    secret = "ghp_" + "b" * 30
    denials = [
        {
            "kind": "execute",
            "title": f"mysql --password={secret}",
            "outcome": "denied",
            "denial_source": "factory-guardrails",
            "denial_reason": f"blocked token {secret}",
        },
        {
            "kind": "execute",
            "title": f"mysql --password={secret}",
            "outcome": "denied",
            "denial_source": "factory-guardrails",
            "denial_reason": f"blocked token {secret}",
        },
        {
            "kind": "read",
            "title": "",
            "outcome": "denied",
            "denial_source": "factory-guardrails",
            "denial_reason": "outside workspace",
        },
        {
            "kind": "edit",
            "title": "Write one",
            "outcome": "denied",
            "denial_source": "factory-guardrails",
            "denial_reason": "read-only stage",
        },
        {
            "kind": "edit",
            "title": "Write two",
            "outcome": "denied",
            "denial_source": "factory-guardrails",
            "denial_reason": "read-only stage",
        },
    ]

    reason = _format_denial_abort_failure_reason(2, "end_turn", denials)

    assert "Denial-aborted turn on attempt 2" in reason
    assert "stop_reason: end_turn" in reason
    assert secret not in reason
    assert "[REDACTED]" in reason
    assert "denial_source: factory-guardrails" in reason
    assert "denial_reason" in reason
    assert "(unnamed)" in reason
    assert "Write one" in reason
    assert "Write two" not in reason

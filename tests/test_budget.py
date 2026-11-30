"""Unit and integration tests for budget cap enforcement and usage telemetry."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from acp_factory.acp.client import FactoryACPClient, TurnResult
from acp_factory.acp.events import TurnSummary, UsageTotals, extract_usage_metrics
from acp_factory.config import (
    AgentConfig,
    BudgetConfig,
    CheckConfig,
    FactoryConfig,
    RetryConfig,
    StageConfig,
)
from acp_factory.runner.loop import (
    check_turn_cap,
    check_usage_cap,
    run_issue_stage,
)
from acp_factory.runner.orchestrator import (
    FactoryRunOutcome,
    _run_session_loop,
    run_factory,
)
from acp_factory.task import (
    LABEL_BUILD,
    LABEL_NEEDS_HUMAN,
    TaskContext,
    budget_usage_from_meta,
    parse_factory_meta,
    render_budget_escalation,
    set_factory_meta,
)
from acp_factory.ui.display import FactoryDisplay

_FAIL_CHECK = "python3 -c 'import sys; sys.exit(1)'"


def _fake_client(usage: dict | None = None):
    """Return a FakeACPClient class plus the list of prompts it receives."""
    prompts: list[str] = []

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            prompts.append(prompt)
            return TurnResult(
                stop_reason="end_turn",
                summary=TurnSummary(
                    prompt=prompt,
                    response_text="ok",
                    thought_text="",
                    stop_reason="end_turn",
                    duration_seconds=0.01,
                    tool_call_count=0,
                    usage=dict(usage) if usage else None,
                ),
            )

    return FakeClient, prompts


def test_extract_usage_metrics_bad_inputs() -> None:
    """Usage telemetry is defensive: malformed values default to zero, never coerced."""
    assert extract_usage_metrics(None) == (0, 0.0)
    assert extract_usage_metrics({}) == (0, 0.0)
    assert extract_usage_metrics({"size": 100}) == (0, 0.0)

    # Malformed / negative / non-finite values are rejected to zero.
    assert extract_usage_metrics({"used": "lots", "cost": {"amount": "many"}}) == (
        0,
        0.0,
    )
    assert extract_usage_metrics({"used": -5, "cost": {"amount": -1.0}}) == (0, 0.0)
    assert extract_usage_metrics(
        {"used": float("nan"), "cost": {"amount": float("inf")}}
    ) == (0, 0.0)
    assert extract_usage_metrics({"used": True, "cost": {"amount": True}}) == (0, 0.0)

    # dict-style cost and object-style cost are both supported.
    assert extract_usage_metrics(
        {"used": 10, "cost": {"amount": 0.05, "currency": "USD"}}
    ) == (
        10,
        0.05,
    )

    class Cost:
        amount = 0.05
        currency = "USD"

    assert extract_usage_metrics({"used": 10, "cost": Cost()}) == (10, 0.05)

    # Standard ACP Usage fields (total_tokens, totalTokens, input/output tokens)
    assert extract_usage_metrics({"total_tokens": 500, "cost": {"amount": 0.01}}) == (
        500,
        0.01,
    )
    assert extract_usage_metrics({"totalTokens": 250}) == (250, 0.0)
    assert extract_usage_metrics({"input_tokens": 100, "output_tokens": 50}) == (
        150,
        0.0,
    )
    assert extract_usage_metrics({"tokens": 80}) == (80, 0.0)
    assert extract_usage_metrics({"used": 41_470, "total_tokens": 514_272}) == (
        514_272,
        0.0,
    )
    assert extract_usage_metrics(
        {"used": 41_470, "input_tokens": 100, "output_tokens": 50}
    ) == (150, 0.0)
    assert extract_usage_metrics(
        {
            "used": 42_939,
            "total_tokens": 400_958,
            "input_tokens": 37_081,
            "output_tokens": 3_169,
            "thought_tokens": 1_924,
            "cached_read_tokens": 358_784,
        }
    ) == (42_174, 0.0)


def test_budget_breach_message_helpers() -> None:
    """Breach messages are deterministic and only fire for the configured caps."""
    unlimited = BudgetConfig()
    assert check_turn_cap(0, unlimited) is None
    assert check_usage_cap(0, 0.0, unlimited) is None

    assert check_turn_cap(0, unlimited) is None
    assert check_usage_cap(0, 0.0, unlimited) is None

    turn_breach = check_turn_cap(1, BudgetConfig(max_turns=1))
    assert turn_breach is not None
    assert "max_turns" in turn_breach
    assert "(1)" in turn_breach

    token_breach = check_usage_cap(101, 0.0, BudgetConfig(max_tokens_per_run=100))
    assert token_breach is not None
    assert "max_tokens_per_run" in token_breach
    assert "101" in token_breach

    cost_breach = check_usage_cap(0, 1.5, BudgetConfig(max_cost_usd=1.0))
    assert cost_breach is not None
    assert "max_cost_usd" in cost_breach
    assert "$1.50" in cost_breach
    # At exactly the cap, no breach is reported (limits are inclusive).
    assert (
        check_usage_cap(
            100, 1.0, BudgetConfig(max_tokens_per_run=100, max_cost_usd=1.0)
        )
        is None
    )


def test_render_budget_escalation() -> None:
    block = render_budget_escalation(
        reason="Budget cap breached: cumulative tokens 125,000 exceeded max_tokens_per_run (100,000)",
        total_tokens=125_000,
        total_cost_usd=0.85,
        turns_used=2,
    )
    assert block.startswith("## Budget Escalation")
    assert "**Cumulative Tokens:** 125,000" in block
    assert "**Cumulative Cost (USD):** $0.85" in block
    assert "**Turns Completed:** 2" in block


@pytest.mark.parametrize(
    (
        "budget_kwargs",
        "usage_payload",
        "max_attempts",
        "expected_turns",
        "expected_reason",
        "expected_tokens",
        "expected_cost",
    ),
    [
        (
            {"max_turns": 1},
            None,
            3,
            1,
            "turn count (1) reached max_turns (1)",
            0,
            0.0,
        ),
        (
            {"max_tokens_per_run": 100},
            {"used": 60, "size": 1000, "cost": None},
            5,
            2,
            "run tokens 120 exceeded max_tokens_per_run (100)",
            120,
            0.0,
        ),
        (
            {"max_cost_usd": 0.4},
            {"used": 10, "size": 1000, "cost": {"amount": 0.25, "currency": "USD"}},
            5,
            2,
            "run cost $0.50 exceeded max_cost_usd ($0.40)",
            20,
            0.5,
        ),
    ],
    ids=["turn_cap", "token_cap", "cost_cap"],
)
async def test_budget_cap_halts_loop(
    tmp_path: Path,
    budget_kwargs: dict[str, object],
    usage_payload: dict[str, object] | None,
    max_attempts: int,
    expected_turns: int,
    expected_reason: str,
    expected_tokens: int,
    expected_cost: float,
) -> None:
    """Budget caps (turns, tokens, cost) halt the loop on breach."""
    cfg = FactoryConfig(
        task="do work",
        budget=BudgetConfig.model_validate(budget_kwargs),
        checks=[CheckConfig(name="always-fail", cmd=_FAIL_CHECK)],
        retry=RetryConfig(max_attempts=max_attempts),
    )
    fake, prompts = _fake_client(usage_payload)
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", fake):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is False
    assert outcome.budget_breached is True
    assert outcome.attempts_used == expected_turns
    assert len(prompts) == expected_turns
    assert expected_reason in (outcome.failure_reason or "")
    assert outcome.usage.turns == expected_turns
    assert outcome.usage.tokens == expected_tokens
    assert outcome.usage.cost_usd == expected_cost


async def test_budget_escalation_transitions_issue(tmp_path: Path) -> None:
    """AC-6: a budget breach updates the factory block and transitions to needs-human."""
    task = TaskContext(
        issue_number=6,
        title="budget test",
        labels=[LABEL_BUILD],
        url="https://github.com/acme/repo/issues/6",
        factory_block="## Problem\nRunaway loop.",
    )
    failed = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=2,
        total_duration_seconds=1.0,
        failure_reason=(
            "Budget cap breached: cumulative tokens 100 exceeded "
            "max_tokens_per_run (50)"
        ),
        budget_breached=True,
        usage=UsageTotals(tokens=100, cost_usd=0.5, turns=2),
    )
    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory", new=AsyncMock(return_value=failed)
        ),
        patch(
            "acp_factory.runner.loop.update_issue_factory_block", new=AsyncMock()
        ) as mock_update,
        patch(
            "acp_factory.runner.loop.transition_issue_label", new=AsyncMock()
        ) as mock_transition,
    ):
        outcome = await run_issue_stage(tmp_path, 6, dry_run=False)

    assert outcome.succeeded is False
    assert outcome.budget_breached is True

    assert mock_update.await_args is not None
    updated_block = mock_update.await_args.args[1]
    assert "## Budget Escalation" in updated_block
    assert "**Cumulative Tokens:** 100" in updated_block
    meta = parse_factory_meta(updated_block)
    assert meta["stage"] == "needs-human"
    assert meta["tokens"] == "100"
    assert meta["cost"] == "0.5"
    assert meta["turns"] == "2"

    assert mock_transition.await_args is not None
    assert mock_transition.await_args.args[1] == LABEL_NEEDS_HUMAN


def test_multi_stage_budget_accumulation() -> None:
    """AC-7: cumulative totals persist and accumulate across stages via factory meta."""
    empty = "## Spec\n...\n"
    assert budget_usage_from_meta(empty) == UsageTotals(tokens=0, cost_usd=0.0, turns=0)

    block2 = set_factory_meta(
        empty, stage="build", tokens="120", cost="0.25", turns="2"
    )
    assert budget_usage_from_meta(block2) == UsageTotals(
        tokens=120, cost_usd=0.25, turns=2
    )

    block3 = set_factory_meta(
        block2, stage="needs-human", tokens="240", cost="0.5", turns="4"
    )
    assert budget_usage_from_meta(block3) == UsageTotals(
        tokens=240, cost_usd=0.5, turns=4
    )

    # Malformed meta values are rejected to zero rather than coerced into wrong data.
    bad = budget_usage_from_meta(
        "<!-- factory:meta tokens=abc cost=not-a-number turns=-3 -->"
    )
    assert bad == UsageTotals(tokens=0, cost_usd=0.0, turns=0)


async def test_run_json_records_usage(tmp_path: Path) -> None:
    """AC-8: run.json records cumulative usage and the active budget limits."""
    (tmp_path / ".factory").mkdir()
    cfg = FactoryConfig(
        task="do work",
        budget=BudgetConfig(max_tokens_per_run=100_000, max_cost_usd=1.0, max_turns=5),
    )
    fake, _ = _fake_client(
        {"used": 1250, "size": 20000, "cost": {"amount": 0.012, "currency": "USD"}}
    )
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", fake):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert outcome.run_dir is not None
    data = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["usage"]["total_tokens"] == 1250
    assert data["usage"]["total_cost_usd"] == 0.012
    assert data["usage"]["total_turns"] == 1
    assert data["usage"]["telemetry_available"] is True
    assert data["budget"]["max_tokens_per_run"] == 100_000
    assert data["budget"]["max_cost_usd"] == 1.0
    assert data["budget"]["max_turns"] == 5


@pytest.mark.parametrize(
    (
        "usage_payload",
        "initial_usage",
        "expected_run_usage",
        "expected_total_usage",
        "expected_telemetry",
    ),
    [
        (
            None,
            UsageTotals(tokens=59_564, cost_usd=1.25, turns=3),
            UsageTotals(tokens=0, cost_usd=0.0, turns=1),
            UsageTotals(tokens=59_564, cost_usd=1.25, turns=4),
            False,
        ),
        (
            {"used": 1000, "size": 20000, "cost": {"amount": 0.02, "currency": "USD"}},
            UsageTotals(tokens=50_000, cost_usd=1.0, turns=2),
            UsageTotals(tokens=1000, cost_usd=0.02, turns=1),
            UsageTotals(tokens=51_000, cost_usd=1.02, turns=3),
            True,
        ),
    ],
    ids=["zero_usage", "with_usage"],
)
async def test_run_json_per_run_isolation(
    tmp_path: Path,
    usage_payload: dict[str, object] | None,
    initial_usage: UsageTotals,
    expected_run_usage: UsageTotals,
    expected_total_usage: UsageTotals,
    expected_telemetry: bool,
) -> None:
    """run.json records only this run's usage, not seeded cumulative totals."""
    (tmp_path / ".factory").mkdir()
    cfg = FactoryConfig(task="do work")
    fake, _ = _fake_client(usage_payload)
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", fake):
        outcome = await run_factory(cfg, tmp_path, initial_usage=initial_usage)

    assert outcome.succeeded is True
    assert outcome.run_dir is not None
    data = json.loads((outcome.run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["usage"]["total_tokens"] == expected_run_usage.tokens
    assert data["usage"]["total_cost_usd"] == expected_run_usage.cost_usd
    assert data["usage"]["total_turns"] == expected_run_usage.turns
    assert data["usage"]["telemetry_available"] is expected_telemetry
    assert outcome.usage == expected_total_usage
    assert outcome.run_usage == expected_run_usage


async def test_per_run_usage_cap_ignores_initial_usage(
    tmp_path: Path,
) -> None:
    """Budget caps (max_tokens_per_run, max_cost_usd) apply to run_usage, not initial_usage."""
    cfg = FactoryConfig(
        task="do work",
        budget=BudgetConfig(max_tokens_per_run=50_000, max_cost_usd=1.0),
        checks=[],
        retry=RetryConfig(max_attempts=3),
    )
    fake, prompts = _fake_client(
        {"total_tokens": 1_000, "used": 500, "cost": {"amount": 0.25}}
    )
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", fake):
        outcome = await run_factory(
            cfg,
            tmp_path,
            initial_usage=UsageTotals(tokens=50_000, cost_usd=1.0, turns=2),
        )

    assert outcome.succeeded is True
    assert outcome.budget_breached is False
    assert len(prompts) == 1
    assert outcome.run_usage.tokens == 1_000
    assert outcome.run_usage.cost_usd == 0.25
    assert outcome.usage.tokens == 51_000
    assert outcome.usage.cost_usd == 1.25


async def test_multi_stage_seeds_initial_usage(tmp_path: Path) -> None:
    """run_issue_stage seeds cumulative usage from the issue's persisted factory meta."""
    task = TaskContext(
        issue_number=6,
        title="budget test",
        labels=[LABEL_BUILD],
        url="https://github.com/acme/repo/issues/6",
        factory_block="<!-- factory:meta stage=build tokens=100 cost=0.5 turns=3 -->\n## Spec\n...",
    )
    success = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.1,
        last_response_text="## Built\nSTATUS: OK",
        usage=UsageTotals(tokens=140, cost_usd=0.6, turns=4),
    )
    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory", new=AsyncMock(return_value=success)
        ) as mock_run_factory,
    ):
        outcome = await run_issue_stage(tmp_path, 6, dry_run=True)

    assert outcome.succeeded is True
    assert mock_run_factory.call_args.kwargs["initial_usage"] == UsageTotals(
        tokens=100, cost_usd=0.5, turns=3
    )
    # Success path persists the updated totals back into the verdict's factory block.
    assert outcome.stage_verdict is not None
    meta = parse_factory_meta(outcome.stage_verdict.updated_factory_block)
    assert meta["tokens"] == "140"
    assert meta["cost"] == "0.6"
    assert meta["turns"] == "4"


@pytest.mark.parametrize(
    "subcmd", [None, "issue", "next"], ids=["root", "issue", "next"]
)
def test_cli_budget_flags_in_help(subcmd: str | None) -> None:
    """--max-tokens / --max-cost / --max-turns appear in top-level, issue, and next help."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    args = [subcmd, "--help"] if subcmd else ["--help"]
    res = CliRunner().invoke(app, args)
    assert res.exit_code == 0
    for flag in ("--max-tokens", "--max-cost", "--max-turns"):
        assert flag in res.output


def test_cli_run_applies_budget_overrides() -> None:
    """The `run` command threads global budget flags into the resolved config."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    cfg = FactoryConfig(task="task")
    runner = CliRunner()
    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=cfg),
        patch(
            "acp_factory.cli.run_factory", new_callable=AsyncMock
        ) as mock_run_factory,
    ):
        mock_run_factory.return_value = FactoryRunOutcome(
            succeeded=True, exit_code=0, attempts_used=1, total_duration_seconds=0.0
        )
        res = runner.invoke(
            app,
            [
                "run",
                "--max-turns",
                "2",
                "--max-tokens",
                "100",
                "--max-cost",
                "0.5",
                "some task",
            ],
        )
        assert res.exit_code == 0
        called_cfg = mock_run_factory.call_args.args[0]
        assert called_cfg.budget.max_turns == 2
        assert called_cfg.budget.max_tokens_per_run == 100
        assert called_cfg.budget.max_cost_usd == 0.5


async def test_stage_with_prior_turns_meta_respects_per_run_turn_cap(
    tmp_path: Path,
) -> None:
    """Findings 1: a stage seeded with turns >= max_turns in factory meta still runs its turn."""
    task = TaskContext(
        issue_number=6,
        title="stage test",
        labels=["factory:triage"],
        url="https://github.com/acme/repo/issues/6",
        factory_block="<!-- factory:meta turns=3 tokens=50 cost=0.1 -->\n## Problem\nSome spec.",
    )
    fake, prompts = _fake_client()
    # Provide a minimal base config with checks=[] so attempt 1 succeeds immediately
    base_cfg = FactoryConfig(
        task="triage task",
        stages={
            "triage": StageConfig(checks=[]),
        },
    )
    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch("acp_factory.runner.orchestrator.FactoryACPClient", fake),
        patch("acp_factory.runner.loop.update_issue_factory_block", new=AsyncMock()),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        outcome = await run_issue_stage(
            tmp_path,
            6,
            base_config=base_cfg,
            dry_run=True,
            max_turns=3,
        )

    # The stage run succeeded its 1 attempt, dispatched 1 agent turn, and updated cumulative turns to 4.
    assert outcome.succeeded is True
    assert outcome.budget_breached is False
    assert len(prompts) == 1
    assert outcome.usage.turns == 4
    assert outcome.usage.tokens == 50
    assert outcome.usage.cost_usd == 0.1


class _StreamingAgent:
    """Minimal ACP agent double that streams usage through the real transcript recorder."""

    def __init__(
        self, usage_updates: list[dict[str, Any]], *, honor_cancel: bool = True
    ) -> None:
        self.session_id = "test-session"
        self._usage_updates = usage_updates
        self.honor_cancel = honor_cancel
        self.recorder: Any = None
        self.cancel_calls = 0
        self.send_prompt_calls = 0
        self.task_cancelled = False
        self.stop_calls = 0
        self._cancelled = asyncio.Event()
        self._never = asyncio.Event()

    async def send_prompt(self, prompt: str, *, resources: Any = None) -> str:
        self.send_prompt_calls += 1
        for update in self._usage_updates:
            self.recorder.set_usage(update)
            await asyncio.sleep(0)
        try:
            if self.honor_cancel:
                await self._cancelled.wait()
                return "cancelled"
            await self._never.wait()
        except asyncio.CancelledError:
            self.task_cancelled = True
            raise
        return "end_turn"

    async def cancel(self) -> bool:
        self.cancel_calls += 1
        if self.honor_cancel:
            self._cancelled.set()
        return True

    async def close_session(self) -> None:
        pass

    async def stop(self) -> None:
        self.stop_calls += 1


def _streaming_client(
    tmp_path: Path,
    usage_updates: list[dict[str, Any]],
    *,
    honor_cancel: bool = True,
) -> tuple[FactoryACPClient, _StreamingAgent]:
    client = FactoryACPClient(
        tmp_path,
        AgentConfig(timeout=10, discover_apm_resources=False),
    )
    agent = _StreamingAgent(usage_updates, honor_cancel=honor_cancel)
    agent.recorder = client.tracker.recorder
    client._agent = cast(Any, agent)
    return client, agent


def _token_budget(limit: int):
    return lambda tokens, cost: check_usage_cap(
        tokens, cost, BudgetConfig(max_tokens_per_run=limit)
    )


async def test_cancel_on_token_cap(tmp_path: Path) -> None:
    """AC-1: a streamed token breach cancels the in-flight turn before it finishes."""
    client, agent = _streaming_client(
        tmp_path, [{"total_tokens": 40}, {"total_tokens": 120}]
    )

    result = await client.send_prompt(
        "do work",
        timeout=5,
        budget_check=_token_budget(100),
        cancel_grace_seconds=1,
    )

    assert agent.cancel_calls == 1
    assert result.stop_reason == "cancelled"
    assert result.budget_breach is not None
    assert "max_tokens_per_run" in result.budget_breach
    assert result.summary.tokens == 120
    assert client.tracker.history[-1].stop_reason == "cancelled"
    await client.stop()


async def test_cancel_on_token_cap_halts_run(tmp_path: Path) -> None:
    """AC-1: a mid-turn token breach cancels the turn and skips post-turn checks/retries."""
    created: list[_StreamingAgent] = []

    class NoSpawnClient(FactoryACPClient):
        async def start(
            self, *, load_existing: bool = False, fork_from: str | None = None
        ) -> None:
            return None

    def factory(**kwargs: Any) -> FactoryACPClient:
        client = NoSpawnClient(**kwargs)
        agent = _StreamingAgent([{"total_tokens": 40}, {"total_tokens": 120}])
        agent.recorder = client.tracker.recorder
        client._agent = cast(Any, agent)
        created.append(agent)
        return client

    cfg = FactoryConfig(
        task="do work",
        budget=BudgetConfig(max_tokens_per_run=100),
        checks=[CheckConfig(name="always-fail", cmd=_FAIL_CHECK)],
        retry=RetryConfig(max_attempts=3),
    )
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", factory):
        outcome = await run_factory(cfg, tmp_path)

    agent = created[0]
    assert agent.send_prompt_calls == 1
    assert agent.cancel_calls == 1
    assert outcome.attempts_used == 1
    assert outcome.check_history == []
    assert outcome.budget_breached is True
    assert "max_tokens_per_run" in (outcome.failure_reason or "")
    assert outcome.run_usage.tokens == 120
    assert agent.stop_calls == 1


async def test_cancel_on_cost_cap(tmp_path: Path) -> None:
    """AC-2: a streamed cost breach cancels the turn and preserves partial usage."""
    client, agent = _streaming_client(
        tmp_path,
        [{"cost": {"amount": 0.02}}, {"cost": {"amount": 0.08}}],
    )

    result = await client.send_prompt(
        "do work",
        timeout=5,
        budget_check=lambda tokens, cost: check_usage_cap(
            tokens, cost, BudgetConfig(max_cost_usd=0.05)
        ),
        cancel_grace_seconds=1,
    )

    assert agent.cancel_calls == 1
    assert result.stop_reason == "cancelled"
    assert result.budget_breach is not None
    assert "max_cost_usd" in result.budget_breach
    assert result.summary.cost_usd == pytest.approx(0.08)
    await client.stop()


async def test_cancel_on_cost_cap_across_prior_turns(tmp_path: Path) -> None:
    """AC-2: live-turn cost is added to completed turns in the same run."""
    prompts: list[str] = []
    payloads = [{"cost": {"amount": 0.25}}, {"cost": {"amount": 0.30}}]

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(
            self,
            prompt: str,
            *,
            timeout: float | None = None,
            budget_check: Any = None,
        ) -> TurnResult:
            prompts.append(prompt)
            usage = payloads[len(prompts) - 1]
            tokens, cost = extract_usage_metrics(usage)
            breach = budget_check(tokens, cost) if budget_check is not None else None
            return TurnResult(
                stop_reason="cancelled" if breach else "end_turn",
                summary=TurnSummary(
                    prompt=prompt,
                    response_text="ok",
                    thought_text="",
                    stop_reason="cancelled" if breach else "end_turn",
                    duration_seconds=0.01,
                    tool_call_count=0,
                    usage=dict(usage),
                ),
                budget_breach=breach,
            )

    cfg = FactoryConfig(
        task="do work",
        budget=BudgetConfig(max_cost_usd=0.40),
        checks=[CheckConfig(name="always-fail", cmd=_FAIL_CHECK)],
        retry=RetryConfig(max_attempts=3),
    )
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeClient):
        outcome = await run_factory(cfg, tmp_path)

    assert len(prompts) == 2
    assert len(outcome.check_history) == 1
    assert outcome.budget_breached is True
    assert "max_cost_usd" in (outcome.failure_reason or "")
    assert outcome.run_usage.cost_usd == pytest.approx(0.55)


async def test_cancel_on_timeout(tmp_path: Path) -> None:
    """AC-3: a turn timeout sends session/cancel and finalizes the partial transcript."""
    client, agent = _streaming_client(tmp_path, [])

    with pytest.raises(TimeoutError, match=r"Timed out after 0\.01s"):
        await client.send_prompt("do work", timeout=0.01, cancel_grace_seconds=1)

    assert agent.cancel_calls == 1
    assert client.tracker.history[-1].stop_reason == "cancelled"
    await client.stop()


async def test_cancel_on_timeout_preserves_partial_transcript(tmp_path: Path) -> None:
    """AC-3: run_factory records the timeout reason and partial transcript before stop()."""
    partial = TurnSummary(
        prompt="do work",
        response_text="partial",
        thought_text="",
        stop_reason="cancelled",
        duration_seconds=0.01,
        tool_call_count=0,
        usage={"total_tokens": 12},
        transcript_markdown="# partial transcript",
    )
    exits: list[bool] = []

    class TimeoutClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = [partial]

        async def __aenter__(self) -> TimeoutClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            exits.append(True)

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            raise TimeoutError("Timed out after 1s")

    cfg = FactoryConfig(task="do work", retry=RetryConfig(max_attempts=1))
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", TimeoutClient):
        outcome = await _run_session_loop(
            config=cfg,
            agent_config=cfg.agent,
            task="do work",
            checks=[],
            active_cwd=tmp_path,
            ui=FactoryDisplay(quiet=True),
            run_id="run-timeout",
            run_usage=UsageTotals(),
            cumulative_usage=UsageTotals(),
            turns_used=0,
            context_tag="",
        )

    assert outcome.failure_reason is not None
    assert "timed out" in outcome.failure_reason.lower()
    assert outcome.turn_transcripts == ["# partial transcript"]
    assert exits == [True]


async def test_cancel_grace_fallback(tmp_path: Path) -> None:
    """AC-4: an agent ignoring session/cancel is force-cancelled after the grace window."""
    client, agent = _streaming_client(
        tmp_path,
        [{"total_tokens": 40}, {"total_tokens": 120}],
        honor_cancel=False,
    )

    result = await client.send_prompt(
        "do work",
        timeout=5,
        budget_check=_token_budget(100),
        cancel_grace_seconds=0.01,
    )

    assert agent.cancel_calls == 1
    assert agent.task_cancelled is True
    assert result.stop_reason == "cancelled"
    assert result.budget_breach is not None
    await client.__aexit__(None, None, None)
    assert agent.stop_calls == 1


async def test_cancel_without_agent_returns_false(tmp_path: Path) -> None:
    """cancel() is a no-op when no agent is connected or it lacks cancel()."""
    client = FactoryACPClient(
        tmp_path, AgentConfig(timeout=10, discover_apm_resources=False)
    )
    assert await client.cancel() is False

    client._agent = cast(Any, object())
    assert await client.cancel() is False


async def test_max_turns_halts_before_dispatch(tmp_path: Path) -> None:
    """AC-5: an already-reached turn cap dispatches no prompt and sends no cancel."""
    instances: list[Any] = []

    class NoTurnClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []
            self.send_prompt_called = False
            self.cancel_calls = 0
            instances.append(self)

        async def __aenter__(self) -> NoTurnClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            self.send_prompt_called = True
            raise AssertionError("send_prompt must not run once max_turns is reached")

        async def cancel(self) -> bool:
            self.cancel_calls += 1
            return True

    cfg = FactoryConfig(
        task="do work",
        budget=BudgetConfig(max_turns=1),
        retry=RetryConfig(max_attempts=2),
    )
    with patch("acp_factory.runner.orchestrator.FactoryACPClient", NoTurnClient):
        outcome = await _run_session_loop(
            config=cfg,
            agent_config=cfg.agent,
            task="do work",
            checks=[],
            active_cwd=tmp_path,
            ui=FactoryDisplay(quiet=True),
            run_id="run-test",
            run_usage=UsageTotals(),
            cumulative_usage=UsageTotals(),
            turns_used=1,
            context_tag="",
        )

    assert outcome.budget_breached is True
    assert "max_turns" in (outcome.failure_reason or "")
    assert outcome.usage.turns == 0
    assert instances[0].send_prompt_called is False
    assert instances[0].cancel_calls == 0

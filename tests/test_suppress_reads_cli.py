"""CLI and runner wiring tests for the suppress_reads configuration switch."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from acp_factory.cli import app
from acp_factory.config import (
    AgentConfig,
    FactoryConfig,
    StageBranchConfig,
    StageConfig,
)
from acp_factory.runner.loop import run_branch_review, run_fleet_next, run_issue_stage
from acp_factory.runner.orchestrator import FactoryRunOutcome
from acp_factory.runner.stage_config import resolve_stage_config
from acp_factory.task import TaskContext


def _outcome() -> FactoryRunOutcome:
    return FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.0,
    )


def _write_config(workspace: Path, content: str) -> None:
    factory_dir = workspace / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    (factory_dir / "config.toml").write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], True),
        (["--suppress-reads"], True),
        (["--no-suppress-reads"], False),
    ],
    ids=["omitted-preserves-config", "enabled", "disabled"],
)
def test_cli_run_forwards_suppress_reads(
    tmp_path: Path, args: list[str], expected: bool
) -> None:
    workspace = tmp_path / "repo"
    _write_config(
        workspace,
        """\
version = "1"
task = "task"

[agent]
name = "opencode"
suppress_reads = true
""",
    )

    with patch(
        "acp_factory.cli.run_factory", new_callable=AsyncMock
    ) as mock_run_factory:
        mock_run_factory.return_value = _outcome()
        result = CliRunner().invoke(
            app, ["run", "--offline", "--workspace", str(workspace), *args]
        )

    assert result.exit_code == 0, result.output
    called_cfg = mock_run_factory.call_args.args[0]
    assert called_cfg.agent.suppress_reads is expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], None),
        (["--suppress-reads"], True),
        (["--no-suppress-reads"], False),
    ],
    ids=["omitted", "enabled", "disabled"],
)
def test_cli_issue_forwards_suppress_reads(
    tmp_path: Path, args: list[str], expected: bool | None
) -> None:
    run_stage = AsyncMock(return_value=_outcome())
    with patch("acp_factory.cli.run_issue_stage", new=run_stage):
        result = CliRunner().invoke(
            app, ["issue", "5", "--workspace", str(tmp_path), *args]
        )

    assert result.exit_code == 0, result.output
    issue_call = run_stage.await_args
    assert issue_call is not None
    assert issue_call.kwargs["suppress_reads"] is expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], None),
        (["--suppress-reads"], True),
        (["--no-suppress-reads"], False),
    ],
    ids=["omitted", "enabled", "disabled"],
)
def test_cli_next_single_repo_forwards_suppress_reads(
    tmp_path: Path, args: list[str], expected: bool | None
) -> None:
    task = TaskContext(issue_number=11, title="Task", labels=["factory:spec"])
    run_stage = AsyncMock(return_value=_outcome())
    with (
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=[task]),
        ),
        patch("acp_factory.cli.run_issue_stage", new=run_stage),
    ):
        result = CliRunner().invoke(app, ["next", "--workspace", str(tmp_path), *args])

    assert result.exit_code == 0, result.output
    run_stage.assert_awaited_once()
    next_call = run_stage.await_args
    assert next_call is not None
    assert next_call.kwargs["suppress_reads"] is expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], None),
        (["--suppress-reads"], True),
        (["--no-suppress-reads"], False),
    ],
    ids=["omitted", "enabled", "disabled"],
)
def test_cli_next_fleet_forwards_suppress_reads(
    tmp_path: Path, args: list[str], expected: bool | None
) -> None:
    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    with (
        patch("acp_factory.cli.FactoryConfig.discover", return_value=cfg),
        patch(
            "acp_factory.runner.loop.run_fleet_next", new_callable=AsyncMock
        ) as mock_fleet_next,
    ):
        mock_fleet_next.return_value = []
        result = CliRunner().invoke(app, ["next", "--fleet", *args])

    assert result.exit_code == 0, result.output
    assert mock_fleet_next.call_args.kwargs["suppress_reads"] is expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], None),
        (["--suppress-reads"], True),
        (["--no-suppress-reads"], False),
    ],
    ids=["omitted", "enabled", "disabled"],
)
def test_cli_review_forwards_suppress_reads(
    tmp_path: Path, args: list[str], expected: bool | None
) -> None:
    run_review = AsyncMock(return_value=_outcome())
    with patch("acp_factory.cli.run_branch_review", new=run_review):
        result = CliRunner().invoke(
            app, ["review", "--workspace", str(tmp_path), *args]
        )

    assert result.exit_code == 0, result.output
    review_call = run_review.await_args
    assert review_call is not None
    assert review_call.kwargs["suppress_reads"] is expected


def test_resolve_stage_config_applies_suppress_reads_after_stage_resolution(
    tmp_path: Path,
) -> None:
    base_cfg = FactoryConfig(
        agent=AgentConfig(suppress_reads=False),
        stages={
            "review": StageConfig(
                suppress_reads=False,
                branches=[StageBranchConfig(name="branch", suppress_reads=False)],
            )
        },
    )

    omitted = resolve_stage_config(
        base_cfg,
        "review",
        tmp_path,
        task_context_md="context",
        worktree=False,
        dry_run=False,
    )
    assert omitted.agent.suppress_reads is False
    assert omitted.branches[0].suppress_reads is False

    enabled = resolve_stage_config(
        base_cfg,
        "review",
        tmp_path,
        task_context_md="context",
        worktree=False,
        dry_run=False,
        suppress_reads=True,
    )
    assert enabled.agent.suppress_reads is True
    assert enabled.branches[0].suppress_reads is True

    disabled = resolve_stage_config(
        base_cfg.with_overrides(stage="review", suppress_reads=True),
        "review",
        tmp_path,
        task_context_md="context",
        worktree=False,
        dry_run=False,
        suppress_reads=False,
    )
    assert disabled.agent.suppress_reads is False
    assert disabled.branches[0].suppress_reads is False


async def test_resolve_stage_config_fleet_override_wins_over_repo_stage(
    tmp_path: Path,
) -> None:
    fleet_cfg = FactoryConfig(
        agent=AgentConfig(suppress_reads=False),
        stages={"review": StageConfig(suppress_reads=False)},
    )
    repo = tmp_path / "repo"
    _write_config(
        repo,
        """\
version = "1"

[stages.review]
suppress_reads = true
""",
    )

    preserved = resolve_stage_config(
        fleet_cfg,
        "review",
        repo,
        task_context_md="context",
        worktree=False,
        dry_run=False,
        fleet_config=fleet_cfg,
    )
    assert preserved.agent.suppress_reads is False

    overridden = resolve_stage_config(
        fleet_cfg,
        "review",
        repo,
        task_context_md="context",
        worktree=False,
        dry_run=False,
        fleet_config=fleet_cfg,
        suppress_reads=True,
    )
    assert overridden.agent.suppress_reads is True


async def test_run_issue_stage_forwards_suppress_reads(tmp_path: Path) -> None:
    task = TaskContext(issue_number=7, title="Task", labels=["factory:spec"])
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.0,
        last_response_text="## Behavior\nReturn 200 OK.\nSTATUS: SPEC_READY",
    )

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=outcome),
        ) as mock_run_factory,
        patch("acp_factory.runner.loop.update_issue_factory_block", new=AsyncMock()),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        await run_issue_stage(tmp_path, 7, offline=True, suppress_reads=True)

    called_cfg = mock_run_factory.call_args.args[0]
    assert called_cfg.agent.suppress_reads is True


async def test_run_fleet_next_forwards_suppress_reads(tmp_path: Path) -> None:
    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    tasks = [TaskContext(issue_number=11, title="Task", labels=["factory:spec"])]
    run_stage = AsyncMock(return_value=_outcome())

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=tmp_path),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=tasks),
        ),
        patch("acp_factory.runner.loop.run_issue_stage", new=run_stage),
    ):
        await run_fleet_next(cfg, suppress_reads=True)

    run_stage.assert_awaited_once()
    fleet_call = run_stage.await_args
    assert fleet_call is not None
    assert fleet_call.kwargs["suppress_reads"] is True


@pytest.mark.parametrize(
    "review_stage",
    [None, StageConfig(branches=[StageBranchConfig(name="branch")])],
    ids=["bundled-template", "configured-review"],
)
async def test_run_branch_review_forwards_suppress_reads(
    tmp_path: Path, review_stage: StageConfig | None
) -> None:
    base_cfg = FactoryConfig(task="base")
    if review_stage is not None:
        base_cfg.stages["review"] = review_stage

    captured: list[FactoryConfig] = []

    async def fake_run_factory(
        config: FactoryConfig, workspace: Path, **kwargs: object
    ) -> FactoryRunOutcome:
        captured.append(config)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=0,
            total_duration_seconds=0.0,
        )

    with (
        patch("acp_factory.runner.loop.FactoryConfig.discover", return_value=base_cfg),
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
        await run_branch_review(
            tmp_path,
            branch="feature",
            description="fix",
            suppress_reads=True,
        )

    assert captured[0].agent.suppress_reads is True
    if review_stage is not None:
        assert captured[0].branches[0].suppress_reads is True


@pytest.mark.parametrize("command", ["run", "issue", "next", "review"])
def test_cli_help_lists_suppress_reads_switch(command: str) -> None:
    result = CliRunner().invoke(app, [command, "--help"])
    assert result.exit_code == 0
    assert "--suppress-reads" in result.output

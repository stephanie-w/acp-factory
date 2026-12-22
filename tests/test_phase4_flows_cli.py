"""Tests for Phase 4: bundled `refactor` flow, CLI `--flow`, `status`/`history` flow columns, and starter template."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from acp_factory.cli import app, history_cmd, status_cmd
from acp_factory.config import BUILTIN_FLOWS, DEFAULT_REFACTOR_FLOW, FactoryConfig
from acp_factory.resources import get_bundled_resources_dir
from acp_factory.runner.loop import run_issue_stage
from acp_factory.runner.orchestrator import FactoryRunOutcome
from acp_factory.task import LABEL_BUILD, LABEL_SPEC, IssueBlocker, TaskContext
from acp_factory.verdict import parse_stage_verdict


def test_builtin_refactor_flow_is_available_out_of_the_box() -> None:
    """`refactor` is bundled in `BUILTIN_FLOWS` with default stage capabilities."""
    cfg = FactoryConfig()
    assert "refactor" in BUILTIN_FLOWS
    assert cfg.get_flow("refactor") == DEFAULT_REFACTOR_FLOW

    assert cfg.stage_capabilities("refactor-plan").revision_brief is True
    assert cfg.stage_capabilities("refactor-plan").worktree is False
    assert cfg.stage_capabilities("refactor-apply").worktree is True
    review_caps = cfg.stage_capabilities("refactor-review")
    assert review_caps.worktree is True
    assert review_caps.require_clean_worktree is True
    assert review_caps.delta_review is True
    assert review_caps.inject_prior_notes_from == "refactor-apply"

    # Unique stage ownership infers `refactor` even without an explicit `flow:refactor` label
    flow_name, flow_cfg = cfg.resolve_issue_flow(
        ["factory:refactor-plan"], stage="refactor-plan"
    )
    assert flow_name == "refactor"
    verdict = parse_stage_verdict(
        "refactor-plan",
        "# Refactor Contract\n\n## Invariant\n- No behavior change.\n\nSTATUS: READY\n",
        flow=flow_cfg,
    )
    assert verdict.target_label == "factory:plan-ready"
    assert verdict.action == "update_issue_block"


def test_bundled_config_template_parses_with_refactor_stages() -> None:
    """`resources/templates/config.toml` parses cleanly and defines refactor stages and validator."""
    template_path = get_bundled_resources_dir() / "templates" / "config.toml"
    cfg = FactoryConfig.from_file(template_path)
    for stage_name in ("refactor-plan", "refactor-apply", "refactor-review"):
        assert stage_name in cfg.stages
    assert "validate-refactor-plan" in cfg.named_checks


def test_issue_cli_exposes_flow_option() -> None:
    """`acp-factory issue --help` exposes `--flow` / `-f`."""
    runner = CliRunner()
    res = runner.invoke(app, ["issue", "--help"])
    assert res.exit_code == 0
    assert "--flow" in res.output


def test_issue_cli_exposes_force_option_without_conflicting_with_flow() -> None:
    """`acp-factory issue --help` exposes long-only `--force` alongside `--flow` / `-f`."""
    runner = CliRunner()
    res = runner.invoke(app, ["issue", "--help"])
    assert res.exit_code == 0
    assert "--force" in res.output
    assert "--flow" in res.output
    assert "-f" in res.output


def test_issue_cli_forwards_force_to_run_issue_stage(tmp_path: Path) -> None:
    """`acp-factory issue --stage <S> --force` forwards `force=True` to the runner."""
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=0,
        total_duration_seconds=0.0,
    )
    runner = CliRunner()
    with patch(
        "acp_factory.cli.run_issue_stage",
        new=AsyncMock(return_value=outcome),
    ) as mock_run_issue:
        res = runner.invoke(
            app,
            [
                "issue",
                "42",
                "--stage",
                "spec",
                "--force",
                "--workspace",
                str(tmp_path),
            ],
        )

    assert res.exit_code == 0
    mock_run_issue.assert_awaited_once()
    assert mock_run_issue.await_args is not None
    assert mock_run_issue.await_args.kwargs["stage_override"] == "spec"
    assert mock_run_issue.await_args.kwargs["force"] is True


async def test_run_issue_stage_honors_flow_override(tmp_path: Path) -> None:
    """`flow_override` selects the requested flow explicitly and rejects stage mismatches."""
    cfg = FactoryConfig()
    task = TaskContext(
        issue_number=30,
        title="Refactor parser",
        labels=["factory:refactor-plan"],
    )
    fake_outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.1,
        last_response_text="# Refactor Contract\n\nSTATUS: READY\n",
    )

    with (
        patch(
            "acp_factory.runner.loop.ensure_workspace_git_sync", new_callable=AsyncMock
        ),
        patch(
            "acp_factory.runner.loop.fetch_issue",
            new_callable=AsyncMock,
            return_value=task,
        ),
        patch(
            "acp_factory.runner.loop.run_factory",
            new_callable=AsyncMock,
            return_value=fake_outcome,
        ),
        patch(
            "acp_factory.runner.loop.update_issue_factory_block",
            new_callable=AsyncMock,
        ),
        patch(
            "acp_factory.runner.loop.transition_issue_label",
            new_callable=AsyncMock,
        ),
    ):
        outcome = await run_issue_stage(
            tmp_path,
            30,
            flow_override="refactor",
            base_config=cfg,
            offline=True,
        )
        assert outcome.succeeded is True
        assert outcome.stage_verdict is not None
        assert outcome.stage_verdict.target_label == "factory:plan-ready"

        with pytest.raises(ValueError, match="does not belong to flow 'pr'"):
            await run_issue_stage(
                tmp_path,
                30,
                flow_override="pr",
                base_config=cfg,
                offline=True,
            )


def test_status_cmd_displays_flow_and_plan_ready_gate(tmp_path: Path) -> None:
    """`status` renders the `Flow` column, `refactor-plan` actionable state, and `plan-ready` gate."""
    tasks = [
        TaskContext(
            issue_number=11,
            title="Plan seam split",
            labels=["flow:refactor", "factory:refactor-plan"],
        ),
        TaskContext(
            issue_number=12,
            title="Contract ready",
            labels=["flow:refactor", "factory:plan-ready"],
        ),
    ]
    out = StringIO()
    with (
        patch(
            "acp_factory.cli.list_all_factory_issues",
            new_callable=AsyncMock,
            return_value=tasks,
        ),
        patch(
            "acp_factory.cli.console",
            new=Console(file=out, force_terminal=False, width=200),
        ),
    ):
        status_cmd(workspace=tmp_path, fleet=False)

    rendered = out.getvalue()
    assert "Flow" in rendered
    assert "refactor" in rendered
    assert "Actionable (refactor-plan)" in rendered
    assert "Human Gate 1 (Plan Approval)" in rendered


def test_history_cmd_displays_flow_column(tmp_path: Path) -> None:
    """`history` displays the `Flow` column (`refactor` when present, `-` otherwise)."""
    runs_dir = tmp_path / ".factory" / "runs"
    for run_id, ts, extra in (
        (
            "run-refactor",
            "2026-11-24T12:00:00+00:00",
            {"flow": "refactor", "stage": "refactor-plan"},
        ),
        ("run-default", "2026-11-24T11:00:00+00:00", {"stage": "build"}),
    ):
        d = runs_dir / run_id
        d.mkdir(parents=True)
        (d / "run.json").write_text(
            json.dumps({"run_id": run_id, "timestamp": ts, "succeeded": True, **extra}),
            encoding="utf-8",
        )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=False)

    rendered = out.getvalue()
    assert "Flow" in rendered
    assert "refactor" in rendered
    assert "refactor-plan" in rendered


def test_status_cmd_displays_open_blockers_same_and_cross_repo(tmp_path: Path) -> None:
    """`status` renders open blockers (`#N` same-repo, `owner/repo#N` cross-repo) and hides closed ones."""
    tasks = [
        TaskContext(
            issue_number=10,
            title="Blocked feature",
            url="https://github.com/acme/repo/issues/10",
            labels=[LABEL_SPEC],
            blocked_by=[
                IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN"),
                IssueBlocker(issue_number=7, repo_slug="other/lib", state="OPEN"),
            ],
        ),
        TaskContext(
            issue_number=11,
            title="Prerequisite merged",
            url="https://github.com/acme/repo/issues/11",
            labels=[LABEL_SPEC],
            blocked_by=[
                IssueBlocker(issue_number=8, repo_slug="acme/repo", state="CLOSED")
            ],
        ),
    ]
    out = StringIO()
    with (
        patch(
            "acp_factory.cli.list_all_factory_issues",
            new_callable=AsyncMock,
            return_value=tasks,
        ),
        patch(
            "acp_factory.cli.console",
            new=Console(file=out, force_terminal=False, width=200),
        ),
    ):
        status_cmd(workspace=tmp_path, fleet=False)

    rendered = " ".join(out.getvalue().split())
    assert "Blocked (spec; blocked by #9, other/lib#7)" in rendered
    assert "Actionable (spec)" in rendered


def test_status_cmd_flags_dependency_cycles(tmp_path: Path) -> None:
    """`status` prints cycle warnings and still exits successfully."""
    tasks = [
        TaskContext(
            issue_number=20,
            title="Cycle A",
            url="https://github.com/acme/repo/issues/20",
            labels=[LABEL_BUILD],
            blocked_by=[
                IssueBlocker(issue_number=21, repo_slug="acme/repo", state="OPEN")
            ],
        ),
        TaskContext(
            issue_number=21,
            title="Cycle B",
            url="https://github.com/acme/repo/issues/21",
            labels=[LABEL_BUILD],
            blocked_by=[
                IssueBlocker(issue_number=20, repo_slug="acme/repo", state="OPEN")
            ],
        ),
    ]
    out = StringIO()
    with (
        patch(
            "acp_factory.cli.list_all_factory_issues",
            new_callable=AsyncMock,
            return_value=tasks,
        ),
        patch(
            "acp_factory.cli.console",
            new=Console(file=out, force_terminal=False, width=200),
        ),
    ):
        status_cmd(workspace=tmp_path, fleet=False)

    rendered = " ".join(out.getvalue().split())
    assert "Dependency cycle detected:" in rendered
    assert "acme/repo#20 -> acme/repo#21 -> acme/repo#20" in rendered


def test_issue_cli_rejects_open_blocker_without_force(tmp_path: Path) -> None:
    """`issue <N>` rejects an issue with open blockers before invoking the agent."""
    task = TaskContext(
        issue_number=50,
        title="Blocked feature",
        url="https://github.com/acme/repo/issues/50",
        labels=[LABEL_SPEC],
        blocked_by=[IssueBlocker(issue_number=49, repo_slug="acme/repo", state="OPEN")],
    )
    run_factory = AsyncMock()

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch("acp_factory.runner.loop.run_factory", new=run_factory),
    ):
        result = CliRunner().invoke(
            app, ["issue", "50", "--workspace", str(tmp_path), "--offline"]
        )

    assert result.exit_code == 1
    assert "Issue Stage Error" in result.output
    assert "#49" in result.output
    assert "--force" in result.output
    run_factory.assert_not_awaited()


def test_issue_cli_force_runs_blocked_issue(tmp_path: Path) -> None:
    """`issue <N> --force` bypasses the blocker guard and runs the stage."""
    task = TaskContext(
        issue_number=50,
        title="Blocked feature",
        url="https://github.com/acme/repo/issues/50",
        labels=[LABEL_SPEC],
        blocked_by=[IssueBlocker(issue_number=49, repo_slug="acme/repo", state="OPEN")],
    )
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.1,
        last_response_text="## Behavior\nDone.\nSTATUS: SPEC_READY",
    )

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=outcome),
        ) as mock_run,
        patch("acp_factory.runner.loop.update_issue_factory_block", new=AsyncMock()),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        result = CliRunner().invoke(
            app,
            [
                "issue",
                "50",
                "--workspace",
                str(tmp_path),
                "--offline",
                "--force",
            ],
        )

    assert result.exit_code == 0, result.output
    mock_run.assert_awaited_once()


def test_status_cmd_flags_multiple_factory_labels(tmp_path: Path) -> None:
    """`status` flags open issues with more than one `factory:*` label."""
    from acp_factory.task import LABEL_SPEC_READY

    tasks = [
        TaskContext(
            issue_number=60,
            title="Multiple labels",
            url="https://github.com/acme/repo/issues/60",
            labels=[LABEL_SPEC_READY, LABEL_BUILD],
        ),
        TaskContext(
            issue_number=61,
            title="Normal single label",
            url="https://github.com/acme/repo/issues/61",
            labels=[LABEL_SPEC],
        ),
    ]
    out = StringIO()
    with (
        patch(
            "acp_factory.cli.list_all_factory_issues",
            new_callable=AsyncMock,
            return_value=tasks,
        ),
        patch(
            "acp_factory.cli.console",
            new=Console(file=out, force_terminal=False, width=220),
        ),
    ):
        status_cmd(workspace=tmp_path, fleet=False)

    rendered = " ".join(out.getvalue().split())
    assert "Multiple factory labels (factory:spec-ready, factory:build)" in rendered
    assert "Actionable (spec)" in rendered


def test_issue_cli_rejects_multiple_factory_labels_without_force(
    tmp_path: Path,
) -> None:
    """`issue <N>` fails fast when more than one `factory:*` label is present."""
    from acp_factory.task import LABEL_SPEC_READY

    task = TaskContext(
        issue_number=70,
        title="Multiple labels",
        url="https://github.com/acme/repo/issues/70",
        labels=[LABEL_SPEC_READY, LABEL_BUILD],
    )
    run_factory = AsyncMock()

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch("acp_factory.runner.loop.run_factory", new=run_factory),
    ):
        result = CliRunner().invoke(
            app, ["issue", "70", "--workspace", str(tmp_path), "--offline"]
        )

    assert result.exit_code == 1
    assert "Issue Stage Error" in result.output
    assert "multiple factory:* labels" in result.output
    assert "factory:spec-ready" in result.output
    assert "factory:build" in result.output
    run_factory.assert_not_awaited()


def test_issue_cli_force_overrides_multiple_factory_labels(tmp_path: Path) -> None:
    """`issue <N> --force` bypasses the multiple-label guard."""
    from acp_factory.task import LABEL_SPEC_READY

    task = TaskContext(
        issue_number=71,
        title="Force multiple labels",
        url="https://github.com/acme/repo/issues/71",
        labels=[LABEL_SPEC_READY, LABEL_BUILD],
    )
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.1,
        last_response_text="Implemented.\nSTATUS: READY",
    )

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=outcome),
        ) as mock_run,
        patch("acp_factory.runner.loop.update_issue_factory_block", new=AsyncMock()),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        result = CliRunner().invoke(
            app,
            [
                "issue",
                "71",
                "--workspace",
                str(tmp_path),
                "--offline",
                "--force",
            ],
        )

    assert result.exit_code == 0, result.output
    mock_run.assert_awaited_once()


def test_run_cli_override_error_exits_one_without_traceback(tmp_path: Path) -> None:
    """AC-5: `run` surfaces an override startup error cleanly with exit code 1."""
    diagnostic = (
        "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
        "Did you mean 'gpt-5'?"
    )

    with patch(
        "acp_factory.cli.run_factory",
        new=AsyncMock(side_effect=ValueError(diagnostic)),
    ):
        result = CliRunner().invoke(
            app,
            ["run", "do work", "--workspace", str(tmp_path), "--offline"],
        )

    rendered = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "Run Error" in rendered
    assert "Did you mean 'gpt-5'?" in rendered
    assert "Traceback" not in result.output


def test_issue_cli_override_error_surfaces_diagnostic(tmp_path: Path) -> None:
    """AC-5: `issue` surfaces the acpterm override diagnostic without a traceback."""
    diagnostic = (
        "Mode 'plan-tyop' is not recognized for agent 'kiro'. "
        "Available modes: default, plan"
    )
    task = TaskContext(
        issue_number=80,
        title="Override error",
        url="https://github.com/acme/repo/issues/80",
        labels=[LABEL_SPEC],
    )
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=0,
        total_duration_seconds=0.1,
        failure_reason=diagnostic,
    )

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=outcome),
        ),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        result = CliRunner().invoke(
            app, ["issue", "80", "--workspace", str(tmp_path), "--offline"]
        )

    rendered = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "Issue #80 stage failed:" in rendered
    assert "Available modes: default, plan" in rendered
    assert "Traceback" not in result.output


def test_next_cli_override_error_surfaces_diagnostic(tmp_path: Path) -> None:
    """AC-5: `next` surfaces a failed stage diagnostic cleanly even under --quiet."""
    diagnostic = (
        "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
        "Did you mean 'gpt-5'?"
    )
    task = TaskContext(
        issue_number=81,
        title="Override error",
        url="https://github.com/acme/repo/issues/81",
        labels=[LABEL_BUILD],
    )
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=0,
        total_duration_seconds=0.1,
        failure_reason=diagnostic,
    )

    with (
        patch(
            "acp_factory.cli.FactoryConfig.discover",
            return_value=FactoryConfig(task="Build it", active_stage="build"),
        ),
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=[task]),
        ),
        patch(
            "acp_factory.cli.run_issue_stage",
            new=AsyncMock(return_value=outcome),
        ),
    ):
        result = CliRunner().invoke(
            app, ["--quiet", "next", "--workspace", str(tmp_path)]
        )

    rendered = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "Issue #81 stage failed:" in rendered
    assert "Did you mean 'gpt-5'?" in rendered
    assert "Traceback" not in result.output

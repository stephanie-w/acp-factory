"""Unit tests for the pure stage-config resolver seam."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from acp_factory.config import FactoryConfig, StageConfig
from acp_factory.runner.stage_config import resolve_stage_config

STAGE_CONFIG_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "acp_factory"
    / "runner"
    / "stage_config.py"
)


def test_resolve_stage_config_uses_configured_stage(tmp_path: Path) -> None:
    """The configured-stage branch resolves the named stage and applies run flags."""
    base_cfg = FactoryConfig(
        task="base task",
        stages={"build": StageConfig(worktree=True, read_only=False)},
    )

    cfg = resolve_stage_config(
        base_cfg,
        "build",
        tmp_path,
        task_context_md="## Task Context\nBuild it.",
        worktree=True,
        dry_run=True,
    )

    assert cfg.active_stage == "build"
    assert cfg.task == "## Task Context\nBuild it."
    assert cfg.worktree is True
    assert cfg.dry_run is True


@pytest.mark.parametrize(
    "stage",
    ["triage", "spec", "review", "retro", "refactor-plan", "refactor-review"],
)
def test_resolve_stage_config_unconfigured_fallback_is_read_only(
    tmp_path: Path, stage: str
) -> None:
    """The unconfigured fallback marks read-only stages read-only and sets active stage."""
    cfg = resolve_stage_config(
        FactoryConfig(),
        stage,
        tmp_path,
        task_context_md="context",
        worktree=False,
        dry_run=False,
    )

    assert cfg.active_stage == stage
    assert cfg.agent.read_only is True
    assert cfg.task == "context"


@pytest.mark.parametrize("stage", ["build", "refactor-apply"])
def test_resolve_stage_config_unconfigured_fallback_is_writable(
    tmp_path: Path, stage: str
) -> None:
    """The fallback keeps mutating stages writable."""
    cfg = resolve_stage_config(
        FactoryConfig(),
        stage,
        tmp_path,
        task_context_md="context",
        worktree=True,
        dry_run=False,
    )

    assert cfg.active_stage == stage
    assert cfg.agent.read_only is False
    assert cfg.worktree is True


def test_resolve_stage_config_fleet_uses_central_stage(tmp_path: Path) -> None:
    """The fleet branch resolves through `resolve_repo_stage` with central governance."""
    fleet_cfg = FactoryConfig(
        task="central",
        stages={"build": StageConfig(worktree=True)},
    )

    cfg = resolve_stage_config(
        fleet_cfg,
        "build",
        tmp_path,
        task_context_md="## Task Context\nFleet task",
        worktree=True,
        dry_run=True,
        fleet_config=fleet_cfg,
    )

    assert cfg.active_stage == "build"
    assert cfg.task == "## Task Context\nFleet task"
    assert cfg.worktree is True
    assert cfg.dry_run is True


@pytest.mark.parametrize(
    "stage",
    ["triage", "spec", "review", "retro", "refactor-plan", "refactor-review"],
)
def test_resolve_stage_config_fleet_fallback_sets_active_stage(
    tmp_path: Path, stage: str
) -> None:
    """Fleet fallback for an unconfigured read-only stage marks it read-only and active."""
    fleet_cfg = FactoryConfig()

    cfg = resolve_stage_config(
        fleet_cfg,
        stage,
        tmp_path,
        task_context_md="context",
        worktree=True,
        dry_run=False,
        fleet_config=fleet_cfg,
    )

    assert cfg.active_stage == stage
    assert cfg.agent.read_only is True


def test_resolve_stage_config_applies_budget_overrides_last(tmp_path: Path) -> None:
    """CLI budget caps override the resolved stage budget."""
    cfg = resolve_stage_config(
        FactoryConfig(stages={"build": StageConfig()}),
        "build",
        tmp_path,
        task_context_md="context",
        worktree=False,
        dry_run=False,
        max_tokens=123,
        max_cost=1.25,
        max_turns=7,
    )

    assert cfg.budget.max_tokens_per_run == 123
    assert cfg.budget.max_cost_usd == 1.25
    assert cfg.budget.max_turns == 7


def test_stage_config_does_not_import_loop() -> None:
    """`stage_config` must stay below `loop` in the dependency direction."""
    tree = ast.parse(STAGE_CONFIG_PATH.read_text(encoding="utf-8"))
    imported_modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }

    assert "loop" not in imported_modules
    assert "acp_factory.runner.loop" not in imported_modules
    assert not any(module.endswith(".loop") for module in imported_modules)

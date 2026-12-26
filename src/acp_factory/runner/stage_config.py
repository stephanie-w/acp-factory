"""Pure `FactoryConfig` stage resolution for GitHub issue dispatch."""

from __future__ import annotations

from pathlib import Path

from ..config import DEFAULT_READ_ONLY_STAGES, FactoryConfig


def resolve_stage_config(
    base_cfg: FactoryConfig,
    stage: str,
    workspace: Path,
    *,
    task_context_md: str,
    worktree: bool,
    dry_run: bool,
    fleet_config: FactoryConfig | None = None,
    max_tokens: int | None = None,
    max_cost: float | None = None,
    max_turns: int | None = None,
    suppress_reads: bool | None = None,
) -> FactoryConfig:
    """Resolve the effective `FactoryConfig` for one issue stage.

    Collapses the fleet (`resolve_repo_stage`), configured-stage, and
    unconfigured-fallback paths into a single resolver, then applies the
    optional CLI budget overrides last.

    Args:
        base_cfg: The discovered configuration for the workspace.
        stage: The stage to resolve.
        workspace: The resolved workspace root.
        task_context_md: The issue context injected into the stage prompt.
        worktree: Whether the stage runs in an issue worktree.
        dry_run: Whether the run is a dry run.
        fleet_config: The central fleet config, when running in fleet mode.
        max_tokens: Optional token cap override.
        max_cost: Optional cost cap override.
        max_turns: Optional turn cap override.
        suppress_reads: Optional live terminal read-suppression override.

    Returns:
        The resolved configuration for the stage.
    """
    if fleet_config is not None:
        # Fleet mode: resolve the stage from the central governance config,
        # overlaying the target repository's own `pre`/`[checks.*]`.
        cfg = fleet_config.resolve_repo_stage(
            stage,
            workspace,
            workspace=workspace,
            task=task_context_md,
        )
        cfg = cfg.with_overrides(worktree=worktree, dry_run=dry_run)
        if stage not in cfg.stages:
            cfg.active_stage = stage
    elif stage in base_cfg.stages:
        cfg = base_cfg.with_overrides(
            stage=stage,
            workspace=workspace,
            task=task_context_md,
            worktree=worktree,
            dry_run=dry_run,
        )
    else:
        cfg = base_cfg.with_overrides(
            workspace=workspace,
            task=task_context_md,
            read_only=(stage in DEFAULT_READ_ONLY_STAGES),
            worktree=worktree,
            dry_run=dry_run,
        )
        cfg.active_stage = stage

    if suppress_reads is not None:
        cfg = cfg.with_overrides(suppress_reads=suppress_reads)

    if max_tokens is not None or max_cost is not None or max_turns is not None:
        cfg = cfg.with_overrides(
            max_tokens=max_tokens, max_cost=max_cost, max_turns=max_turns
        )

    return cfg

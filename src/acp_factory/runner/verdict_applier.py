"""Post-run verdict application for GitHub issue stages behind a GitHub-adapter seam."""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from ..config import FactoryConfig, FlowConfig, StageCapabilities
from ..github import (
    build_dry_run_gh_plan,
    build_issue_pr_body,
)
from ..history import list_run_history, summarize_issue_lifecycle
from ..task import (
    LABEL_BUILD,
    LABEL_NEEDS_HUMAN,
    MAX_DIRTY_BOUNCES,
    TaskContext,
    format_cost_usd,
    parse_dirty_bounces,
    parse_factory_meta,
    render_budget_escalation,
    render_diff_blast_radius_escalation,
    replace_dirty_worktree_note,
    set_attribution_banner,
    set_factory_meta,
    strip_factory_findings,
)
from ..ui.display import FactoryDisplay, _safe_markup
from ..verdict import (
    BranchReport,
    StageVerdict,
    _stage_slug_from_label,
    aggregate_branch_responses,
    parse_stage_verdict,
)
from .checks import CheckResult
from .integrity import ReviewSnapshot, check_review_integrity
from .orchestrator import FactoryRunOutcome
from .worktree import WorktreeManager

logger = logging.getLogger(__name__)


class IssueGitHubAdapter(Protocol):
    """Narrow seam around the GitHub mutations used to apply a stage outcome."""

    async def fetch_issue(
        self,
        issue_number: int,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> TaskContext:
        """Fetch the issue being processed."""
        ...

    async def update_issue_factory_block(
        self,
        task: TaskContext,
        new_factory_block: str,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> str:
        """Update the managed factory block on the issue body."""
        ...

    async def transition_issue_label(
        self,
        task: TaskContext,
        target_label: str,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> list[str]:
        """Replace the issue's factory stage label with `target_label`."""
        ...

    async def push_and_create_or_update_pr(
        self,
        task: TaskContext,
        *,
        pr_body: str,
        cwd: Path,
        repo_slug: str | None = None,
        base_branch: str | None = None,
    ) -> str:
        """Push the issue branch and create or update its pull request."""
        ...

    async def update_pr_review_section(
        self,
        task: TaskContext,
        review_report: str,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> str:
        """Splice a review report into the existing pull request body."""
        ...


def stage_response_text(outcome: FactoryRunOutcome) -> str:
    """Return the aggregated branch response, or the single response for unbranched runs."""
    if outcome.branch_outcomes:
        return aggregate_branch_responses(
            [
                BranchReport(
                    name=branch.name,
                    title=branch.title,
                    response_text=branch.last_response_text,
                )
                for branch in outcome.branch_outcomes
            ]
        ).combined_response
    return outcome.last_response_text


def dirty_worktree_bounce_label(flow: FlowConfig, stage: str) -> str:
    """Return the revision target label for a review stage when the worktree is dirty."""
    stage_transitions = flow.transitions.get(stage, {})
    for token in ("REVISION_NEEDED", "DEFAULT"):
        transition = stage_transitions.get(token)
        if transition is not None and transition.block_mode == "findings":
            return transition.label
    for transition in stage_transitions.values():
        if transition.block_mode == "findings":
            return transition.label
    return LABEL_BUILD


async def apply_orchestrator_stage(
    *,
    task: TaskContext,
    stage: str,
    flow: FlowConfig,
    workspace: Path,
    issue_number: int,
    repo_slug: str | None,
    repo_label: str,
    dry_run: bool,
    runs_dir: Path,
    display: FactoryDisplay,
    github: IssueGitHubAdapter,
) -> FactoryRunOutcome:
    """Apply an orchestrator-only stage without spawning an ACP agent."""
    start_time = time.monotonic()
    display.show_phase_banner(
        f"[{repo_label}] Issue #{issue_number}: {task.title} (Stage: {stage})",
        style="green",
    )
    verdict = parse_stage_verdict(
        stage,
        "",
        current_factory_block=task.factory_block,
        flow=flow,
    )
    if not verdict.summary:
        verdict.summary = (
            f"Cleaned up worktree for Issue #{issue_number} and set {verdict.target_label}."
            if verdict.action == "cleanup_worktree"
            else f"Completed orchestrator stage '{stage}' -> {verdict.target_label}."
        )
    if dry_run:
        plan = build_dry_run_gh_plan(
            task,
            verdict,
            workspace=workspace,
            runs_dir=runs_dir,
        )
        display.show_dry_run_plan(plan)
        duration = max(0.0, time.monotonic() - start_time)
        return FactoryRunOutcome(
            succeeded=True,
            exit_code=0,
            attempts_used=1,
            total_duration_seconds=duration,
            stage_verdict=verdict,
            dry_run_plan=plan,
        )

    if verdict.action == "cleanup_worktree":
        await WorktreeManager.remove_issue_worktree(workspace, issue_number)
    await github.transition_issue_label(
        task, verdict.target_label, cwd=workspace, repo_slug=repo_slug
    )
    duration = max(0.0, time.monotonic() - start_time)
    display.show_final_summary(
        succeeded=True,
        attempts_used=1,
        max_attempts=1,
        total_duration=duration,
    )
    if verdict.action == "cleanup_worktree":
        try:
            records = list_run_history(workspace, runs_dir=runs_dir)
        except Exception as exc:
            logger.warning(
                "Failed to read local run history for Issue #%s: %s", issue_number, exc
            )
            records = []
        try:
            summary = summarize_issue_lifecycle(
                records,
                issue_number=issue_number,
                repo_slug=repo_slug,
                factory_block=task.factory_block,
            )
            if summary is not None:
                display.show_issue_lifecycle_summary(summary)
        except Exception as exc:
            logger.warning(
                "Failed to render issue lifecycle summary for Issue #%s: %s",
                issue_number,
                exc,
            )
    return FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=duration,
        stage_verdict=verdict,
    )


async def apply_dirty_worktree_abort(
    *,
    task: TaskContext,
    stage: str,
    flow: FlowConfig,
    workspace: Path,
    repo_slug: str | None,
    dry_run: bool,
    failure_reason: str,
    github: IssueGitHubAdapter,
    dirty_files: Sequence[str] = (),
    max_dirty_bounces: int = MAX_DIRTY_BOUNCES,
) -> FactoryRunOutcome:
    """Return a dirty-worktree abort, bouncing or escalating to human review.

    Consecutive dirty aborts are counted in `<!-- factory:meta dirty_bounces=... -->`.
    The first abort bounces to the flow's revision label with the dirty paths,
    while reaching `max_dirty_bounces` escalates to `factory:needs-human` so an
    externally-dirtied worktree cannot loop forever between builder and review.
    """
    new_bounces = parse_dirty_bounces(parse_factory_meta(task.factory_block)) + 1
    escalated = new_bounces >= max_dirty_bounces
    target_label = (
        LABEL_NEEDS_HUMAN if escalated else dirty_worktree_bounce_label(flow, stage)
    )
    stage_slug = "needs-human" if escalated else _stage_slug_from_label(target_label)
    updated_block = replace_dirty_worktree_note(
        task.factory_block,
        dirty_files=dirty_files,
        bounce_count=new_bounces,
        max_bounces=max_dirty_bounces,
        escalated=escalated,
    )
    updated_block = set_factory_meta(
        updated_block,
        stage=stage_slug,
        dirty_bounces=str(new_bounces),
    )
    verdict = StageVerdict(
        stage=stage,
        status="needs_human" if escalated else "dirty_worktree",
        target_label=target_label,
        updated_factory_block=updated_block,
        summary=failure_reason,
    )
    if not dry_run:
        await github.update_issue_factory_block(
            task, updated_block, cwd=workspace, repo_slug=repo_slug
        )
        await github.transition_issue_label(
            task, target_label, cwd=workspace, repo_slug=repo_slug
        )
    return FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=0,
        total_duration_seconds=0.0,
        failure_reason=failure_reason,
        stage_verdict=verdict,
    )


def _oscillation_kind(matched_round: int, seen_trees: Sequence[str]) -> str:
    """Classify a repeated tree match as a no-op retry or an A/B oscillation."""
    return "no-op retry" if matched_round == len(seen_trees) else "oscillation"


async def apply_oscillation_abort(
    *,
    task: TaskContext,
    stage: str,
    workspace: Path,
    repo_slug: str | None,
    dry_run: bool,
    failure_reason: str,
    github: IssueGitHubAdapter,
    head_sha: str,
    tree_sha: str,
    matched_round: int,
    seen_trees: Sequence[str],
    display: FactoryDisplay | None = None,
    runs_dir: Path | None = None,
    base_branch: str | None = None,
) -> FactoryRunOutcome:
    """Escalate a repeated rejected Git tree before spawning another reviewer.

    A repeat matching the most recently recorded tree is a no-op retry; a repeat
    matching an earlier entry is an A -> B -> A oscillation. Both escalate to
    `factory:needs-human` with zero reviewer tokens.
    """
    kind = _oscillation_kind(matched_round, seen_trees)
    section = (
        "## Review Oscillation Escalation\n"
        f"Detected a {kind}: pre-review commit `{head_sha}` has Git tree `{tree_sha}`, "
        f"which matches the previously rejected tree from Round {matched_round}. "
        "The reviewer was not spawned; a human must decide how to proceed."
    )
    base = strip_factory_findings(task.factory_block).strip()
    updated_block = set_factory_meta(
        f"{base}\n\n{section}".strip(),
        stage="needs-human",
    )
    verdict = StageVerdict(
        stage=stage,
        status="needs_human",
        target_label=LABEL_NEEDS_HUMAN,
        updated_factory_block=updated_block,
        summary=failure_reason,
    )
    if dry_run:
        plan = build_dry_run_gh_plan(
            task,
            verdict,
            workspace=workspace,
            runs_dir=runs_dir,
            base_branch=base_branch,
        )
        ui = display or FactoryDisplay()
        ui.show_dry_run_plan(plan)
        return FactoryRunOutcome(
            succeeded=False,
            exit_code=1,
            attempts_used=0,
            total_duration_seconds=0.0,
            failure_reason=failure_reason,
            stage_verdict=verdict,
            dry_run_plan=plan,
        )
    await github.update_issue_factory_block(
        task, updated_block, cwd=workspace, repo_slug=repo_slug
    )
    await github.transition_issue_label(
        task, LABEL_NEEDS_HUMAN, cwd=workspace, repo_slug=repo_slug
    )
    return FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=0,
        total_duration_seconds=0.0,
        failure_reason=failure_reason,
        stage_verdict=verdict,
    )


def _last_failed_diff_blast_radius_check(
    outcome: FactoryRunOutcome,
) -> CheckResult | None:
    """Return the final failed diff-blast-radius check, if the last attempt ended on it."""
    if not outcome.check_history or not outcome.check_history[-1]:
        return None
    last_check = outcome.check_history[-1][-1]
    if last_check.name == "diff-blast-radius" and not last_check.passed:
        return last_check
    return None


async def apply_stage_outcome(
    *,
    task: TaskContext,
    stage: str,
    flow_name: str,
    flow: FlowConfig,
    outcome: FactoryRunOutcome,
    caps: StageCapabilities,
    cfg: FactoryConfig,
    base_cfg: FactoryConfig,
    workspace: Path,
    issue_number: int,
    repo_slug: str | None,
    dry_run: bool,
    display: FactoryDisplay,
    github: IssueGitHubAdapter,
    pre_review_sha: str | None,
    review_snapshot: ReviewSnapshot | None,
    review_wt_path: Path | None,
) -> FactoryRunOutcome:
    """Apply failure escalation and success verdicts to GitHub and local worktree state."""
    if not outcome.succeeded:
        if outcome.is_provider_deferred:
            kind = (
                str(outcome.failure_kind)
                if outcome.failure_kind is not None
                else "provider_deferred"
            )
            reason = outcome.failure_reason or "Provider deferred"
            logger.warning(
                "Provider deferral (%s) for Issue #%s; preserving current "
                "factory:* label: %s",
                kind,
                issue_number,
                reason,
            )
            display.console.print(
                f"[bold yellow]Provider deferral ({_safe_markup(kind)}) for "
                f"Issue #{issue_number}: {_safe_markup(reason)}.[/bold yellow] "
                "Current factory:* label was left unchanged for the next run."
            )
            return outcome
        if outcome.budget_breached:
            escalation = render_budget_escalation(
                reason=outcome.failure_reason or "Budget cap breached",
                total_tokens=outcome.usage.tokens,
                total_cost_usd=outcome.usage.cost_usd,
                turns_used=outcome.usage.turns,
            )
            escalated_block = (
                f"{strip_factory_findings(task.factory_block).strip()}\n\n{escalation}"
            ).strip()
            escalated_block = set_factory_meta(
                escalated_block,
                stage="needs-human",
                tokens=str(outcome.usage.tokens),
                cost=format_cost_usd(outcome.usage.cost_usd),
                turns=str(outcome.usage.turns),
            )
            escalated_block = set_attribution_banner(
                escalated_block, stage=stage, agent=cfg.agent.name
            )
            if dry_run:
                fail_verdict = StageVerdict(
                    stage=stage,
                    status="budget_breached",
                    target_label=LABEL_NEEDS_HUMAN,
                    updated_factory_block=escalated_block,
                    summary=outcome.failure_reason or "Budget cap breached",
                )
                plan = build_dry_run_gh_plan(
                    task,
                    fail_verdict,
                    workspace=workspace,
                    run_dir=outcome.run_dir,
                    runs_dir=base_cfg.resolve_runs_dir(workspace),
                    base_branch=cfg.base_branch,
                )
                outcome.dry_run_plan = plan
                display.show_dry_run_plan(plan)
            else:
                await github.update_issue_factory_block(
                    task,
                    escalated_block,
                    cwd=workspace,
                    repo_slug=repo_slug,
                )
                await github.transition_issue_label(
                    task, LABEL_NEEDS_HUMAN, cwd=workspace, repo_slug=repo_slug
                )
            return outcome
        diff_blast_check = _last_failed_diff_blast_radius_check(outcome)
        if diff_blast_check is not None:
            details = (
                diff_blast_check.truncated_output.strip()
                or diff_blast_check.raw_output.strip()
            )
            escalation = render_diff_blast_radius_escalation(
                reason=outcome.failure_reason or "Diff blast-radius limit exceeded",
                details=details,
            )
            escalated_block = (
                f"{strip_factory_findings(task.factory_block).strip()}\n\n{escalation}"
            ).strip()
            escalated_block = set_factory_meta(
                escalated_block,
                stage="needs-human",
                tokens=str(outcome.usage.tokens),
                cost=format_cost_usd(outcome.usage.cost_usd),
                turns=str(outcome.usage.turns),
            )
            escalated_block = set_attribution_banner(
                escalated_block, stage=stage, agent=cfg.agent.name
            )
            if dry_run:
                fail_verdict = StageVerdict(
                    stage=stage,
                    status="diff_blast_radius",
                    target_label=LABEL_NEEDS_HUMAN,
                    updated_factory_block=escalated_block,
                    summary=outcome.failure_reason
                    or "Diff blast-radius limit exceeded",
                )
                plan = build_dry_run_gh_plan(
                    task,
                    fail_verdict,
                    workspace=workspace,
                    run_dir=outcome.run_dir,
                    runs_dir=base_cfg.resolve_runs_dir(workspace),
                    base_branch=cfg.base_branch,
                )
                outcome.dry_run_plan = plan
                display.show_dry_run_plan(plan)
            else:
                await github.update_issue_factory_block(
                    task,
                    escalated_block,
                    cwd=workspace,
                    repo_slug=repo_slug,
                )
                await github.transition_issue_label(
                    task, LABEL_NEEDS_HUMAN, cwd=workspace, repo_slug=repo_slug
                )
            return outcome
        if dry_run:
            fail_verdict = StageVerdict(
                stage=stage,
                status="failed",
                target_label=LABEL_NEEDS_HUMAN,
                updated_factory_block=task.factory_block,
                summary=outcome.failure_reason or "Stage failed",
            )
            plan = build_dry_run_gh_plan(
                task,
                fail_verdict,
                workspace=workspace,
                run_dir=outcome.run_dir,
                runs_dir=base_cfg.resolve_runs_dir(workspace),
                base_branch=cfg.base_branch,
            )
            outcome.dry_run_plan = plan
            display.show_dry_run_plan(plan)
        else:
            await github.transition_issue_label(
                task, LABEL_NEEDS_HUMAN, cwd=workspace, repo_slug=repo_slug
            )
        return outcome

    verdict = parse_stage_verdict(
        stage,
        stage_response_text(outcome),
        current_factory_block=task.factory_block,
        reviewed_sha=pre_review_sha,
        reviewed_tree=(
            review_snapshot.tree_sha or None if review_snapshot is not None else None
        ),
        max_review_rounds=(
            base_cfg.effective_max_review_rounds if flow_name == "pr" else None
        ),
        flow=flow,
    )
    outcome.stage_verdict = verdict

    # Pre-publish integrity guard: HEAD must be unchanged and the tree clean since review start
    if (
        caps.require_clean_worktree
        and verdict.publish_pr
        and review_snapshot is not None
        and pre_review_sha
        and review_wt_path
    ):
        drift = await check_review_integrity(review_snapshot)
        if drift is not None:
            verdict = drift.to_stage_verdict(
                stage=stage, factory_block=task.factory_block
            )
            outcome.stage_verdict = verdict

    # Persist cumulative budget usage (and non-default flow name) into factory meta so
    # totals and flow provenance survive across stage transitions.
    meta_updates: dict[str, str] = {
        "tokens": str(outcome.usage.tokens),
        "cost": format_cost_usd(outcome.usage.cost_usd),
        "turns": str(outcome.usage.turns),
    }
    if flow_name != "pr":
        meta_updates["flow"] = flow_name
    if caps.require_clean_worktree:
        # A successful review means the pre-review clean check passed; a later
        # unrelated dirty abort must start its consecutive counter fresh.
        meta_updates["dirty_bounces"] = ""
    verdict.updated_factory_block = set_factory_meta(
        verdict.updated_factory_block or task.factory_block,
        **meta_updates,
    )
    verdict.updated_factory_block = set_attribution_banner(
        verdict.updated_factory_block,
        stage=stage,
        agent=cfg.agent.name,
    )
    # Review findings live on the PR so the Issue stays focused on the spec + meta.
    # Stripping also removes stale fallback findings written before a PR existed.
    if task.pr_url and verdict.review_report.strip():
        verdict.updated_factory_block = strip_factory_findings(
            verdict.updated_factory_block
        )
    outcome.stage_verdict = verdict

    if dry_run:
        plan = build_dry_run_gh_plan(
            task,
            verdict,
            workspace=workspace,
            run_dir=outcome.run_dir,
            runs_dir=base_cfg.resolve_runs_dir(workspace),
            reviewed_sha=pre_review_sha,
            base_branch=cfg.base_branch,
        )
        outcome.dry_run_plan = plan
        display.show_dry_run_plan(plan)
        return outcome

    if verdict.updated_factory_block and (
        verdict.updated_factory_block != task.factory_block
    ):
        await github.update_issue_factory_block(
            task,
            verdict.updated_factory_block,
            cwd=workspace,
            repo_slug=repo_slug,
        )

    if verdict.action == "publish_pr" or verdict.publish_pr:
        wt_cwd = outcome.preserved_worktree or WorktreeManager.issue_worktree_path(
            workspace, issue_number
        )
        pr_cwd = wt_cwd if wt_cwd.exists() else workspace
        pr_body = build_issue_pr_body(task, verdict, reviewed_sha=pre_review_sha)
        await github.push_and_create_or_update_pr(
            task,
            pr_body=pr_body,
            cwd=pr_cwd,
            repo_slug=repo_slug,
            base_branch=cfg.base_branch,
        )
    elif task.pr_url and verdict.review_report.strip():
        # No push needed this round: splice the fresh report into the existing PR body.
        await github.update_pr_review_section(
            task,
            verdict.review_report,
            cwd=workspace,
            repo_slug=repo_slug,
        )

    if verdict.action == "cleanup_worktree":
        await WorktreeManager.remove_issue_worktree(workspace, issue_number)

    await github.transition_issue_label(
        task, verdict.target_label, cwd=workspace, repo_slug=repo_slug
    )
    return outcome

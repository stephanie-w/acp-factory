"""Unit and seam tests for post-run verdict application behind the GitHub-adapter seam."""

from __future__ import annotations

import ast
import json
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from rich.console import Console

from acp_factory.acp.events import UsageTotals
from acp_factory.config import FactoryConfig, FlowConfig, TransitionConfig
from acp_factory.runner.checks import CheckResult
from acp_factory.runner.integrity import ReviewSnapshot
from acp_factory.runner.loop import run_issue_stage
from acp_factory.runner.orchestrator import FactoryRunOutcome
from acp_factory.runner.verdict_applier import (
    apply_dirty_worktree_abort,
    apply_orchestrator_stage,
    apply_stage_outcome,
)
from acp_factory.task import (
    LABEL_BUILD,
    LABEL_COMPLETED,
    LABEL_NEEDS_HUMAN,
    LABEL_PR_READY,
    LABEL_SPEC,
    LABEL_SPEC_READY,
    TaskContext,
    parse_factory_meta,
    parse_seen_trees,
    render_diff_blast_radius_escalation,
    set_factory_meta,
)
from acp_factory.ui.display import FactoryDisplay

VERDICT_APPLIER_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "acp_factory"
    / "runner"
    / "verdict_applier.py"
)


class _FakeGitHubAdapter:
    """In-memory GitHub adapter recording mutations without any CLI calls."""

    def __init__(self, task: TaskContext | None = None) -> None:
        self.task = task
        self.fetched: list[int] = []
        self.updated_blocks: list[str] = []
        self.transitions: list[str] = []
        self.pushed_prs: list[str] = []
        self.pushed_pr_bases: list[str | None] = []
        self.review_sections: list[str] = []

    async def fetch_issue(
        self,
        issue_number: int,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> TaskContext:
        self.fetched.append(issue_number)
        assert self.task is not None
        return self.task

    async def update_issue_factory_block(
        self,
        task: TaskContext,
        new_factory_block: str,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> str:
        self.updated_blocks.append(new_factory_block)
        return new_factory_block

    async def transition_issue_label(
        self,
        task: TaskContext,
        target_label: str,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> list[str]:
        self.transitions.append(target_label)
        return [*task.labels, target_label]

    async def push_and_create_or_update_pr(
        self,
        task: TaskContext,
        *,
        pr_body: str,
        cwd: Path,
        repo_slug: str | None = None,
        base_branch: str | None = None,
    ) -> str:
        self.pushed_prs.append(pr_body)
        self.pushed_pr_bases.append(base_branch)
        return "https://example.test/pr/1"

    async def update_pr_review_section(
        self,
        task: TaskContext,
        review_report: str,
        *,
        cwd: Path,
        repo_slug: str | None = None,
    ) -> str:
        self.review_sections.append(review_report)
        return review_report


def _success(response: str) -> FactoryRunOutcome:
    return FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.1,
        last_response_text=response,
    )


async def test_apply_orchestrator_stage_live_transitions_and_cleans_worktree(
    tmp_path: Path,
) -> None:
    """Live orchestrator stages remove the worktree and transition the label."""
    task = TaskContext(
        issue_number=9, title="Cleanup", labels=["factory:review", LABEL_BUILD]
    )
    fake = _FakeGitHubAdapter(task)
    flow = FactoryConfig().get_flow("pr")

    with patch(
        "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
        new=AsyncMock(return_value=True),
    ) as mock_remove:
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=flow,
            workspace=tmp_path,
            issue_number=9,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=False,
            runs_dir=tmp_path / "runs",
            display=FactoryDisplay(),
            github=fake,
        )

    assert outcome.succeeded is True
    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.target_label == LABEL_COMPLETED
    assert fake.transitions == [LABEL_COMPLETED]
    mock_remove.assert_awaited_once_with(tmp_path, 9)


async def test_apply_orchestrator_stage_dry_run_plans_without_mutation(
    tmp_path: Path,
) -> None:
    """Dry-run orchestrator stages return a plan without mutating GitHub or worktrees."""
    task = TaskContext(issue_number=10, title="Cleanup", labels=[LABEL_BUILD])
    fake = _FakeGitHubAdapter(task)

    with patch(
        "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
        new=AsyncMock(return_value=True),
    ) as mock_remove:
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=FactoryConfig().get_flow("pr"),
            workspace=tmp_path,
            issue_number=10,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=True,
            runs_dir=tmp_path / "runs",
            display=FactoryDisplay(),
            github=fake,
        )

    assert outcome.dry_run_plan is not None
    assert fake.transitions == []
    mock_remove.assert_not_awaited()


async def test_apply_dirty_worktree_abort_bounces_to_findings_label(
    tmp_path: Path,
) -> None:
    """A dirty live review bounces with dirty paths and increments dirty_bounces."""
    task = TaskContext(
        issue_number=11,
        title="Review",
        labels=["factory:review"],
        factory_block="## Specification\n- Keep API.",
    )
    fake = _FakeGitHubAdapter(task)
    flow = FlowConfig(
        entry="review",
        transitions={
            "review": {
                "DEFAULT": TransitionConfig(
                    label=LABEL_BUILD,
                    action="update_issue_block",
                    block_mode="findings",
                )
            }
        },
    )

    outcome = await apply_dirty_worktree_abort(
        task=task,
        stage="review",
        flow=flow,
        workspace=tmp_path,
        repo_slug=None,
        dry_run=False,
        failure_reason="dirty",
        github=fake,
        dirty_files=(" M apm.lock.yaml",),
    )

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.failure_reason == "dirty"
    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.status == "dirty_worktree"
    assert outcome.stage_verdict.target_label == LABEL_BUILD
    assert fake.transitions == [LABEL_BUILD]
    assert len(fake.updated_blocks) == 1
    updated = fake.updated_blocks[0]
    assert "## Dirty Worktree Abort (Bounce 1/2)" in updated
    assert " M apm.lock.yaml" in updated
    assert "Commit or clean" in updated
    assert parse_factory_meta(updated)["dirty_bounces"] == "1"
    assert parse_factory_meta(updated)["stage"] == "build"


async def test_apply_dirty_worktree_abort_escalates_at_cap(
    tmp_path: Path,
) -> None:
    """A second consecutive dirty abort escalates to needs-human instead of bouncing."""
    task = TaskContext(
        issue_number=21,
        title="Review",
        labels=["factory:review"],
        factory_block=set_factory_meta(
            "## Specification\n- Keep API.", stage="review", dirty_bounces="1"
        ),
    )
    fake = _FakeGitHubAdapter(task)
    flow = FactoryConfig().get_flow("pr")

    outcome = await apply_dirty_worktree_abort(
        task=task,
        stage="review",
        flow=flow,
        workspace=tmp_path,
        repo_slug=None,
        dry_run=False,
        failure_reason="dirty again",
        github=fake,
        dirty_files=(" M apm.lock.yaml",),
    )

    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.status == "needs_human"
    assert outcome.stage_verdict.target_label == LABEL_NEEDS_HUMAN
    assert fake.transitions == [LABEL_NEEDS_HUMAN]
    assert len(fake.updated_blocks) == 1
    updated = fake.updated_blocks[0]
    assert "## Dirty Worktree Escalation" in updated
    assert "2/2" in updated
    assert "Human intervention" in updated
    assert " M apm.lock.yaml" in updated
    meta = parse_factory_meta(updated)
    assert meta["dirty_bounces"] == "2"
    assert meta["stage"] == "needs-human"


async def test_apply_dirty_worktree_abort_dry_run_does_not_transition(
    tmp_path: Path,
) -> None:
    """A dry-run dirty worktree reports failure without label or block mutation."""
    task = TaskContext(
        issue_number=12,
        title="Review",
        labels=["factory:review"],
        factory_block=set_factory_meta(
            "## Specification\n- Keep API.", stage="review", dirty_bounces="1"
        ),
    )
    fake = _FakeGitHubAdapter(task)

    outcome = await apply_dirty_worktree_abort(
        task=task,
        stage="review",
        flow=FactoryConfig().get_flow("pr"),
        workspace=tmp_path,
        repo_slug=None,
        dry_run=True,
        failure_reason="dirty",
        github=fake,
        dirty_files=(" M apm.lock.yaml",),
    )

    assert outcome.succeeded is False
    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.target_label == LABEL_NEEDS_HUMAN
    assert fake.transitions == []
    assert fake.updated_blocks == []


def _review_task_with_seen_trees(issue_number: int, seen_trees: str) -> TaskContext:
    return TaskContext(
        issue_number=issue_number,
        title="Review",
        labels=["factory:review"],
        factory_block=set_factory_meta(
            "## Specification\n- Keep API.",
            stage="review",
            review_round="2",
            last_reviewed_sha="sha-1",
            seen_trees=seen_trees,
            tokens="50",
        ),
    )


async def test_run_issue_stage_oscillation_aborts_noop_retry_before_review(
    tmp_path: Path,
) -> None:
    """A repeated latest tree (no-op retry) escalates before spawning the reviewer."""
    (tmp_path / ".worktrees" / "issue-31").mkdir(parents=True)
    task = _review_task_with_seen_trees(31, "tree-a,tree-b")
    fake = _FakeGitHubAdapter(task)

    with (
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(side_effect=AssertionError("reviewer must not be spawned")),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="sha-3"),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_tree_sha",
            new=AsyncMock(return_value="tree-b"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
    ):
        outcome = await run_issue_stage(tmp_path, 31, github=fake, offline=True)

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.attempts_used == 0
    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.status == "needs_human"
    assert outcome.stage_verdict.target_label == LABEL_NEEDS_HUMAN
    assert fake.transitions == [LABEL_NEEDS_HUMAN]
    updated = fake.updated_blocks[0]
    assert "## Review Oscillation Escalation" in updated
    assert "no-op retry" in updated
    assert "sha-3" in updated
    assert "tree-b" in updated
    assert "Round 2" in updated
    meta = parse_factory_meta(updated)
    assert meta["stage"] == "needs-human"
    assert parse_seen_trees(meta) == ("tree-a", "tree-b")
    assert meta["review_round"] == "2"
    assert meta["last_reviewed_sha"] == "sha-1"
    assert meta["tokens"] == "50"
    assert outcome.dry_run_plan is None


async def test_run_issue_stage_oscillation_aborts_a_b_a_dry_run(
    tmp_path: Path,
) -> None:
    """Reverting to an earlier rejected tree is an oscillation and dry-run mutates nothing."""
    (tmp_path / ".worktrees" / "issue-32").mkdir(parents=True)
    task = _review_task_with_seen_trees(32, "tree-a,tree-b")
    fake = _FakeGitHubAdapter(task)

    with (
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(side_effect=AssertionError("reviewer must not be spawned")),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="sha-3"),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_tree_sha",
            new=AsyncMock(return_value="tree-a"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
    ):
        outcome = await run_issue_stage(
            tmp_path,
            32,
            github=fake,
            dry_run=True,
            offline=True,
        )

    assert outcome.succeeded is False
    assert outcome.attempts_used == 0
    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.target_label == LABEL_NEEDS_HUMAN
    assert outcome.dry_run_plan is not None
    assert outcome.dry_run_plan.verdict_status == "needs_human"
    assert "oscillation" in outcome.dry_run_plan.updated_factory_block
    assert "Round 1" in outcome.dry_run_plan.updated_factory_block
    assert fake.transitions == []
    assert fake.updated_blocks == []


async def test_run_issue_stage_distinct_tree_advances_to_review(
    tmp_path: Path,
) -> None:
    """A never-seen tree proceeds into run_factory normally."""
    (tmp_path / ".worktrees" / "issue-33").mkdir(parents=True)
    task = _review_task_with_seen_trees(33, "tree-a")
    fake = _FakeGitHubAdapter(task)
    outcome = _success("### Findings\n- None.\n\nSTATUS: ACCEPTED")
    mock_run = AsyncMock(return_value=outcome)

    with (
        patch("acp_factory.runner.loop.run_factory", new=mock_run),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="sha-2"),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_tree_sha",
            new=AsyncMock(return_value="tree-b"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await run_issue_stage(tmp_path, 33, github=fake, offline=True)

    mock_run.assert_awaited_once()
    assert result.stage_verdict is not None
    assert result.stage_verdict.target_label == LABEL_PR_READY
    assert "seen_trees" not in parse_factory_meta(fake.updated_blocks[0])


async def test_run_issue_stage_dirty_repeated_tree_still_dirty_aborts(
    tmp_path: Path,
) -> None:
    """Dirty worktree handling takes precedence over oscillation detection."""
    (tmp_path / ".worktrees" / "issue-34").mkdir(parents=True)
    task = _review_task_with_seen_trees(34, "tree-a")
    fake = _FakeGitHubAdapter(task)

    with (
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(side_effect=AssertionError("reviewer must not be spawned")),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="sha-2"),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_tree_sha",
            new=AsyncMock(return_value="tree-a"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "acp_factory.runner.integrity.list_dirty_worktree_files",
            new=AsyncMock(return_value=(" M src/app.py",)),
        ),
    ):
        outcome = await run_issue_stage(tmp_path, 34, github=fake, offline=True)

    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.status == "dirty_worktree"
    assert fake.transitions == [LABEL_BUILD]
    assert "## Review Oscillation Escalation" not in fake.updated_blocks[0]
    assert "## Dirty Worktree Abort" in fake.updated_blocks[0]


async def test_apply_stage_outcome_success_updates_block_and_transitions(
    tmp_path: Path,
) -> None:
    """A successful spec run persists meta and transitions to `spec-ready`."""
    task = TaskContext(
        issue_number=13,
        title="Spec",
        labels=[LABEL_SPEC],
        factory_block="## Problem\nNeed it.",
    )
    fake = _FakeGitHubAdapter(task)
    outcome = _success("## Behavior\nReturn 200 OK.\nSTATUS: SPEC_READY")

    result = await apply_stage_outcome(
        task=task,
        stage="spec",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("spec"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=13,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result.stage_verdict is not None
    assert result.stage_verdict.target_label == LABEL_SPEC_READY
    assert fake.transitions == [LABEL_SPEC_READY]
    assert len(fake.updated_blocks) == 1
    assert "tokens=0" in fake.updated_blocks[0]


async def test_apply_stage_outcome_accepted_review_publishes_pr(
    tmp_path: Path,
) -> None:
    """An accepted review publishes the PR through the adapter and moves to pr-ready."""
    task = TaskContext(issue_number=14, title="Review", labels=["factory:review"])
    fake = _FakeGitHubAdapter(task)
    outcome = _success("### Findings\n- None.\n\nSTATUS: ACCEPTED")
    result = await apply_stage_outcome(
        task=task,
        stage="review",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("review"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=14,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result.stage_verdict is not None
    assert result.stage_verdict.target_label == LABEL_PR_READY
    assert len(fake.pushed_prs) == 1
    assert fake.transitions == [LABEL_PR_READY]


@pytest.mark.parametrize(
    ("base_branch", "expected"), [("develop", "develop"), (None, None)]
)
async def test_apply_stage_outcome_pr_base_branch(
    tmp_path: Path, base_branch: str | None, expected: str | None
) -> None:
    """AC-5/AC-3: configured base branches flow into PR publication."""
    task = TaskContext(issue_number=15, title="Review", labels=["factory:review"])
    fake = _FakeGitHubAdapter(task)
    outcome = _success("### Findings\n- None.\n\nSTATUS: ACCEPTED")

    await apply_stage_outcome(
        task=task,
        stage="review",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("review"),
        cfg=FactoryConfig(base_branch=base_branch),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=15,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert fake.pushed_pr_bases == [expected]


async def test_apply_stage_outcome_clean_review_clears_dirty_bounces(
    tmp_path: Path,
) -> None:
    """A successful clean review removes the consecutive dirty-bounce counter."""
    task = TaskContext(
        issue_number=27,
        title="Review",
        labels=["factory:review"],
        factory_block=set_factory_meta(
            "## Specification\n- Keep API.", stage="review", dirty_bounces="2"
        ),
    )
    fake = _FakeGitHubAdapter(task)

    result = await apply_stage_outcome(
        task=task,
        stage="review",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=_success("### Findings\n- None.\n\nSTATUS: ACCEPTED"),
        caps=FactoryConfig().stage_capabilities("review"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=27,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result.stage_verdict is not None
    assert len(fake.updated_blocks) == 1
    assert "dirty_bounces" not in parse_factory_meta(fake.updated_blocks[0])


async def test_apply_stage_outcome_non_review_preserves_dirty_bounces(
    tmp_path: Path,
) -> None:
    """Builder stages do not clear the dirty-bounce counter."""
    task = TaskContext(
        issue_number=28,
        title="Build",
        labels=[LABEL_BUILD],
        factory_block=set_factory_meta(
            "## Specification\n- Keep API.", stage="build", dirty_bounces="1"
        ),
    )
    fake = _FakeGitHubAdapter(task)

    result = await apply_stage_outcome(
        task=task,
        stage="build",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=_success("Implementation complete.\nSTATUS: READY"),
        caps=FactoryConfig().stage_capabilities("build"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=28,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result.stage_verdict is not None
    assert len(fake.updated_blocks) == 1
    assert parse_factory_meta(fake.updated_blocks[0])["dirty_bounces"] == "1"


async def test_apply_stage_outcome_review_revision_updates_pr_section(
    tmp_path: Path,
) -> None:
    """A non-publish review splices its report into the existing PR body."""
    task = TaskContext(
        issue_number=15,
        title="Review",
        labels=["factory:review"],
        pr_url="https://github.com/acme/repo/pull/15",
    )
    fake = _FakeGitHubAdapter(task)
    outcome = _success("### Findings\n- Fix null guard.\n\nSTATUS: REVISION_NEEDED")

    result = await apply_stage_outcome(
        task=task,
        stage="review",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("review"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=15,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result.stage_verdict is not None
    assert result.stage_verdict.target_label == LABEL_BUILD
    assert fake.pushed_prs == []
    assert len(fake.review_sections) == 1
    assert "Fix null guard." in fake.review_sections[0]
    assert fake.transitions == [LABEL_BUILD]


async def test_apply_stage_outcome_review_integrity_drift_blocks_publish(
    tmp_path: Path,
) -> None:
    """Pre-publish drift projects a needs-human verdict instead of publishing."""
    task = TaskContext(issue_number=16, title="Review", labels=["factory:review"])
    fake = _FakeGitHubAdapter(task)
    outcome = _success("### Findings\n- None.\n\nSTATUS: ACCEPTED")
    snapshot = ReviewSnapshot(path=tmp_path, head_sha="pre-sha", clean=True)

    with (
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="post-sha"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await apply_stage_outcome(
            task=task,
            stage="review",
            flow_name="pr",
            flow=FactoryConfig().get_flow("pr"),
            outcome=outcome,
            caps=FactoryConfig().stage_capabilities("review"),
            cfg=FactoryConfig(),
            base_cfg=FactoryConfig(),
            workspace=tmp_path,
            issue_number=16,
            repo_slug=None,
            dry_run=False,
            display=FactoryDisplay(),
            github=fake,
            pre_review_sha="pre-sha",
            review_snapshot=snapshot,
            review_wt_path=tmp_path,
        )

    assert result.stage_verdict is not None
    assert result.stage_verdict.target_label == LABEL_NEEDS_HUMAN
    assert fake.pushed_prs == []
    assert fake.transitions == [LABEL_NEEDS_HUMAN]
    assert any("Publish Integrity Failure" in block for block in fake.updated_blocks)


async def test_apply_stage_outcome_budget_breach_escalates(
    tmp_path: Path,
) -> None:
    """Budget breaches persist escalation meta and transition to needs-human."""
    task = TaskContext(
        issue_number=17,
        title="Budget",
        labels=[LABEL_BUILD],
        factory_block="## Problem\nRunaway.",
    )
    fake = _FakeGitHubAdapter(task)
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=2,
        total_duration_seconds=1.0,
        failure_reason="Budget cap breached",
        budget_breached=True,
        usage=UsageTotals(tokens=100, cost_usd=0.5, turns=2),
    )

    result = await apply_stage_outcome(
        task=task,
        stage="build",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("build"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=17,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result is outcome
    assert fake.transitions == [LABEL_NEEDS_HUMAN]
    assert len(fake.updated_blocks) == 1
    updated = fake.updated_blocks[0]
    assert "## Budget Escalation" in updated
    meta = parse_factory_meta(updated)
    assert meta["stage"] == "needs-human"
    assert meta["tokens"] == "100"


async def test_apply_stage_outcome_generic_failure_transitions_needs_human(
    tmp_path: Path,
) -> None:
    """Generic failures transition to needs-human without editing the block."""
    task = TaskContext(issue_number=18, title="Failure", labels=[LABEL_BUILD])
    fake = _FakeGitHubAdapter(task)
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=1,
        total_duration_seconds=0.1,
        failure_reason="Agent crashed",
    )

    result = await apply_stage_outcome(
        task=task,
        stage="build",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("build"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=18,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result is outcome
    assert fake.updated_blocks == []
    assert fake.transitions == [LABEL_NEEDS_HUMAN]


async def test_apply_stage_outcome_dry_run_returns_plan_without_mutation(
    tmp_path: Path,
) -> None:
    """Dry-run success produces a plan and performs no GitHub mutations."""
    task = TaskContext(issue_number=19, title="Spec", labels=[LABEL_SPEC])
    fake = _FakeGitHubAdapter(task)
    outcome = _success("## Behavior\nReturn 200 OK.\nSTATUS: SPEC_READY")

    result = await apply_stage_outcome(
        task=task,
        stage="spec",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("spec"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=19,
        repo_slug=None,
        dry_run=True,
        display=FactoryDisplay(),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result.dry_run_plan is not None
    assert fake.updated_blocks == []
    assert fake.transitions == []


async def test_run_issue_stage_dispatches_through_injected_adapter(
    tmp_path: Path,
) -> None:
    """`run_issue_stage(github=...)` dispatches without patching GitHub functions."""
    task = TaskContext(
        issue_number=20,
        title="Dispatch",
        labels=[LABEL_SPEC],
    )
    fake = _FakeGitHubAdapter(task)
    outcome = _success("## Behavior\nReturn 200 OK.\nSTATUS: SPEC_READY")

    with patch(
        "acp_factory.runner.loop.run_factory",
        new=AsyncMock(return_value=outcome),
    ):
        result = await run_issue_stage(
            tmp_path,
            20,
            github=fake,
            offline=True,
        )

    assert result.stage_verdict is not None
    assert result.stage_verdict.target_label == LABEL_SPEC_READY
    assert fake.fetched == [20]
    assert fake.transitions == [LABEL_SPEC_READY]
    assert len(fake.updated_blocks) == 1


@pytest.mark.parametrize("module_name", ["verdict_applier", "stage_config"])
def test_extracted_modules_do_not_import_loop(module_name: str) -> None:
    """Neither extracted seam may import the dispatcher back (acyclic direction)."""
    path = VERDICT_APPLIER_PATH.parent / f"{module_name}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported_modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }

    assert "loop" not in imported_modules
    assert "acp_factory.runner.loop" not in imported_modules
    assert not any(module.endswith(".loop") for module in imported_modules)


def _write_issue_runs(runs_dir: Path, issue_number: int) -> None:
    """Write two lifecycle run records for the issue, newest first on disk."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    for run_id, stage, timestamp, tokens in (
        ("build-run", "build", "2026-11-13T10:00:00+00:00", 100),
        ("review-run", "review", "2026-11-13T11:00:00+00:00", 200),
    ):
        run_dir = runs_dir / run_id
        run_dir.mkdir()
        payload = {
            "run_id": run_id,
            "timestamp": timestamp,
            "stage": stage,
            "issue_number": issue_number,
            "attempts_used": 1,
            "duration_seconds": 2.0,
            "usage": {
                "total_turns": 1,
                "total_tokens": tokens,
                "total_cost_usd": 0.001,
                "telemetry_available": True,
            },
            "used_skills": ["tdd-builder"],
        }
        (run_dir / "run.json").write_text(json.dumps(payload), encoding="utf-8")


async def test_orchestrator_stage_history_lifecycle_summary(
    tmp_path: Path,
) -> None:
    """AC-2: live done renders per-stage lifecycle stats from local history."""
    task = TaskContext(issue_number=9, title="Cleanup", labels=[LABEL_BUILD])
    fake = _FakeGitHubAdapter(task)
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))
    runs_dir = tmp_path / "runs"
    _write_issue_runs(runs_dir, issue_number=9)

    with patch(
        "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
        new=AsyncMock(return_value=True),
    ) as mock_remove:
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=FactoryConfig().get_flow("pr"),
            workspace=tmp_path,
            issue_number=9,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=False,
            runs_dir=runs_dir,
            display=display,
            github=fake,
        )

    output = buffer.getvalue()
    assert outcome.succeeded is True
    mock_remove.assert_awaited_once_with(tmp_path, 9)
    assert fake.transitions == [LABEL_COMPLETED]
    assert fake.fetched == []
    assert "Issue #9 Lifecycle Summary" in output
    assert "build" in output
    assert "review" in output
    assert "Total" in output
    assert "300" in output
    assert "$0.0020" in output
    assert "tdd-builder" in output


async def test_orchestrator_stage_meta_fallback(tmp_path: Path) -> None:
    """AC-3: done falls back to factory meta totals when local history is absent."""
    task = TaskContext(
        issue_number=11,
        title="Cleanup",
        labels=[LABEL_BUILD],
        factory_block="<!-- factory:meta tokens=1234 cost=0.0567 turns=7 -->",
    )
    fake = _FakeGitHubAdapter(task)
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    with patch(
        "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
        new=AsyncMock(return_value=True),
    ):
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=FactoryConfig().get_flow("pr"),
            workspace=tmp_path,
            issue_number=11,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=False,
            runs_dir=tmp_path / "runs",
            display=display,
            github=fake,
        )

    output = buffer.getvalue()
    assert outcome.succeeded is True
    assert fake.transitions == [LABEL_COMPLETED]
    assert "Issue #11 Lifecycle Summary (from issue metadata)" in output
    assert "1,234" in output
    assert "$0.0567" in output


async def test_orchestrator_stage_no_history_no_meta_omits_summary(
    tmp_path: Path,
) -> None:
    """AC-3: no local history and no meta counters omit the lifecycle summary."""
    task = TaskContext(issue_number=12, title="Cleanup", labels=[LABEL_BUILD])
    fake = _FakeGitHubAdapter(task)
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    with patch(
        "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
        new=AsyncMock(return_value=True),
    ):
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=FactoryConfig().get_flow("pr"),
            workspace=tmp_path,
            issue_number=12,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=False,
            runs_dir=tmp_path / "runs",
            display=display,
            github=fake,
        )

    output = buffer.getvalue()
    assert outcome.succeeded is True
    assert fake.transitions == [LABEL_COMPLETED]
    assert "Lifecycle Summary" not in output


async def test_orchestrator_stage_corrupt_run_json_still_succeeds(
    tmp_path: Path,
) -> None:
    """AC-4: corrupt run.json files never fail done and still use meta fallback."""
    task = TaskContext(
        issue_number=13,
        title="Cleanup",
        labels=[LABEL_BUILD],
        factory_block="<!-- factory:meta tokens=99 cost=0.01 turns=3 -->",
    )
    fake = _FakeGitHubAdapter(task)
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))
    runs_dir = tmp_path / "runs"
    bad_run = runs_dir / "broken"
    bad_run.mkdir(parents=True)
    (bad_run / "run.json").write_text("{not valid json", encoding="utf-8")

    with patch(
        "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
        new=AsyncMock(return_value=True),
    ) as mock_remove:
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=FactoryConfig().get_flow("pr"),
            workspace=tmp_path,
            issue_number=13,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=False,
            runs_dir=runs_dir,
            display=display,
            github=fake,
        )

    output = buffer.getvalue()
    assert outcome.succeeded is True
    assert outcome.exit_code == 0
    mock_remove.assert_awaited_once_with(tmp_path, 13)
    assert fake.transitions == [LABEL_COMPLETED]
    assert "Issue #13 Lifecycle Summary (from issue metadata)" in output
    assert "99" in output


async def test_orchestrator_stage_history_read_failure_never_fails_done(
    tmp_path: Path,
) -> None:
    """AC-4: list_run_history errors are logged and fall back to meta totals."""
    task = TaskContext(
        issue_number=14,
        title="Cleanup",
        labels=[LABEL_BUILD],
        factory_block="<!-- factory:meta tokens=55 cost=0.02 turns=4 -->",
    )
    fake = _FakeGitHubAdapter(task)
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    with (
        patch(
            "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
            new=AsyncMock(return_value=True),
        ) as mock_remove,
        patch(
            "acp_factory.runner.verdict_applier.list_run_history",
            side_effect=PermissionError("denied"),
        ),
    ):
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=FactoryConfig().get_flow("pr"),
            workspace=tmp_path,
            issue_number=14,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=False,
            runs_dir=tmp_path / "runs",
            display=display,
            github=fake,
        )

    output = buffer.getvalue()
    assert outcome.succeeded is True
    assert outcome.exit_code == 0
    mock_remove.assert_awaited_once_with(tmp_path, 14)
    assert fake.transitions == [LABEL_COMPLETED]
    assert "Issue #14 Lifecycle Summary (from issue metadata)" in output


async def test_orchestrator_stage_dry_run_skips_lifecycle_summary(
    tmp_path: Path,
) -> None:
    """AC-5: dry-run keeps its plan-only behavior and never reads history."""
    task = TaskContext(issue_number=15, title="Cleanup", labels=[LABEL_BUILD])
    fake = _FakeGitHubAdapter(task)
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))

    with (
        patch(
            "acp_factory.runner.worktree.WorktreeManager.remove_issue_worktree",
            new=AsyncMock(return_value=True),
        ) as mock_remove,
        patch(
            "acp_factory.runner.verdict_applier.list_run_history",
            side_effect=AssertionError("dry-run must not read history"),
        ),
    ):
        outcome = await apply_orchestrator_stage(
            task=task,
            stage="done",
            flow=FactoryConfig().get_flow("pr"),
            workspace=tmp_path,
            issue_number=15,
            repo_slug=None,
            repo_label=tmp_path.name,
            dry_run=True,
            runs_dir=tmp_path / "runs",
            display=display,
            github=fake,
        )

    output = buffer.getvalue()
    assert outcome.dry_run_plan is not None
    assert fake.transitions == []
    mock_remove.assert_not_awaited()
    assert "Lifecycle Summary" not in output


@pytest.mark.parametrize(
    ("failure_kind", "dry_run"),
    [
        ("rate_limited", False),
        ("quota_exhausted", False),
        ("rate_limited", True),
        ("quota_exhausted", True),
    ],
)
async def test_apply_stage_outcome_provider_deferred_preserves_labels(
    tmp_path: Path, failure_kind: str, dry_run: bool
) -> None:
    from acp_factory.runner.orchestrator import FailureKind

    task = TaskContext(issue_number=21, title="Throttled", labels=[LABEL_BUILD])
    fake = _FakeGitHubAdapter(task)
    buffer = StringIO()
    display = FactoryDisplay(Console(file=buffer, width=200, highlight=False))
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=1,
        total_duration_seconds=0.1,
        failure_reason=f"Provider failure: {failure_kind}",
        failure_kind=FailureKind(failure_kind),
        agent_name="opencode",
    )

    result = await apply_stage_outcome(
        task=task,
        stage="build",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("build"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=21,
        repo_slug=None,
        dry_run=dry_run,
        display=display,
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result is outcome
    assert result.exit_code == 1
    assert result.dry_run_plan is None
    assert fake.transitions == []
    assert fake.updated_blocks == []
    output = buffer.getvalue()
    assert failure_kind in output
    assert "label" in output.lower()
    assert "unchanged" in output.lower()


async def test_apply_stage_outcome_non_deferred_still_escalates(
    tmp_path: Path,
) -> None:
    task = TaskContext(issue_number=22, title="Hard failure", labels=[LABEL_BUILD])
    fake = _FakeGitHubAdapter(task)
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=1,
        total_duration_seconds=0.1,
        failure_reason="Agent crashed",
    )

    await apply_stage_outcome(
        task=task,
        stage="build",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("build"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=22,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(quiet=True),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert fake.transitions == [LABEL_NEEDS_HUMAN]


def _diff_blast_radius_check(detail: str) -> CheckResult:
    return CheckResult(
        name="diff-blast-radius",
        check_type="cmd",
        command_or_prompt="git diff --numstat main...HEAD",
        passed=False,
        exit_code=1,
        raw_output=detail,
        truncated_output=detail,
        duration_seconds=0.1,
        status="retry",
    )


_DIFF_BLAST_DETAIL = (
    "Diff blast-radius threshold exceeded against main...HEAD:\n"
    "- Changed files: 4 (max 2)\n"
    "- Diff lines: 80 (max 50)\n\n"
    "+60/-20 (80 lines)  src/generated.py"
)


async def test_apply_stage_outcome_diff_blast_radius_escalates(
    tmp_path: Path,
) -> None:
    """AC-7: diff-blast-radius exhaustion writes an escalation banner and label."""
    task = TaskContext(
        issue_number=61,
        title="Blast radius",
        labels=[LABEL_BUILD],
        factory_block="## Problem\nOut-of-scope edits.",
    )
    fake = _FakeGitHubAdapter(task)
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=2,
        total_duration_seconds=1.0,
        failure_reason="Check 'diff-blast-radius' failed on attempt 2",
        check_history=[[_diff_blast_radius_check(_DIFF_BLAST_DETAIL)]],
        usage=UsageTotals(tokens=120, cost_usd=0.25, turns=2),
    )

    result = await apply_stage_outcome(
        task=task,
        stage="build",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("build"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=61,
        repo_slug=None,
        dry_run=False,
        display=FactoryDisplay(quiet=True),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert result is outcome
    assert fake.transitions == [LABEL_NEEDS_HUMAN]
    assert len(fake.updated_blocks) == 1
    updated = fake.updated_blocks[0]
    assert "## Diff Blast-Radius Escalation" in updated
    assert "Check 'diff-blast-radius' failed on attempt 2" in updated
    assert "Changed files: 4 (max 2)" in updated
    assert "src/generated.py" in updated
    meta = parse_factory_meta(updated)
    assert meta["stage"] == "needs-human"
    assert meta["tokens"] == "120"


async def test_apply_stage_outcome_diff_blast_radius_dry_run_plan(
    tmp_path: Path,
) -> None:
    """AC-7: dry-run populates the plan with the escalation without mutating GitHub."""
    task = TaskContext(
        issue_number=62,
        title="Blast radius",
        labels=[LABEL_BUILD],
        factory_block="## Problem\nOut-of-scope edits.",
    )
    fake = _FakeGitHubAdapter(task)
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=2,
        total_duration_seconds=1.0,
        failure_reason="Check 'diff-blast-radius' failed on attempt 2",
        check_history=[[_diff_blast_radius_check(_DIFF_BLAST_DETAIL)]],
        usage=UsageTotals(tokens=120, cost_usd=0.25, turns=2),
    )

    result = await apply_stage_outcome(
        task=task,
        stage="build",
        flow_name="pr",
        flow=FactoryConfig().get_flow("pr"),
        outcome=outcome,
        caps=FactoryConfig().stage_capabilities("build"),
        cfg=FactoryConfig(),
        base_cfg=FactoryConfig(),
        workspace=tmp_path,
        issue_number=62,
        repo_slug=None,
        dry_run=True,
        display=FactoryDisplay(quiet=True),
        github=fake,
        pre_review_sha=None,
        review_snapshot=None,
        review_wt_path=None,
    )

    assert fake.updated_blocks == []
    assert fake.transitions == []
    assert result.dry_run_plan is not None
    assert result.dry_run_plan.target_label == LABEL_NEEDS_HUMAN
    assert result.dry_run_plan.verdict_status == "diff_blast_radius"
    assert "## Diff Blast-Radius Escalation" in (
        result.dry_run_plan.updated_factory_block
    )
    assert "src/generated.py" in result.dry_run_plan.updated_factory_block


def test_render_diff_blast_radius_escalation_truncates_cleanly() -> None:
    """AC-7: long escalation details are bounded to max_chars."""
    rendered = render_diff_blast_radius_escalation(
        reason="Too many changed files",
        details="x" * 500,
        max_chars=180,
    )

    assert len(rendered) <= 180
    assert rendered.startswith("## Diff Blast-Radius Escalation")
    assert "Too many changed files" in rendered
    assert "... (truncated)" in rendered

    with pytest.raises(ValueError):
        render_diff_blast_radius_escalation(reason="x", details="y", max_chars=0)

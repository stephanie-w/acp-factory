"""Unit tests for Phase 3: StageCapabilities, flow resolution, admission, and flow-aware dispatcher."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from acp_factory.acp.client import TurnResult
from acp_factory.acp.events import TurnSummary
from acp_factory.config import (
    CheckConfig,
    FactoryConfig,
    FlowConfig,
    RetryConfig,
    StageConfig,
    TransitionConfig,
)
from acp_factory.github import build_repo_admission, transition_issue_label
from acp_factory.runner import worktree as worktree_module
from acp_factory.runner.loop import run_issue_stage
from acp_factory.runner.orchestrator import FactoryRunOutcome, run_factory
from acp_factory.runner.worktree import (
    DiffFileStat,
    DiffStats,
    collect_diff_stats,
    format_diff_blast_radius_failure,
)
from acp_factory.task import (
    LABEL_NEEDS_HUMAN,
    TaskContext,
    extract_flow_from_labels,
    parse_factory_meta,
    set_factory_meta,
)


def _refactor_config() -> FactoryConfig:
    """Build a FactoryConfig with custom refactor stages and a `[flows.refactor]` state machine."""
    return FactoryConfig(
        stages={
            "refactor-plan": StageConfig(
                read_only=True,
                revision_brief=True,
            ),
            "refactor-apply": StageConfig(
                read_only=False,
                worktree=True,
            ),
            "refactor-review": StageConfig(
                read_only=True,
                worktree=True,
                require_clean_worktree=True,
                delta_review=True,
                inject_prior_notes_from="refactor-apply",
            ),
        },
        flows={
            "refactor": FlowConfig(
                entry="refactor-plan",
                transitions={
                    "refactor-plan": {
                        "READY": TransitionConfig(
                            label="factory:plan-ready",
                            action="update_issue_block",
                            block_mode="replace",
                        ),
                        "SPLIT_NEEDED": TransitionConfig(
                            label="factory:needs-human",
                            action="update_issue_block",
                            block_mode="replace",
                        ),
                    },
                    "refactor-apply": {
                        "DEFAULT": TransitionConfig(
                            label="factory:refactor-review",
                            action="none",
                            block_mode="preserve",
                            status="applied",
                        ),
                    },
                    "refactor-review": {
                        "ACCEPTED": TransitionConfig(
                            label="factory:pr-ready",
                            action="publish_pr",
                            block_mode="clear_findings",
                            record_review_report=True,
                        ),
                        "DEFAULT": TransitionConfig(
                            label="factory:refactor-apply",
                            action="update_issue_block",
                            block_mode="findings",
                            max_rounds=2,
                            record_review_report=True,
                        ),
                    },
                    "done": {
                        "DEFAULT": TransitionConfig(
                            label="factory:completed",
                            action="cleanup_worktree",
                            block_mode="preserve",
                        ),
                    },
                },
            ),
        },
    )


def test_stage_capabilities_combine_explicit_flags_and_legacy_defaults() -> None:
    """StageCapabilities reads explicit StageConfig flags and preserves PR defaults."""
    cfg = _refactor_config()

    # Legacy PR defaults still apply when stages are not explicitly declared
    assert cfg.stage_capabilities("build").worktree is True
    assert cfg.stage_capabilities("review").require_clean_worktree is True
    assert cfg.stage_capabilities("review").inject_prior_notes_from == "build"
    assert cfg.stage_capabilities("spec").revision_brief is True
    assert cfg.stage_capabilities("done").orchestrator_only is True

    # Custom refactor stage capabilities come from StageConfig
    assert cfg.stage_capabilities("refactor-plan").worktree is False
    assert cfg.stage_capabilities("refactor-plan").revision_brief is True
    assert cfg.stage_capabilities("refactor-apply").worktree is True
    assert cfg.stage_capabilities("refactor-apply").require_clean_worktree is False
    review_caps = cfg.stage_capabilities("refactor-review")
    assert review_caps.worktree is True
    assert review_caps.require_clean_worktree is True
    assert review_caps.delta_review is True
    assert review_caps.inject_prior_notes_from == "refactor-apply"


def test_resolve_issue_flow_explicit_inferred_and_mismatch() -> None:
    """`resolve_issue_flow` honors `flow:<name>`, infers unique owners, and rejects mismatches."""
    cfg = _refactor_config()

    # 1. Explicit flow:<name>
    name, flow = cfg.resolve_issue_flow(
        ["flow:refactor", "factory:refactor-plan"], stage="refactor-plan"
    )
    assert name == "refactor"
    assert flow.entry == "refactor-plan"

    # 2. Missing flow:<name> uniquely inferred from stage ownership
    inferred_name, _ = cfg.resolve_issue_flow(
        ["factory:refactor-plan"], stage="refactor-plan"
    )
    assert inferred_name == "refactor"

    # 3. Default PR flow when absent
    default_name, _ = cfg.resolve_issue_flow(["factory:spec"], stage="spec")
    assert default_name == "pr"

    # 4. Explicit flow mismatch fails fast
    with pytest.raises(ValueError, match="does not belong to flow 'pr'"):
        cfg.resolve_issue_flow(
            ["flow:pr", "factory:refactor-plan"], stage="refactor-plan"
        )

    # 5. Unknown explicit flow fails fast
    with pytest.raises(ValueError, match="Unknown flow 'unknown'"):
        cfg.resolve_issue_flow(["flow:unknown", "factory:triage"], stage="triage")


def test_build_repo_admission_respects_worktree_capabilities() -> None:
    """Read-only custom flow stages never consume branch slots; worktree stages do."""
    cfg = _refactor_config()
    plan_task = TaskContext(
        issue_number=1,
        title="Plan refactor",
        labels=["flow:refactor", "factory:refactor-plan"],
    )
    apply_task = TaskContext(
        issue_number=2,
        title="Apply refactor",
        labels=["flow:refactor", "factory:refactor-apply"],
    )
    pr_ready_task = TaskContext(
        issue_number=3,
        title="PR waiting merge",
        labels=["flow:refactor", "factory:pr-ready"],
    )

    admission = build_repo_admission(
        "acme/repo",
        [plan_task, apply_task, pr_ready_task],
        max_active_branches_per_repo=1,
        config=cfg,
    )
    assert [t.issue_number for t in admission.pr_ready_issues] == [3]
    assert [t.issue_number for t in admission.build_review_issues] == [2]
    assert [t.issue_number for t in admission.actionable_issues] == [1, 2]
    assert extract_flow_from_labels(plan_task.labels) == "refactor"


async def test_transition_issue_label_preserves_flow_label_and_replaces_custom_factory_label(
    tmp_path: Path,
) -> None:
    """`transition_issue_label` swaps `factory:*` stage labels while keeping `flow:*` intact."""
    task = TaskContext(
        issue_number=10,
        title="Extract seam",
        labels=["flow:refactor", "factory:refactor-plan", "enhancement"],
    )
    with patch("acp_factory.github.run_gh", new_callable=AsyncMock) as mock_gh:
        updated = await transition_issue_label(task, "factory:plan-ready", cwd=tmp_path)

    assert "flow:refactor" in updated
    assert "enhancement" in updated
    assert "factory:plan-ready" in updated
    assert "factory:refactor-plan" not in updated
    assert mock_gh.await_count == 3


async def test_run_issue_stage_dispatches_custom_refactor_flow_and_records_flow_meta(
    tmp_path: Path,
) -> None:
    """`run_issue_stage` resolves `flow:refactor`, runs `refactor-plan`, and transitions via FlowConfig."""
    cfg = _refactor_config()
    task = TaskContext(
        issue_number=25,
        title="Split loop.py",
        labels=["flow:refactor", "factory:refactor-plan"],
    )
    fake_outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.2,
        last_response_text="# Refactor Contract\n\n## Invariant\n- Keep API.\n\nSTATUS: READY\n",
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
        ) as mock_run_factory,
        patch(
            "acp_factory.runner.loop.update_issue_factory_block",
            new_callable=AsyncMock,
        ) as mock_update_block,
        patch(
            "acp_factory.runner.loop.transition_issue_label",
            new_callable=AsyncMock,
        ) as mock_transition,
    ):
        outcome = await run_issue_stage(
            tmp_path,
            25,
            base_config=cfg,
            offline=True,
        )

    assert outcome.succeeded is True
    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.target_label == "factory:plan-ready"
    assert "flow=refactor" in outcome.stage_verdict.updated_factory_block
    assert mock_run_factory.await_args is not None
    assert mock_run_factory.await_args.kwargs["flow"] == "refactor"
    mock_update_block.assert_awaited_once()
    mock_transition.assert_awaited_once()
    assert mock_transition.await_args is not None
    assert mock_transition.await_args.args[1] == "factory:plan-ready"


@pytest.mark.parametrize(
    ("stage", "label", "expect_sync", "expect_fetch", "response"),
    [
        ("done", "factory:done", False, False, "STATUS: DONE"),
        ("build", "factory:build", False, True, "Implementation complete."),
        ("review", "factory:review", False, True, "STATUS: REVISE"),
        ("spec", "factory:spec", True, False, "STATUS: READY"),
    ],
)
async def test_run_issue_stage_git_sync_is_stage_aware(
    tmp_path: Path,
    stage: str,
    label: str,
    expect_sync: bool,
    expect_fetch: bool,
    response: str,
) -> None:
    """Only non-worktree, non-orchestrator stages sync the main checkout."""
    cfg = FactoryConfig()
    task = TaskContext(issue_number=60, title="Sync gating", labels=[label])
    fake_outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.1,
        last_response_text=response,
    )

    with (
        patch(
            "acp_factory.runner.loop.ensure_workspace_git_sync",
            new_callable=AsyncMock,
        ) as mock_sync,
        patch(
            "acp_factory.runner.loop.fetch_workspace_origin",
            new_callable=AsyncMock,
            return_value=False,
        ) as mock_fetch,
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
            "acp_factory.runner.loop.WorktreeManager.remove_issue_worktree",
            new_callable=AsyncMock,
            return_value=True,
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
            60,
            base_config=cfg,
            offline=True,
        )

    assert outcome.stage_verdict is not None
    assert (mock_sync.await_count == 1) is expect_sync
    assert (mock_fetch.await_count == 1) is expect_fetch
    if expect_fetch:
        mock_fetch.assert_awaited_once_with(tmp_path.resolve(), offline=True)


async def test_dirty_worktree_on_custom_review_stage_bounces_to_flow_apply_label(
    tmp_path: Path,
) -> None:
    """A dirty worktree during `refactor-review` bounces to `factory:refactor-apply`, not `factory:build`."""
    cfg = _refactor_config()
    task = TaskContext(
        issue_number=26,
        title="Review seam",
        labels=["flow:refactor", "factory:refactor-review"],
    )
    wt_path = tmp_path / ".worktrees" / "issue-26"
    wt_path.mkdir(parents=True)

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
            "acp_factory.runner.loop.WorktreeManager.issue_worktree_path",
            return_value=wt_path,
        ),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new_callable=AsyncMock,
            return_value="abc1234",
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            "acp_factory.runner.integrity.list_dirty_worktree_files",
            new_callable=AsyncMock,
            return_value=(" M src/app.py",),
        ),
        patch(
            "acp_factory.runner.loop.update_issue_factory_block",
            new_callable=AsyncMock,
        ) as mock_update_block,
        patch(
            "acp_factory.runner.loop.transition_issue_label",
            new_callable=AsyncMock,
        ) as mock_transition,
    ):
        outcome = await run_issue_stage(
            tmp_path,
            26,
            base_config=cfg,
            offline=True,
        )

    assert outcome.succeeded is False
    mock_update_block.assert_awaited_once()
    mock_transition.assert_awaited_once()
    assert mock_transition.await_args is not None
    assert mock_transition.await_args.args[1] == "factory:refactor-apply"


async def test_dirty_worktree_bounce_cap_escalates_to_needs_human(
    tmp_path: Path,
) -> None:
    """A second consecutive dirty review escalates instead of bouncing again."""
    cfg = _refactor_config()
    task = TaskContext(
        issue_number=29,
        title="Review seam",
        labels=["flow:refactor", "factory:refactor-review"],
        factory_block=set_factory_meta(
            "## Specification\n- Keep API.",
            stage="refactor-review",
            dirty_bounces="1",
        ),
    )
    wt_path = tmp_path / ".worktrees" / "issue-29"
    wt_path.mkdir(parents=True)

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
            "acp_factory.runner.loop.WorktreeManager.issue_worktree_path",
            return_value=wt_path,
        ),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new_callable=AsyncMock,
            return_value="abc1234",
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            "acp_factory.runner.integrity.list_dirty_worktree_files",
            new_callable=AsyncMock,
            return_value=(" M apm.lock.yaml",),
        ),
        patch(
            "acp_factory.runner.loop.update_issue_factory_block",
            new_callable=AsyncMock,
        ) as mock_update_block,
        patch(
            "acp_factory.runner.loop.transition_issue_label",
            new_callable=AsyncMock,
        ) as mock_transition,
    ):
        outcome = await run_issue_stage(
            tmp_path,
            29,
            base_config=cfg,
            offline=True,
        )

    assert outcome.succeeded is False
    assert outcome.stage_verdict is not None
    assert outcome.stage_verdict.status == "needs_human"
    mock_transition.assert_awaited_once()
    assert mock_transition.await_args is not None
    assert mock_transition.await_args.args[1] == LABEL_NEEDS_HUMAN
    mock_update_block.assert_awaited_once()
    assert mock_update_block.await_args is not None
    updated = mock_update_block.await_args.args[1]
    assert "## Dirty Worktree Escalation" in updated
    assert " M apm.lock.yaml" in updated
    meta = parse_factory_meta(updated)
    assert meta["dirty_bounces"] == "2"
    assert meta["stage"] == "needs-human"


def _fake_client_with_prompts(response_text: str, prompts: list[str]) -> type:
    """Return a fake ACP client that records prompts and returns one response."""

    class FakeACPClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeACPClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            prompts.append(prompt)
            return TurnResult(
                stop_reason="end_turn",
                summary=TurnSummary(
                    prompt=prompt,
                    response_text=response_text,
                    thought_text="",
                    stop_reason="end_turn",
                    duration_seconds=0.01,
                    tool_call_count=0,
                ),
            )

    return FakeACPClient


async def test_clean_worktree_gate_retries_then_succeeds(tmp_path: Path) -> None:
    """A dirty post-builder tree feeds a clean-worktree check into the retry prompt."""
    prompts: list[str] = []
    cfg = FactoryConfig(
        task="Build feature",
        active_stage="build",
        retry=RetryConfig(max_attempts=2),
    )

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("Implementation complete.", prompts),
        ),
        patch(
            "acp_factory.runner.orchestrator.is_worktree_clean",
            new=AsyncMock(side_effect=[False, True]),
        ),
        patch(
            "acp_factory.runner.orchestrator.list_dirty_worktree_files",
            new=AsyncMock(return_value=(" M src/app.py",)),
        ),
    ):
        outcome = await run_factory(cfg, tmp_path, require_clean_worktree_after=True)

    assert outcome.succeeded is True
    assert outcome.attempts_used == 2
    assert len(prompts) == 2
    assert "clean-worktree" in prompts[1]
    assert " M src/app.py" in prompts[1]
    assert len(outcome.check_history) == 1
    clean_check = outcome.check_history[0][0]
    assert clean_check.name == "clean-worktree"
    assert clean_check.passed is False
    assert " M src/app.py" in clean_check.truncated_output


async def test_clean_worktree_gate_exhaustion_fails_without_review(
    tmp_path: Path,
) -> None:
    """A persistently dirty builder tree fails and never reaches a review bounce."""
    cfg = FactoryConfig(
        task="Build feature",
        active_stage="build",
        retry=RetryConfig(max_attempts=2),
    )

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("Implementation complete.", []),
        ),
        patch(
            "acp_factory.runner.orchestrator.is_worktree_clean",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "acp_factory.runner.orchestrator.list_dirty_worktree_files",
            new=AsyncMock(return_value=(" M apm.lock.yaml",)),
        ),
    ):
        outcome = await run_factory(cfg, tmp_path, require_clean_worktree_after=True)

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.failure_reason == "Check 'clean-worktree' failed on attempt 2"


async def test_configured_checks_run_despite_empty_response(tmp_path: Path) -> None:
    """Configured checks still run when the agent ends with an empty text summary."""
    cfg = FactoryConfig(
        task="Build feature",
        active_stage="build",
        checks=[CheckConfig(name="test", cmd="true")],
        retry=RetryConfig(max_attempts=1),
    )
    fake_checks = AsyncMock(return_value=(True, []))

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("", []),
        ),
        patch(
            "acp_factory.runner.orchestrator.run_checks_sequential",
            new=fake_checks,
        ),
    ):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    fake_checks.assert_awaited_once()


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


async def test_collect_diff_stats_parses_filters_and_handles_binary(
    tmp_path: Path,
) -> None:
    """AC-2: numstat parsing excludes lockfiles/globs and counts binaries as one file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("config", "user.email", "factory@example.com", cwd=repo)
    _git("config", "user.name", "Factory Tests", cwd=repo)
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-qm", "base", cwd=repo)

    _git("checkout", "-qb", "feature", cwd=repo)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("a\nb\nc\n", encoding="utf-8")
    (repo / "uv.lock").write_text("v1\nv2\n", encoding="utf-8")
    (repo / "Cargo.lock").write_text("v1\n", encoding="utf-8")
    (repo / "docs" / "generated").mkdir(parents=True)
    (repo / "docs" / "generated" / "api.md").write_text("gen\n", encoding="utf-8")
    (repo / "ui.snap").write_text("snap\n", encoding="utf-8")
    (repo / "binary.bin").write_bytes(b"\x00\x01\x02\xff")
    _git("add", ".", cwd=repo)
    _git("commit", "-qm", "feature", cwd=repo)

    stats = await collect_diff_stats(
        repo,
        "main",
        ignore_patterns=("*.snap", "docs/generated/*"),
    )

    assert stats is not None
    assert stats.changed_files == 2
    assert stats.total_lines == 3
    assert stats.ignored_count == 4
    by_path = {entry.path: entry for entry in stats.files}
    assert set(by_path) == {"src/app.py", "binary.bin"}
    assert by_path["src/app.py"] == DiffFileStat(path="src/app.py", added=3, deleted=0)
    assert by_path["binary.bin"] == DiffFileStat(
        path="binary.bin", added=0, deleted=0, binary=True
    )


async def test_collect_diff_stats_returns_none_on_git_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: non-git directories and unavailable git skip the guardrail safely."""
    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    assert await collect_diff_stats(non_git, "main") is None

    async def fail_git(*_args: object) -> tuple[int, str, str]:
        raise FileNotFoundError("git missing")

    monkeypatch.setattr(worktree_module, "_run_git", fail_git)
    assert await collect_diff_stats(non_git, "main") is None


def test_format_diff_blast_radius_failure_lists_sorted_files_and_truncates() -> None:
    """AC-3: failure output lists breached limits and top offenders largest-first."""
    stats = DiffStats(
        files=(
            DiffFileStat(path="b.py", added=1, deleted=1),
            DiffFileStat(path="a.py", added=10, deleted=5),
            DiffFileStat(path="bin.dat", added=0, deleted=0, binary=True),
        ),
        ignored_count=2,
    )

    output = format_diff_blast_radius_failure(
        stats,
        base_ref="main",
        max_changed_files=2,
        max_diff_lines=5,
        max_listed_files=2,
    )

    assert "main...HEAD" in output
    assert "Changed files: 3 (max 2)" in output
    assert "Diff lines: 17 (max 5)" in output
    assert "+10/-5 (15 lines)  a.py" in output
    assert "+1/-1 (2 lines)  b.py" in output
    assert "bin.dat" not in output
    assert "... and 1 more file(s)" in output
    assert "2 path(s)" in output.lower()
    assert "git checkout main -- <file>" in output
    assert output.index("a.py") < output.index("b.py")


async def test_diff_blast_radius_threshold_pass(tmp_path: Path) -> None:
    """AC-3: stats at or below configured limits succeed without a retry."""
    cfg = FactoryConfig(
        task="Build feature",
        active_stage="build",
        retry=RetryConfig(max_attempts=1),
        max_changed_files=2,
        max_diff_lines=10,
    )
    stats = DiffStats(
        files=(
            DiffFileStat(path="a.py", added=3, deleted=2),
            DiffFileStat(path="b.py", added=4, deleted=1),
        )
    )
    mock_stats = AsyncMock(return_value=stats)

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("Implementation complete.", []),
        ),
        patch(
            "acp_factory.runner.orchestrator.collect_diff_stats",
            new=mock_stats,
        ),
    ):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert outcome.attempts_used == 1
    assert outcome.check_history == []
    mock_stats.assert_awaited_once()


async def test_diff_blast_radius_breach_retries_then_succeeds(tmp_path: Path) -> None:
    """AC-3: a line-count breach retries with actionable feedback then succeeds."""
    prompts: list[str] = []
    cfg = FactoryConfig(
        task="Build feature",
        active_stage="build",
        retry=RetryConfig(max_attempts=2),
        max_diff_lines=5,
        diff_ignore_patterns=["*.snap"],
    )
    breached = DiffStats(
        files=(DiffFileStat(path="src/app.py", added=10, deleted=0),),
        ignored_count=1,
    )
    within = DiffStats(files=(DiffFileStat(path="src/app.py", added=1, deleted=0),))
    mock_stats = AsyncMock(side_effect=[breached, within])

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("Implementation complete.", prompts),
        ),
        patch(
            "acp_factory.runner.orchestrator.collect_diff_stats",
            new=mock_stats,
        ),
    ):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert outcome.attempts_used == 2
    assert len(prompts) == 2
    assert "diff-blast-radius" in prompts[1]
    assert "src/app.py" in prompts[1]
    assert "+10/-0 (10 lines)" in prompts[1]
    assert len(outcome.check_history) == 1
    check = outcome.check_history[0][0]
    assert check.name == "diff-blast-radius"
    assert check.passed is False
    assert check.status == "retry"
    assert "+10/-0 (10 lines)" in check.truncated_output
    assert mock_stats.await_args_list[0].kwargs["ignore_patterns"] == ["*.snap"]


async def test_diff_blast_radius_breach_exhaustion_fails_without_review(
    tmp_path: Path,
) -> None:
    """AC-3: repeated file-count breaches exhaust retries with checks=[]."""
    cfg = FactoryConfig(
        task="Build feature",
        active_stage="build",
        retry=RetryConfig(max_attempts=2),
        max_changed_files=1,
    )
    breached = DiffStats(
        files=(
            DiffFileStat(path="a.py", added=1, deleted=0),
            DiffFileStat(path="b.py", added=1, deleted=0),
        )
    )
    mock_stats = AsyncMock(return_value=breached)

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("Implementation complete.", []),
        ),
        patch(
            "acp_factory.runner.orchestrator.collect_diff_stats",
            new=mock_stats,
        ),
    ):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.failure_reason == "Check 'diff-blast-radius' failed on attempt 2"
    assert len(outcome.check_history) == 2
    assert outcome.check_history[-1][-1].name == "diff-blast-radius"
    assert mock_stats.await_count == 2


async def test_diff_blast_radius_disabled_zero_overhead(tmp_path: Path) -> None:
    """AC-4: unconfigured stages never invoke collect_diff_stats."""
    cfg = FactoryConfig(
        task="Build feature",
        active_stage="build",
        retry=RetryConfig(max_attempts=1),
    )
    mock_stats = AsyncMock(side_effect=AssertionError("guardrail must not run"))

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("Implementation complete.", []),
        ),
        patch(
            "acp_factory.runner.orchestrator.collect_diff_stats",
            new=mock_stats,
        ),
    ):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert outcome.attempts_used == 1
    mock_stats.assert_not_awaited()


async def test_diff_blast_radius_skipped_on_clean_worktree_stage(
    tmp_path: Path,
) -> None:
    """AC-4: read-only clean-worktree review stages skip the blast-radius guardrail."""
    cfg = FactoryConfig(
        task="Review change",
        active_stage="review",
        retry=RetryConfig(max_attempts=1),
        max_changed_files=1,
        stages={"review": StageConfig(require_clean_worktree=True)},
    )
    mock_stats = AsyncMock(side_effect=AssertionError("guardrail must not run"))

    with (
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            _fake_client_with_prompts("Review complete.", []),
        ),
        patch(
            "acp_factory.runner.orchestrator.collect_diff_stats",
            new=mock_stats,
        ),
    ):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    mock_stats.assert_not_awaited()

"""Unit tests for fleet orchestration: config, admission control, repo sync, and review-round threading."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from rich.console import Console

from acp_factory.config import FactoryConfig
from acp_factory.github import MAX_DEPENDENCY_CYCLES, build_repo_admission
from acp_factory.runner.orchestrator import FactoryRunOutcome
from acp_factory.runner.worktree import (
    detect_default_branch,
    ensure_fleet_repo_checkout,
)
from acp_factory.task import (
    LABEL_BUILD,
    LABEL_COMPLETED,
    LABEL_DONE,
    LABEL_PR_READY,
    LABEL_REVIEW,
    LABEL_SPEC,
    IssueBlocker,
    TaskContext,
)
from acp_factory.verdict import parse_stage_verdict


def _task(number: int, *labels: str) -> TaskContext:
    return TaskContext(
        issue_number=number, title=f"Issue {number}", labels=list(labels)
    )


def test_fleet_config_parsing_and_defaults() -> None:
    cfg = FactoryConfig.model_validate(
        {
            "fleet": {
                "repositories": {"acme/core": "~/DEV/core", "acme/api": "~/DEV/api"},
                "max_active_branches_per_repo": 2,
                "max_review_rounds": 5,
            }
        }
    )
    assert cfg.fleet is not None
    # fleet max_review_rounds wins over top-level
    assert cfg.effective_max_review_rounds == 5

    absent_cfg = FactoryConfig.model_validate({"max_review_rounds": 7})
    assert absent_cfg.fleet is None
    assert absent_cfg.effective_max_review_rounds == 7


@pytest.mark.parametrize(
    (
        "tasks",
        "max_branches",
        "expected_pr_ready",
        "expected_pr_nums",
        "expected_build_review",
        "expected_actionable",
    ),
    [
        (
            [_task(1, LABEL_BUILD), _task(2, LABEL_BUILD), _task(3, LABEL_SPEC)],
            1,
            False,
            [],
            [1],
            [1, 2, 3],
        ),
        (
            [_task(1, LABEL_PR_READY), _task(2, LABEL_BUILD)],
            1,
            True,
            [1],
            [2],
            None,
        ),
        (
            [_task(1, LABEL_SPEC), _task(2, LABEL_REVIEW)],
            2,
            False,
            [],
            [2],
            None,
        ),
        (
            [_task(10, LABEL_BUILD), _task(11, LABEL_PR_READY)],
            1,
            True,
            [11],
            None,
            None,
        ),
    ],
    ids=[
        "single_active_branch",
        "pr_ready_counts_as_contending",
        "no_contending_issues",
        "pr_ready_higher_number_blocks",
    ],
)
def test_build_repo_admission(
    tasks: list[TaskContext],
    max_branches: int,
    expected_pr_ready: bool,
    expected_pr_nums: list[int],
    expected_build_review: list[int] | None,
    expected_actionable: list[int] | None,
) -> None:
    admission = build_repo_admission(
        "acme/repo", tasks, max_active_branches_per_repo=max_branches
    )
    assert admission.has_pr_ready is expected_pr_ready
    assert [t.issue_number for t in admission.pr_ready_issues] == expected_pr_nums
    if expected_build_review is not None:
        assert [
            t.issue_number for t in admission.build_review_issues
        ] == expected_build_review
    if expected_actionable is not None:
        assert [
            t.issue_number for t in admission.actionable_issues
        ] == expected_actionable


def test_max_review_rounds_threaded_through_parse() -> None:
    """The parse entrypoint honors a caller-provided cap instead of the module constant."""
    spec = "## Specification\n- X"
    # Round 1 with cap 2: REVISION_NEEDED -> build
    v1 = parse_stage_verdict(
        "review",
        "finding.\nSTATUS: REVISION_NEEDED",
        current_factory_block=spec,
        reviewed_sha="s1",
        max_review_rounds=2,
    )
    assert v1.target_label == LABEL_BUILD
    assert parse_factory_meta_helper(v1.updated_factory_block)["review_round"] == "1"

    # Round 2 with cap 2 trips the breaker -> needs-human
    v2 = parse_stage_verdict(
        "review",
        "still.\nSTATUS: REVISION_NEEDED",
        current_factory_block=v1.updated_factory_block,
        reviewed_sha="s2",
        max_review_rounds=2,
    )
    assert v2.target_label == "factory:needs-human"
    assert "Review Loop Escalation" in v2.updated_factory_block


def parse_factory_meta_helper(block: str) -> dict[str, str]:
    from acp_factory.task import parse_factory_meta

    return parse_factory_meta(block)


async def test_ensure_fleet_repo_checkout_local_path(tmp_path: Path) -> None:
    repo = tmp_path / "core"
    (repo / ".git").mkdir(parents=True)
    with patch(
        "acp_factory.runner.worktree._run_git",
        new=AsyncMock(return_value=(0, "", "")),
    ) as mock_git:
        checkout = await ensure_fleet_repo_checkout(
            "acme/core", repository_map_value=str(repo)
        )
        assert checkout == repo.resolve()
        # fetch --prune was invoked on the resolved checkout
        assert mock_git.await_args_list[-1].args[1:] == ("fetch", "--prune", "origin")


async def test_ensure_fleet_repo_checkout_missing_path_raises(tmp_path: Path) -> None:
    """An explicit local path that does not exist raises (no on-demand cloning)."""
    from acp_factory.runner.worktree import WorktreeError

    missing = tmp_path / "does-not-exist"
    with pytest.raises(WorktreeError):
        await ensure_fleet_repo_checkout("acme/core", repository_map_value=str(missing))


async def test_detect_default_branch(tmp_path: Path) -> None:
    with patch(
        "acp_factory.runner.worktree._run_git",
        new=AsyncMock(return_value=(0, "origin/main", "")),
    ):
        assert await detect_default_branch(tmp_path) == "main"

    with patch(
        "acp_factory.runner.worktree._run_git",
        new=AsyncMock(return_value=(0, "origin/develop", "")),
    ):
        assert await detect_default_branch(tmp_path) == "develop"


def test_resolve_repo_stage_overlays_checks(tmp_path: Path) -> None:
    central = FactoryConfig.model_validate(
        {
            "stages": {
                "build": {
                    "persona": "personas/implementer.md",
                    "checks": ["test"],
                }
            },
            "named_checks": {"test": {"name": "test", "command": "pytest"}},
        }
    )

    # Repo without .factory scaffolding inherits central config unchanged
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()
    resolved = central.resolve_repo_stage("build", empty_repo)
    assert [c.name for c in resolved.checks] == ["test"]

    # Repo with its own .factory/config.toml overrides pre + checks
    repo = tmp_path / "withcfg"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        'version = "1"\n'
        "[stages.build]\n"
        'pre = ["uv sync"]\n'
        'checks = ["lint"]\n'
        "[checks.lint]\n"
        'command = "uv run ruff check ."\n',
        encoding="utf-8",
    )
    overlaid = central.resolve_repo_stage("build", repo)
    assert overlaid.setup == ["uv sync"]
    assert [c.name for c in overlaid.checks] == ["lint"]
    assert overlaid.checks[0].cmd == "uv run ruff check ."
    # Central persona is inherited (not overridden by repo)
    assert overlaid.agent.persona == "personas/implementer.md"


def test_dry_run_plan_non_accepted_review_has_no_publish_commands() -> None:
    from io import StringIO

    from rich.console import Console

    from acp_factory.github import DryRunPlan
    from acp_factory.ui.display import FactoryDisplay

    plan = DryRunPlan(
        issue_number=0,
        stage="review",
        target_label="factory:build",
        updated_factory_block="### Findings\n- [blocking] x",
        pr_body_file=Path("pr-body.md"),
        commands=["# Review verdict: revision_needed (saved to pr-body.md)"],
        verdict_status="revision_needed",
        publish_pr=False,
    )

    buf = StringIO()
    display = FactoryDisplay(custom_console=Console(file=buf, width=120))
    display.show_dry_run_plan(plan)
    out = buf.getvalue()

    assert "Review Not Accepted" in out
    assert "revision_needed" in out
    assert "Fix the findings" in out
    assert "Run these commands manually" not in out


def test_dry_run_plan_accepted_review_shows_commands() -> None:
    from io import StringIO

    from rich.console import Console

    from acp_factory.github import DryRunPlan
    from acp_factory.ui.display import FactoryDisplay

    plan = DryRunPlan(
        issue_number=0,
        stage="review",
        target_label="factory:pr-ready",
        updated_factory_block="### Findings\n- None",
        pr_body_file=Path("pr-body.md"),
        commands=["git push -u origin feat/x", "gh pr create ..."],
        verdict_status="accepted",
        publish_pr=True,
    )

    buf = StringIO()
    display = FactoryDisplay(custom_console=Console(file=buf, width=120))
    display.show_dry_run_plan(plan)
    out = buf.getvalue()

    assert "Run these commands manually" in out
    assert "git push -u origin feat/x" in out
    assert "Review Not Accepted" not in out


async def test_advance_fleet_repo_threads_central_config(tmp_path: Path) -> None:
    """The fleet runner passes the central config so per-repo stages inherit governance (Finding 1)."""
    from acp_factory.runner.loop import _advance_fleet_repo
    from acp_factory.task import LABEL_SPEC
    from acp_factory.ui.display import FactoryDisplay

    central = FactoryConfig.model_validate(
        {
            "fleet": {
                "repositories": {"acme/core": "~/DEV/core"},
                "max_review_rounds": 4,
            },
            "stages": {"spec": {"persona": "personas/architect.md", "checks": []}},
        }
    )

    spec_task = TaskContext(
        issue_number=1,
        title="x",
        labels=[LABEL_SPEC],
        url="https://github.com/acme/core/issues/1",
    )

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=tmp_path),
        ),
        patch(
            "acp_factory.runner.loop.resolve_base_branch",
            new=AsyncMock(return_value="main"),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=[spec_task]),
        ),
        patch(
            "acp_factory.runner.loop.run_issue_stage",
            new=AsyncMock(
                return_value=FactoryRunOutcome(
                    succeeded=True,
                    exit_code=0,
                    attempts_used=1,
                    total_duration_seconds=0.0,
                )
            ),
        ) as mock_run,
    ):
        result = await _advance_fleet_repo(
            central,
            "acme/core",
            str(tmp_path),
            dry_run=True,
            verbose=False,
            display=FactoryDisplay(),
        )
        assert result.error is None
        # Central config was threaded into run_issue_stage as base_config
        called_kwargs = mock_run.call_args.kwargs
        assert called_kwargs["base_config"] is central


async def test_advance_fleet_repo_pr_ready_blocks_new_build(tmp_path: Path) -> None:
    """A pr-ready issue blocks a second build branch; the pr-ready task is never run (Finding 2)."""
    from acp_factory.runner.loop import _advance_fleet_repo
    from acp_factory.task import LABEL_BUILD, LABEL_PR_READY
    from acp_factory.ui.display import FactoryDisplay

    central = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/core": "~/DEV/core"}}}
    )

    pr_ready_task = TaskContext(
        issue_number=1, title="awaiting merge", labels=[LABEL_PR_READY]
    )
    build_task = TaskContext(issue_number=2, title="next build", labels=[LABEL_BUILD])

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=tmp_path),
        ),
        patch(
            "acp_factory.runner.loop.resolve_base_branch",
            new=AsyncMock(return_value="main"),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=[pr_ready_task, build_task]),
        ),
        patch(
            "acp_factory.runner.loop.run_issue_stage",
            new=AsyncMock(
                return_value=FactoryRunOutcome(
                    succeeded=True,
                    exit_code=0,
                    attempts_used=1,
                    total_duration_seconds=0.0,
                )
            ),
        ) as mock_run,
    ):
        result = await _advance_fleet_repo(
            central,
            "acme/core",
            str(tmp_path),
            dry_run=True,
            verbose=False,
            display=FactoryDisplay(),
        )
        assert result.error is None
        # The pr-ready issue (1) is never passed to run_issue_stage; build (2) is not run either
        # because pr-ready blocks all build/review.
        run_numbers = [c.args[1] for c in mock_run.call_args_list]
        assert 1 not in run_numbers
        assert 2 not in run_numbers


def test_pr_ready_is_not_actionable_stage() -> None:
    """`factory:pr-ready` must not resolve to an actionable stage (Human Gate 2, not runnable)."""
    t = TaskContext(issue_number=1, title="x", labels=[LABEL_PR_READY])
    assert t.current_stage is None


def test_repo_stage_ignores_user_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-7: fleet `resolve_repo_stage` does not inherit the operator's user-level config."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    acp_dir = home / ".acp-factory"
    acp_dir.mkdir(parents=True)
    (acp_dir / "config.toml").write_text(
        'version = "1"\n'
        "[stages.build]\n"
        'pre = ["user-pre"]\n'
        'checks = ["user-check"]\n'
        "[checks.user-check]\n"
        'command = "user cmd"\n',
        encoding="utf-8",
    )

    central = FactoryConfig.model_validate(
        {
            "stages": {
                "build": {
                    "persona": "personas/implementer.md",
                    "pre": ["central-pre"],
                    "checks": ["test"],
                }
            },
            "named_checks": {"test": {"name": "test", "command": "pytest"}},
        }
    )

    bare_repo = tmp_path / "bare"
    bare_repo.mkdir()
    resolved = central.resolve_repo_stage("build", bare_repo)

    assert resolved.setup == ["central-pre"]
    assert [c.name for c in resolved.checks] == ["test"]


def test_resolve_repo_stage_wraps_prompt_with_task_context(tmp_path: Path) -> None:
    """A stage prompt wraps the issue context instead of being overwritten (Finding 1)."""
    central = FactoryConfig.model_validate(
        {
            "stages": {
                "spec": {
                    "persona": "personas/architect.md",
                    "prompt": "prompts/SPEC.md",
                }
            }
        }
    )
    # Write the referenced prompt file so _load_markdown_or_inline resolves it.
    (tmp_path / "prompts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "prompts" / "SPEC.md").write_text(
        "# Specification\nWrite a spec.", encoding="utf-8"
    )

    task_ctx = "## Original Issue Description\nAdd pagination."
    resolved = central.resolve_repo_stage(
        "spec", tmp_path, workspace=tmp_path, task=task_ctx
    )
    assert "# Specification" in resolved.task
    assert "## Task Context" in resolved.task
    assert "Add pagination." in resolved.task


def test_resolve_repo_stage_minimal_fleet_config(tmp_path: Path) -> None:
    """A minimal [fleet]-only config resolves via built-in defaults (Finding 3)."""
    minimal = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/core": "~/DEV/core"}}}
    )
    task_ctx = "## Original Issue Description\nSomething."
    resolved = minimal.resolve_repo_stage(
        "build", tmp_path, workspace=tmp_path, task=task_ctx
    )
    # Fell back to built-in defaults without raising; read_only set for build=False context
    assert resolved.active_stage == "build"
    assert resolved.task == task_ctx  # no prompt to wrap, so task stays as-is


def test_effective_max_review_rounds_precedence() -> None:
    """Top-level max_review_rounds is respected when [fleet].max_review_rounds is unset (Finding 4)."""
    cfg = FactoryConfig.model_validate(
        {"max_review_rounds": 5, "fleet": {"repositories": {"a/b": "~/DEV/b"}}}
    )
    assert cfg.effective_max_review_rounds == 5

    overridden = FactoryConfig.model_validate(
        {"max_review_rounds": 5, "fleet": {"max_review_rounds": 2}}
    )
    assert overridden.effective_max_review_rounds == 2


async def test_ensure_fleet_repo_checkout_rejects_invalid_slug(tmp_path: Path) -> None:
    """A hostile/malformed repo slug is rejected before any git command runs."""
    from acp_factory.runner.worktree import WorktreeError

    for bad_slug in ("../evil", "./x", "a/.hidden", "a", "a/b/c"):
        with patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "", "")),
        ) as mock_git:
            with pytest.raises(WorktreeError):
                await ensure_fleet_repo_checkout(
                    bad_slug, repository_map_value=str(tmp_path)
                )
            # Validation must reject before running any git command
            mock_git.assert_not_awaited()

    # Sanity: a valid slug still works (validation is not over-broad).
    repo = tmp_path / "api"
    (repo / ".git").mkdir(parents=True)
    with patch(
        "acp_factory.runner.worktree._run_git",
        new=AsyncMock(return_value=(0, "", "")),
    ):
        result = await ensure_fleet_repo_checkout(
            "acme/api", repository_map_value=str(repo)
        )
        assert result == repo.resolve()


async def test_list_actionable_issues_retains_pr_ready_for_admission(
    tmp_path: Path,
) -> None:
    """The real list_actionable_issues (not a mock) retains pr-ready for fleet admission (Finding 1)."""
    import json

    from acp_factory.github import list_actionable_issues

    gh_items = [
        {
            "number": 1,
            "title": "awaiting merge",
            "state": "OPEN",
            "body": "",
            "labels": [{"name": "factory:pr-ready"}],
            "comments": [],
            "url": "https://github.com/acme/core/issues/1",
        },
        {
            "number": 2,
            "title": "next build",
            "state": "OPEN",
            "body": "",
            "labels": [{"name": "factory:build"}],
            "comments": [],
            "url": "https://github.com/acme/core/issues/2",
        },
    ]

    with patch(
        "acp_factory.github.run_gh",
        new=AsyncMock(return_value=json.dumps(gh_items)),
    ):
        # Without include_branch_contending: pr-ready dropped (non-fleet next behavior)
        plain = await list_actionable_issues(tmp_path, repo_slug="acme/core")
        assert [t.issue_number for t in plain] == [2]

        # With include_branch_contending: pr-ready retained for admission
        fleet = await list_actionable_issues(
            tmp_path, repo_slug="acme/core", include_branch_contending=True
        )
        assert [t.issue_number for t in fleet] == [1, 2]
        # pr-ready task has no actionable stage but is branch-contending
        pr_ready_task = next(t for t in fleet if t.issue_number == 1)
        assert pr_ready_task.current_stage is None
        assert LABEL_PR_READY in pr_ready_task.labels


async def test_detect_default_branch_falls_back_to_ls_remote(tmp_path: Path) -> None:
    """detect_default_branch falls back to ls-remote when origin/HEAD is absent (Finding 1)."""

    async def fake_git(cwd: Path, *args: str) -> tuple[int, str, str]:
        if args[:2] == ("symbolic-ref",):
            return (1, "", "ref not found")
        if args[0] == "ls-remote":
            return (0, "ref: refs/heads/main\tHEAD\nabcdef\tHEAD", "")
        return (0, "", "")

    with patch(
        "acp_factory.runner.worktree._run_git", new=AsyncMock(side_effect=fake_git)
    ):
        assert await detect_default_branch(tmp_path) == "main"


async def test_run_fleet_next_empty_repositories_returns_empty() -> None:
    """run_fleet_next returns [] instead of raising when [fleet.repositories] is empty (Finding 3)."""
    from acp_factory.runner.loop import run_fleet_next

    cfg = FactoryConfig.model_validate({"fleet": {}})
    result = await run_fleet_next(cfg)
    assert result == []


async def test_collect_fleet_status_does_not_clone(tmp_path: Path) -> None:
    """status --fleet lists via gh --repo without cloning/fetching (read-only)."""

    from acp_factory.runner.loop import collect_fleet_status

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/core": str(tmp_path / "core")}}}
    )
    with (
        patch(
            "acp_factory.runner.loop.list_all_factory_issues",
            new=AsyncMock(return_value=[]),
        ) as mock_list,
        patch(
            "acp_factory.runner.worktree.ensure_fleet_repo_checkout",
            new=AsyncMock(),
        ) as mock_ensure,
    ):
        result = await collect_fleet_status(cfg)
        assert [(s.repo_slug, s.tasks, s.error) for s in result] == [
            ("acme/core", [], None)
        ]
        assert result[0].admission is not None
        mock_list.assert_awaited_once()
        mock_ensure.assert_not_awaited()


async def test_run_fleet_next_isolates_repo_errors(tmp_path: Path) -> None:
    """A failing repo must never block the next repo from advancing (Finding 1)."""
    from acp_factory.runner.loop import run_fleet_next
    from acp_factory.runner.orchestrator import FactoryRunOutcome
    from acp_factory.runner.worktree import WorktreeError

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/a": "~/DEV/a", "acme/b": "~/DEV/b"}}}
    )

    async def fake_checkout(repo_slug: str, *, repository_map_value: str) -> Path:
        if repo_slug == "acme/a":
            raise WorktreeError("missing checkout")
        return tmp_path

    spec_task = TaskContext(issue_number=1, title="x", labels=[LABEL_SPEC])

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(side_effect=fake_checkout),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=[spec_task]),
        ),
        patch(
            "acp_factory.runner.loop.run_issue_stage",
            new=AsyncMock(
                return_value=FactoryRunOutcome(
                    succeeded=True,
                    exit_code=0,
                    attempts_used=1,
                    total_duration_seconds=0.0,
                )
            ),
        ),
    ):
        results = await run_fleet_next(cfg)

    assert [r.repo_slug for r in results] == ["acme/a", "acme/b"]
    assert results[0].error is not None
    assert "missing checkout" in results[0].error
    assert results[1].error is None
    assert results[1].issues_processed == 1


async def test_collect_fleet_status_missing_checkout_uses_valid_cwd(
    tmp_path: Path,
) -> None:
    """A not-yet-cloned fleet repo lists remote issues via a valid cwd (Finding 3)."""
    from acp_factory.runner.loop import collect_fleet_status

    missing = tmp_path / "not-cloned"
    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/core": str(missing)}}}
    )
    with patch(
        "acp_factory.runner.loop.list_all_factory_issues",
        new=AsyncMock(return_value=[]),
    ) as mock_list:
        result = await collect_fleet_status(cfg)

    assert [(s.repo_slug, s.tasks, s.error) for s in result] == [
        ("acme/core", [], None)
    ]
    call = mock_list.call_args
    assert call is not None
    # cwd is positional; must exist or create_subprocess_exec(..., cwd=...) raises.
    assert call.args[0].exists()
    assert call.kwargs["repo_slug"] == "acme/core"
    assert call.kwargs["scan_worktrees"] is False


async def test_run_issue_stage_consumes_base_config_overlay(tmp_path: Path) -> None:
    """run_issue_stage resolves fleet base_config via resolve_repo_stage (Finding 1)."""
    from acp_factory.runner.loop import run_issue_stage
    from acp_factory.runner.orchestrator import FactoryRunOutcome

    repo = tmp_path / "core"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        'version = "1"\n'
        "[stages.spec]\n"
        'pre = ["uv sync"]\n'
        'checks = ["lint"]\n'
        "[checks.lint]\n"
        'command = "uv run ruff check ."\n',
        encoding="utf-8",
    )

    central = FactoryConfig.model_validate(
        {
            "fleet": {"repositories": {"acme/core": str(repo)}},
            "stages": {
                "spec": {
                    "persona": "personas/architect.md",
                    "checks": ["test"],
                }
            },
            "named_checks": {"test": {"name": "test", "command": "pytest"}},
        }
    )

    spec_task = TaskContext(
        issue_number=1,
        title="x",
        labels=[LABEL_SPEC],
        url="https://github.com/acme/core/issues/1",
    )

    with (
        patch(
            "acp_factory.runner.loop.fetch_issue",
            new=AsyncMock(return_value=spec_task),
        ),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(
                return_value=FactoryRunOutcome(
                    succeeded=True,
                    exit_code=0,
                    attempts_used=1,
                    total_duration_seconds=0.0,
                    last_response_text="",
                    run_dir=tmp_path / "runs",
                )
            ),
        ) as mock_run_factory,
    ):
        outcome = await run_issue_stage(
            repo,
            1,
            base_config=central,
            repo_slug="acme/core",
            dry_run=True,
        )
        assert outcome.succeeded

    resolved = mock_run_factory.call_args.args[0]
    # Central persona is inherited; repo pre + checks overlay the central stage.
    assert resolved.agent.persona == "personas/architect.md"
    assert resolved.setup == ["uv sync"]
    assert [c.name for c in resolved.checks] == ["lint"]
    assert resolved.checks[0].cmd == "uv run ruff check ."
    assert mock_run_factory.call_args.kwargs["repo_slug"] == "acme/core"
    assert mock_run_factory.call_args.kwargs["issue_number"] == 1


def test_display_run_header_and_attempt_banner_context() -> None:
    from io import StringIO

    from rich.console import Console

    from acp_factory.config import FactoryConfig
    from acp_factory.ui.display import FactoryDisplay

    cfg = FactoryConfig.model_validate(
        {
            "task": "Test task",
            "stages": {
                "spec": {
                    "agent": "opencode",
                    "mode": "plan",
                    "read_only": True,
                }
            },
        }
    )
    cfg.active_stage = "spec"

    buf = StringIO()
    display = FactoryDisplay(custom_console=Console(file=buf, width=120))
    display.show_run_header(
        cfg,
        Path("/tmp/repo"),
        repo_slug="acme/widget",
        issue_number=42,
        issue_title="fix widget alignment",
    )
    display.show_attempt_banner(1, 3, context="#42 · spec")

    output = buf.getvalue()
    assert "acme/widget" in output
    assert "#42" in output
    assert "fix widget alignment" in output
    assert "spec" in output
    assert "Worker Attempt" in output
    assert "1 / 3" in output


async def test_run_fleet_next_respects_limit(tmp_path: Path) -> None:
    """run_fleet_next halts once `limit` total issues across repos are processed."""
    from acp_factory.runner.loop import run_fleet_next
    from acp_factory.runner.orchestrator import FactoryRunOutcome

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/a": "~/DEV/a", "acme/b": "~/DEV/b"}}}
    )

    t1 = TaskContext(issue_number=1, title="issue 1", labels=[LABEL_SPEC])
    t2 = TaskContext(issue_number=2, title="issue 2", labels=[LABEL_SPEC])

    mock_run_stage = AsyncMock(
        return_value=FactoryRunOutcome(
            succeeded=True,
            exit_code=0,
            attempts_used=1,
            total_duration_seconds=0.0,
        )
    )

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=tmp_path),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=[t1, t2]),
        ),
        patch("acp_factory.runner.loop.run_issue_stage", new=mock_run_stage),
    ):
        results = await run_fleet_next(cfg, limit=1)

    assert mock_run_stage.call_count == 1
    assert len(results) == 1
    assert results[0].repo_slug == "acme/a"
    assert results[0].issues_processed == 1


@pytest.mark.parametrize("command", ["next", "status"])
def test_cli_next_and_status_help_flags(command: str) -> None:
    """Verify --limit / -n and --fleet-config are exposed in CLI help for next and status."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    result = CliRunner().invoke(app, [command, "--help"])
    assert result.exit_code == 0
    assert "--limit" in result.output or "-n" in result.output
    assert "--fleet-config" in result.output


def test_cli_next_fleet_effective_limit_defaults(tmp_path: Path) -> None:
    """CLI next in fleet mode defaults to limit=1 when neither --limit nor --all is passed."""
    from unittest.mock import AsyncMock, patch

    from typer.testing import CliRunner

    from acp_factory.cli import app
    from acp_factory.config import FactoryConfig

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )

    runner = CliRunner()
    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=cfg),
        patch(
            "acp_factory.runner.loop.run_fleet_next", new_callable=AsyncMock
        ) as mock_fleet_next,
    ):
        mock_fleet_next.return_value = []
        # Case 1: no flags -> effective_limit=1
        res = runner.invoke(app, ["next", "--fleet"])
        assert res.exit_code == 0
        assert mock_fleet_next.call_args.kwargs["limit"] == 1

        # Case 2: --all -> effective_limit=None
        mock_fleet_next.reset_mock()
        res = runner.invoke(app, ["next", "--fleet", "--all"])
        assert res.exit_code == 0
        assert mock_fleet_next.call_args.kwargs["limit"] is None

        # Case 3: --limit 5 -> effective_limit=5
        mock_fleet_next.reset_mock()
        res = runner.invoke(app, ["next", "--fleet", "-n", "5"])
        assert res.exit_code == 0
        assert mock_fleet_next.call_args.kwargs["limit"] == 5


def _write_fleet_toml(path: Path, repos: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["[repositories]"]
    lines.extend(f'"{slug}" = "{checkout}"' for slug, checkout in repos.items())
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_fleet_config_from_file(tmp_path: Path) -> None:
    """AC-5: both nested `[fleet]` and flat root-level keys parse into a FleetConfig."""
    from acp_factory.config import FleetConfig

    nested = tmp_path / "nested.toml"
    nested.write_text(
        "[fleet]\n"
        "max_active_branches_per_repo = 2\n"
        "max_review_rounds = 4\n"
        "[fleet.repositories]\n"
        '"acme/core" = "~/DEV/core"\n',
        encoding="utf-8",
    )
    nested_cfg = FleetConfig.from_file(nested)
    assert nested_cfg.repositories == {"acme/core": "~/DEV/core"}
    assert nested_cfg.max_active_branches_per_repo == 2
    assert nested_cfg.max_review_rounds == 4

    flat = tmp_path / "flat.toml"
    flat.write_text(
        "max_active_branches_per_repo = 3\n"
        "max_review_rounds = 5\n"
        "[repositories]\n"
        '"acme/api" = "~/DEV/api"\n',
        encoding="utf-8",
    )
    flat_cfg = FleetConfig.from_file(flat)
    assert flat_cfg.repositories == {"acme/api": "~/DEV/api"}
    assert flat_cfg.max_active_branches_per_repo == 3
    assert flat_cfg.max_review_rounds == 5


def test_fleet_config_from_file_rejects_bad_inputs(tmp_path: Path) -> None:
    """Malformed paths, extensions, TOML syntax, and invalid schemas are rejected explicitly."""
    from acp_factory.config import FleetConfig

    with pytest.raises(FileNotFoundError):
        FleetConfig.from_file(tmp_path / "missing.toml")

    wrong_ext = tmp_path / "fleet.json"
    wrong_ext.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported fleet config file extension"):
        FleetConfig.from_file(wrong_ext)

    malformed = tmp_path / "malformed.toml"
    malformed.write_text("[repositories\n", encoding="utf-8")
    with pytest.raises(ValueError):
        FleetConfig.from_file(malformed)

    # Out-of-range concurrency cap must not be silently coerced.
    invalid = tmp_path / "invalid.toml"
    invalid.write_text("max_active_branches_per_repo = 0\n", encoding="utf-8")
    with pytest.raises(ValueError):
        FleetConfig.from_file(invalid)


def test_discover_fleet_config_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`~/.acp-factory/fleet.toml` wins over the XDG fallback, and None when neither exists."""
    from acp_factory.config import discover_fleet_config

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    assert discover_fleet_config() is None

    _write_fleet_toml(
        home / ".config/acp-factory/fleet.toml", {"acme/xdg": "~/DEV/xdg"}
    )
    xdg_only = discover_fleet_config()
    assert xdg_only is not None
    assert xdg_only.repositories == {"acme/xdg": "~/DEV/xdg"}

    _write_fleet_toml(
        home / ".acp-factory/fleet.toml", {"acme/primary": "~/DEV/primary"}
    )
    primary = discover_fleet_config()
    assert primary is not None
    assert primary.repositories == {"acme/primary": "~/DEV/primary"}


@pytest.mark.parametrize(
    ("explicit_cli", "expected_repos"),
    [
        (False, {"acme/core": "~/DEV/core"}),
        (True, {"acme/explicit": "~/DEV/explicit"}),
    ],
    ids=["auto_loads_home_when_repo_has_no_fleet", "explicit_cli_option_overrides"],
)
def test_cli_next_fleet_config_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_cli: bool,
    expected_repos: dict[str, str],
) -> None:
    """`next --fleet` overlays user fleet.toml when absent, and `--fleet-config` overrides all."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _write_fleet_toml(home / ".acp-factory/fleet.toml", {"acme/core": "~/DEV/core"})

    if explicit_cli:
        explicit = tmp_path / "custom-fleet.toml"
        _write_fleet_toml(explicit, {"acme/explicit": "~/DEV/explicit"})
        repo_cfg = FactoryConfig.model_validate(
            {"fleet": {"repositories": {"acme/repo": "~/DEV/repo"}}}
        )
        args = ["next", "--fleet-config", str(explicit)]
    else:
        workspace = tmp_path / "repo"
        (workspace / ".factory").mkdir(parents=True)
        (workspace / ".factory" / "config.toml").write_text(
            'version = "1"\n', encoding="utf-8"
        )
        repo_cfg = FactoryConfig.discover(workspace)
        assert repo_cfg.fleet is None
        args = ["next", "--fleet", "--workspace", str(workspace)]

    captured: dict[str, FactoryConfig] = {}

    async def fake_fleet_next(config: FactoryConfig, **kwargs: object):
        captured["config"] = config
        return []

    runner = CliRunner()
    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=repo_cfg),
        patch("acp_factory.runner.loop.run_fleet_next", new=fake_fleet_next),
    ):
        result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    overlaid = captured["config"].fleet
    assert overlaid is not None
    assert overlaid.repositories == expected_repos

    if explicit_cli:
        with pytest.raises(FileNotFoundError):
            repo_cfg.with_fleet_overlay(tmp_path / "does-not-exist.toml")


@pytest.mark.parametrize(
    ("repo_fleet_toml", "expected_repos"),
    [
        ("", {"acme/api": "~/DEV/api"}),
        (
            '[fleet.repositories]\n"acme/repo" = "~/DEV/repo"\n',
            {"acme/repo": "~/DEV/repo"},
        ),
    ],
    ids=["falls_back_to_xdg", "preserves_repo_local_fleet"],
)
def test_fleet_config_overlay_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repo_fleet_toml: str,
    expected_repos: dict[str, str],
) -> None:
    """Repo-local [fleet] wins over operator overlay; otherwise falls back to XDG fleet.toml."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _write_fleet_toml(
        home / ".config/acp-factory/fleet.toml", {"acme/api": "~/DEV/api"}
    )

    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        f'version = "1"\n{repo_fleet_toml}', encoding="utf-8"
    )
    cfg = FactoryConfig.discover(workspace)
    overlaid = cfg.with_fleet_overlay()

    assert overlaid.fleet is not None
    assert overlaid.fleet.repositories == expected_repos
    if not repo_fleet_toml:
        assert cfg.fleet is None


async def test_runner_loop_overlays_fleet_when_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-7: runner entrypoints inherit the operator-level fleet config when `fleet is None`."""
    from acp_factory.runner.loop import collect_fleet_status, run_fleet_next

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _write_fleet_toml(home / ".acp-factory/fleet.toml", {"acme/core": str(tmp_path)})

    spec_task = TaskContext(issue_number=1, title="x", labels=[LABEL_SPEC])

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=tmp_path),
        ),
        patch(
            "acp_factory.runner.loop.resolve_base_branch",
            new=AsyncMock(return_value="main"),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=[spec_task]),
        ),
        patch(
            "acp_factory.runner.loop.run_issue_stage",
            new=AsyncMock(
                return_value=FactoryRunOutcome(
                    succeeded=True,
                    exit_code=0,
                    attempts_used=1,
                    total_duration_seconds=0.0,
                )
            ),
        ),
    ):
        results = await run_fleet_next(FactoryConfig())

    assert [r.repo_slug for r in results] == ["acme/core"]

    with patch(
        "acp_factory.runner.loop.list_all_factory_issues",
        new=AsyncMock(return_value=[]),
    ):
        status = await collect_fleet_status(FactoryConfig())

    assert [(s.repo_slug, s.tasks, s.error) for s in status] == [
        ("acme/core", [], None)
    ]


def _blocked_task(
    number: int,
    *labels: str,
    blockers: list[IssueBlocker] | None = None,
    state: str = "OPEN",
    repo_slug: str | None = "acme/repo",
) -> TaskContext:
    url = f"https://github.com/{repo_slug}/issues/{number}" if repo_slug else ""
    return TaskContext(
        issue_number=number,
        title=f"Issue {number}",
        state=state,
        url=url,
        labels=list(labels),
        blocked_by=blockers or [],
    )


def _cycle_task(
    number: int, blocker_numbers: list[int], repo_slug: str = "acme/repo"
) -> TaskContext:
    return _blocked_task(
        number,
        LABEL_BUILD,
        repo_slug=repo_slug,
        blockers=[
            IssueBlocker(issue_number=b, repo_slug=repo_slug, state="OPEN")
            for b in blocker_numbers
        ],
    )


@pytest.mark.parametrize(
    ("blocker_slug", "blocker_state"),
    [
        ("acme/repo", "OPEN"),
        (None, None),
        ("acme/lib", "OPEN"),
        ("acme/lib", None),
    ],
    ids=[
        "same_repo_open",
        "same_repo_unknown",
        "cross_repo_open",
        "cross_repo_unknown",
    ],
)
def test_build_repo_admission_blocker_gates_all_stages(
    blocker_slug: str | None, blocker_state: str | None
) -> None:
    """AC-1: OPEN or unknown same/cross-repo blockers withhold runnable admission."""
    blocked = _blocked_task(
        10,
        LABEL_SPEC,
        blockers=[
            IssueBlocker(issue_number=9, repo_slug=blocker_slug, state=blocker_state)
        ],
    )
    unblocked = _blocked_task(11, LABEL_SPEC)
    admission = build_repo_admission("acme/repo", [blocked, unblocked])

    assert [t.issue_number for t in admission.actionable_issues] == [11]
    assert [b.task.issue_number for b in admission.blocked_issues] == [10]
    assert [bl.issue_number for bl in admission.blocked_issues[0].blockers] == [9]
    assert admission.dependency_cycles == []


def test_build_repo_admission_blocker_preserves_branch_slot() -> None:
    """AC-1: a blocked lower-numbered build issue cannot starve the next branch slot."""
    blocked = _blocked_task(
        10,
        LABEL_BUILD,
        blockers=[IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN")],
    )
    unblocked = _blocked_task(11, LABEL_BUILD)
    admission = build_repo_admission(
        "acme/repo", [blocked, unblocked], max_active_branches_per_repo=1
    )

    assert [t.issue_number for t in admission.build_review_issues] == [11]
    assert [t.issue_number for t in admission.actionable_issues] == [11]
    assert [b.task.issue_number for b in admission.blocked_issues] == [10]


def test_build_repo_admission_blocker_retains_pr_ready() -> None:
    """AC-1: pr-ready gate issues stay in pr_ready_issues and never consume the branch slot."""
    pr_ready = _blocked_task(
        10,
        LABEL_PR_READY,
        LABEL_BUILD,
        blockers=[IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN")],
    )
    build = _blocked_task(11, LABEL_BUILD)
    admission = build_repo_admission("acme/repo", [pr_ready, build])

    assert [t.issue_number for t in admission.pr_ready_issues] == [10]
    assert admission.has_pr_ready is True
    assert [t.issue_number for t in admission.actionable_issues] == [11]
    assert [t.issue_number for t in admission.build_review_issues] == [11]
    assert [b.task.issue_number for b in admission.blocked_issues] == [10]


def test_build_repo_admission_blocker_exempts_done() -> None:
    """AC-1: orchestrator-only cleanup stages ignore blockers so worktrees are reclaimed."""
    done = _blocked_task(
        10,
        LABEL_DONE,
        state="CLOSED",
        blockers=[IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN")],
    )
    admission = build_repo_admission("acme/repo", [done], config=FactoryConfig())

    assert [t.issue_number for t in admission.actionable_issues] == [10]
    assert admission.blocked_issues == []


@pytest.mark.parametrize("resolution", ["native", "in_batch", "known_states"])
def test_build_repo_admission_closed_blocker_unblocks(resolution: str) -> None:
    """AC-2: only CLOSED blockers unblock, via payload, batch state, or hydration."""
    tasks: list[TaskContext]
    known_states: dict[tuple[str | None, int], str] | None = None
    if resolution == "native":
        tasks = [
            _blocked_task(
                10,
                LABEL_BUILD,
                blockers=[
                    IssueBlocker(issue_number=9, repo_slug="acme/lib", state="CLOSED")
                ],
            )
        ]
    elif resolution == "in_batch":
        tasks = [
            _blocked_task(
                10,
                LABEL_BUILD,
                blockers=[IssueBlocker(issue_number=9, repo_slug="acme/repo")],
            ),
            _blocked_task(9, LABEL_COMPLETED, state="CLOSED", repo_slug="acme/repo"),
        ]
    else:
        tasks = [
            _blocked_task(
                10,
                LABEL_BUILD,
                blockers=[IssueBlocker(issue_number=9, repo_slug="acme/lib")],
            )
        ]
        known_states = {("acme/lib", 9): "CLOSED"}

    admission = build_repo_admission(
        "acme/repo", tasks, known_blocker_states=known_states
    )

    assert [t.issue_number for t in admission.actionable_issues] == [10]
    assert [t.issue_number for t in admission.build_review_issues] == [10]
    assert admission.blocked_issues == []


@pytest.mark.parametrize(
    ("edges", "expected_cycles"),
    [
        ({10: [10]}, [["acme/repo#10", "acme/repo#10"]]),
        (
            {10: [11], 11: [10]},
            [["acme/repo#10", "acme/repo#11", "acme/repo#10"]],
        ),
        (
            {10: [11], 11: [12], 12: [10]},
            [
                [
                    "acme/repo#10",
                    "acme/repo#11",
                    "acme/repo#12",
                    "acme/repo#10",
                ]
            ],
        ),
    ],
    ids=["self_loop", "two_node", "three_node"],
)
def test_build_repo_admission_cycle_detection(
    edges: dict[int, list[int]], expected_cycles: list[list[str]]
) -> None:
    """AC-3: self, two-node, and three-node cycles are canonicalized and excluded."""
    tasks = [_cycle_task(number, blockers) for number, blockers in edges.items()]
    admission = build_repo_admission("acme/repo", tasks)

    assert admission.dependency_cycles == expected_cycles
    assert admission.actionable_issues == []
    assert admission.build_review_issues == []
    assert {b.task.issue_number for b in admission.blocked_issues} == set(edges)


def test_build_repo_admission_cycle_closed_edge_not_reported() -> None:
    """AC-3: a CLOSED edge breaks the cycle and creates no false positive."""
    dependent = _cycle_task(10, [11])
    closed_edge = _blocked_task(
        11,
        LABEL_BUILD,
        blockers=[IssueBlocker(issue_number=10, repo_slug="acme/repo", state="CLOSED")],
    )
    admission = build_repo_admission("acme/repo", [dependent, closed_edge])

    assert admission.dependency_cycles == []
    assert [t.issue_number for t in admission.actionable_issues] == [11]
    assert [b.task.issue_number for b in admission.blocked_issues] == [10]


def test_build_repo_admission_cycle_detection_bounded_on_dense_graph() -> None:
    """AC-3: dense blocker graphs cap cycle reporting instead of enumerating every path."""
    numbers = list(range(1, 10))
    tasks = [
        _cycle_task(number, [other for other in numbers if other != number])
        for number in numbers
    ]
    admission = build_repo_admission("acme/repo", tasks)

    assert admission.dependency_cycles
    assert len(admission.dependency_cycles) <= MAX_DEPENDENCY_CYCLES
    assert admission.actionable_issues == []
    assert {b.task.issue_number for b in admission.blocked_issues} == set(numbers)


def _outcome() -> FactoryRunOutcome:
    return FactoryRunOutcome(
        succeeded=True, exit_code=0, attempts_used=1, total_duration_seconds=0.0
    )


@pytest.mark.parametrize(
    ("args", "expected_numbers"),
    [
        ([], [11]),
        (["--limit", "1"], [11]),
        (["--all"], [11, 12]),
    ],
    ids=["default_first", "explicit_limit", "all"],
)
def test_next_blocker_skips_to_unblocked_issue(
    tmp_path: Path, args: list[str], expected_numbers: list[int]
) -> None:
    """AC-4: single-repo next skips blocked issues and respects limit/all slicing."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    blocked = _blocked_task(
        10,
        LABEL_SPEC,
        blockers=[IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN")],
    )
    tasks = [blocked, _blocked_task(11, LABEL_SPEC), _blocked_task(12, LABEL_SPEC)]
    run_stage = AsyncMock(return_value=_outcome())

    with (
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=tasks),
        ),
        patch("acp_factory.cli.run_issue_stage", new=run_stage),
    ):
        result = CliRunner().invoke(app, ["next", "--workspace", str(tmp_path), *args])

    assert result.exit_code == 0, result.output
    assert [call.args[1] for call in run_stage.await_args_list] == expected_numbers


def test_next_blocker_reports_all_blocked_without_running(tmp_path: Path) -> None:
    """AC-4: when every actionable issue is blocked, report them and exit 0."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    blocked = _blocked_task(
        10,
        LABEL_SPEC,
        blockers=[IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN")],
    )
    run_stage = AsyncMock(return_value=_outcome())

    with (
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=[blocked]),
        ),
        patch("acp_factory.cli.run_issue_stage", new=run_stage),
    ):
        result = CliRunner().invoke(app, ["next", "--workspace", str(tmp_path)])

    assert result.exit_code == 0, result.output
    run_stage.assert_not_awaited()
    output = " ".join(result.output.split())
    assert "1 actionable issue(s) blocked by open prerequisites" in output
    assert "#10" in output
    assert "acme/repo#9" in output


def test_next_cycle_warns_and_skips(tmp_path: Path) -> None:
    """AC-4: cyclic issues are surfaced with a warning and never run."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    tasks = [_cycle_task(10, [11]), _cycle_task(11, [10])]
    run_stage = AsyncMock(return_value=_outcome())

    with (
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=tasks),
        ),
        patch("acp_factory.cli.run_issue_stage", new=run_stage),
    ):
        result = CliRunner().invoke(app, ["next", "--workspace", str(tmp_path)])

    assert result.exit_code == 0, result.output
    run_stage.assert_not_awaited()
    output = " ".join(result.output.split())
    assert "Dependency cycle detected:" in output
    assert "acme/repo#10 -> acme/repo#11 -> acme/repo#10" in output


async def test_run_fleet_next_blocker_skips_prep_issue(tmp_path: Path) -> None:
    """AC-5: fleet prep skips blocked triage/spec issues for the next unblocked one."""
    from acp_factory.runner.loop import run_fleet_next

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    tasks = [
        _blocked_task(
            10,
            LABEL_SPEC,
            blockers=[
                IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN")
            ],
        ),
        _blocked_task(11, LABEL_SPEC),
    ]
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
        results = await run_fleet_next(cfg)

    assert [call.args[1] for call in run_stage.await_args_list] == [11]
    admission = results[0].admission
    assert admission is not None
    assert [b.task.issue_number for b in admission.blocked_issues] == [10]


async def test_run_fleet_next_blocker_skips_build_issue(tmp_path: Path) -> None:
    """AC-5: fleet branch-contending phase admits the next unblocked build/review issue."""
    from acp_factory.runner.loop import run_fleet_next

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    tasks = [
        _blocked_task(
            10,
            LABEL_BUILD,
            blockers=[
                IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN")
            ],
        ),
        _blocked_task(11, LABEL_BUILD),
    ]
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
        patch(
            "acp_factory.runner.loop.resolve_base_branch",
            new=AsyncMock(return_value="main"),
        ),
        patch("acp_factory.runner.loop.run_issue_stage", new=run_stage),
    ):
        results = await run_fleet_next(cfg)

    assert [call.args[1] for call in run_stage.await_args_list] == [11]
    admission = results[0].admission
    assert admission is not None
    assert [t.issue_number for t in admission.build_review_issues] == [11]


async def test_run_fleet_next_cycle_surfaces_admission(tmp_path: Path) -> None:
    """AC-5: fleet cycles are attached to the result without hanging the pass."""
    from acp_factory.runner.loop import run_fleet_next

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    tasks = [_cycle_task(10, [11]), _cycle_task(11, [10])]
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
        results = await run_fleet_next(cfg)

    run_stage.assert_not_awaited()
    admission = results[0].admission
    assert admission is not None
    assert admission.dependency_cycles == [
        ["acme/repo#10", "acme/repo#11", "acme/repo#10"]
    ]


def test_cli_next_cycle_fleet_warns_without_aborting(tmp_path: Path) -> None:
    """AC-5: `next --fleet` prints cycle warnings but still exits 0."""
    from typer.testing import CliRunner

    from acp_factory.cli import app
    from acp_factory.github import RepoAdmission
    from acp_factory.runner.loop import FleetRepoResult

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    admission = RepoAdmission(
        repo_slug="acme/repo",
        dependency_cycles=[["acme/repo#10", "acme/repo#11", "acme/repo#10"]],
    )

    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=cfg),
        patch(
            "acp_factory.runner.loop.run_fleet_next",
            new=AsyncMock(
                return_value=[
                    FleetRepoResult(repo_slug="acme/repo", admission=admission)
                ]
            ),
        ),
    ):
        result = CliRunner().invoke(app, ["next", "--fleet"])

    assert result.exit_code == 0, result.output
    output = " ".join(result.output.split())
    assert "Dependency cycle detected:" in output
    assert "acme/repo#10 -> acme/repo#11 -> acme/repo#10" in output


def test_status_fleet_renders_blockers_and_cycles(tmp_path: Path) -> None:
    """`status --fleet` shows open blockers per repo and prints cycle warnings (AC-3)."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    blocked = _blocked_task(
        10,
        LABEL_SPEC,
        blockers=[
            IssueBlocker(issue_number=9, repo_slug="acme/repo", state="OPEN"),
            IssueBlocker(issue_number=7, repo_slug="acme/lib", state="OPEN"),
        ],
    )
    tasks = [blocked, _cycle_task(20, [21]), _cycle_task(21, [20])]
    out = StringIO()

    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=cfg),
        patch(
            "acp_factory.runner.loop.list_all_factory_issues",
            new=AsyncMock(return_value=tasks),
        ),
        patch(
            "acp_factory.cli.console",
            new=Console(file=out, force_terminal=False, width=200),
        ),
    ):
        result = CliRunner().invoke(
            app, ["status", "--fleet", "--workspace", str(tmp_path)]
        )

    assert result.exit_code == 0, result.output
    rendered = " ".join(out.getvalue().split())
    assert "Blocked (spec; blocked by #9, acme/lib#7)" in rendered
    assert "Dependency cycle detected:" in rendered
    assert "acme/repo#20 -> acme/repo#21 -> acme/repo#20" in rendered


async def test_collect_fleet_status_attaches_admission(tmp_path: Path) -> None:
    """Per-repo status carries a `RepoAdmission` with blockers/cycles (AC-3)."""
    from acp_factory.runner.loop import collect_fleet_status

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    tasks = [_cycle_task(10, [11]), _cycle_task(11, [10])]

    with patch(
        "acp_factory.runner.loop.list_all_factory_issues",
        new=AsyncMock(return_value=tasks),
    ):
        status = await collect_fleet_status(cfg)

    assert len(status) == 1
    admission = status[0].admission
    assert admission is not None
    assert [b.task.issue_number for b in admission.blocked_issues] == [10, 11]
    assert admission.dependency_cycles == [
        ["acme/repo#10", "acme/repo#11", "acme/repo#10"]
    ]


# --- Issue #152: `[github] blocked_by` fleet plumbing -------------------------


async def test_collect_fleet_status_forwards_blocked_by_config(tmp_path: Path) -> None:
    from acp_factory.runner.loop import collect_fleet_status

    cfg = FactoryConfig.model_validate(
        {
            "github": {"blocked_by": "off"},
            "fleet": {"repositories": {"acme/core": str(tmp_path / "core")}},
        }
    )
    with patch(
        "acp_factory.runner.loop.list_all_factory_issues",
        new=AsyncMock(return_value=[]),
    ) as mock_list:
        await collect_fleet_status(cfg)

    forwarded = mock_list.call_args.kwargs["config"]
    assert forwarded.github.blocked_by == "off"


async def test_run_fleet_next_forwards_blocked_by_config(tmp_path: Path) -> None:
    from acp_factory.runner.loop import run_fleet_next

    cfg = FactoryConfig.model_validate(
        {
            "github": {"blocked_by": "off"},
            "fleet": {"repositories": {"acme/core": str(tmp_path / "core")}},
        }
    )
    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=tmp_path),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=[]),
        ) as mock_list,
    ):
        await run_fleet_next(cfg)

    forwarded = mock_list.call_args.kwargs["config"]
    assert forwarded.github.blocked_by == "off"


async def test_advance_fleet_repo_uses_repo_base_branch(tmp_path: Path) -> None:
    """AC-4: fleet worktrees branch from the repo-local base_branch."""
    from acp_factory.runner.loop import _advance_fleet_repo
    from acp_factory.ui.display import FactoryDisplay

    repo = tmp_path / "core"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        'version = "1"\nbase_branch = "develop"\n', encoding="utf-8"
    )
    central = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/core": str(repo)}}}
    )
    build_task = TaskContext(issue_number=11, title="Build", labels=[LABEL_BUILD])

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=repo),
        ),
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=[build_task]),
        ),
        patch(
            "acp_factory.runner.loop.run_issue_stage",
            new=AsyncMock(
                return_value=FactoryRunOutcome(
                    succeeded=True,
                    exit_code=0,
                    attempts_used=1,
                    total_duration_seconds=0.0,
                )
            ),
        ) as mock_run,
    ):
        await _advance_fleet_repo(
            central,
            "acme/core",
            str(repo),
            dry_run=True,
            verbose=False,
            display=FactoryDisplay(),
        )

    assert mock_run.call_args.kwargs["base_ref"] == "origin/develop"


async def test_run_issue_stage_resolves_fleet_base_branch(tmp_path: Path) -> None:
    """AC-4: run_issue_stage threads the base branch into worktree refs and prompts."""
    from acp_factory.runner.loop import run_issue_stage
    from acp_factory.runner.orchestrator import FactoryRunOutcome

    repo = tmp_path / "core"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        'version = "1"\nbase_branch = "develop"\n', encoding="utf-8"
    )
    central = FactoryConfig.model_validate(
        {
            "fleet": {"repositories": {"acme/core": str(repo)}},
            "stages": {"build": {}},
        }
    )
    build_task = TaskContext(
        issue_number=12,
        title="Build",
        labels=[LABEL_BUILD],
        url="https://github.com/acme/core/issues/12",
    )
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.0,
    )

    with (
        patch(
            "acp_factory.runner.loop.fetch_issue",
            new=AsyncMock(return_value=build_task),
        ),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=outcome),
        ) as mock_run_factory,
        patch(
            "acp_factory.runner.loop.apply_stage_outcome",
            new=AsyncMock(return_value=outcome),
        ),
    ):
        await run_issue_stage(
            repo,
            12,
            base_config=central,
            repo_slug="acme/core",
            dry_run=True,
        )

    assert mock_run_factory.call_args.kwargs["base_ref"] == "origin/develop"
    assert mock_run_factory.call_args.kwargs["base_branch"] == "develop"
    resolved = mock_run_factory.call_args.args[0]
    assert "- **Base Branch:** `develop`" in resolved.task


async def test_run_fleet_next_provider_deferred_stops_fleet_and_remaining_issues(
    tmp_path: Path,
) -> None:
    from acp_factory.runner.loop import run_fleet_next
    from acp_factory.runner.orchestrator import FailureKind
    from acp_factory.ui.display import FactoryDisplay

    cfg = FactoryConfig.model_validate(
        {
            "fleet": {
                "repositories": {
                    "acme/a": str(tmp_path / "a"),
                    "acme/b": str(tmp_path / "b"),
                }
            }
        }
    )
    deferred = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=1,
        total_duration_seconds=0.1,
        failure_reason="Provider quota exhausted: insufficient credits",
        failure_kind=FailureKind.QUOTA_EXHAUSTED,
        agent_name="opencode",
    )
    spec_tasks = [
        _task(1, LABEL_SPEC),
        _task(2, LABEL_SPEC),
    ]
    run_stage = AsyncMock(return_value=deferred)
    buffer = StringIO()
    display = FactoryDisplay(
        Console(file=buffer, width=200, highlight=False), quiet=True
    )

    with (
        patch(
            "acp_factory.runner.loop.ensure_fleet_repo_checkout",
            new=AsyncMock(return_value=tmp_path),
        ) as mock_checkout,
        patch(
            "acp_factory.runner.loop.list_actionable_issues",
            new=AsyncMock(return_value=spec_tasks),
        ),
        patch("acp_factory.runner.loop.run_issue_stage", new=run_stage),
    ):
        results = await run_fleet_next(cfg, display=display)

    assert [r.repo_slug for r in results] == ["acme/a"]
    assert results[0].deferred_kind is FailureKind.QUOTA_EXHAUSTED
    assert results[0].deferred_reason == deferred.failure_reason
    assert results[0].deferred_agent == "opencode"
    assert results[0].error is None
    assert run_stage.await_count == 1
    assert mock_checkout.await_count == 1
    assert "deferred" in buffer.getvalue().lower()


@pytest.mark.parametrize(
    "next_args",
    [["--all"], ["-n", "2"]],
    ids=["all", "limit"],
)
def test_next_stops_on_provider_deferred(tmp_path: Path, next_args: list[str]) -> None:
    from typer.testing import CliRunner

    from acp_factory.cli import app
    from acp_factory.runner.orchestrator import FailureKind

    tasks = [_task(10, LABEL_SPEC), _task(11, LABEL_SPEC)]
    deferred = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=1,
        total_duration_seconds=0.1,
        failure_reason="Provider rate limit: too many requests",
        failure_kind=FailureKind.RATE_LIMITED,
        agent_name="opencode",
    )
    run_stage = AsyncMock(return_value=deferred)

    with (
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=tasks),
        ),
        patch("acp_factory.cli.run_issue_stage", new=run_stage),
    ):
        result = CliRunner().invoke(
            app, ["next", "--workspace", str(tmp_path), *next_args]
        )

    assert result.exit_code == 1, result.output
    assert run_stage.await_count == 1
    output = " ".join(result.output.split()).lower()
    assert "defer" in output
    assert "rate_limited" in output
    assert "skipped" in output
    assert "preserved" in output


def test_next_fleet_summary_reports_provider_deferred(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from acp_factory.cli import app
    from acp_factory.runner.loop import FleetRepoResult
    from acp_factory.runner.orchestrator import FailureKind

    cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/a": str(tmp_path)}}}
    )
    deferred_result = FleetRepoResult(
        repo_slug="acme/a",
        deferred_kind=FailureKind.QUOTA_EXHAUSTED,
        deferred_reason="Provider quota exhausted: no credits remaining",
        deferred_agent="opencode",
    )

    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=cfg),
        patch(
            "acp_factory.runner.loop.run_fleet_next",
            new=AsyncMock(return_value=[deferred_result]),
        ),
    ):
        result = CliRunner().invoke(app, ["next", "--fleet"])

    assert result.exit_code == 1, result.output
    output = " ".join(result.output.split())
    assert "acme/a: deferred (quota_exhausted)" in output
    assert "Provider quota exhausted" in output


# ---------------------------------------------------------------------------
# YAML/TOML parity for fleet configs (issue #294)
# ---------------------------------------------------------------------------


def test_fleet_config_from_file_yaml_nested_and_flat(tmp_path: Path) -> None:
    """AC-4: FleetConfig.from_file accepts YAML in both nested and flat shapes."""
    from acp_factory.config import FleetConfig

    nested = tmp_path / "fleet.yaml"
    nested.write_text(
        "fleet:\n"
        "  max_active_branches_per_repo: 2\n"
        "  max_review_rounds: 4\n"
        "  repositories:\n"
        "    acme/core: ~/DEV/core\n",
        encoding="utf-8",
    )
    nested_cfg = FleetConfig.from_file(nested)
    assert nested_cfg.repositories == {"acme/core": "~/DEV/core"}
    assert nested_cfg.max_active_branches_per_repo == 2
    assert nested_cfg.max_review_rounds == 4

    flat = tmp_path / "fleet.yml"
    flat.write_text(
        "max_active_branches_per_repo: 3\nrepositories:\n  acme/api: ~/DEV/api\n",
        encoding="utf-8",
    )
    flat_cfg = FleetConfig.from_file(flat)
    assert flat_cfg.repositories == {"acme/api": "~/DEV/api"}
    assert flat_cfg.max_active_branches_per_repo == 3

    bad = tmp_path / "bad.yaml"
    bad.write_text("max_active_branches_per_repo: [1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid YAML"):
        FleetConfig.from_file(bad)


def test_discover_fleet_config_yaml_and_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2/AC-4: YAML fleet discovery works and same-directory ambiguity fails fast."""
    from acp_factory.config import discover_fleet_config

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    assert discover_fleet_config() is None

    yaml_fleet = home / ".config" / "acp-factory" / "fleet.yaml"
    yaml_fleet.parent.mkdir(parents=True)
    yaml_fleet.write_text("repositories:\n  acme/yaml: ~/DEV/yaml\n", encoding="utf-8")
    discovered = discover_fleet_config()
    assert discovered is not None
    assert discovered.repositories == {"acme/yaml": "~/DEV/yaml"}

    primary_dir = home / ".acp-factory"
    primary_dir.mkdir(parents=True)
    (primary_dir / "fleet.yaml").write_text(
        "repositories:\n  acme/primary: ~/DEV/primary\n", encoding="utf-8"
    )
    primary_cfg = discover_fleet_config()
    assert primary_cfg is not None
    assert primary_cfg.repositories == {"acme/primary": "~/DEV/primary"}

    (primary_dir / "fleet.toml").write_text(
        '[repositories]\n"acme/toml" = "~/DEV/toml"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Ambiguous") as excinfo:
        discover_fleet_config()
    assert "fleet.yaml" in str(excinfo.value)
    assert "fleet.toml" in str(excinfo.value)


def test_fleet_yaml_explicit_fleet_config(tmp_path: Path) -> None:
    """AC-4: --fleet-config accepts a YAML path."""
    from acp_factory.config import discover_fleet_config

    explicit = tmp_path / "custom.yaml"
    explicit.write_text(
        "fleet:\n  repositories:\n    acme/explicit: /tmp/explicit\n",
        encoding="utf-8",
    )
    fleet = discover_fleet_config(explicit)
    assert fleet is not None
    assert fleet.repositories == {"acme/explicit": "/tmp/explicit"}

"""Unit and seam tests for review-integrity snapshots and drift detection."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import acp_factory.runner.integrity as integrity_module
from acp_factory.config import FactoryConfig
from acp_factory.runner.integrity import (
    IntegrityDrift,
    ReviewSnapshot,
    check_review_integrity,
    snapshot_review_tree,
)
from acp_factory.runner.loop import run_branch_review
from acp_factory.runner.orchestrator import FactoryRunOutcome
from acp_factory.task import LABEL_NEEDS_HUMAN, parse_factory_meta


async def test_snapshot_review_tree_captures_head_and_cleanliness(
    tmp_path: Path,
) -> None:
    """The pre-review snapshot records the tree path, HEAD, and cleanliness."""
    with (
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="abc123"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
    ):
        snapshot = await snapshot_review_tree(tmp_path)

    assert snapshot == ReviewSnapshot(path=tmp_path, head_sha="abc123", clean=True)


def test_dirty_snapshot_failure_reason_matches_issue_review_wording(
    tmp_path: Path,
) -> None:
    snapshot = ReviewSnapshot(path=tmp_path, head_sha="abc123", clean=False)

    assert snapshot.dirty_failure_reason() == (
        f"Review aborted: working tree at {tmp_path} is dirty "
        "(uncommitted changes). Clean or commit before review."
    )


@pytest.mark.parametrize(
    ("post_sha", "post_clean", "detected"),
    [
        ("abc123", True, False),
        ("def456", True, True),
        ("abc123", False, True),
        ("def456", False, True),
    ],
)
async def test_check_review_integrity_detects_drift(
    tmp_path: Path, post_sha: str, post_clean: bool, detected: bool
) -> None:
    """Drift is raised by a SHA mismatch, a dirty tree, or both."""
    pre = ReviewSnapshot(path=tmp_path, head_sha="abc123", clean=True)

    with (
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value=post_sha),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=post_clean),
        ),
    ):
        drift = await check_review_integrity(pre)

    if detected:
        assert drift is not None
        assert drift.pre == pre
        assert drift.post == ReviewSnapshot(
            path=tmp_path, head_sha=post_sha, clean=post_clean
        )
    else:
        assert drift is None


def test_integrity_drift_failure_reason() -> None:
    drift = IntegrityDrift(
        pre=ReviewSnapshot(path=Path("wt"), head_sha="abc123", clean=True),
        post=ReviewSnapshot(path=Path("wt"), head_sha="def456", clean=False),
    )

    assert drift.failure_reason == (
        "Publication aborted: working tree changed during review "
        "(`abc123` -> `def456`, clean=False)."
    )


def test_integrity_drift_to_stage_verdict() -> None:
    drift = IntegrityDrift(
        pre=ReviewSnapshot(path=Path("wt"), head_sha="abc123", clean=True),
        post=ReviewSnapshot(path=Path("wt"), head_sha="def456", clean=False),
    )
    block = (
        "## Specification\n- Keep behavior.\n\n"
        "<!-- factory:findings:start -->\n"
        "## Latest Review Findings (Round 1/2)\n- stale finding\n"
        "<!-- factory:findings:end -->"
    )

    verdict = drift.to_stage_verdict(stage="review", factory_block=block)

    assert verdict.stage == "review"
    assert verdict.status == "needs_human"
    assert verdict.target_label == LABEL_NEEDS_HUMAN
    assert verdict.summary == "Publish aborted: working tree changed during review"
    assert "## Publish Integrity Failure" in verdict.updated_factory_block
    assert "the working tree changed during review" in verdict.updated_factory_block
    assert "(`abc123` -> `def456`, clean=False)" in verdict.updated_factory_block
    assert "stale finding" not in verdict.updated_factory_block
    meta = parse_factory_meta(verdict.updated_factory_block)
    assert meta["stage"] == "needs-human"
    assert meta["last_reviewed_sha"] == "def456"


async def test_run_branch_review_aborts_publication_on_drift(tmp_path: Path) -> None:
    """A post-review SHA change aborts standalone PR publication."""
    accepted = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.4,
        last_response_text="### Findings\n- None.\n\nSTATUS: ACCEPTED",
    )

    with (
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=FactoryConfig(task="base"),
        ),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=accepted),
        ),
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(side_effect=["pre-sha", "post-sha"]),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "acp_factory.runner.loop.push_and_create_or_update_standalone_pr",
            new=AsyncMock(),
        ) as mock_push,
        patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "", "")),
        ),
    ):
        outcome = await run_branch_review(
            tmp_path,
            branch="feature",
            description="fix",
            create_pr=True,
            dry_run=False,
        )

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.failure_reason == (
        "Publication aborted: working tree changed during review "
        "(`pre-sha` -> `post-sha`, clean=True)."
    )
    mock_push.assert_not_awaited()


def test_integrity_module_does_not_import_loop_or_orchestrator() -> None:
    """The extracted seam keeps the runner dependency graph acyclic."""
    source = Path(integrity_module.__file__).read_text(encoding="utf-8")
    forbidden: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 1 and module in {"loop", "orchestrator"}:
                forbidden.add(module)
            if module in {
                "acp_factory.runner.loop",
                "acp_factory.runner.orchestrator",
            }:
                forbidden.add(module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {
                    "acp_factory.runner.loop",
                    "acp_factory.runner.orchestrator",
                }:
                    forbidden.add(alias.name)

    assert forbidden == set()

"""Review-integrity snapshots and pre-publish drift detection."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ..task import (
    LABEL_NEEDS_HUMAN,
    format_dirty_files_block,
    set_factory_meta,
    strip_factory_findings,
)
from ..verdict import StageVerdict
from .worktree import (
    WorktreeError,
    get_head_sha,
    get_head_tree_sha,
    is_worktree_clean,
    list_dirty_worktree_files,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReviewSnapshot:
    """HEAD and cleanliness observed for a working tree before review."""

    path: Path
    head_sha: str
    clean: bool
    dirty_files: tuple[str, ...] = ()
    tree_sha: str = ""

    def dirty_failure_reason(self) -> str:
        """Return the pre-review abort message for a dirty working tree."""
        reason = (
            f"Review aborted: working tree at {self.path} is dirty "
            "(uncommitted changes). Clean or commit before review."
        )
        if self.dirty_files:
            return f"{reason}\n\n{format_dirty_files_block(self.dirty_files)}"
        return reason


@dataclass(frozen=True)
class IntegrityDrift:
    """Pre/post review snapshots that disagree on HEAD or cleanliness."""

    pre: ReviewSnapshot
    post: ReviewSnapshot

    @property
    def detected(self) -> bool:
        """Return True when the working tree changed during review."""
        return self.post.head_sha != self.pre.head_sha or not self.post.clean

    @property
    def failure_reason(self) -> str:
        """Return the publish-aborted reason for standalone branch reviews."""
        return (
            f"Publication aborted: working tree changed during review "
            f"(`{self.pre.head_sha}` -> `{self.post.head_sha}`, "
            f"clean={self.post.clean})."
        )

    def to_stage_verdict(self, *, stage: str, factory_block: str) -> StageVerdict:
        """Project drift into a `needs_human` verdict with updated factory meta."""
        esc_block = set_factory_meta(
            f"{strip_factory_findings(factory_block)}\n\n"
            f"## Publish Integrity Failure\n"
            f"Publication aborted: the working tree changed during review "
            f"(`{self.pre.head_sha}` -> `{self.post.head_sha}`, "
            f"clean={self.post.clean}). "
            f"A human must re-verify before pushing.",
            stage="needs-human",
            last_reviewed_sha=self.post.head_sha,
        )
        return StageVerdict(
            stage=stage,
            status="needs_human",
            target_label=LABEL_NEEDS_HUMAN,
            updated_factory_block=esc_block,
            summary="Publish aborted: working tree changed during review",
        )


async def snapshot_review_tree(path: Path) -> ReviewSnapshot:
    """Capture HEAD, cleanliness, and dirty files for `path` before review starts."""
    head_sha = await get_head_sha(path)
    try:
        tree_sha = await get_head_tree_sha(path)
    except WorktreeError as exc:
        logger.warning("Could not read HEAD^{tree} in %s: %s", path, exc)
        tree_sha = ""
    clean = await is_worktree_clean(path)
    dirty_files = () if clean else await list_dirty_worktree_files(path)
    return ReviewSnapshot(
        path=path,
        head_sha=head_sha,
        clean=clean,
        dirty_files=dirty_files,
        tree_sha=tree_sha,
    )


async def check_review_integrity(snapshot: ReviewSnapshot) -> IntegrityDrift | None:
    """Re-snapshot `path` and return drift, or None when the tree is unchanged."""
    post = ReviewSnapshot(
        path=snapshot.path,
        head_sha=await get_head_sha(snapshot.path),
        clean=await is_worktree_clean(snapshot.path),
    )
    drift = IntegrityDrift(pre=snapshot, post=post)
    return drift if drift.detected else None

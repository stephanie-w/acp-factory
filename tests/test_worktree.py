"""Unit tests for worktree root resolution and issue worktree lifecycle."""

from __future__ import annotations

import importlib.util
import io
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from rich.console import Console

from acp_factory.runner import worktree as worktree_module
from acp_factory.runner.worktree import (
    GitSyncError,
    WorktreeError,
    WorktreeManager,
    ensure_workspace_git_sync,
    fetch_workspace_origin,
    is_worktree_clean,
    resolve_base_branch,
    resolve_base_ref,
)
from acp_factory.task import TaskContext


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", cwd=path)
    _git("config", "user.email", "factory@example.com", cwd=path)
    _git("config", "user.name", "Factory Tests", cwd=path)
    (path / "README.md").write_text("initial\n", encoding="utf-8")
    _git("add", "README.md", cwd=path)
    _git("commit", "-qm", "initial", cwd=path)
    return path.resolve()


def _add_issue_worktree(main_root: Path, issue_number: int) -> Path:
    wt_path = main_root / ".worktrees" / f"issue-{issue_number}"
    _git(
        "worktree",
        "add",
        "-q",
        "-b",
        f"factory/issue-{issue_number}",
        str(wt_path),
        cwd=main_root,
    )
    return wt_path


def test_issue_worktree_path_no_subprocess(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")

    with patch(
        "acp_factory.repo.subprocess.run",
        side_effect=AssertionError("git must not run for an already-resolved root"),
    ):
        assert (
            WorktreeManager.issue_worktree_path(main_root, 7)
            == main_root / ".worktrees" / "issue-7"
        )


async def test_create_reuses_active_worktree_symlink(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "real-main")
    wt_path = _add_issue_worktree(main_root, 5)
    link = tmp_path / "link-main"
    link.symlink_to(main_root, target_is_directory=True)
    symlinked_common = link / ".git"

    def fake_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "rev-parse", "--path-format=absolute"]:
            return subprocess.CompletedProcess(cmd, 0, f"{symlinked_common}\n", "")
        raise AssertionError(f"unexpected git invocation: {cmd}")

    real_run_git = worktree_module._run_git
    calls: list[tuple[str, ...]] = []

    async def spy_run_git(cwd: Path, *args: str):
        calls.append(args)
        return await real_run_git(cwd, *args)

    with (
        patch("acp_factory.repo.subprocess.run", side_effect=fake_run),
        patch("acp_factory.runner.worktree._run_git", new=spy_run_git),
    ):
        manager = WorktreeManager(
            link / ".worktrees" / "issue-5", enabled=True, issue_number=5
        )
        result = await manager.create()

    assert result == wt_path
    assert manager.worktree_path == wt_path
    assert not any(args[:2] == ("worktree", "add") for args in calls)


def test_issue_worktree_path_anchoring(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    sub_dir = main_root / "src"
    sub_dir.mkdir()
    wt_path = _add_issue_worktree(main_root, 5)

    assert WorktreeManager.issue_worktree_path(wt_path, 5) == wt_path
    assert (
        WorktreeManager.issue_worktree_path(sub_dir, 7)
        == main_root / ".worktrees" / "issue-7"
    )


async def test_create_reuses_active_worktree(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    wt_path = _add_issue_worktree(main_root, 5)
    real_run_git = worktree_module._run_git
    calls: list[tuple[str, ...]] = []

    async def spy_run_git(cwd: Path, *args: str):
        calls.append(args)
        return await real_run_git(cwd, *args)

    manager = WorktreeManager(wt_path, enabled=True, issue_number=5)

    with patch("acp_factory.runner.worktree._run_git", new=spy_run_git):
        result = await manager.create()

    assert result == wt_path
    assert manager.worktree_path == wt_path
    assert manager.branch_name == "factory/issue-5"
    assert not any(args[:2] == ("worktree", "add") for args in calls)
    assert not (wt_path / ".worktrees").exists()


async def test_create_from_different_worktree_anchors_to_main(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    wt_a = _add_issue_worktree(main_root, 5)

    manager = WorktreeManager(wt_a, enabled=True, issue_number=6)
    result = await manager.create()

    expected = main_root / ".worktrees" / "issue-6"
    assert result == expected
    assert result.exists()
    assert (result / ".git").is_file()
    assert not (wt_a / ".worktrees").exists()
    assert manager.branch_name == "factory/issue-6"


@pytest.mark.parametrize("issue_number", [42, None], ids=["issue", "ephemeral"])
async def test_create_from_remote_base_ref_does_not_set_upstream(
    tmp_path: Path, issue_number: int | None
) -> None:
    """New worktree branches created from origin/<base> must not track origin/<base>."""
    _bare, local = _setup_remote_and_local(tmp_path)
    default_branch = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=local).stdout.strip()
    _git("config", "branch.autoSetupMerge", "true", cwd=local)
    _git("config", "push.default", "simple", cwd=local)
    _git("config", "push.autoSetupRemote", "true", cwd=local)

    manager = WorktreeManager(local, enabled=True, issue_number=issue_number)
    wt_path = await manager.create(base_ref=f"origin/{default_branch}")
    try:
        upstream = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "@{u}"],
            cwd=wt_path,
            check=False,
            capture_output=True,
            text=True,
        )
        assert upstream.returncode != 0
        # Pushing with push.default=simple + push.autoSetupRemote=true succeeds
        # instead of failing with a mismatched upstream branch error.
        _git("push", "-q", cwd=wt_path)
        new_upstream = _git(
            "rev-parse", "--abbrev-ref", "@{u}", cwd=wt_path
        ).stdout.strip()
        assert new_upstream == f"origin/{manager.branch_name}"
    finally:
        await manager.cleanup(succeeded=True)
        if issue_number is not None:
            await WorktreeManager.remove_issue_worktree(local, issue_number)


async def test_worktree_git_identity_isolation(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")

    wt_path = await WorktreeManager(main_root, enabled=True, issue_number=5).create()

    assert _git("config", "user.name", cwd=wt_path).stdout.strip() == "acp-factory[bot]"
    assert (
        _git("config", "user.email", cwd=wt_path).stdout.strip()
        == "acp-factory[bot]@users.noreply.github.com"
    )
    # The parent repository must keep the developer's interactive identity untouched.
    assert _git("config", "user.name", cwd=main_root).stdout.strip() == "Factory Tests"
    assert (
        _git("config", "user.email", cwd=main_root).stdout.strip()
        == "factory@example.com"
    )

    (wt_path / "bot.txt").write_text("bot\n", encoding="utf-8")
    _git("add", "bot.txt", cwd=wt_path)
    _git("commit", "-qm", "feat: bot commit", cwd=wt_path)
    assert (
        _git("log", "-1", "--pretty=%an <%ae>", cwd=wt_path).stdout.strip()
        == "acp-factory[bot] <acp-factory[bot]@users.noreply.github.com>"
    )

    # Reusing an existing worktree re-applies the bot identity and stays isolated.
    reused = await WorktreeManager(main_root, enabled=True, issue_number=5).create()
    assert reused == wt_path
    assert _git("config", "user.name", cwd=reused).stdout.strip() == "acp-factory[bot]"
    assert _git("config", "user.name", cwd=main_root).stdout.strip() == "Factory Tests"


async def test_remove_issue_worktree_from_subdirectory(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    wt_path = _add_issue_worktree(main_root, 5)
    sub_dir = main_root / "src"
    sub_dir.mkdir()

    removed = await WorktreeManager.remove_issue_worktree(sub_dir, 5)

    assert removed is True
    assert not wt_path.exists()
    branches = _git("branch", "--list", "factory/issue-5", cwd=main_root)
    assert branches.stdout.strip() == ""


def test_status_worktree_detection_from_subdirectory(tmp_path: Path) -> None:
    from acp_factory import cli

    main_root = _init_repo(tmp_path / "main")
    wt_path = _add_issue_worktree(main_root, 5)
    sub_dir = main_root / "src"
    sub_dir.mkdir()
    task = TaskContext(issue_number=5, title="Issue 5", labels=["factory:build"])

    buffer = io.StringIO()
    with (
        patch(
            "acp_factory.cli.list_all_factory_issues",
            new=AsyncMock(return_value=[task]),
        ),
        patch(
            "acp_factory.cli.console",
            new=Console(file=buffer, width=200),
        ),
    ):
        cli.status_cmd(workspace=sub_dir, fleet=False)

    assert str(wt_path.relative_to(main_root)) in buffer.getvalue()


def _setup_remote_and_local(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git("init", "--bare", "-q", cwd=bare)

    local = tmp_path / "local"
    _git("clone", "-q", str(bare), str(local), cwd=tmp_path)
    _git("config", "user.email", "factory@example.com", cwd=local)
    _git("config", "user.name", "Factory Tests", cwd=local)
    (local / "README.md").write_text("initial\n", encoding="utf-8")
    _git("add", "README.md", cwd=local)
    _git("commit", "-qm", "initial", cwd=local)
    _git("push", "-q", "-u", "origin", "HEAD", cwd=local)
    return bare, local


def _push_remote_commit(
    bare: Path, tmp_path: Path, filename: str, content: str, message: str
) -> None:
    other = tmp_path / "other"
    _git("clone", "-q", str(bare), str(other), cwd=tmp_path)
    _git("config", "user.email", "other@example.com", cwd=other)
    _git("config", "user.name", "Other Dev", cwd=other)
    (other / filename).write_text(content, encoding="utf-8")
    _git("add", filename, cwd=other)
    _git("commit", "-qm", message, cwd=other)
    _git("push", "-q", "origin", "HEAD", cwd=other)


@pytest.mark.parametrize(
    ("change_kind", "expected_strict", "expected_ignore_untracked"),
    [
        ("none", True, True),
        ("untracked", False, True),
        ("unstaged", False, False),
        ("staged", False, False),
    ],
    ids=["clean", "untracked_only", "tracked_unstaged", "tracked_staged"],
)
async def test_is_worktree_clean_include_untracked(
    tmp_path: Path,
    change_kind: str,
    expected_strict: bool,
    expected_ignore_untracked: bool,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    if change_kind == "untracked":
        (repo / "scratch.tmp").write_text("scratch\n", encoding="utf-8")
    elif change_kind == "unstaged":
        (repo / "README.md").write_text("modified\n", encoding="utf-8")
    elif change_kind == "staged":
        (repo / "README.md").write_text("staged\n", encoding="utf-8")
        _git("add", "README.md", cwd=repo)

    assert await is_worktree_clean(repo) is expected_strict
    assert (
        await is_worktree_clean(repo, include_untracked=False)
        is expected_ignore_untracked
    )


@pytest.mark.parametrize(
    ("mode", "offline", "expected"),
    [
        ("offline", True, False),
        ("non_git", False, False),
        ("no_remote", False, False),
        ("with_origin", False, True),
    ],
    ids=["offline", "not_git_repo", "no_remote", "with_origin"],
)
async def test_fetch_workspace_origin_cases(
    tmp_path: Path, mode: str, offline: bool, expected: bool
) -> None:
    if mode == "non_git":
        target = tmp_path / "non_git"
        target.mkdir()
    elif mode == "no_remote":
        target = _init_repo(tmp_path / "local_no_remote")
    elif mode == "with_origin":
        _, target = _setup_remote_and_local(tmp_path)
    else:
        _, target = _setup_remote_and_local(tmp_path)

    assert await fetch_workspace_origin(target, offline=offline) is expected


async def test_fetch_workspace_origin_raises_on_fetch_failure(tmp_path: Path) -> None:
    bare, local = _setup_remote_and_local(tmp_path)
    # Remove the backing object store so ``git fetch --prune origin`` fails.
    shutil.rmtree(bare)
    with pytest.raises(GitSyncError, match="Pre-flight sync failed"):
        await fetch_workspace_origin(local)


@pytest.mark.parametrize(
    ("mode", "offline"),
    [
        ("non_git", True),
        ("non_git", False),
        ("no_remote", False),
        ("up_to_date", False),
    ],
    ids=["offline", "not_git_repo", "no_remote", "up_to_date"],
)
async def test_ensure_workspace_git_sync_noop_cases(
    tmp_path: Path, mode: str, offline: bool
) -> None:
    if mode == "non_git":
        target = tmp_path / "non_git"
        target.mkdir()
    elif mode == "no_remote":
        target = _init_repo(tmp_path / "local_no_remote")
    else:
        _, target = _setup_remote_and_local(tmp_path)

    assert await ensure_workspace_git_sync(target, offline=offline) == 0


async def test_ensure_workspace_git_sync_auto_fast_forwards(tmp_path: Path) -> None:
    bare, local = _setup_remote_and_local(tmp_path)
    _push_remote_commit(
        bare,
        tmp_path,
        "feature.txt",
        "upstream feature\n",
        "feat: new upstream feature",
    )

    synced = await ensure_workspace_git_sync(local)
    assert synced == 1
    assert (local / "feature.txt").read_text(encoding="utf-8") == "upstream feature\n"


async def test_ensure_workspace_git_sync_fast_forwards_with_unrelated_untracked_files(
    tmp_path: Path,
) -> None:
    bare, local = _setup_remote_and_local(tmp_path)
    _push_remote_commit(
        bare,
        tmp_path,
        "feature.txt",
        "upstream feature\n",
        "feat: new upstream feature",
    )
    (local / "scratch.tmp").write_text("local scratch\n", encoding="utf-8")

    synced = await ensure_workspace_git_sync(local)

    assert synced == 1
    assert (local / "feature.txt").read_text(encoding="utf-8") == "upstream feature\n"
    assert (local / "scratch.tmp").read_text(encoding="utf-8") == "local scratch\n"


async def test_ensure_workspace_git_sync_colliding_untracked_file_aborts(
    tmp_path: Path,
) -> None:
    bare, local = _setup_remote_and_local(tmp_path)
    _push_remote_commit(
        bare,
        tmp_path,
        "feature.txt",
        "upstream feature\n",
        "feat: new upstream feature",
    )
    (local / "feature.txt").write_text("local untracked collision\n", encoding="utf-8")

    with pytest.raises(GitSyncError, match="could not fast-forward"):
        await ensure_workspace_git_sync(local)


async def test_ensure_workspace_git_sync_dirty_aborts(tmp_path: Path) -> None:
    bare, local = _setup_remote_and_local(tmp_path)
    _push_remote_commit(
        bare,
        tmp_path,
        "feature.txt",
        "upstream feature\n",
        "feat: new upstream feature",
    )

    (local / "README.md").write_text("dirty uncommitted change\n", encoding="utf-8")
    with pytest.raises(GitSyncError, match="uncommitted changes"):
        await ensure_workspace_git_sync(local)


async def test_ensure_workspace_git_sync_diverged_aborts(tmp_path: Path) -> None:
    bare, local = _setup_remote_and_local(tmp_path)
    _push_remote_commit(bare, tmp_path, "remote.txt", "remote\n", "remote commit")

    (local / "local.txt").write_text("local\n", encoding="utf-8")
    _git("add", "local.txt", cwd=local)
    _git("commit", "-qm", "local commit", cwd=local)

    with pytest.raises(GitSyncError, match="diverged"):
        await ensure_workspace_git_sync(local)


async def test_resolve_base_branch_uses_configured_without_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: an explicit base branch wins without invoking git detection."""

    async def fail_detect(_repo: Path) -> str:
        raise AssertionError("git detection must not run for a configured branch")

    monkeypatch.setattr(worktree_module, "detect_default_branch", fail_detect)

    assert await resolve_base_branch(tmp_path, configured="  develop  ") == "develop"


async def test_resolve_base_branch_detects_repository_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: without configuration the detected default branch is returned."""

    async def detected(_repo: Path) -> str:
        return "trunk"

    monkeypatch.setattr(worktree_module, "detect_default_branch", detected)

    assert await resolve_base_branch(tmp_path) == "trunk"


@pytest.mark.parametrize("exc", [WorktreeError("no origin"), OSError("git missing")])
async def test_resolve_base_branch_falls_back_to_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    """AC-2: detection failures fall back to `main` instead of aborting."""

    async def fail_detect(_repo: Path) -> str:
        raise exc

    monkeypatch.setattr(worktree_module, "detect_default_branch", fail_detect)

    assert await resolve_base_branch(tmp_path) == "main"


async def test_resolve_base_ref_prefers_local_branch(tmp_path: Path) -> None:
    """AC-1: an existing local base branch resolves to itself."""
    repo = _init_repo_on_branch(tmp_path / "repo", "develop")

    assert await resolve_base_ref(repo, "  develop  ") == "develop"


async def test_resolve_base_ref_falls_back_to_origin_tracking(tmp_path: Path) -> None:
    """AC-1: a base branch absent locally resolves to its origin tracking ref."""
    repo = _init_repo_on_branch(tmp_path / "repo", "main")
    base_sha = _git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    _git("update-ref", "refs/remotes/origin/develop", base_sha, cwd=repo)

    assert await resolve_base_ref(repo, "develop") == "origin/develop"


async def test_resolve_base_ref_keeps_already_qualified_ref(tmp_path: Path) -> None:
    """AC-1: an already-qualified origin ref is returned without re-prefixing."""
    repo = _init_repo_on_branch(tmp_path / "repo", "main")
    base_sha = _git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    _git("update-ref", "refs/remotes/origin/develop", base_sha, cwd=repo)

    assert await resolve_base_ref(repo, "origin/develop") == "origin/develop"


async def test_resolve_base_ref_falls_back_in_non_git_directory(tmp_path: Path) -> None:
    """AC-1: non-git directories return the validated name unchanged."""
    assert await resolve_base_ref(tmp_path, "develop") == "develop"


async def test_resolve_base_ref_falls_back_when_git_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: a missing git executable does not abort ref resolution."""

    async def fail_git(*_args: object) -> tuple[int, str, str]:
        raise OSError("git missing")

    monkeypatch.setattr(worktree_module, "_run_git", fail_git)

    assert await resolve_base_ref(tmp_path, "develop") == "develop"


@pytest.mark.parametrize(
    "bad_ref", [None, "", "   ", "-x", "--upload-pack=evil", "main develop"]
)
async def test_resolve_base_ref_rejects_blank_or_unsafe_ref(
    tmp_path: Path, bad_ref: str | None
) -> None:
    """AC-1: blank and unsafe refs are rejected explicitly."""
    with pytest.raises(ValueError, match="base_branch"):
        await resolve_base_ref(tmp_path, cast(str, bad_ref))


def _load_check_build_scope() -> Any:
    path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "acp_factory"
        / "resources"
        / "skills"
        / "tdd-builder"
        / "scripts"
        / "check_build_scope.py"
    )
    spec = importlib.util.spec_from_file_location("check_build_scope", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _init_repo_on_branch(path: Path, branch: str) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", "-b", branch, cwd=path)
    _git("config", "user.email", "factory@example.com", cwd=path)
    _git("config", "user.name", "Factory Tests", cwd=path)
    (path / "README.md").write_text("initial\n", encoding="utf-8")
    _git("add", "README.md", cwd=path)
    _git("commit", "-qm", "initial", cwd=path)
    return path.resolve()


def _commit_host_path_leak(repo: Path) -> None:
    _git("checkout", "-qb", "feature", cwd=repo)
    (repo / "settings.py").write_text(
        'SECRET = "/home/alice/private"\n', encoding="utf-8"
    )
    _git("add", "settings.py", cwd=repo)
    _git("commit", "-qm", "leak host path", cwd=repo)


def test_check_build_scope_uses_factory_base_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-8: `FACTORY_BASE_BRANCH` supplies the diff base on a develop-only repo."""
    module = _load_check_build_scope()
    repo = _init_repo_on_branch(tmp_path / "repo", "develop")
    _commit_host_path_leak(repo)
    monkeypatch.setenv("FACTORY_BASE_BRANCH", "develop")

    errors, fatal = module.check_diff_for_host_paths(repo)

    assert fatal is None
    assert any("settings.py" in error for error in errors)
    assert any("/home/alice" in error for error in errors)


def test_check_build_scope_uses_origin_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-8: `refs/remotes/origin/HEAD` detects the base without a `main` branch."""
    module = _load_check_build_scope()
    repo = _init_repo_on_branch(tmp_path / "repo", "develop")
    base_sha = _git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    _git("update-ref", "refs/remotes/origin/develop", base_sha, cwd=repo)
    _git(
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/develop",
        cwd=repo,
    )
    _commit_host_path_leak(repo)
    monkeypatch.delenv("FACTORY_BASE_BRANCH", raising=False)

    errors, fatal = module.check_diff_for_host_paths(repo)

    assert fatal is None
    assert any("/home/alice" in error for error in errors)


@pytest.mark.parametrize("bad_ref", ["-x", "--upload-pack=evil", "main develop"])
async def test_resolve_base_branch_rejects_unsafe_configured_ref(
    tmp_path: Path, bad_ref: str
) -> None:
    """Unsafe configured refs raise ValueError in resolve_base_branch."""
    with pytest.raises(ValueError, match="base_branch"):
        await resolve_base_branch(tmp_path, configured=bad_ref)


@pytest.mark.parametrize("bad_detected", ["-x", "bad branch"])
async def test_resolve_base_branch_falls_back_on_unsafe_detected_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_detected: str
) -> None:
    """Unsafe remote-detected default branch names fall back safely to main."""

    async def fake_detect(_repo: Path) -> str:
        return bad_detected

    monkeypatch.setattr(
        "acp_factory.runner.worktree.detect_default_branch", fake_detect
    )
    assert await resolve_base_branch(tmp_path) == "main"


@pytest.mark.parametrize("bad_base", ["-x", "main develop"])
async def test_run_branch_review_rejects_unsafe_cli_base(
    tmp_path: Path, bad_base: str
) -> None:
    """CLI --base values share the same ref validation guard as FactoryConfig.base_branch."""
    from acp_factory.runner.loop import run_branch_review

    with pytest.raises(ValueError, match="base_branch"):
        await run_branch_review(tmp_path, base=bad_base, offline=True)


async def test_create_disabled_preserves_linked_worktree(tmp_path: Path) -> None:
    """WorktreeManager.create() with enabled=False stays in the invoked linked worktree."""
    main_root = _init_repo(tmp_path / "main")
    linked_wt = (tmp_path / "linked-wt").resolve()
    _git("worktree", "add", "-q", "-b", "feat/linked", str(linked_wt), cwd=main_root)

    manager = WorktreeManager(linked_wt, enabled=False)
    active_cwd = await manager.create()

    assert active_cwd == linked_wt
    assert active_cwd != main_root
    assert manager.repo_root == main_root
    assert manager.worktree_path is None


async def test_run_factory_disabled_worktree_stays_in_linked_worktree(
    tmp_path: Path,
) -> None:
    """run_factory() with worktree=False runs agent, prompt, and checks in the linked worktree."""
    from acp_factory.acp.events import TurnSummary
    from acp_factory.config import CheckConfig, FactoryConfig
    from acp_factory.runner.orchestrator import run_factory

    main_root = _init_repo(tmp_path / "main")
    linked_wt = (tmp_path / "linked-wt").resolve()
    _git("worktree", "add", "-q", "-b", "feat/linked", str(linked_wt), cwd=main_root)

    captured_workspaces: list[Path] = []
    captured_prompts: list[str] = []

    class FakeClient:
        def __init__(self, *, workspace: Path, **kwargs: Any) -> None:
            captured_workspaces.append(workspace)
            self.session_id = "ses_linked"
            self.tracker = type("Tracker", (), {"history": []})()
            self.discovered_skill_paths: tuple[Path, ...] = ()
            self.explicit_skill_paths: tuple[Path, ...] = ()

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> object:
            captured_prompts.append(prompt)
            return type(
                "TurnResult",
                (),
                {
                    "stop_reason": "end_turn",
                    "summary": TurnSummary(
                        prompt=prompt,
                        response_text="done",
                        thought_text="",
                        stop_reason="end_turn",
                        duration_seconds=0.01,
                        tool_call_count=0,
                    ),
                },
            )()

    cfg = FactoryConfig(
        task="Inspect linked worktree",
        worktree=False,
        runs_dir=str(tmp_path / "runs"),
        checks=[CheckConfig(name="pwd-check", cmd="pwd")],
    )

    with patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeClient):
        outcome = await run_factory(cfg, linked_wt)

    assert outcome.succeeded is True
    assert captured_workspaces == [linked_wt]
    assert len(captured_prompts) == 1
    assert str(linked_wt) in captured_prompts[0]
    assert outcome.check_history
    assert Path(outcome.check_history[0][0].raw_output.strip()).resolve() == linked_wt

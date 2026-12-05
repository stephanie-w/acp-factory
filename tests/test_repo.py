"""Unit tests for the stdlib-only repository-root leaf module."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from acp_factory import repo as repo_module
from acp_factory.repo import resolve_main_repo_root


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


def test_resolve_main_repo_root(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    sub_dir = main_root / "src" / "pkg"
    sub_dir.mkdir(parents=True)
    wt_path = _add_issue_worktree(main_root, 5)
    wt_sub_dir = wt_path / "nested"
    wt_sub_dir.mkdir()

    assert resolve_main_repo_root(main_root) == main_root
    assert resolve_main_repo_root(sub_dir) == main_root
    assert resolve_main_repo_root(wt_path) == main_root
    assert resolve_main_repo_root(wt_sub_dir) == main_root


def test_resolve_main_repo_root_fallback_without_git(tmp_path: Path) -> None:
    main_root = tmp_path / "fake-main"
    (main_root / ".git").mkdir(parents=True)
    sub_dir = main_root / "nested"
    sub_dir.mkdir()
    assert resolve_main_repo_root(sub_dir) == main_root.resolve()

    linked_wt = tmp_path / "fake-wt"
    linked_wt.mkdir()
    gitdir = main_root / ".git" / "worktrees" / "issue-1"
    gitdir.mkdir(parents=True)
    (linked_wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    assert resolve_main_repo_root(linked_wt) == main_root.resolve()


def test_resolve_main_repo_root_relative_gitdir(tmp_path: Path) -> None:
    main_root = tmp_path / "fake-main"
    gitdir = main_root / ".git" / "worktrees" / "issue-1"
    gitdir.mkdir(parents=True)
    linked_wt = tmp_path / "fake-wt"
    linked_wt.mkdir()
    relative = Path("..") / "fake-main" / ".git" / "worktrees" / "issue-1"
    (linked_wt / ".git").write_text(f"gitdir: {relative}\n", encoding="utf-8")

    assert resolve_main_repo_root(linked_wt) == main_root.resolve()


def test_resolve_main_repo_root_tilde_gitdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    main_root = tmp_path / "fake-main"
    gitdir = main_root / ".git" / "worktrees" / "issue-1"
    gitdir.mkdir(parents=True)
    linked_wt = tmp_path / "fake-wt"
    linked_wt.mkdir()
    (linked_wt / ".git").write_text(
        "gitdir: ~/fake-main/.git/worktrees/issue-1\n", encoding="utf-8"
    )

    assert resolve_main_repo_root(linked_wt) == main_root.resolve()


def test_resolve_main_repo_root_outside_repo_returns_resolved_path(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert resolve_main_repo_root(plain) == plain.resolve()
    missing = tmp_path / "missing"
    assert resolve_main_repo_root(missing) == missing.resolve()


def test_resolve_main_repo_root_fast_path_skips_git(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    link = tmp_path / "link-main"
    link.symlink_to(main_root, target_is_directory=True)

    with patch(
        "acp_factory.repo.subprocess.run",
        side_effect=AssertionError("git must not run for a resolved main root"),
    ):
        assert resolve_main_repo_root(main_root) == main_root
        assert resolve_main_repo_root(link) == main_root


def test_resolve_main_repo_root_timeout(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    sub_dir = main_root / "src"
    sub_dir.mkdir()

    def fake_run(cmd: list[str], **kwargs: object) -> None:
        assert kwargs.get("timeout") == 10.0
        raise subprocess.TimeoutExpired(cmd="git", timeout=10.0)

    with patch("acp_factory.repo.subprocess.run", side_effect=fake_run):
        assert resolve_main_repo_root(sub_dir) == main_root


def test_resolve_main_repo_root_git_oserror_falls_back(tmp_path: Path) -> None:
    main_root = _init_repo(tmp_path / "main")
    sub_dir = main_root / "src"
    sub_dir.mkdir()

    with patch(
        "acp_factory.repo.subprocess.run",
        side_effect=FileNotFoundError("git is not installed"),
    ):
        assert resolve_main_repo_root(sub_dir) == main_root


def test_runner_worktree_reexports_resolve_main_repo_root() -> None:
    from acp_factory.runner.worktree import (
        resolve_main_repo_root as worktree_resolve_main_repo_root,
    )

    assert worktree_resolve_main_repo_root is resolve_main_repo_root
    assert repo_module.resolve_main_repo_root is resolve_main_repo_root


def test_config_import_does_not_load_runner() -> None:
    code = (
        "import sys, acp_factory.config, acp_factory.repo; "
        "assert 'acp_factory.runner' not in sys.modules, "
        "sorted(m for m in sys.modules if m.startswith('acp_factory.runner'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

"""Repository-root detection utilities (stdlib-only leaf module)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

_GITDIR_RE = re.compile(r"^gitdir:\s*(.+?)\s*$")


def _main_root_from_gitdir(gitdir: Path) -> Path:
    """Return the main repository root that owns a linked-worktree `gitdir`."""
    parts = gitdir.parts
    if ".git" in parts:
        index = parts.index(".git")
        if index > 0:
            return Path(*parts[:index])
    return gitdir


def _fallback_main_repo_root(path: Path) -> Path:
    """Climb from `path` to the nearest `.git` entry and derive the main root."""
    for candidate in (path, *path.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return candidate
        if dot_git.is_file():
            try:
                match = _GITDIR_RE.match(dot_git.read_text(encoding="utf-8").strip())
            except OSError:
                continue
            if match is None:
                continue
            gitdir = Path(match.group(1)).expanduser()
            if not gitdir.is_absolute():
                gitdir = (candidate / gitdir).resolve()
            return _main_root_from_gitdir(gitdir)
    return path


def resolve_main_repo_root(path: Path) -> Path:
    """Return the canonical main repository root for `path`.

    Handles being invoked from a repository subdirectory, a linked worktree, or a
    worktree subdirectory. Prefers git's common directory; falls back to climbing
    the filesystem for `.git` files/directories, then to `path.resolve()` when no
    repository marker exists (e.g. mocked unit tests).
    """
    resolved = path.resolve()
    if (resolved / ".git").is_dir():
        return resolved
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],  # noqa: S607
            cwd=resolved,
            capture_output=True,
            text=True,
            check=False,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _fallback_main_repo_root(resolved)

    if proc.returncode == 0 and proc.stdout.strip():
        common_dir = Path(proc.stdout.strip())
        root = common_dir.parent if common_dir.name == ".git" else common_dir
        return root.resolve()
    return _fallback_main_repo_root(resolved)

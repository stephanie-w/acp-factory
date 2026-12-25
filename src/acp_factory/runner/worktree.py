"""Git worktree lifecycle management for isolated and issue-persistent acp-factory runs."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import logging
import re
import shutil
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..repo import resolve_main_repo_root as resolve_main_repo_root
from ..task import FACTORY_BOT_EMAIL, FACTORY_BOT_NAME
from ..ui.display import FactoryDisplay
from .guardrails import GENERATED_LOCKFILE_MANIFESTS

logger = logging.getLogger(__name__)


class WorktreeError(RuntimeError):
    """Raised when git worktree creation or cleanup fails."""


class GitSyncError(RuntimeError):
    """Raised when the local workspace cannot be cleanly synced with upstream origin."""


_REPO_SLUG_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$"
)


async def _run_git(cwd: Path, *args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", errors="replace").strip(),
        stderr.decode("utf-8", errors="replace").strip(),
    )


@dataclass(frozen=True)
class DiffFileStat:
    """Per-file added/deleted line counts from a diff."""

    path: str
    added: int
    deleted: int
    binary: bool = False


@dataclass(frozen=True)
class DiffStats:
    """Aggregate diff blast-radius statistics for a branch range."""

    files: tuple[DiffFileStat, ...]
    ignored_count: int = 0

    @property
    def changed_files(self) -> int:
        """Return the number of non-ignored changed files."""
        return len(self.files)

    @property
    def total_lines(self) -> int:
        """Return total added plus deleted lines across non-ignored files."""
        return sum(entry.added + entry.deleted for entry in self.files)


def _is_diff_ignored(path: str, ignore_patterns: Sequence[str]) -> bool:
    """Return True when a path matches a default lockfile or ignore glob."""
    basename = path.rsplit("/", 1)[-1]
    if basename in GENERATED_LOCKFILE_MANIFESTS:
        return True
    for pattern in ignore_patterns:
        if fnmatch.fnmatch(path, pattern):
            return True
        if "/" not in pattern and fnmatch.fnmatch(basename, pattern):
            return True
    return False


async def collect_diff_stats(
    cwd: Path,
    base_ref: str,
    *,
    ignore_patterns: Sequence[str] = (),
) -> DiffStats | None:
    """Collect `git diff --numstat <base_ref>...HEAD` stats, ignoring lockfiles/globs.

    Returns ``None`` when git fails or is unavailable so callers can skip the
    guardrail rather than trapping the builder in an unfixable retry loop.
    """
    try:
        rc, out, err = await _run_git(cwd, "diff", "--numstat", f"{base_ref}...HEAD")
    except OSError as exc:
        logger.warning(
            "Could not collect diff stats in %s against %s: %s", cwd, base_ref, exc
        )
        return None
    if rc != 0:
        logger.warning(
            "git diff --numstat %s...HEAD failed in %s: %s",
            base_ref,
            cwd,
            err or f"exit {rc}",
        )
        return None

    files: list[DiffFileStat] = []
    ignored_count = 0
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            logger.warning("Ignoring malformed git numstat line: %r", line)
            continue
        added_raw, deleted_raw, path = parts
        if added_raw == "-" and deleted_raw == "-":
            added = 0
            deleted = 0
            binary = True
        else:
            try:
                added = int(added_raw)
                deleted = int(deleted_raw)
            except ValueError:
                logger.warning("Ignoring malformed git numstat line: %r", line)
                continue
            binary = False
        if _is_diff_ignored(path, ignore_patterns):
            ignored_count += 1
            continue
        files.append(
            DiffFileStat(
                path=path,
                added=added,
                deleted=deleted,
                binary=binary,
            )
        )
    return DiffStats(files=tuple(files), ignored_count=ignored_count)


def format_diff_blast_radius_failure(
    stats: DiffStats,
    *,
    base_ref: str,
    max_changed_files: int | None,
    max_diff_lines: int | None,
    max_listed_files: int = 50,
) -> str:
    """Render actionable retry feedback for a breached diff blast-radius guardrail."""
    if max_listed_files < 0:
        raise ValueError("max_listed_files must be non-negative")
    lines: list[str] = [
        f"Diff blast-radius threshold exceeded against {base_ref}...HEAD:"
    ]
    if max_changed_files is not None and stats.changed_files > max_changed_files:
        lines.append(
            f"- Changed files: {stats.changed_files} (max {max_changed_files})"
        )
    if max_diff_lines is not None and stats.total_lines > max_diff_lines:
        lines.append(f"- Diff lines: {stats.total_lines} (max {max_diff_lines})")
    lines.append("")
    lines.append("Changed files (largest first):")

    ordered = sorted(
        stats.files,
        key=lambda entry: (-(entry.added + entry.deleted), entry.path),
    )
    listed = ordered[:max_listed_files]
    for entry in listed:
        if entry.binary:
            lines.append(f"(binary)  {entry.path}")
        else:
            total = entry.added + entry.deleted
            lines.append(
                f"+{entry.added}/-{entry.deleted} ({total} lines)  {entry.path}"
            )
    remaining = len(ordered) - len(listed)
    if remaining > 0:
        lines.append(f"... and {remaining} more file(s)")

    if stats.ignored_count > 0:
        lines.append("")
        lines.append(
            f"Ignored {stats.ignored_count} path(s) matching generated lockfiles "
            "or diff_ignore_patterns."
        )

    lines.append("")
    lines.append(
        "Revert unrelated changes before finishing (for example "
        f"`git checkout {base_ref} -- <file>` or `git rm <file>`), then "
        "commit or amend your changes."
    )
    return "\n".join(lines)


async def _configure_worktree_git_identity(
    repo_root: Path, worktree_path: Path
) -> None:
    """Apply the factory bot identity to one worktree without touching the parent repo.

    Uses worktree-local config so the developer's interactive `user.name`/`user.email`
    in the main repository remain unchanged. Failures are logged rather than fatal
    because `GIT_AUTHOR_*`/`GIT_COMMITTER_*` env vars provide attribution fallback.
    """
    rc, _out, err = await _run_git(
        repo_root, "config", "extensions.worktreeConfig", "true"
    )
    if rc != 0:
        logger.warning(
            "Could not enable extensions.worktreeConfig in %s: %s", repo_root, err
        )
        return

    for key, value in (
        ("user.name", FACTORY_BOT_NAME),
        ("user.email", FACTORY_BOT_EMAIL),
    ):
        rc, _out, err = await _run_git(
            worktree_path, "config", "--worktree", key, value
        )
        if rc != 0:
            logger.warning(
                "Could not set worktree %s in %s: %s", key, worktree_path, err
            )


async def get_head_sha(cwd: Path) -> str:
    """Return the current `HEAD` commit SHA in `cwd`, raising on failure."""
    rc, sha, err = await _run_git(cwd, "rev-parse", "HEAD")
    if rc != 0 or not sha:
        raise WorktreeError(f"git rev-parse HEAD failed in {cwd}: {err or 'no SHA'}")
    return sha


async def get_head_tree_sha(cwd: Path) -> str:
    """Return the current `HEAD^{tree}` Git tree SHA in `cwd`, raising on failure."""
    rc, tree_sha, err = await _run_git(cwd, "rev-parse", "HEAD^{tree}")
    if rc != 0 or not tree_sha:
        raise WorktreeError(
            f"git rev-parse HEAD^{{tree}} failed in {cwd}: {err or 'no tree SHA'}"
        )
    return tree_sha


async def is_worktree_clean(cwd: Path, *, include_untracked: bool = True) -> bool:
    """Return True when `git status --porcelain` is empty in `cwd`.

    When `include_untracked` is False, untracked files are ignored while tracked
    staged/unstaged changes and unmerged paths still make the tree dirty.
    """
    if include_untracked:
        rc, out, _err = await _run_git(cwd, "status", "--porcelain")
    else:
        rc, out, _err = await _run_git(
            cwd, "status", "--porcelain", "--untracked-files=no"
        )
    return rc == 0 and out == ""


async def list_dirty_worktree_files(cwd: Path) -> tuple[str, ...]:
    """Return non-empty `git status --porcelain` lines from `cwd`.

    Porcelain status columns are significant (for example ` M file.py` versus
    `M  file.py`), so unlike `_run_git` this does not strip leading whitespace;
    only trailing line terminators are removed. Non-git directories and git
    failures yield an empty tuple.
    """
    proc = await asyncio.create_subprocess_exec(
        "git",
        "status",
        "--porcelain",
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _stderr = await proc.communicate()
    if (proc.returncode or 0) != 0:
        return ()
    text = stdout.decode("utf-8", errors="replace").rstrip("\r\n")
    if not text:
        return ()
    return tuple(line for line in text.split("\n") if line)


async def detect_default_branch(repo: Path) -> str:
    """Return the repository's default branch.

    Prefers `refs/remotes/origin/HEAD`; falls back to `git ls-remote --symref origin HEAD`
    (works for shallow/partial clones where the symbolic ref is absent).
    """
    rc, ref, _err = await _run_git(
        repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"
    )
    if rc == 0 and ref:
        return ref.split("/", 1)[1] if "/" in ref else ref

    rc2, out, err2 = await _run_git(repo, "ls-remote", "--symref", "origin", "HEAD")
    if rc2 != 0 or not out:
        raise WorktreeError(
            f"Cannot detect default branch in {repo}: {err2 or 'no origin/HEAD'}"
        )
    # `git ls-remote --symref origin HEAD` prints e.g.
    #   ref: refs/heads/main\tHEAD
    for line in out.splitlines():
        if line.startswith("ref: refs/heads/"):
            return line.split("refs/heads/", 1)[1].split("\t", 1)[0].strip()
    raise WorktreeError(f"Cannot parse default branch from ls-remote in {repo}: {out}")


async def resolve_base_branch(repo: Path, configured: str | None = None) -> str:
    """Resolve the base branch for worktree, review, and PR operations.

    Precedence: an explicitly configured branch wins (without invoking git),
    then the repository's detected default branch, then ``"main"`` as a
    last-resort fallback for non-git directories, unavailable remotes, or
    unsafe remote refs.
    """
    from ..config import validate_base_branch

    validated = validate_base_branch(configured)
    if validated is not None:
        return validated
    try:
        detected = await detect_default_branch(repo)
        validated_detected = validate_base_branch(detected)
        return validated_detected if validated_detected is not None else "main"
    except (WorktreeError, OSError, ValueError):
        return "main"


async def resolve_base_ref(cwd: Path, base_branch: str) -> str:
    """Resolve a base branch name to a git-resolvable ref in ``cwd``.

    Prefers the exact branch ref, then ``origin/<branch>`` when only a remote
    tracking ref exists. Invalid names are rejected and non-git directories (or
    a missing git executable) fall back to the validated branch name so callers
    never receive an unverified or unsafe ref.
    """
    from ..config import validate_base_branch

    validated = validate_base_branch(base_branch)
    if validated is None:
        raise ValueError("base_branch must not be blank")

    candidates = [validated]
    if not validated.startswith(("origin/", "refs/")):
        candidates.append(f"origin/{validated}")

    for candidate in candidates:
        try:
            rc, _out, _err = await _run_git(
                cwd, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"
            )
        except OSError:
            return validated
        if rc == 0:
            return candidate
    return validated


async def fetch_workspace_origin(repo_root: Path, *, offline: bool = False) -> bool:
    """Fetch `origin` with prune in the repository's main checkout.

    Returns False when offline, when `repo_root` is not a git repository, or
    when no `origin` remote is configured. Raises `GitSyncError` if the fetch
    itself fails; otherwise returns True.
    """
    if offline:
        return False

    main_root = resolve_main_repo_root(repo_root)

    rc, top_level, _ = await _run_git(main_root, "rev-parse", "--show-toplevel")
    if rc != 0 or not top_level:
        return False

    rc, remotes, _ = await _run_git(main_root, "remote")
    if rc != 0 or "origin" not in remotes.split():
        return False

    rc_fetch, _, fetch_err = await _run_git(main_root, "fetch", "--prune", "origin")
    if rc_fetch != 0:
        raise GitSyncError(
            f"Pre-flight sync failed: unable to fetch from 'origin' in {main_root}: {fetch_err}"
        )
    return True


async def ensure_workspace_git_sync(
    repo_root: Path,
    *,
    offline: bool = False,
    display: FactoryDisplay | None = None,
) -> int:
    """Ensure the local repository is in sync with its upstream remote tracking branch.

    If the repository has a tracking branch and local HEAD is clean and behind, it
    automatically fast-forwards to match upstream (`git merge --ff-only @{u}`).
    If the working tree is dirty and behind, or if local HEAD has diverged from
    upstream, `GitSyncError` is raised to abort immediately before launching an agent.

    Returns the number of commits fast-forwarded (0 if already up to date).
    """
    main_root = resolve_main_repo_root(repo_root)
    if not await fetch_workspace_origin(main_root, offline=offline):
        return 0

    # 1. Check current branch in main_root
    rc_branch, current_branch, _ = await _run_git(
        main_root, "rev-parse", "--abbrev-ref", "HEAD"
    )
    if rc_branch != 0 or not current_branch or current_branch == "HEAD":
        # Detached HEAD - skip branch syncing, but fetch already happened
        return 0

    # 2. Check upstream tracking branch
    rc_up, upstream, _ = await _run_git(main_root, "rev-parse", "--abbrev-ref", "@{u}")
    if rc_up != 0 or not upstream:
        # Branch has no upstream tracking branch
        return 0

    # 3. Check commit delta between local HEAD and upstream
    rc_behind, behind_str, _ = await _run_git(
        main_root, "rev-list", "--count", f"HEAD..{upstream}"
    )
    rc_ahead, ahead_str, _ = await _run_git(
        main_root, "rev-list", "--count", f"{upstream}..HEAD"
    )

    behind = int(behind_str) if rc_behind == 0 and behind_str.isdigit() else 0
    ahead = int(ahead_str) if rc_ahead == 0 and ahead_str.isdigit() else 0

    if behind == 0:
        return 0

    # Local is behind upstream; untracked scratch files are safe unless they
    # collide with incoming tracked files, which `git merge --ff-only` rejects.
    clean = await is_worktree_clean(main_root, include_untracked=False)
    if not clean:
        raise GitSyncError(
            f"Pre-flight sync aborted: local branch '{current_branch}' is {behind} commit(s) "
            f"behind '{upstream}' and has uncommitted changes. "
            "Please stash or commit your changes and run 'git pull' before running acp-factory."
        )

    if ahead > 0:
        raise GitSyncError(
            f"Pre-flight sync aborted: local branch '{current_branch}' has diverged from "
            f"'{upstream}' ({ahead} commit(s) ahead, {behind} commit(s) behind). "
            "Please reconcile your git branches manually before running acp-factory."
        )

    # Clean and strictly behind -> auto fast-forward
    rc_merge, merge_out, merge_err = await _run_git(
        main_root, "merge", "--ff-only", upstream
    )
    if rc_merge != 0:
        raise GitSyncError(
            f"Pre-flight auto-sync failed: could not fast-forward '{current_branch}' to '{upstream}': "
            f"{merge_err or merge_out}"
        )

    logger.info(
        "Pre-flight git sync: fast-forwarded %s to match %s (%d new commit%s)",
        current_branch,
        upstream,
        behind,
        "s" if behind > 1 else "",
    )
    if display and hasattr(display, "console"):
        display.console.print(
            f"[bold green]✓ Pre-flight sync:[/bold green] Fast-forwarded [cyan]{current_branch}[/cyan] "
            f"to match [cyan]{upstream}[/cyan] ({behind} new commit{'s' if behind > 1 else ''})."
        )

    return behind


def _expand_path(raw: str) -> Path:
    """Expand a user path (leading `~`) into an absolute `Path`."""
    return Path(raw).expanduser() if raw.startswith("~") else Path(raw)


def resolve_fleet_repo_path(
    repo_slug: str,
    *,
    repository_map_value: str,
) -> Path:
    """Resolve a fleet repository to its local checkout path (explicit path only)."""
    if not _REPO_SLUG_RE.match(repo_slug):
        raise WorktreeError(
            f"Invalid fleet repository slug '{repo_slug}'. Expected 'owner/repo'."
        )
    return _expand_path(repository_map_value).resolve()


async def ensure_fleet_repo_checkout(
    repo_slug: str,
    *,
    repository_map_value: str,
) -> Path:
    """Resolve a fleet target repository to a local checkout and ensure a fresh baseline.

    `repository_map_value` must be an explicit local checkout path (absolute or
    `~`-relative); on-demand cloning is intentionally not supported. After resolving,
    `git fetch --prune origin` guarantees new issue worktrees never branch from a stale
    local HEAD.
    """
    checkout = resolve_fleet_repo_path(
        repo_slug,
        repository_map_value=repository_map_value,
    )

    if not checkout.exists():
        raise WorktreeError(
            f"Fleet repository '{repo_slug}' maps to missing path '{checkout}'"
        )
    if not (checkout / ".git").exists():
        raise WorktreeError(f"'{checkout}' is not a git repository")

    rc, _out, err = await _run_git(checkout, "fetch", "--prune", "origin")
    if rc != 0:
        raise WorktreeError(f"git fetch --prune origin failed in {checkout}: {err}")
    return checkout


class WorktreeManager:
    """Manages an isolated git worktree (temporary or issue-persistent)."""

    def __init__(
        self,
        repo_root: Path,
        *,
        enabled: bool = False,
        issue_number: int | None = None,
        keep_on_failure: bool = True,
        keep_on_success: bool = False,
    ) -> None:
        self.invocation_root = repo_root.resolve()
        self.repo_root = resolve_main_repo_root(self.invocation_root)
        self.enabled = enabled or (issue_number is not None)
        self.issue_number = issue_number
        # Issue worktrees persist across build/review rounds until the `done` stage
        self.keep_on_failure = True if issue_number is not None else keep_on_failure
        self.keep_on_success = True if issue_number is not None else keep_on_success

        self.worktree_path: Path | None = None
        self.branch_name: str | None = None
        self.preserved_path: Path | None = None

    @staticmethod
    def issue_worktree_path(repo_root: Path, issue_number: int) -> Path:
        """Return the deterministic worktree path `.worktrees/issue-<id>` for a GitHub Issue."""
        return (
            resolve_main_repo_root(repo_root) / ".worktrees" / f"issue-{issue_number}"
        )

    @staticmethod
    def issue_branch_name(issue_number: int) -> str:
        """Return the deterministic branch name `factory/issue-<id>` for a GitHub Issue."""
        return f"factory/issue-{issue_number}"

    async def create(self, *, base_ref: str | None = None) -> Path:
        """Create or reuse a git worktree if enabled, or return invocation_root.

        `base_ref` overrides the ref to branch from (default `HEAD`). Fleet runs pass
        `origin/<default-branch>` so new issue branches start from a fresh baseline.
        """
        if not self.enabled:
            return self.invocation_root

        rc, top_level, err = await _run_git(
            self.repo_root, "rev-parse", "--show-toplevel"
        )
        if rc != 0 or not top_level:
            raise WorktreeError(
                f"Cannot create git worktree: '{self.repo_root}' is not a git repository ({err})."
            )

        effective_base = base_ref or "HEAD"

        if self.issue_number is not None:
            self.branch_name = self.issue_branch_name(self.issue_number)
            wt_path = self.issue_worktree_path(self.repo_root, self.issue_number)
            # Invoked from inside the target issue's own worktree: reuse it in place.
            # Compare canonical paths so symlinked roots (e.g. macOS `/var` -> `/private/var`)
            # do not produce a false negative and trigger a duplicate `git worktree add`.
            if self.invocation_root.resolve().is_relative_to(wt_path.resolve()):
                self.worktree_path = wt_path
                await _configure_worktree_git_identity(self.repo_root, wt_path)
                return wt_path
            # Reuse existing worktree if already created in a prior build/review round
            if wt_path.exists() and (wt_path / ".git").exists():
                self.worktree_path = wt_path
                await _configure_worktree_git_identity(self.repo_root, wt_path)
                return wt_path

            wt_path.parent.mkdir(parents=True, exist_ok=True)
            # Check if branch already exists locally
            branch_rc, _, _ = await _run_git(
                self.repo_root, "rev-parse", "--verify", self.branch_name
            )

            if branch_rc == 0:
                rc, _out, err = await _run_git(
                    self.repo_root,
                    "worktree",
                    "add",
                    str(wt_path),
                    self.branch_name,
                )
            else:
                rc, _out, err = await _run_git(
                    self.repo_root,
                    "worktree",
                    "add",
                    "--no-track",
                    "-b",
                    self.branch_name,
                    str(wt_path),
                    effective_base,
                )
            if rc != 0:
                raise WorktreeError(
                    f"Failed to create issue worktree at {wt_path}: {err}"
                )
            await _configure_worktree_git_identity(self.repo_root, wt_path)
            self.worktree_path = wt_path
            return wt_path

        run_id = uuid.uuid4().hex[:8]
        self.branch_name = f"acp-factory/{run_id}"
        base_dir = Path(tempfile.gettempdir()) / "acp-factory-worktrees"
        base_dir.mkdir(parents=True, exist_ok=True)
        wt_path = base_dir / f"{self.repo_root.name}-{run_id}"

        rc, _out, err = await _run_git(
            self.repo_root,
            "worktree",
            "add",
            "--no-track",
            "-b",
            self.branch_name,
            str(wt_path),
            effective_base,
        )
        if rc != 0:
            raise WorktreeError(f"Failed to create git worktree at {wt_path}: {err}")

        self.worktree_path = wt_path
        return wt_path

    async def cleanup(self, *, succeeded: bool) -> Path | None:
        """Remove or preserve the worktree based on run outcome and policy."""
        if not self.enabled or self.worktree_path is None:
            return None

        should_keep = self.keep_on_success if succeeded else self.keep_on_failure
        if should_keep:
            self.preserved_path = self.worktree_path
            return self.preserved_path

        wt_path = self.worktree_path
        branch = self.branch_name
        self.worktree_path = None

        await _remove_worktree_and_branch(self.repo_root, wt_path, branch)
        return None

    @classmethod
    async def remove_issue_worktree(cls, repo_root: Path, issue_number: int) -> bool:
        """Remove the persistent `.worktrees/issue-<id>` worktree and local branch during the `done` stage."""
        main_root = resolve_main_repo_root(repo_root)
        wt_path = cls.issue_worktree_path(main_root, issue_number)
        branch = cls.issue_branch_name(issue_number)
        existed = wt_path.exists()
        await _remove_worktree_and_branch(main_root, wt_path, branch)
        return existed


async def _remove_worktree_and_branch(
    repo_root: Path, wt_path: Path, branch: str | None
) -> None:
    with contextlib.suppress(Exception):
        await _run_git(repo_root, "worktree", "remove", "--force", str(wt_path))
    if wt_path.exists():
        with contextlib.suppress(Exception):
            shutil.rmtree(wt_path, ignore_errors=True)
    if branch:
        with contextlib.suppress(Exception):
            await _run_git(repo_root, "branch", "-D", branch)

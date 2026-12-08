"""GitHub CLI (`gh`) integration for fetching issues, updating specs in-place, and transitioning labels."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .config import BlockedByMode, FactoryConfig, resolve_runs_dir
from .repo import resolve_main_repo_root
from .task import (
    LABEL_PR_READY,
    IssueBlocker,
    TaskContext,
    _normalized_repo_slug,
    clean_spec_block,
    extract_pr_description_section,
    extract_pr_review_section,
    extract_repo_slug,
    render_issue_body,
    render_pr_body_with_managed_sections,
    render_pr_body_with_review,
    render_pr_description_section,
    resolve_open_blockers,
    strip_pr_review_section,
)
from .verdict import StageVerdict

ISSUE_JSON_FIELDS = "number,title,state,body,labels,comments,url,blockedBy"
ISSUE_JSON_FIELDS_WITHOUT_BLOCKED_BY = "number,title,state,body,labels,comments,url"

logger = logging.getLogger(__name__)

# Capability detection is process/session-scoped: one probe failure per host is
# enough to skip `blockedBy` for the rest of this batch command.
_BLOCKED_BY_UNSUPPORTED_HOSTS: set[str] = set()
_BLOCKED_BY_WARNED_HOSTS: set[str] = set()

_UNSUPPORTED_BLOCKED_BY_PATTERNS = (
    re.compile(r"unknown json field:\s*[\"']?blockedby[\"']?", re.IGNORECASE),
    re.compile(r"field\s+[\"']?blockedby[\"']?\s+doesn't exist", re.IGNORECASE),
    re.compile(r"cannot query field\s+[\"']?blockedby[\"']?", re.IGNORECASE),
)


def reset_blocked_by_cache() -> None:
    """Clear the per-process `blockedBy` capability cache (test isolation helper)."""
    _BLOCKED_BY_UNSUPPORTED_HOSTS.clear()
    _BLOCKED_BY_WARNED_HOSTS.clear()


def _resolve_github_host(repo_slug: str | None) -> str:
    """Derive a cache key for the GitHub host targeted by `repo_slug` or `GH_HOST`."""
    if repo_slug:
        parts = repo_slug.split("/")
        if len(parts) >= 3:
            for part in parts:
                if "." in part or ":" in part:
                    return part.lower()
    env_host = os.environ.get("GH_HOST", "").strip()
    if env_host:
        return env_host.lower()
    return "default"


def _is_unsupported_blocked_by_error(exc: GitHubError) -> bool:
    """Return True only when `gh` reports that the `blockedBy` field is unsupported."""
    message = str(exc)
    return any(pattern.search(message) for pattern in _UNSUPPORTED_BLOCKED_BY_PATTERNS)


async def _run_issue_json_gh(
    args: list[str],
    cwd: Path,
    *,
    repo_slug: str | None = None,
    blocked_by_mode: BlockedByMode = "auto",
    extra_args: Sequence[str] = (),
) -> str:
    """Run a `gh issue` JSON query honoring the configured `blockedBy` policy.

    `args` carries the subcommand and non-JSON flags; this helper appends `--json`
    plus the appropriate field list. Unsupported-field failures in `auto` mode are
    cached per host and retried once without `blockedBy`, while every other
    `GitHubError` propagates unchanged.
    """
    if blocked_by_mode not in ("auto", "required", "off"):
        raise ValueError(f"unsupported blocked_by mode: {blocked_by_mode!r}")

    host_key = _resolve_github_host(repo_slug)

    def command(fields: str) -> list[str]:
        cmd = [*args, "--json", fields]
        if repo_slug:
            cmd.extend(["--repo", repo_slug])
        cmd.extend(extra_args)
        return cmd

    def warn_once() -> None:
        if host_key in _BLOCKED_BY_WARNED_HOSTS:
            return
        _BLOCKED_BY_WARNED_HOSTS.add(host_key)
        logger.warning(
            "GitHub host %r does not support native `blockedBy` issue dependencies; "
            "dependency gating is disabled for this session. Upgrade the `gh` CLI or "
            'set `[github] blocked_by = "off"` in .factory/config.toml to skip the probe.',
            host_key,
        )

    if blocked_by_mode == "off":
        return await run_gh(command(ISSUE_JSON_FIELDS_WITHOUT_BLOCKED_BY), cwd=cwd)

    if blocked_by_mode == "required":
        try:
            return await run_gh(command(ISSUE_JSON_FIELDS), cwd=cwd)
        except GitHubError as exc:
            if _is_unsupported_blocked_by_error(exc):
                raise GitHubError(
                    "Native `blockedBy` issue dependencies are required "
                    '(`[github] blocked_by = "required"`) but this GitHub host or '
                    "`gh` CLI does not support them. Upgrade `gh` or set "
                    '`[github] blocked_by = "auto"` / "off" in '
                    ".factory/config.toml for GitHub Enterprise Server."
                ) from exc
            raise

    # auto
    if host_key in _BLOCKED_BY_UNSUPPORTED_HOSTS:
        return await run_gh(command(ISSUE_JSON_FIELDS_WITHOUT_BLOCKED_BY), cwd=cwd)
    try:
        return await run_gh(command(ISSUE_JSON_FIELDS), cwd=cwd)
    except GitHubError as exc:
        if not _is_unsupported_blocked_by_error(exc):
            raise
        _BLOCKED_BY_UNSUPPORTED_HOSTS.add(host_key)
        warn_once()
        return await run_gh(command(ISSUE_JSON_FIELDS_WITHOUT_BLOCKED_BY), cwd=cwd)


# Blocker edges are attacker-influenceable, so cycle detection caps its
# traversal instead of enumerating every elementary cycle on a dense graph.
MAX_DEPENDENCY_CYCLES = 100
MAX_CYCLE_SEARCH_STEPS = 10_000
MAX_CYCLE_LENGTH = 100


@dataclass
class DryRunPlan:
    """Saved local files and copy-pasteable `gh`/`git` commands for `--dry-run` mode."""

    issue_number: int
    stage: str
    target_label: str
    updated_factory_block: str
    issue_body_file: Path | None = None
    pr_body_file: Path | None = None
    commands: list[str] = field(default_factory=list)
    verdict_status: str = ""
    publish_pr: bool = False


class GitHubError(RuntimeError):
    """Raised when a `gh` CLI command fails."""


_IDEMPOTENT_GH_SUBCOMMANDS = frozenset({"view", "list", "edit", "status"})

# The request never reached GitHub, so replaying it cannot create duplicates.
_PRE_CONNECT_TRANSIENT_PATTERNS = (
    re.compile(r"dial tcp", re.IGNORECASE),
    re.compile(r"tls handshake timeout", re.IGNORECASE),
    re.compile(r"no such host", re.IGNORECASE),
    re.compile(r"error connecting to", re.IGNORECASE),
)

# GitHub answered, so a retry is only safe for commands that tolerate replay.
_POST_CONNECT_TRANSIENT_PATTERNS = (
    re.compile(r"connection reset by peer", re.IGNORECASE),
    re.compile(r"unexpected eof", re.IGNORECASE),
    re.compile(r"\bhttp\s+50[234]\b", re.IGNORECASE),
    re.compile(r"bad gateway", re.IGNORECASE),
    re.compile(r"service unavailable", re.IGNORECASE),
    re.compile(r"gateway timeout", re.IGNORECASE),
)

DEFAULT_GH_MAX_RETRIES = 2
DEFAULT_GH_RETRY_BACKOFF = 1.0


def _is_idempotent_gh_command(args: Sequence[str]) -> bool:
    """Return whether a `gh` invocation is safe to replay after a response was received."""
    if len(args) >= 2:
        action = args[1]
    elif args:
        action = args[0]
    else:
        return False
    return action.lower() in _IDEMPOTENT_GH_SUBCOMMANDS


def _is_transient_gh_error(message: str, args: Sequence[str]) -> bool:
    """Return whether a failed `gh` invocation is worth retrying."""
    if any(pattern.search(message) for pattern in _PRE_CONNECT_TRANSIENT_PATTERNS):
        return True
    if not _is_idempotent_gh_command(args):
        return False
    return any(pattern.search(message) for pattern in _POST_CONNECT_TRANSIENT_PATTERNS)


def _gh_subprocess_env() -> dict[str, str] | None:
    """Return an env overriding `GH_TOKEN` with `FACTORY_GH_TOKEN`, or None to inherit."""
    factory_token = os.environ.get("FACTORY_GH_TOKEN")
    if not factory_token:
        return None
    return {**os.environ, "GH_TOKEN": factory_token}


async def run_gh(
    args: list[str],
    cwd: Path,
    *,
    input_text: str | None = None,
    timeout: float | None = None,
    max_retries: int = DEFAULT_GH_MAX_RETRIES,
    retry_backoff: float = DEFAULT_GH_RETRY_BACKOFF,
) -> str:
    """Execute a `gh` CLI command asynchronously and return stdout.

    Transient network failures are retried with exponential backoff. When
    `timeout` is set, a subprocess still running after that many seconds is
    killed and a `GitHubError` is raised so a hung `gh` call cannot stall a batch.
    """
    stdin_bytes = input_text.encode("utf-8") if input_text is not None else None
    retries = max(0, max_retries)
    attempts = retries + 1
    attempt = 0

    while True:
        proc = await asyncio.create_subprocess_exec(
            "gh",
            *args,
            cwd=str(cwd),
            env=_gh_subprocess_env(),
            stdin=asyncio.subprocess.PIPE if input_text is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes), timeout=timeout
            )
        except TimeoutError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise GitHubError(
                f"gh {' '.join(args)} timed out after {timeout}s"
            ) from None
        stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()

        if proc.returncode == 0:
            return stdout

        detail = stderr or stdout
        if attempt < retries and _is_transient_gh_error(detail, args):
            delay = retry_backoff * (2**attempt)
            logger.warning(
                "gh %s failed (attempt %d/%d); retrying in %.1fs: %s",
                " ".join(args),
                attempt + 1,
                attempts,
                delay,
                detail,
            )
            if delay > 0:
                await asyncio.sleep(delay)
            attempt += 1
            continue

        raise GitHubError(
            f"gh {' '.join(args)} failed (exit {proc.returncode}): {detail}"
        )


async def fetch_issue(
    issue_number: int,
    cwd: Path,
    *,
    repo_slug: str | None = None,
    blocked_by_mode: BlockedByMode = "auto",
) -> TaskContext:
    """Fetch a single GitHub Issue and parse its body, factory block, labels, and human comments."""
    out = await _run_issue_json_gh(
        ["issue", "view", str(issue_number)],
        cwd,
        repo_slug=repo_slug,
        blocked_by_mode=blocked_by_mode,
    )
    data = json.loads(out)
    task = TaskContext.from_gh_json(data, repo_slug=repo_slug)
    try:
        await _merge_open_pr_feedback(task, cwd, repo_slug=repo_slug)
    except (GitHubError, json.JSONDecodeError):
        # PR feedback is best-effort: issues without a pushed branch or PR must still load.
        pass
    return task


async def _merge_open_pr_feedback(
    task: TaskContext, cwd: Path, *, repo_slug: str | None = None
) -> None:
    """Fetch comments and reviews from the open PR for `task.branch`, if one exists."""
    list_cmd = [
        "pr",
        "list",
        "--head",
        task.branch,
        "--state",
        "open",
        "--json",
        "number,url",
    ]
    if repo_slug:
        list_cmd.extend(["--repo", repo_slug])
    list_out = await run_gh(list_cmd, cwd=cwd)
    open_prs = json.loads(list_out) if list_out else []
    if not isinstance(open_prs, list) or not open_prs:
        return
    open_pr = open_prs[0]
    if not isinstance(open_pr, dict) or "number" not in open_pr:
        return

    task.pr_url = str(open_pr.get("url") or "") or None
    view_cmd = [
        "pr",
        "view",
        str(open_pr["number"]),
        "--json",
        "comments,reviews,body",
    ]
    if repo_slug:
        view_cmd.extend(["--repo", repo_slug])
    view_out = await run_gh(view_cmd, cwd=cwd)
    feedback = json.loads(view_out) if view_out else {}
    if not isinstance(feedback, dict):
        return
    task.merge_pr_feedback(
        feedback.get("comments") or [],
        feedback.get("reviews") or [],
    )
    body = feedback.get("body")
    if isinstance(body, str):
        task.pr_body = body
        task.pr_review_body = extract_pr_review_section(body)


async def _list_issues_with_worktrees(
    cwd: Path,
    *,
    include: Callable[[TaskContext], bool],
    label: str | None = None,
    limit: int = 50,
    repo_slug: str | None = None,
    scan_worktrees: bool = True,
    include_worktree: Callable[[TaskContext], bool] | None = None,
    blocked_by_mode: BlockedByMode = "auto",
) -> list[TaskContext]:
    """Fetch open issues, admit them via `include`, then append unseen local worktree issues.

    `label` narrows the `gh` query; `scan_worktrees` gates the `.worktrees/issue-*`
    fallback for closed issues, and `include_worktree` admits each fetched fallback
    task (all when omitted).
    """
    cmd = [
        "issue",
        "list",
        "--state",
        "open",
        "--limit",
        str(limit),
    ]

    out = await _run_issue_json_gh(
        cmd,
        cwd,
        repo_slug=repo_slug,
        blocked_by_mode=blocked_by_mode,
        extra_args=("--label", label) if label else (),
    )
    items = json.loads(out) if out else []
    tasks: list[TaskContext] = []
    seen_numbers: set[int] = set()
    for item in items:
        task = TaskContext.from_gh_json(item, repo_slug=repo_slug)
        if include(task):
            tasks.append(task)
            seen_numbers.add(task.issue_number)

    # Also check local .worktrees/issue-<id> directories in case their issue was closed by a PR merge
    worktrees_root = resolve_main_repo_root(cwd) / ".worktrees"
    if scan_worktrees and worktrees_root.is_dir():
        for entry in sorted(worktrees_root.iterdir()):
            if entry.is_dir() and entry.name.startswith("issue-"):
                num_str = entry.name.removeprefix("issue-")
                if num_str.isdigit():
                    issue_num = int(num_str)
                    if issue_num not in seen_numbers:
                        try:
                            wt_task = await fetch_issue(
                                issue_num,
                                cwd=cwd,
                                repo_slug=repo_slug,
                                blocked_by_mode=blocked_by_mode,
                            )
                        except GitHubError:
                            continue
                        if include_worktree is None or include_worktree(wt_task):
                            tasks.append(wt_task)
                            seen_numbers.add(issue_num)

    # Process oldest issue numbers first
    tasks.sort(key=lambda t: t.issue_number)
    return tasks


async def list_actionable_issues(
    cwd: Path,
    *,
    stage_label: str | None = None,
    limit: int = 50,
    repo_slug: str | None = None,
    include_branch_contending: bool = False,
    config: FactoryConfig | None = None,
    blocked_by_mode: BlockedByMode | None = None,
) -> list[TaskContext]:
    """List GitHub Issues that have an actionable `factory:*` stage (including closed issues with leftover worktrees).

    `include_branch_contending` (fleet admission) additionally retains branch-holding
    gate issues (such as `pr-ready`) whose active stage is None but that still occupy a
    branch/PR slot.
    """
    effective_mode: BlockedByMode = blocked_by_mode or (
        config.github.blocked_by if config is not None else "auto"
    )
    return await _list_issues_with_worktrees(
        cwd,
        include=lambda task: (
            bool(stage_label)
            or task.stage_for_config(config) is not None
            or (
                include_branch_contending and _is_branch_contending(task, config=config)
            )
        ),
        label=stage_label,
        limit=limit,
        repo_slug=repo_slug,
        scan_worktrees=not stage_label,
        include_worktree=lambda task: task.stage_for_config(config) == "done",
        blocked_by_mode=effective_mode,
    )


async def list_all_factory_issues(
    cwd: Path,
    *,
    limit: int = 50,
    repo_slug: str | None = None,
    scan_worktrees: bool = True,
    config: FactoryConfig | None = None,
    blocked_by_mode: BlockedByMode | None = None,
) -> list[TaskContext]:
    """Return open GitHub Issues carrying any `factory:*` label plus any closed issues that still have a local worktree.

    `scan_worktrees` is False when `cwd` is only a valid spawn directory (e.g. a missing
    fleet checkout falls back to `Path.cwd()`), so unrelated `.worktrees/` dirs are ignored.
    """
    effective_mode: BlockedByMode = blocked_by_mode or (
        config.github.blocked_by if config is not None else "auto"
    )
    return await _list_issues_with_worktrees(
        cwd,
        include=lambda task: any(lbl.startswith("factory:") for lbl in task.labels),
        limit=limit,
        repo_slug=repo_slug,
        scan_worktrees=scan_worktrees,
        blocked_by_mode=effective_mode,
    )


def _cycle_node_ref(repo_slug: str | None, issue_number: int) -> str:
    if repo_slug:
        return f"{repo_slug}#{issue_number}"
    return f"#{issue_number}"


def _canonicalize_cycle(path: Sequence[str]) -> list[str]:
    """Rotate a cycle to its lexicographically smallest node and close the loop."""
    start = min(range(len(path)), key=path.__getitem__)
    rotated = list(path[start:]) + list(path[:start])
    return [*rotated, rotated[0]]


def detect_blocker_cycles(
    tasks: Sequence[TaskContext],
    *,
    unresolved_blockers: Mapping[tuple[str | None, int], Sequence[IssueBlocker]],
    default_repo_slug: str | None = None,
) -> list[list[str]]:
    """Return canonicalized dependency cycles among the batch's unresolved blocker edges.

    Only edges whose target is also present in `tasks` are walked, so detection needs
    no extra `gh` calls. Resolved (`CLOSED`) blockers are absent from
    `unresolved_blockers` and therefore cannot create false-positive cycles.

    Because blocker edges derive from attacker-influenceable issue content, the
    traversal is capped by `MAX_CYCLE_SEARCH_STEPS`, `MAX_CYCLE_LENGTH`, and
    `MAX_DEPENDENCY_CYCLES`. Cyclic issues remain excluded from admission even when
    reporting truncates early; only the reported path list may be incomplete.
    """
    default_slug = _normalized_repo_slug(default_repo_slug)
    node_keys: dict[tuple[str | None, int], str] = {}
    for task in tasks:
        slug = _normalized_repo_slug(extract_repo_slug(task.url)) or default_slug
        node_keys[(slug, task.issue_number)] = _cycle_node_ref(slug, task.issue_number)

    adjacency: dict[str, list[str]] = {ref: [] for ref in node_keys.values()}
    for task in tasks:
        task_slug = _normalized_repo_slug(extract_repo_slug(task.url))
        slug = task_slug or default_slug
        source = _cycle_node_ref(slug, task.issue_number)
        for blocker in unresolved_blockers.get(
            (extract_repo_slug(task.url), task.issue_number), ()
        ):
            target_slug = _normalized_repo_slug(blocker.repo_slug) or default_slug
            if (target_slug, blocker.issue_number) not in node_keys:
                continue
            adjacency[source].append(_cycle_node_ref(target_slug, blocker.issue_number))
    for node, neighbors in adjacency.items():
        adjacency[node] = sorted(set(neighbors))

    # Enumerating from the smallest member keeps each elementary cycle to a single
    # traversal and avoids unbounded revisits of shared nodes.
    cycles: set[tuple[str, ...]] = set()
    steps = 0
    truncated = False
    for start in sorted(adjacency):
        if truncated:
            break
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        while stack and not truncated:
            node, path = stack.pop()
            for neighbor in adjacency[node]:
                steps += 1
                if (
                    steps > MAX_CYCLE_SEARCH_STEPS
                    or len(cycles) >= MAX_DEPENDENCY_CYCLES
                ):
                    truncated = True
                    break
                if neighbor == start:
                    cycles.add(tuple(_canonicalize_cycle(path)))
                elif (
                    neighbor > start
                    and neighbor not in path
                    and len(path) < MAX_CYCLE_LENGTH
                ):
                    stack.append((neighbor, [*path, neighbor]))
    return [list(cycle) for cycle in sorted(cycles)]


@dataclass(frozen=True)
class BlockedIssue:
    """An actionable issue withheld from admission by unresolved blockers."""

    task: TaskContext
    blockers: list[IssueBlocker] = field(default_factory=list)


@dataclass
class RepoAdmission:
    """Stage-aware per-repo admission decision for the fleet runner."""

    repo_slug: str
    pr_ready_issues: list[TaskContext] = field(default_factory=list)
    build_review_issues: list[TaskContext] = field(default_factory=list)
    actionable_issues: list[TaskContext] = field(default_factory=list)
    blocked_issues: list[BlockedIssue] = field(default_factory=list)
    dependency_cycles: list[list[str]] = field(default_factory=list)

    @property
    def has_pr_ready(self) -> bool:
        """True when any issue is awaiting Human Gate 2 (blocks new build/review)."""
        return bool(self.pr_ready_issues)


def build_repo_admission(
    repo_slug: str,
    tasks: list[TaskContext],
    *,
    max_active_branches_per_repo: int = 1,
    config: FactoryConfig | None = None,
    known_blocker_states: Mapping[tuple[str | None, int], str] | None = None,
) -> RepoAdmission:
    """Classify a repository's issues for stage-aware, blocker-gated admission control.

    Branch-contending stages (those with `worktree = true`) and `publish_pr` gate labels
    (e.g. `factory:pr-ready`) are mutually exclusive per repo. A PR-ready issue awaiting
    Human Gate 2 merge blocks any new branch-contending stage regardless of issue-number
    order, while non-worktree stages/flows (e.g. `triage`, `spec`, `refactor-plan`, audits)
    never consume a branch slot.

    Any issue with an unresolved (`OPEN` or unknown) blocker is withheld from runnable
    admission across all stages and recorded in `blocked_issues`. Only an explicit
    `CLOSED` state resolves a blocker, so issues become eligible automatically once their
    prerequisites close. Orchestrator-only cleanup stages (e.g. `done`) stay exempt so
    leftover worktrees are always reclaimed.
    """
    normalized_repo = _normalized_repo_slug(repo_slug)
    seeded_states: dict[tuple[str | None, int], str] = {}
    for task in tasks:
        if extract_repo_slug(task.url) is None:
            seeded_states[(normalized_repo, task.issue_number)] = (
                task.state.strip().upper()
            )
    if known_blocker_states:
        seeded_states.update(known_blocker_states)
    unresolved = resolve_open_blockers(tasks, known_states=seeded_states)

    pr_ready: list[TaskContext] = []
    build_review: list[TaskContext] = []
    actionable: list[TaskContext] = []
    blocked: list[BlockedIssue] = []
    pr_gate_labels = (
        config.publish_pr_labels() if config is not None else {LABEL_PR_READY}
    )
    for task in tasks:
        stage = task.stage_for_config(config)
        exempt = (
            config.stage_capabilities(stage).orchestrator_only
            if config is not None
            else stage == "done"
        )
        pending = (
            []
            if exempt
            else list(
                unresolved.get((extract_repo_slug(task.url), task.issue_number), ())
            )
        )
        if any(lbl in pr_gate_labels for lbl in task.labels):
            pr_ready.append(task)
        elif (
            config.is_branch_contending_stage(stage)
            if config is not None
            else stage in ("build", "review")
        ) and not pending:
            build_review.append(task)
        if stage is not None:
            if pending:
                blocked.append(BlockedIssue(task=task, blockers=pending))
            else:
                actionable.append(task)

    pr_ready.sort(key=lambda t: t.issue_number)
    build_review.sort(key=lambda t: t.issue_number)
    actionable.sort(key=lambda t: t.issue_number)
    blocked.sort(key=lambda b: b.task.issue_number)
    build_review = build_review[:max_active_branches_per_repo]
    return RepoAdmission(
        repo_slug=repo_slug,
        pr_ready_issues=pr_ready,
        build_review_issues=build_review,
        actionable_issues=actionable,
        blocked_issues=blocked,
        dependency_cycles=detect_blocker_cycles(
            tasks,
            unresolved_blockers=unresolved,
            default_repo_slug=normalized_repo,
        ),
    )


def _is_branch_contending(
    task: TaskContext, *, config: FactoryConfig | None = None
) -> bool:
    """Return True when a task holds a branch/PR-contending stage or gate label."""
    if config is not None:
        stage = task.stage_for_config(config)
        return config.is_branch_contending_stage(stage) or any(
            lbl in config.publish_pr_labels() for lbl in task.labels
        )
    return task.current_stage in ("build", "review") or LABEL_PR_READY in task.labels


async def update_issue_factory_block(
    task: TaskContext,
    new_factory_block: str,
    cwd: Path,
    *,
    repo_slug: str | None = None,
) -> str:
    """Update the `<!-- factory:start --> ... <!-- factory:end -->` block in-place on the GitHub Issue.

    Never posts comments on the issue thread; updates the Issue Body via stdin (`--body-file -`).
    """
    full_body = render_issue_body(task.original_body, new_factory_block)
    cmd = ["issue", "edit", str(task.issue_number), "--body-file", "-"]
    if repo_slug:
        cmd.extend(["--repo", repo_slug])
    await run_gh(cmd, cwd=cwd, input_text=full_body)
    task.factory_block = new_factory_block.strip()
    return full_body


async def update_pr_review_section(
    task: TaskContext,
    review_report: str,
    cwd: Path,
    *,
    repo_slug: str | None = None,
) -> str:
    """Update the managed review section in the open PR body, preserving all other text.

    The PR body is re-fetched immediately before editing so human edits made during
    the review run are never overwritten.
    """
    list_cmd = [
        "pr",
        "list",
        "--head",
        task.branch,
        "--state",
        "open",
        "--json",
        "number,body",
    ]
    if repo_slug:
        list_cmd.extend(["--repo", repo_slug])
    list_out = await run_gh(list_cmd, cwd=cwd)
    open_prs = json.loads(list_out) if list_out else []
    if not isinstance(open_prs, list) or not open_prs:
        raise GitHubError(f"No open PR found for branch {task.branch}")
    open_pr = open_prs[0]
    if not isinstance(open_pr, dict) or "number" not in open_pr:
        raise GitHubError(f"Malformed PR payload for branch {task.branch}")

    new_body = render_pr_body_with_review(str(open_pr.get("body") or ""), review_report)
    edit_cmd = ["pr", "edit", str(open_pr["number"]), "--body-file", "-"]
    if repo_slug:
        edit_cmd.extend(["--repo", repo_slug])
    await run_gh(edit_cmd, cwd=cwd, input_text=new_body)
    return new_body


LABEL_COLOR_MAP: dict[str, str] = {
    "factory:triage": "D4C5F9",
    "factory:spec": "C2E0C6",
    "factory:spec-ready": "FEF2C0",
    "factory:build": "1D76DB",
    "factory:review": "5319E7",
    "factory:pr-ready": "0E8A16",
    "factory:done": "BFDADC",
    "factory:completed": "0E8A16",
    "factory:needs-human": "D93F0B",
    "flow:refactor": "006B75",
    "factory:refactor-plan": "C2E0C6",
    "factory:plan-ready": "FEF2C0",
    "factory:refactor-apply": "1D76DB",
    "factory:refactor-review": "5319E7",
}


def _extract_pr_number(pr_url: str | None) -> str | None:
    """Extract a PR number from a GitHub pull request URL, or None when malformed."""
    if not pr_url:
        return None
    match = re.search(r"/pull/(\d+)", pr_url)
    return match.group(1) if match else None


def _extract_repo_slug(url: str) -> str | None:
    """Extract `owner/repo` from a GitHub issue URL (`https://github.com/owner/repo/issues/1`)."""
    return extract_repo_slug(url)


async def ensure_label_exists(
    label: str, cwd: Path, *, repo_slug: str | None = None
) -> None:
    """Ensure a `factory:*` label exists in the GitHub repository."""
    color = LABEL_COLOR_MAP.get(label, "EDEDED")
    cmd = ["label", "create", label, "--color", color, "--force"]
    if repo_slug:
        cmd.extend(["--repo", repo_slug])
    await run_gh(cmd, cwd=cwd)


async def transition_issue_label(
    task: TaskContext,
    target_label: str,
    cwd: Path,
    *,
    repo_slug: str | None = None,
) -> list[str]:
    """Deterministically replace existing `factory:*` stage labels on the issue with `target_label`."""
    await ensure_label_exists(target_label, cwd=cwd, repo_slug=repo_slug)

    labels_to_remove = [
        lbl for lbl in task.labels if lbl.startswith("factory:") and lbl != target_label
    ]
    if labels_to_remove:
        rm_cmd = ["issue", "edit", str(task.issue_number)]
        if repo_slug:
            rm_cmd.extend(["--repo", repo_slug])
        for rem in labels_to_remove:
            rm_cmd.extend(["--remove-label", rem])
        await run_gh(rm_cmd, cwd=cwd)

    add_cmd = ["issue", "edit", str(task.issue_number), "--add-label", target_label]
    if repo_slug:
        add_cmd.extend(["--repo", repo_slug])
    await run_gh(add_cmd, cwd=cwd)

    updated_labels = [lbl for lbl in task.labels if lbl not in labels_to_remove]
    if target_label not in updated_labels:
        updated_labels.append(target_label)
    task.labels = updated_labels
    return updated_labels


async def push_and_create_or_update_pr(
    task: TaskContext,
    *,
    pr_body: str,
    cwd: Path,
    repo_slug: str | None = None,
    base_branch: str | None = None,
) -> str:
    """Push `task.branch` to origin and open or update a GitHub Pull Request (without ever merging)."""
    effective_base = (
        base_branch.strip() if base_branch and base_branch.strip() else None
    )
    proc = await asyncio.create_subprocess_exec(
        "git",
        "push",
        "-u",
        "origin",
        task.branch,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout_b, stderr_b = await proc.communicate()
    if proc.returncode != 0:
        err = stderr_b.decode("utf-8", errors="replace").strip()
        raise GitHubError(f"git push origin {task.branch} failed: {err}")

    pr_title = f"{task.title} (#{task.issue_number})"
    full_pr_body = f"Closes #{task.issue_number}\n\n{pr_body.strip()}\n"

    existing_json = await run_gh(
        [
            "pr",
            "list",
            "--head",
            task.branch,
            "--state",
            "open",
            "--json",
            "number,url",
            *(["--repo", repo_slug] if repo_slug else []),
        ],
        cwd=cwd,
    )
    existing = json.loads(existing_json) if existing_json else []
    if existing:
        pr_num = str(existing[0]["number"])
        pr_url = str(existing[0]["url"])
        current_json = await run_gh(
            [
                "pr",
                "view",
                pr_num,
                "--json",
                "body",
                *(["--repo", repo_slug] if repo_slug else []),
            ],
            cwd=cwd,
        )
        current = json.loads(current_json) if current_json else {}
        current_body = (
            str(current.get("body") or "") if isinstance(current, dict) else ""
        )
        review_report = extract_pr_review_section(pr_body)
        fresh_description = extract_pr_description_section(pr_body)
        if current_body and fresh_description:
            # Refresh the factory-managed description and review sections in place,
            # preserving any human-written text outside the managed markers.
            updated_body = render_pr_body_with_managed_sections(
                current_body,
                description=fresh_description,
                review_report=review_report or None,
            )
            if not review_report:
                # Acceptance reports can be empty (a bare `STATUS: ACCEPTED`); clear
                # the previous round's managed review section instead of leaving it stale.
                updated_body = strip_pr_review_section(updated_body)
        elif current_body and review_report:
            updated_body = render_pr_body_with_review(current_body, review_report)
        else:
            updated_body = full_pr_body
        await run_gh(
            [
                "pr",
                "edit",
                pr_num,
                "--title",
                pr_title,
                "--body-file",
                "-",
                *(["--repo", repo_slug] if repo_slug else []),
            ],
            cwd=cwd,
            input_text=updated_body,
        )
        task.pr_url = pr_url
        return pr_url

    pr_url = await run_gh(
        [
            "pr",
            "create",
            "--head",
            task.branch,
            *(["--base", effective_base] if effective_base else []),
            "--title",
            pr_title,
            "--body-file",
            "-",
            *(["--repo", repo_slug] if repo_slug else []),
        ],
        cwd=cwd,
        input_text=full_pr_body,
    )
    task.pr_url = pr_url
    return pr_url


async def push_and_create_or_update_standalone_pr(
    branch: str,
    *,
    base: str = "main",
    pr_title: str,
    pr_body: str,
    cwd: Path,
) -> str:
    """Push `branch` to origin and open or update a standalone GitHub Pull Request (no issue required)."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "push",
        "-u",
        "origin",
        branch,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout_b, stderr_b = await proc.communicate()
    if proc.returncode != 0:
        err = stderr_b.decode("utf-8", errors="replace").strip()
        raise GitHubError(f"git push origin {branch} failed: {err}")

    clean_body = f"{pr_body.strip()}\n"
    existing_json = await run_gh(
        [
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url",
        ],
        cwd=cwd,
    )
    existing = json.loads(existing_json) if existing_json else []
    if existing:
        pr_num = str(existing[0]["number"])
        pr_url = str(existing[0]["url"])
        await run_gh(
            ["pr", "edit", pr_num, "--title", pr_title, "--body-file", "-"],
            cwd=cwd,
            input_text=clean_body,
        )
        return pr_url

    return await run_gh(
        [
            "pr",
            "create",
            "--base",
            base,
            "--head",
            branch,
            "--title",
            pr_title,
            "--body-file",
            "-",
        ],
        cwd=cwd,
        input_text=clean_body,
    )


def build_dry_run_standalone_pr_plan(
    branch: str,
    *,
    base: str = "main",
    pr_title: str,
    pr_body: str,
    verdict: StageVerdict,
    workspace: Path,
    run_dir: Path | None = None,
    runs_dir: Path | None = None,
    create_pr: bool = False,
) -> DryRunPlan:
    """Save standalone review/PR body locally and build manual `git`/`gh` commands for `--dry-run`."""
    out_dir = run_dir or ((runs_dir or resolve_runs_dir(workspace)) / "dry-run")
    out_dir.mkdir(parents=True, exist_ok=True)

    cwd = Path.cwd().resolve()
    ws_resolved = workspace.resolve()
    outside_workspace = cwd != ws_resolved

    safe_branch = branch.replace("/", "-")
    pr_body_file = out_dir / f"pr-{safe_branch}-body.md"
    pr_body_file.write_text(f"{pr_body.strip()}\n", encoding="utf-8")

    commands: list[str] = []
    if create_pr and verdict.publish_pr:
        if outside_workspace:
            commands.append(f"cd {shlex.quote(str(ws_resolved))}")
        rel_pr_file = _rel_or_abs(pr_body_file, ws_resolved)
        commands.append(f"git push -u origin {shlex.quote(branch)}")
        commands.append(
            f"gh pr create --base {shlex.quote(base)} --head {shlex.quote(branch)} "
            f"--title {shlex.quote(pr_title)} "
            f"--body-file {shlex.quote(str(rel_pr_file))}"
        )
    else:
        rel_pr_file = _rel_or_abs(pr_body_file, cwd)
        commands.append(f"# Review verdict: {verdict.status} (saved to {rel_pr_file})")

    return DryRunPlan(
        issue_number=0,
        stage="review",
        target_label=verdict.target_label,
        updated_factory_block=verdict.updated_factory_block,
        pr_body_file=pr_body_file,
        commands=commands,
        verdict_status=verdict.status,
        publish_pr=verdict.publish_pr,
    )


def build_issue_pr_body(
    task: TaskContext,
    verdict: StageVerdict,
    *,
    reviewed_sha: str | None = None,
) -> str:
    """Build the inner PR body: managed description (summary + clean spec) and review report."""
    spec_text = clean_spec_block(verdict.updated_factory_block) or task.original_body
    description = f"## Summary\n{verdict.summary}\n\n## Specification\n{spec_text}"
    if reviewed_sha:
        description += f"\n\nReviewed-SHA: `{reviewed_sha}`"
    body = render_pr_description_section(description)
    if verdict.review_report.strip():
        body = render_pr_body_with_review(body, verdict.review_report)
    return body


def build_dry_run_gh_plan(
    task: TaskContext,
    verdict: StageVerdict,
    *,
    workspace: Path,
    run_dir: Path | None = None,
    runs_dir: Path | None = None,
    reviewed_sha: str | None = None,
    base_branch: str | None = None,
) -> DryRunPlan:
    """Save proposed Issue/PR bodies locally and return the exact `gh` commands for the human."""
    effective_base = (
        base_branch.strip() if base_branch and base_branch.strip() else None
    )
    out_dir = run_dir or ((runs_dir or resolve_runs_dir(workspace)) / "dry-run")
    out_dir.mkdir(parents=True, exist_ok=True)

    cwd = Path.cwd().resolve()
    ws_resolved = workspace.resolve()
    outside_workspace = cwd != ws_resolved
    repo_slug = _extract_repo_slug(task.url)
    repo_flag = (
        f" -R {shlex.quote(repo_slug)}" if (outside_workspace and repo_slug) else ""
    )

    commands: list[str] = []
    if outside_workspace and not repo_slug:
        commands.append(f"cd {shlex.quote(str(ws_resolved))}")

    issue_body_file: Path | None = None
    pr_body_file: Path | None = None
    path_base = cwd if (outside_workspace and repo_slug) else ws_resolved

    # 1. Issue body update command (if factory_block changed)
    if verdict.updated_factory_block and (
        verdict.updated_factory_block != task.factory_block
    ):
        full_body = render_issue_body(task.original_body, verdict.updated_factory_block)
        issue_body_file = out_dir / f"issue-{task.issue_number}-body.md"
        issue_body_file.write_text(full_body, encoding="utf-8")
        rel_issue_file = _rel_or_abs(issue_body_file, path_base)
        commands.append(
            f"gh issue edit {task.issue_number}{repo_flag} --body-file {shlex.quote(str(rel_issue_file))}"
        )

    # 2. PR body update/create commands (review reports live in the managed PR section)
    pr_ref = _extract_pr_number(task.pr_url) or task.pr_url
    if verdict.publish_pr:
        pr_title = f"{task.title} (#{task.issue_number})"
        inner_body = build_issue_pr_body(task, verdict, reviewed_sha=reviewed_sha)
        full_pr_body = f"Closes #{task.issue_number}\n\n{inner_body.strip()}\n"
        if pr_ref and task.pr_body.strip():
            # Mirror the live path: refresh only the managed sections of the
            # existing PR body so human-written text survives the update.
            fresh_review = extract_pr_review_section(inner_body)
            merged_body = render_pr_body_with_managed_sections(
                task.pr_body,
                description=extract_pr_description_section(inner_body),
                review_report=fresh_review or None,
            )
            if not fresh_review:
                # Empty acceptance report: clear the stale managed review section,
                # matching `push_and_create_or_update_pr`.
                merged_body = strip_pr_review_section(merged_body)
            full_pr_body = f"{merged_body.rstrip()}\n"
        pr_body_file = out_dir / f"pr-{task.issue_number}-body.md"
        pr_body_file.write_text(full_pr_body, encoding="utf-8")
        rel_pr_file = _rel_or_abs(pr_body_file, path_base)
        git_prefix = (
            f"git -C {shlex.quote(str(ws_resolved))} " if outside_workspace else "git "
        )
        commands.append(f"{git_prefix}push -u origin {shlex.quote(task.branch)}")
        if pr_ref:
            if not task.pr_body.strip():
                commands.append(
                    "# WARNING: no fetched PR body available; this file replaces the "
                    "entire PR description. Preserve human-written text manually."
                )
            commands.append(
                f"gh pr edit {shlex.quote(pr_ref)}{repo_flag} "
                f"--body-file {shlex.quote(str(rel_pr_file))}"
            )
        else:
            base_flag = (
                f" --base {shlex.quote(effective_base)}" if effective_base else ""
            )
            commands.append(
                f"gh pr create{repo_flag}{base_flag} --head {shlex.quote(task.branch)} "
                f"--title {shlex.quote(pr_title)} "
                f"--body-file {shlex.quote(str(rel_pr_file))}"
            )
    elif task.pr_url and verdict.review_report.strip():
        pr_body_file = out_dir / f"pr-{task.issue_number}-body.md"
        if task.pr_body.strip():
            merged_body = render_pr_body_with_review(
                task.pr_body, verdict.review_report
            )
            pr_body_file.write_text(f"{merged_body.rstrip()}\n", encoding="utf-8")
        else:
            inner_body = build_issue_pr_body(task, verdict, reviewed_sha=reviewed_sha)
            pr_body_file.write_text(f"{inner_body.strip()}\n", encoding="utf-8")
            commands.append(
                "# WARNING: no fetched PR body available; this file replaces the "
                "entire PR description. Re-insert only the factory:review section "
                "to preserve human-written text."
            )
        rel_pr_file = _rel_or_abs(pr_body_file, path_base)
        commands.append(
            f"gh pr edit {shlex.quote(pr_ref or '')}{repo_flag} "
            f"--body-file {shlex.quote(str(rel_pr_file))}"
        )

    # 3. Label creation & transition commands (split remove/add to avoid gh parallel mutation race)
    if verdict.stage == "done":
        from .runner.worktree import WorktreeManager

        main_root = resolve_main_repo_root(ws_resolved)
        wt_path = WorktreeManager.issue_worktree_path(main_root, task.issue_number)
        wt_rel = _rel_or_abs(wt_path, main_root)
        git_prefix = (
            f"git -C {shlex.quote(str(main_root))} " if cwd != main_root else "git "
        )
        commands.append(
            f"{git_prefix}worktree remove --force {shlex.quote(str(wt_rel))}"
        )

    label_color = LABEL_COLOR_MAP.get(verdict.target_label, "EDEDED")
    commands.append(
        f"gh label create {shlex.quote(verdict.target_label)} "
        f"--color {label_color} --force{repo_flag}"
    )

    labels_to_remove = [
        lbl
        for lbl in task.labels
        if lbl.startswith("factory:") and lbl != verdict.target_label
    ]
    if labels_to_remove:
        rm_parts = ["gh", "issue", "edit", str(task.issue_number)]
        if repo_flag:
            rm_parts.extend(["-R", shlex.quote(repo_slug or "")])
        for rem in labels_to_remove:
            rm_parts.extend(["--remove-label", shlex.quote(rem)])
        commands.append(" ".join(rm_parts))

    add_parts = ["gh", "issue", "edit", str(task.issue_number)]
    if repo_flag:
        add_parts.extend(["-R", shlex.quote(repo_slug or "")])
    add_parts.extend(["--add-label", shlex.quote(verdict.target_label)])
    commands.append(" ".join(add_parts))

    return DryRunPlan(
        issue_number=task.issue_number,
        stage=verdict.stage,
        target_label=verdict.target_label,
        updated_factory_block=verdict.updated_factory_block,
        issue_body_file=issue_body_file,
        pr_body_file=pr_body_file,
        commands=commands,
        verdict_status=verdict.status,
        publish_pr=verdict.publish_pr,
    )


def _rel_or_abs(path: Path, base: Path) -> Path:
    try:
        return path.resolve().relative_to(base.resolve())
    except ValueError:
        return path.resolve()

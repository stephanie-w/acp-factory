"""Run-history discovery over resolved and legacy `runs/*/run.json` artifacts."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .config import FactoryConfig, resolve_runs_dir
from .repo import resolve_main_repo_root
from .runner.worktree import (
    WorktreeError,
    resolve_fleet_repo_path,
)
from .task import budget_usage_from_meta

_SKIP_DIRS = {"latest", "dry-run"}
DEFAULT_RETRO_LIMIT = 20


def _sort_records(records: list[dict[str, Any]]) -> None:
    """Sort records newest first by ISO timestamp, falling back to run id."""
    records.sort(
        key=lambda r: str(r.get("timestamp") or r.get("run_id") or ""),
        reverse=True,
    )


def candidate_runs_dirs(workspace: Path, runs_dir: Path | None = None) -> list[Path]:
    """Return existing run directories to search, primary first.

    The resolved `runs_dir` wins, then the legacy `<workspace>/.factory/runs/`
    directory, then the main repository's legacy directory when `workspace` is a
    linked worktree. Duplicate paths are collapsed so a run is never listed twice.
    """
    ws = workspace.resolve()
    primary = (runs_dir or resolve_runs_dir(ws)).resolve()
    candidates = [primary, (ws / ".factory" / "runs").resolve()]
    main_root = resolve_main_repo_root(ws).resolve()
    if main_root != ws:
        candidates.append((main_root / ".factory" / "runs").resolve())

    seen: set[Path] = set()
    existing: list[Path] = []
    for candidate in candidates:
        if candidate in seen or not candidate.is_dir():
            continue
        seen.add(candidate)
        existing.append(candidate)
    return existing


def list_run_history(
    workspace: Path, *, runs_dir: Path | None = None
) -> list[dict[str, Any]]:
    """Return run metadata records from resolved and legacy run directories.

    Only directories containing a `run.json` are considered; the `latest` symlink
    and `dry-run` staging directory are skipped. Records are sorted by their ISO
    `timestamp` (falling back to `run_id`) in descending order. When the same
    `run_id` exists in both the resolved and legacy directories, the resolved
    entry wins.
    """
    records: list[dict[str, Any]] = []
    seen_run_ids: set[str] = set()

    for candidate_dir in candidate_runs_dirs(workspace, runs_dir):
        for run_json in sorted(candidate_dir.glob("*/run.json")):
            run_dir = run_json.parent
            if run_dir.name in _SKIP_DIRS:
                continue
            try:
                data = json.loads(run_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            run_id = str(data.get("run_id") or run_dir.name)
            if run_id in seen_run_ids:
                continue
            seen_run_ids.add(run_id)
            records.append(data)

    _sort_records(records)
    return records


def list_fleet_run_history(config: FactoryConfig) -> list[dict[str, Any]]:
    """Return merged run metadata records across every fleet checkout, newest first.

    Each record is attributed to its fleet map key when it does not already carry a
    `repo_slug`. Repositories with an invalid slug, missing checkout, absent run
    directories, or unreadable `run.json` files are skipped rather than aborting
    the aggregation.
    """
    if config.fleet is None:
        return []

    records: list[dict[str, Any]] = []
    for repo_slug, repo_value in config.fleet.repositories.items():
        try:
            checkout = resolve_fleet_repo_path(
                repo_slug,
                repository_map_value=repo_value,
            )
        except WorktreeError:
            continue
        for record in list_run_history(
            checkout, runs_dir=config.resolve_runs_dir(checkout)
        ):
            if not record.get("repo_slug"):
                record["repo_slug"] = repo_slug
            records.append(record)

    _sort_records(records)
    return records


def _positive_selector_int(value: object, *, name: str) -> int:
    """Return a positive int selector, rejecting bools, non-ints, and < 1."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _stage_filter_allows(record: dict[str, Any], stage: str | None) -> bool:
    """Return True when a record passes the stage filter and retro exclusion."""
    record_stage = record.get("stage")
    if stage is not None and record_stage != stage:
        return False
    return not (stage != "retro" and record_stage == "retro")


def select_retro_runs(
    records: Sequence[dict[str, Any]],
    *,
    targets: Sequence[str] = (),
    last: int | None = None,
    issue: int | None = None,
    branch: str | None = None,
    stage: str | None = None,
    default_limit: int = DEFAULT_RETRO_LIMIT,
) -> list[dict[str, Any]]:
    """Select runs for a retrospective from newest-first run metadata records.

    Args:
        records: Run records ordered newest first (as returned by
            `list_run_history()`).
        targets: Explicit ``"latest"`` token or run ID/prefix tokens. Mutually
            exclusive with the filter flags.
        last: Optional maximum number of newest matching runs.
        issue: Optional issue number filter.
        branch: Optional branch-name filter.
        stage: Optional stage filter. Retro records are excluded unless
            ``stage == "retro"``.
        default_limit: Cap applied only to the default window and ``--last``
            mode.

    Returns:
        Selected run records in deterministic order.

    Raises:
        ValueError: If selectors conflict, values are invalid, or a target
            cannot be resolved unambiguously.
    """
    target_list = list(targets)
    if target_list and any(value is not None for value in (last, issue, branch, stage)):
        raise ValueError(
            "positional targets cannot be combined with --last, --issue, "
            "--branch, or --stage"
        )
    if last is not None:
        last = _positive_selector_int(last, name="last")
    if issue is not None:
        issue = _positive_selector_int(issue, name="issue")
    if not isinstance(default_limit, bool) and isinstance(default_limit, int):
        default_cap = _positive_selector_int(default_limit, name="default_limit")
    else:
        raise ValueError("default_limit must be a positive integer")

    if target_list:
        selected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_token in target_list:
            if not isinstance(raw_token, str) or not raw_token.strip():
                raise ValueError("Run ID or prefix target must not be empty")
            selector = raw_token.strip()
            if selector == "latest":
                match = next(
                    (record for record in records if record.get("stage") != "retro"),
                    None,
                )
                if match is None:
                    if len(target_list) == 1:
                        return []
                    raise ValueError(
                        "Run ID or prefix not found: 'latest' (no non-retro runs)"
                    )
            else:
                exact = next(
                    (
                        record
                        for record in records
                        if str(record.get("run_id") or "") == selector
                    ),
                    None,
                )
                if exact is not None:
                    match = exact
                else:
                    prefix_matches = [
                        record
                        for record in records
                        if str(record.get("run_id") or "").startswith(selector)
                    ]
                    if not prefix_matches:
                        raise ValueError(f"Run ID or prefix not found: {selector}")
                    if len(prefix_matches) > 1:
                        listed = ", ".join(
                            str(record.get("run_id") or "")
                            for record in prefix_matches[:5]
                        )
                        raise ValueError(
                            f"Ambiguous run ID prefix '{selector}': matches {listed}"
                        )
                    match = prefix_matches[0]
            key = str(match.get("run_id") or "") or str(id(match))
            if key not in seen:
                seen.add(key)
                selected.append(match)
        return selected

    default_window = last is None and issue is None and branch is None
    if default_window:
        pool = list(records)
        for index, record in enumerate(pool):
            if record.get("stage") == "retro" and record.get("succeeded") is True:
                pool = pool[:index]
                break
        matching = [record for record in pool if _stage_filter_allows(record, stage)]
        return matching[:default_cap]

    matching = [record for record in records if _stage_filter_allows(record, stage)]
    if issue is not None:
        matching = [
            record
            for record in matching
            if type(record.get("issue_number")) is int
            and record["issue_number"] == issue
        ]
    if branch is not None:
        matching = [record for record in matching if record.get("branch") == branch]
    if last is not None:
        matching = matching[:last]
    return matching


@dataclass(frozen=True, slots=True)
class StageLifecycleStats:
    """Aggregated run statistics for one stage of an issue's lifecycle."""

    stage: str
    runs: int
    attempts: int
    duration_seconds: float
    turns: int
    tokens: int
    cost_usd: float
    telemetry_available: bool
    used_skills: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class IssueLifecycleSummary:
    """Cumulative lifecycle statistics for a single issue."""

    issue_number: int
    source: Literal["history", "meta"]
    stages: tuple[StageLifecycleStats, ...]
    total_runs: int
    total_attempts: int
    total_duration_seconds: float
    total_turns: int
    total_tokens: int
    total_cost_usd: float
    telemetry_available: bool
    used_skills: tuple[str, ...] = ()


def _non_negative_int(value: object) -> int:
    """Return a non-negative int, or 0 for bools, non-ints, and negative values."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _non_negative_float(value: object) -> float:
    """Return a finite non-negative float, or 0.0 for bad or negative values."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0:
        return 0.0
    return parsed


def _skill_names(value: object) -> tuple[str, ...]:
    """Return sorted non-empty string skills from a list/tuple, ignoring anything else."""
    if not isinstance(value, list | tuple):
        return ()
    return tuple(sorted({item for item in value if isinstance(item, str) and item}))


def _record_matches_issue(
    record: dict[str, Any], issue_number: int, repo_slug: str | None
) -> bool:
    """Return whether a run record belongs to the target issue and repository."""
    if type(record.get("issue_number")) is not int:
        return False
    if record["issue_number"] != issue_number:
        return False
    record_slug = record.get("repo_slug")
    if (
        isinstance(repo_slug, str)
        and repo_slug
        and isinstance(record_slug, str)
        and record_slug
    ):
        return repo_slug.casefold() == record_slug.casefold()
    return True


def summarize_issue_lifecycle(
    records: Sequence[dict[str, Any]],
    *,
    issue_number: int,
    repo_slug: str | None = None,
    factory_block: str = "",
) -> IssueLifecycleSummary | None:
    """Aggregate local run history for an issue, falling back to factory meta totals.

    Records are expected newest-first, as returned by `list_run_history`, so stages
    are grouped in chronological first-execution order. Malformed metric fields are
    coerced to zero rather than raising. When no local records match, the cumulative
    counters in `factory_block` are used; `None` is returned when those are absent
    or all zero.
    """
    matching = [
        record
        for record in records
        if isinstance(record, dict)
        and _record_matches_issue(record, issue_number, repo_slug)
    ]

    if not matching:
        usage = budget_usage_from_meta(factory_block)
        if usage.tokens <= 0 and usage.cost_usd <= 0.0 and usage.turns <= 0:
            return None
        return IssueLifecycleSummary(
            issue_number=issue_number,
            source="meta",
            stages=(),
            total_runs=0,
            total_attempts=0,
            total_duration_seconds=0.0,
            total_turns=usage.turns,
            total_tokens=usage.tokens,
            total_cost_usd=usage.cost_usd,
            telemetry_available=bool(usage.tokens > 0 or usage.cost_usd > 0),
        )

    accumulators: dict[str, dict[str, Any]] = {}
    for record in reversed(matching):
        usage = record.get("usage")
        usage_dict = usage if isinstance(usage, dict) else {}
        stage = str(record.get("stage") or "unknown")
        state = accumulators.setdefault(
            stage,
            {
                "runs": 0,
                "attempts": 0,
                "duration_seconds": 0.0,
                "turns": 0,
                "tokens": 0,
                "cost_usd": 0.0,
                "telemetry_available": False,
                "skills": set(),
            },
        )
        state["runs"] += 1
        state["attempts"] += _non_negative_int(record.get("attempts_used"))
        state["duration_seconds"] += _non_negative_float(record.get("duration_seconds"))
        turns = _non_negative_int(usage_dict.get("total_turns"))
        tokens = _non_negative_int(usage_dict.get("total_tokens"))
        cost = _non_negative_float(usage_dict.get("total_cost_usd"))
        state["turns"] += turns
        state["tokens"] += tokens
        state["cost_usd"] += cost
        if usage_dict.get("telemetry_available") is True or tokens > 0 or cost > 0.0:
            state["telemetry_available"] = True
        state["skills"].update(_skill_names(record.get("used_skills")))

    stages = tuple(
        StageLifecycleStats(
            stage=stage,
            runs=state["runs"],
            attempts=state["attempts"],
            duration_seconds=state["duration_seconds"],
            turns=state["turns"],
            tokens=state["tokens"],
            cost_usd=state["cost_usd"],
            telemetry_available=state["telemetry_available"],
            used_skills=tuple(sorted(state["skills"])),
        )
        for stage, state in accumulators.items()
    )
    all_skills = tuple(
        sorted({skill for stage in stages for skill in stage.used_skills})
    )
    return IssueLifecycleSummary(
        issue_number=issue_number,
        source="history",
        stages=stages,
        total_runs=sum(stage.runs for stage in stages),
        total_attempts=sum(stage.attempts for stage in stages),
        total_duration_seconds=sum(stage.duration_seconds for stage in stages),
        total_turns=sum(stage.turns for stage in stages),
        total_tokens=sum(stage.tokens for stage in stages),
        total_cost_usd=sum(stage.cost_usd for stage in stages),
        telemetry_available=any(stage.telemetry_available for stage in stages),
        used_skills=all_skills,
    )

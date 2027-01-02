"""Persist and re-read the artifacts a factory stage run leaves behind."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..acp.events import UsageTotals
from ..config import CheckConfig, FactoryConfig
from ..verdict import _clean_markdown_stage_body, _find_terminal_status_or_verdict
from .checks import CheckResult
from .redact import redact_json_value, redact_secrets

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RunMetadata:
    """Identity, git/issue context, and optional flow metadata for a persisted run."""

    flow: str | None = None
    issue_number: int | None = None
    issue_title: str | None = None
    repo_slug: str | None = None
    branch: str | None = None
    base_ref: str | None = None
    session_id: str | None = None
    session_title: str | None = None
    head_sha: str | None = None
    discovered_skills: tuple[str, ...] = ()
    used_skills: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PrimeArtifacts:
    """Artifacts produced by the read-only prime session of a branched run."""

    session_id: str | None = None
    session_title: str | None = None
    agent: str | None = None
    succeeded: bool = False
    attempts_used: int = 0
    failure_reason: str | None = None
    failure_kind: str | None = None
    turn_transcripts: list[str] = field(default_factory=list)
    turn_summaries: list[dict[str, Any]] = field(default_factory=list)
    turn_condensed: list[dict[str, Any]] = field(default_factory=list)
    usage: UsageTotals = field(default_factory=UsageTotals)
    discovered_skills: list[str] = field(default_factory=list)
    used_skills: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class BranchRunOutcome:
    """Result, artifacts, and fork lineage of one configured stage branch."""

    name: str
    agent: str
    succeeded: bool
    attempts_used: int
    title: str | None = None
    last_response_text: str = ""
    session_id: str | None = None
    parent_session_id: str | None = None
    forked: bool = False
    failure_reason: str | None = None
    failure_kind: str | None = None
    turn_transcripts: list[str] = field(default_factory=list)
    turn_summaries: list[dict[str, Any]] = field(default_factory=list)
    turn_condensed: list[dict[str, Any]] = field(default_factory=list)
    check_history: list[list[CheckResult]] = field(default_factory=list)
    usage: UsageTotals = field(default_factory=UsageTotals)
    discovered_skills: list[str] = field(default_factory=list)
    used_skills: list[str] = field(default_factory=list)


def _iter_leaf_strings(value: object) -> list[str]:
    """Return every string leaf nested under ``value`` without scanning keys."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [leaf for child in value.values() for leaf in _iter_leaf_strings(child)]
    if isinstance(value, (list, tuple)):
        return [leaf for child in value for leaf in _iter_leaf_strings(child)]
    return []


def _skill_file_pattern(skill_file: str, *, allow_dot_slash: bool) -> re.Pattern[str]:
    """Compile a path-boundary pattern for a concrete ``SKILL.md`` path."""
    escaped = re.escape(skill_file)
    leading = r"(?:^|(?<=[\s'\"=:(\[]))"
    if allow_dot_slash:
        leading = r"(?:^|(?<=[\s'\"=:(\[])|(?<=\./))"
    trailing = r"(?=$|[\s'\",);\]#:])"
    return re.compile(f"{leading}{escaped}{trailing}")


def detect_used_skills(
    skill_paths: Sequence[Path],
    turn_summaries: Sequence[dict[str, Any]],
    *,
    workspace: Path,
) -> list[str]:
    """Return sorted, deduplicated names of offered skills whose ``SKILL.md`` was referenced.

    Only tool-call titles and ``raw_input`` values are inspected, and only the
    concrete ``SKILL.md`` file path matches (not sibling ``templates/``,
    ``scripts/``, or bare skill directory paths). Outputs
    (``content``/``raw_output``) are excluded because merely listing or searching
    a skill's files must not count as using it.
    """
    ws = workspace.resolve()
    candidates: list[str] = []
    for summary in turn_summaries:
        if not isinstance(summary, dict):
            continue
        tool_calls = summary.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            continue
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            title = tool_call.get("title")
            if isinstance(title, str):
                candidates.append(title)
            candidates.extend(_iter_leaf_strings(tool_call.get("raw_input")))
    normalized = [candidate.replace("\\", "/") for candidate in candidates]

    matched: set[str] = set()
    for skill_path in skill_paths:
        name = skill_path.parent.name
        if not name or name in matched:
            continue
        resolved_skill = skill_path.resolve()
        patterns = [
            _skill_file_pattern(resolved_skill.as_posix(), allow_dot_slash=False)
        ]
        try:
            relative = resolved_skill.relative_to(ws).as_posix()
        except ValueError:
            relative = None
        if relative:
            patterns.append(_skill_file_pattern(relative, allow_dot_slash=True))
        if any(
            pattern.search(candidate)
            for pattern in patterns
            for candidate in normalized
        ):
            matched.add(name)
    return sorted(matched)


def _slugify(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-") or "check"


def _branch_slug(name: str, used_slugs: set[str]) -> str:
    """Return a unique, path-safe directory slug for a branch name."""
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-") or "branch"
    slug = base
    suffix = 2
    while slug in used_slugs:
        slug = f"{base}-{suffix}"
        suffix += 1
    used_slugs.add(slug)
    return slug


def _usage_dict(usage: UsageTotals) -> dict[str, Any]:
    """Return the JSON shape shared by top-level, prime, and branch usage."""
    return {
        "total_tokens": usage.tokens,
        "total_cost_usd": round(usage.cost_usd, 6),
        "total_turns": usage.turns,
        "telemetry_available": bool(usage.tokens > 0 or usage.cost_usd > 0),
    }


def _add_usage(left: UsageTotals, right: UsageTotals) -> UsageTotals:
    """Return the sum of two usage totals without mutating either input."""
    return UsageTotals(
        tokens=left.tokens + right.tokens,
        cost_usd=left.cost_usd + right.cost_usd,
        turns=left.turns + right.turns,
    )


def sum_check_usage(checks: Sequence[CheckResult]) -> UsageTotals:
    """Sum non-null per-check usage into a fresh ``UsageTotals``."""
    total = UsageTotals()
    for check in checks:
        if check.usage is not None:
            total = _add_usage(total, check.usage)
    return total


def _has_prompt_check_transcript(check: CheckResult) -> bool:
    """Return True when a prompt check carries any persistable session transcript."""
    return check.check_type == "prompt" and any(
        value is not None
        for value in (
            check.transcript_markdown,
            check.turn_summary,
            check.turn_condensed,
        )
    )


def _configured_prompt_check_skills(
    config: FactoryConfig, *, branched: bool
) -> list[str]:
    """Return skills configured on prompt checks in active flat or branch checks."""
    prompt_checks: list[CheckConfig] = []
    if branched:
        for branch in config.branches:
            for item in branch.checks:
                if isinstance(item, CheckConfig):
                    prompt_checks.append(item)
                else:
                    named = config.named_checks.get(item)
                    if named is not None:
                        prompt_checks.append(named)
    else:
        prompt_checks.extend(config.checks)
    return [skill for check in prompt_checks if check.prompt for skill in check.skills]


def _write_session_attempts(
    session_dir: Path,
    *,
    turn_transcripts: list[str],
    turn_summaries: list[dict[str, Any]],
    turn_condensed: list[dict[str, Any]],
    check_history: list[list[CheckResult]] | None = None,
) -> None:
    """Write one session's per-attempt transcripts and check logs under ``session_dir``."""
    max_turns = max(len(turn_transcripts), len(turn_summaries), len(turn_condensed))
    for idx in range(1, max_turns + 1):
        attempt_dir = session_dir / f"attempt-{idx}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        if idx - 1 < len(turn_transcripts):
            (attempt_dir / "transcript.md").write_text(
                redact_secrets(turn_transcripts[idx - 1]), encoding="utf-8"
            )
        if turn_summaries and idx - 1 < len(turn_summaries):
            (attempt_dir / "transcript.json").write_text(
                json.dumps(redact_json_value(turn_summaries[idx - 1]), indent=2),
                encoding="utf-8",
            )
        if turn_condensed and idx - 1 < len(turn_condensed):
            (attempt_dir / "transcript.summary.json").write_text(
                json.dumps(redact_json_value(turn_condensed[idx - 1]), indent=2),
                encoding="utf-8",
            )

    for idx, attempt_checks in enumerate(check_history or [], start=1):
        attempt_dir = session_dir / f"attempt-{idx}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        for chk_idx, chk_res in enumerate(attempt_checks, start=1):
            slug = _slugify(chk_res.name)
            log_file = attempt_dir / f"check-{chk_idx}-{slug}.log"
            log_file.write_text(redact_secrets(chk_res.raw_output), encoding="utf-8")
            if not _has_prompt_check_transcript(chk_res):
                continue
            check_dir = attempt_dir / f"check-{chk_idx}-{slug}"
            check_dir.mkdir(parents=True, exist_ok=True)
            if chk_res.transcript_markdown is not None:
                (check_dir / "transcript.md").write_text(
                    redact_secrets(chk_res.transcript_markdown), encoding="utf-8"
                )
            if chk_res.turn_summary is not None:
                (check_dir / "transcript.json").write_text(
                    json.dumps(redact_json_value(chk_res.turn_summary), indent=2),
                    encoding="utf-8",
                )
            if chk_res.turn_condensed is not None:
                (check_dir / "transcript.summary.json").write_text(
                    json.dumps(redact_json_value(chk_res.turn_condensed), indent=2),
                    encoding="utf-8",
                )


def _build_review_report(response_text: str) -> str:
    """Return a standalone review report that retains the terminal verdict/status token."""
    cleaned = _clean_markdown_stage_body(response_text) or response_text.strip()
    terminal_match, _ = _find_terminal_status_or_verdict(response_text)
    if terminal_match is not None:
        terminal_line = response_text[
            terminal_match.start() : terminal_match.end()
        ].strip()
        if terminal_line and terminal_line not in cleaned:
            cleaned = f"{cleaned}\n\n{terminal_line}".strip()
    return cleaned


_IMPLEMENTATION_SUMMARY_RE = re.compile(
    r"(?m)^#{1,4}\s+(?:Implementation|Refactor)\s+Summary\b"
)


def _extract_implementation_notes(response_text: str) -> str | None:
    """Return the standalone `### Implementation Summary` section, or None if absent."""
    match = _IMPLEMENTATION_SUMMARY_RE.search(response_text)
    if match is None:
        return None

    notes = response_text[match.start() :]
    terminal_match, _ = _find_terminal_status_or_verdict(notes)
    if terminal_match is not None:
        notes = notes[: terminal_match.start()]

    notes = notes.strip()
    return notes or None


def _update_latest_run_symlink(runs_dir: Path, run_id: str) -> None:
    """Point `runs_dir/latest` at the newest run directory."""
    latest_run = runs_dir / "latest"

    try:
        if latest_run.is_symlink() or latest_run.exists():
            latest_run.unlink()
        latest_run.symlink_to(run_id, target_is_directory=True)
    except OSError as exc:
        logger.debug("Could not update latest run symlink: %s", exc)


def _artifact_pointer_filenames(
    kind: str,
    *,
    issue_number: int | None,
    branch: str | None,
) -> list[str]:
    """Return the scoped `latest-*` pointer names for an issue and/or branch.

    Issue builds also update their branch pointer so a later standalone review of
    the same branch sees the notes, while disjoint branches stay isolated.
    """
    filenames: list[str] = []
    if issue_number is not None:
        filenames.append(f"latest-{kind}-issue-{issue_number}.md")
    if branch and branch.strip():
        filenames.append(f"latest-{kind}-branch-{_slugify(branch)}.md")
    if not filenames:
        filenames.append(f"latest-{kind}.md")
    return filenames


def _update_latest_artifact_pointer(
    runs_dir: Path,
    run_id: str,
    *,
    filename: str,
    relative_target: Path,
    text: str,
) -> None:
    """Point a stage-specific `latest-*` artifact at the newest run.

    Symlinks are preferred; when the platform forbids them, the text is copied to
    the artifact so callers always have a discoverable file.
    """
    latest_artifact = runs_dir / filename

    try:
        if latest_artifact.is_symlink() or latest_artifact.exists():
            latest_artifact.unlink()
        latest_artifact.symlink_to(Path(run_id) / relative_target)
    except OSError as exc:
        logger.debug("Could not symlink %s, writing a copy instead: %s", filename, exc)
        try:
            latest_artifact.write_text(text, encoding="utf-8")
        except OSError as write_exc:
            logger.warning("Could not write %s pointer: %s", filename, write_exc)


def _read_run_metadata(run_dir: Path) -> dict[str, Any] | None:
    """Return the parsed `run.json` metadata for `run_dir`, if any."""
    run_json = run_dir / "run.json"
    try:
        data = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _build_notes_metadata_matches(
    data: dict[str, Any],
    *,
    branch: str | None,
    head_sha: str | None,
    expected_stage: str = "build",
) -> bool:
    """Return True when run metadata belongs to the reviewed build/apply branch and HEAD."""
    if data.get("stage") != expected_stage:
        return False
    recorded_branch = data.get("branch")
    if not recorded_branch or recorded_branch != branch:
        return False
    recorded_sha = data.get("head_sha")
    # A missing SHA on either side means the build predates SHA recording; the
    # branch match is the strongest evidence available in that case.
    return not (head_sha and recorded_sha and recorded_sha != head_sha)


def _scan_matching_build_notes(
    runs_dir: Path,
    *,
    branch: str | None,
    head_sha: str | None,
    expected_stage: str = "build",
) -> str | None:
    """Return notes from the newest matching stage run for `branch` and `head_sha`."""
    if not branch:
        return None

    matches: list[tuple[str, Path]] = []
    for run_json in runs_dir.glob("*/run.json"):
        run_dir = run_json.parent
        if run_dir.name in {"latest", "dry-run"}:
            continue
        meta = _read_run_metadata(run_dir)
        if meta is None or not _build_notes_metadata_matches(
            meta, branch=branch, head_sha=head_sha, expected_stage=expected_stage
        ):
            continue
        matches.append((str(meta.get("timestamp") or run_dir.name), run_dir))

    for _timestamp, run_dir in sorted(matches, reverse=True):
        candidate = run_dir / "implementation-notes.md"
        try:
            notes = candidate.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.debug("Could not read prior build notes at %s: %s", candidate, exc)
            continue
        if notes:
            return notes
    return None


class RunArtifactStore:
    """Persist and re-read the artifacts of factory stage runs.

    The store binds one workspace and its resolved runs directory so every
    artifact written and read for a run stays in the same bucket.
    """

    def __init__(self, workspace: Path, config: FactoryConfig) -> None:
        self._config = config
        self._runs_dir = config.resolve_runs_dir(workspace)

    def persist(
        self,
        run_id: str,
        *,
        succeeded: bool,
        attempts_used: int,
        total_duration: float,
        setup_logs: list[str],
        turn_transcripts: list[str],
        check_history: list[list[CheckResult]],
        failure_reason: str | None,
        failure_kind: str | None = None,
        usage: UsageTotals | None = None,
        turn_summaries: list[dict[str, Any]] | None = None,
        turn_condensed: list[dict[str, Any]] | None = None,
        last_response_text: str = "",
        metadata: RunMetadata | None = None,
        prime: PrimeArtifacts | None = None,
        branches: Sequence[BranchRunOutcome] | None = None,
    ) -> Path:
        """Write structured run logs into `<runs_dir>/<run-id>/` and return that dir."""
        runs_dir = self._runs_dir
        config = self._config
        meta = metadata or RunMetadata()
        run_dir = runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        if setup_logs:
            (run_dir / "setup.log").write_text(
                redact_secrets("\n\n".join(setup_logs)), encoding="utf-8"
            )

        branch_list = list(branches or [])
        branched = prime is not None or bool(branch_list)
        branch_dirs: list[tuple[BranchRunOutcome, str]] = []
        if branched:
            used_slugs: set[str] = {"prime"}
            branch_dirs = [
                (branch, _branch_slug(branch.name, used_slugs))
                for branch in branch_list
            ]
            if prime is not None:
                _write_session_attempts(
                    run_dir / "prime",
                    turn_transcripts=prime.turn_transcripts,
                    turn_summaries=prime.turn_summaries,
                    turn_condensed=prime.turn_condensed,
                )
            for branch, slug in branch_dirs:
                _write_session_attempts(
                    run_dir / slug,
                    turn_transcripts=branch.turn_transcripts,
                    turn_summaries=branch.turn_summaries,
                    turn_condensed=branch.turn_condensed,
                    check_history=branch.check_history,
                )
        else:
            _write_session_attempts(
                run_dir,
                turn_transcripts=turn_transcripts,
                turn_summaries=turn_summaries or [],
                turn_condensed=turn_condensed or [],
                check_history=check_history,
            )

        if usage is None and branched:
            sessions: list[PrimeArtifacts | BranchRunOutcome] = [
                *([prime] if prime is not None else []),
                *branch_list,
            ]
            aggregated = UsageTotals()
            for session in sessions:
                aggregated.tokens += session.usage.tokens
                aggregated.cost_usd += session.usage.cost_usd
                aggregated.turns += session.usage.turns
            usage = aggregated
        if branched:
            authoritative_checks = [
                check
                for branch in branch_list
                for attempt_checks in branch.check_history
                for check in attempt_checks
            ]
        else:
            authoritative_checks = [
                check for attempt_checks in check_history for check in attempt_checks
            ]
        check_usage = sum_check_usage(authoritative_checks)
        effective_usage = _add_usage(usage or UsageTotals(), check_usage)

        discovered_skills = set(meta.discovered_skills)
        used_skills = set(meta.used_skills)
        if prime is not None:
            discovered_skills.update(prime.discovered_skills)
            used_skills.update(prime.used_skills)
        for branch in branch_list:
            discovered_skills.update(branch.discovered_skills)
            used_skills.update(branch.used_skills)
        for check in authoritative_checks:
            discovered_skills.update(check.discovered_skills)
            used_skills.update(check.used_skills)

        configured_skills = list(
            dict.fromkeys(
                [
                    *config.agent.skills,
                    *_configured_prompt_check_skills(config, branched=branched),
                ]
            )
        )
        run_meta: dict[str, Any] = {
            "run_id": run_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "stage": config.active_stage,
            "agent": config.agent.name,
            "model": config.agent.model,
            "mode": config.agent.mode,
            "thought_level": config.agent.thought_level,
            "read_only": config.agent.read_only,
            "persona": config.agent.persona,
            "skills": configured_skills,
            "discovered_skills": sorted(discovered_skills),
            "used_skills": sorted(used_skills),
            "issue_number": meta.issue_number,
            "issue_title": meta.issue_title,
            "repo_slug": meta.repo_slug,
            "branch": meta.branch,
            "base_ref": meta.base_ref,
            "session_id": meta.session_id
            or (prime.session_id if prime is not None else None),
            "session_title": meta.session_title,
            "head_sha": meta.head_sha,
            "succeeded": succeeded,
            "attempts_used": attempts_used,
            "max_attempts": config.retry.max_attempts,
            "duration_seconds": round(total_duration, 3),
            "failure_reason": failure_reason,
            "failure_kind": (str(failure_kind) if failure_kind is not None else None),
            "budget": {
                "max_tokens_per_run": config.budget.max_tokens_per_run,
                "max_cost_usd": config.budget.max_cost_usd,
                "max_turns": config.budget.max_turns,
            },
            "usage": _usage_dict(effective_usage),
        }
        if prime is not None:
            run_meta["prime"] = {
                "dir": "prime",
                "session_id": prime.session_id,
                "session_title": prime.session_title,
                "agent": prime.agent,
                "succeeded": prime.succeeded,
                "attempts_used": prime.attempts_used,
                "failure_reason": prime.failure_reason,
                "usage": _usage_dict(prime.usage),
            }
        if branched:
            run_meta["branches"] = [
                {
                    "name": branch.name,
                    "dir": slug,
                    "agent": branch.agent,
                    "session_id": branch.session_id,
                    "parent_session_id": (
                        branch.parent_session_id if branch.forked else None
                    ),
                    "forked": branch.forked,
                    "succeeded": branch.succeeded,
                    "attempts_used": branch.attempts_used,
                    "failure_reason": branch.failure_reason,
                    "usage": _usage_dict(
                        _add_usage(
                            branch.usage,
                            sum_check_usage(
                                [
                                    check
                                    for attempt_checks in branch.check_history
                                    for check in attempt_checks
                                ]
                            ),
                        )
                    ),
                }
                for branch, slug in branch_dirs
            ]
        if check_usage.tokens > 0 or check_usage.cost_usd > 0 or check_usage.turns > 0:
            run_meta["check_usage"] = _usage_dict(check_usage)
        if meta.flow is not None:
            run_meta["flow"] = meta.flow
        (run_dir / "run.json").write_text(
            json.dumps(run_meta, indent=2), encoding="utf-8"
        )

        has_transcripts = bool(turn_transcripts or turn_summaries or turn_condensed)
        if prime is not None:
            has_transcripts = has_transcripts or bool(
                prime.turn_transcripts or prime.turn_summaries or prime.turn_condensed
            )
        for branch in branch_list:
            has_transcripts = has_transcripts or bool(
                branch.turn_transcripts
                or branch.turn_summaries
                or branch.turn_condensed
            )
        has_transcripts = has_transcripts or any(
            _has_prompt_check_transcript(check) for check in authoritative_checks
        )
        if not config.dry_run and has_transcripts:
            _update_latest_run_symlink(runs_dir, run_id)

        stage_caps = config.stage_capabilities(config.active_stage)
        if stage_caps.delta_review and last_response_text.strip():
            report_text = redact_secrets(_build_review_report(last_response_text))
            if report_text:
                (run_dir / "report.md").write_text(report_text, encoding="utf-8")
                for filename in _artifact_pointer_filenames(
                    "report", issue_number=meta.issue_number, branch=meta.branch
                ):
                    _update_latest_artifact_pointer(
                        runs_dir,
                        run_id,
                        filename=filename,
                        relative_target=Path("report.md"),
                        text=report_text,
                    )

        if stage_caps.worktree and not stage_caps.delta_review:
            notes_text = _extract_implementation_notes(last_response_text)
            if notes_text:
                notes_text = redact_secrets(notes_text)
                (run_dir / "implementation-notes.md").write_text(
                    notes_text, encoding="utf-8"
                )
                for filename in _artifact_pointer_filenames(
                    "build-notes", issue_number=meta.issue_number, branch=meta.branch
                ):
                    _update_latest_artifact_pointer(
                        runs_dir,
                        run_id,
                        filename=filename,
                        relative_target=Path("implementation-notes.md"),
                        text=notes_text,
                    )

        if config.active_stage == "retro" and last_response_text.strip():
            cleaned = (
                _clean_markdown_stage_body(last_response_text)
                or last_response_text.strip()
            )
            report_text = redact_secrets(cleaned)
            if report_text:
                (run_dir / "retro-report.md").write_text(report_text, encoding="utf-8")
                _update_latest_artifact_pointer(
                    runs_dir,
                    run_id,
                    filename="latest-retro.md",
                    relative_target=Path("retro-report.md"),
                    text=report_text,
                )

        return run_dir

    def prior_build_notes(
        self,
        *,
        issue_number: int | None = None,
        branch: str | None = None,
        head_sha: str | None = None,
        require_match: bool = False,
        expected_stage: str = "build",
    ) -> str | None:
        """Return scoped build/apply notes from the runs directory, or None when none apply.

        Never falls back to repo-wide `<workspace>/.factory/` pointers: issue and
        branch scope are required so stale notes cannot leak into unrelated reviews.
        With ``require_match`` the backing run must belong to ``branch`` (and share
        ``head_sha`` when both sides record one), otherwise no notes are returned.
        """
        runs_dir = self._runs_dir
        candidates: list[Path] = []
        if issue_number is not None:
            candidates.append(runs_dir / f"latest-build-notes-issue-{issue_number}.md")
        if branch and branch.strip():
            candidates.append(
                runs_dir / f"latest-build-notes-branch-{_slugify(branch)}.md"
            )
        if not candidates:
            candidates.append(runs_dir / "latest-build-notes.md")

        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
                notes = candidate.read_text(encoding="utf-8").strip()
            except OSError as exc:
                logger.debug(
                    "Could not read prior build notes at %s: %s", candidate, exc
                )
                continue
            if not notes:
                continue

            target = candidate.resolve() if candidate.is_symlink() else candidate
            meta = _read_run_metadata(target.parent)
            if meta is None:
                # A plain-copy pointer has no sibling run.json; only a copy is safe
                # to trust when no branch/HEAD verification was requested.
                if require_match:
                    continue
            else:
                if issue_number is not None and meta.get("issue_number") not in (
                    None,
                    issue_number,
                ):
                    continue
                if require_match and not _build_notes_metadata_matches(
                    meta,
                    branch=branch,
                    head_sha=head_sha,
                    expected_stage=expected_stage,
                ):
                    continue
            return notes

        if require_match:
            return _scan_matching_build_notes(
                runs_dir,
                branch=branch,
                head_sha=head_sha,
                expected_stage=expected_stage,
            )
        return None

"""Helpers for resolving and inspecting local acp-factory transcripts."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .acp.events import extract_usage_metrics
from .config import resolve_runs_dir
from .history import candidate_runs_dirs, list_run_history

logger = logging.getLogger(__name__)

_CHECK_DIR_RE = re.compile(r"^check-(\d+)-(.+)$")


@dataclass(frozen=True)
class PromptCheckTranscript:
    """A persisted prompt-check transcript discovered in an attempt directory."""

    index: int
    slug: str
    dir_name: str
    transcript_path: Path


def _pick_transcript_in_attempt(attempt_dir: Path) -> Path | None:
    """Return `transcript.json` if present, else `transcript.summary.json`."""
    for name in ("transcript.json", "transcript.summary.json"):
        candidate = attempt_dir / name
        if candidate.is_file():
            return candidate
    return None


def discover_attempt_checks(attempt_dir: Path) -> list[PromptCheckTranscript]:
    """Return persisted prompt-check transcripts sorted by index then directory."""
    if not attempt_dir.is_dir():
        return []
    entries: list[PromptCheckTranscript] = []
    for child in attempt_dir.iterdir():
        if not child.is_dir():
            continue
        match = _CHECK_DIR_RE.match(child.name)
        if match is None:
            continue
        transcript_path = _pick_transcript_in_attempt(child)
        if transcript_path is None:
            continue
        entries.append(
            PromptCheckTranscript(
                index=int(match.group(1)),
                slug=match.group(2),
                dir_name=child.name,
                transcript_path=transcript_path,
            )
        )
    return sorted(entries, key=lambda entry: (entry.index, entry.dir_name))


def _attempt_sort_key(attempt_dir: Path) -> tuple[int, str]:
    """Sort `attempt-<n>` directories numerically, with non-numeric names last."""
    suffix = attempt_dir.name.removeprefix("attempt-")
    return (int(suffix) if suffix.isdigit() else 10**9, attempt_dir.name)


def _branch_attempt_dirs(branch_dir: Path) -> list[Path]:
    """Return a branch's `attempt-*` directories sorted by attempt number."""
    return sorted(
        (p for p in branch_dir.glob("attempt-*") if p.is_dir()),
        key=_attempt_sort_key,
    )


def discover_run_branches(run_dir: Path) -> list[str]:
    """Return branch slug directories holding at least one attempt transcript.

    Ordering is deterministic: `prime` first, then `run.json` `branches[].dir`
    values in declared order, then any remaining slugs lexicographically.
    """
    if not run_dir.is_dir():
        return []
    discovered: set[str] = set()
    for child in run_dir.iterdir():
        if not child.is_dir() or child.name.startswith("attempt-"):
            continue
        if any(
            _pick_transcript_in_attempt(attempt_dir) is not None
            for attempt_dir in _branch_attempt_dirs(child)
        ):
            discovered.add(child.name)
    if not discovered:
        return []

    declared: list[str] = []
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("branches"), list):
        for entry in data["branches"]:
            if not isinstance(entry, dict):
                continue
            slug = entry.get("dir")
            if isinstance(slug, str) and slug in discovered and slug not in declared:
                declared.append(slug)

    ordered = ["prime"] if "prime" in discovered else []
    ordered.extend(slug for slug in declared if slug not in ordered)
    ordered.extend(slug for slug in sorted(discovered) if slug not in ordered)
    return ordered


def _validate_branch_slug(branch: str) -> None:
    """Reject branch slugs that are empty, whitespace-only, or path-like."""
    if (
        not branch
        or branch != branch.strip()
        or branch in (".", "..")
        or "/" in branch
        or "\\" in branch
    ):
        raise ValueError(
            f"Invalid branch slug {branch!r}; expected a single directory name."
        )


def _validate_check_selector(check: str) -> None:
    """Reject check selectors that are empty, whitespace-padded, or path-like."""
    if (
        not check
        or check != check.strip()
        or check in (".", "..")
        or "/" in check
        or "\\" in check
    ):
        raise ValueError(
            f"Invalid check selector {check!r}; expected a check slug, "
            "1-based index, or directory name."
        )


def _resolve_check_transcript(attempt_dir: Path, check: str) -> Path:
    """Resolve a prompt-check selector within an attempt directory."""
    _validate_check_selector(check)
    checks = discover_attempt_checks(attempt_dir)
    if not checks:
        raise FileNotFoundError(
            "No persisted prompt-check transcripts exist for attempt directory "
            f"{attempt_dir}."
        )

    for entry in checks:
        if entry.dir_name == check:
            return entry.transcript_path

    if check.isdigit():
        index = int(check)
        for entry in checks:
            if entry.index == index:
                return entry.transcript_path

    matches = [entry for entry in checks if entry.slug == check]
    if not matches:
        lowered = check.lower()
        matches = [entry for entry in checks if entry.slug == lowered]
    if len(matches) == 1:
        return matches[0].transcript_path
    if len(matches) > 1:
        names = ", ".join(entry.dir_name for entry in matches)
        raise FileNotFoundError(
            f"Ambiguous prompt check selector {check!r} in {attempt_dir}; "
            f"matching checks: {names}."
        )

    available = ", ".join(entry.dir_name for entry in checks)
    raise FileNotFoundError(
        f"Prompt check {check!r} not found in {attempt_dir}; "
        f"available prompt checks: {available}."
    )


def _find_branch_transcript(branch_dir: Path, attempt: int) -> Path | None:
    """Return a branch attempt transcript, falling back to a direct transcript."""
    nested = _pick_transcript_in_attempt(branch_dir / f"attempt-{attempt}")
    if nested is not None:
        return nested
    return _pick_transcript_in_attempt(branch_dir)


def _resolve_branch_transcript(
    run_dir: Path, branch: str, attempt: int, *, check: str | None = None
) -> Path:
    """Resolve `<run-dir>/<branch>` for `attempt`, listing branches on failure."""
    _validate_branch_slug(branch)
    branch_dir = run_dir / branch
    if check is not None:
        _validate_check_selector(check)
        attempt_dir = branch_dir / f"attempt-{attempt}"
        if attempt_dir.is_dir():
            return _resolve_check_transcript(attempt_dir, check)
    else:
        found = _find_branch_transcript(branch_dir, attempt)
        if found is not None:
            return found
    available = discover_run_branches(run_dir)
    if available:
        raise FileNotFoundError(
            f"Branch {branch!r} has no transcript for attempt-{attempt} in "
            f"{run_dir}; available branches: {', '.join(available)}."
        )
    raise FileNotFoundError(
        f"Branch {branch!r} has no transcript for attempt-{attempt} in "
        f"{run_dir}; the run has no branch subdirectories."
    )


def _resolve_in_run_dir(
    run_dir: Path,
    attempt: int,
    branch: str | None,
    *,
    check: str | None = None,
) -> Path | None:
    """Resolve a transcript inside a run directory, honoring branched layouts."""
    if branch is not None:
        return _resolve_branch_transcript(run_dir, branch, attempt, check=check)
    flat_attempt = run_dir / f"attempt-{attempt}"
    if check is not None:
        if flat_attempt.is_dir() and (
            _pick_transcript_in_attempt(flat_attempt) is not None
            or discover_attempt_checks(flat_attempt)
        ):
            return _resolve_check_transcript(flat_attempt, check)
        available = discover_run_branches(run_dir)
        if not available:
            if flat_attempt.is_dir():
                return _resolve_check_transcript(flat_attempt, check)
            return None
        if "prime" in available:
            prime_attempt = run_dir / "prime" / f"attempt-{attempt}"
            if prime_attempt.is_dir():
                return _resolve_check_transcript(prime_attempt, check)
        raise FileNotFoundError(
            f"Branched run {run_dir} requires --branch <slug> for "
            f"attempt-{attempt}; available branches: {', '.join(available)}."
        )
    flat = _pick_transcript_in_attempt(flat_attempt)
    if flat is not None:
        return flat
    available = discover_run_branches(run_dir)
    if not available:
        return None
    if "prime" in available:
        prime = _find_branch_transcript(run_dir / "prime", attempt)
        if prime is not None:
            return prime
    raise FileNotFoundError(
        f"Branched run {run_dir} requires --branch <slug> for attempt-{attempt}; "
        f"available branches: {', '.join(available)}."
    )


def _iter_run_transcripts(run_dir: Path) -> list[tuple[str | None, str, Path]]:
    """Return `(branch, attempt_label, path)` for flat or branched run attempts."""
    flat_dirs = sorted(
        (p for p in run_dir.glob("attempt-*") if p.is_dir()), key=_attempt_sort_key
    )
    if flat_dirs:
        flat_entries: list[tuple[str | None, str, Path]] = []
        for attempt_dir in flat_dirs:
            path = _pick_transcript_in_attempt(attempt_dir)
            if path is not None:
                flat_entries.append((None, attempt_dir.name, path))
            for check_entry in discover_attempt_checks(attempt_dir):
                flat_entries.append(
                    (
                        None,
                        f"{attempt_dir.name}/{check_entry.dir_name}",
                        check_entry.transcript_path,
                    )
                )
        if flat_entries:
            return flat_entries
    entries: list[tuple[str | None, str, Path]] = []
    for slug in discover_run_branches(run_dir):
        for attempt_dir in _branch_attempt_dirs(run_dir / slug):
            path = _pick_transcript_in_attempt(attempt_dir)
            if path is not None:
                entries.append((slug, f"{slug}/{attempt_dir.name}", path))
            for check_entry in discover_attempt_checks(attempt_dir):
                entries.append(
                    (
                        slug,
                        f"{slug}/{attempt_dir.name}/{check_entry.dir_name}",
                        check_entry.transcript_path,
                    )
                )
    return entries


def resolve_run_dir(
    target: str | None,
    *,
    workspace: Path,
    runs_dir: Path | None = None,
) -> Path | None:
    """Resolve a run ID, prefix, `latest`, or directory to its run directory."""
    ws = workspace.resolve()
    primary_runs_dir = (runs_dir or resolve_runs_dir(ws)).resolve()
    candidates = candidate_runs_dirs(ws, primary_runs_dir)

    if target is None:
        records = list_run_history(ws, runs_dir=primary_runs_dir)
        if records:
            run_id = str(records[0]["run_id"])
            for candidate_dir in candidates:
                if (candidate_dir / run_id).is_dir():
                    return candidate_dir / run_id
        for candidate_dir in candidates:
            latest = candidate_dir / "latest"
            if latest.is_dir():
                return latest
        return None

    explicit = Path(target).expanduser()
    if explicit.is_dir():
        return explicit

    run_dir = next(
        (
            candidate_dir / target
            for candidate_dir in candidates
            if (candidate_dir / target).is_dir()
        ),
        None,
    )
    if run_dir is not None:
        return run_dir

    matches = sorted(
        {
            candidate_dir / p.name
            for candidate_dir in candidates
            for p in candidate_dir.iterdir()
            if p.is_dir()
            and p.name not in ("latest", "dry-run")
            and p.name.startswith(target)
        }
    )
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches[:5])
        raise FileNotFoundError(f"Ambiguous run ID prefix {target!r}; matches: {names}")
    return None


def resolve_transcript_path(
    target: str | None,
    *,
    workspace: Path,
    attempt: int = 1,
    branch: str | None = None,
    check: str | None = None,
    runs_dir: Path | None = None,
) -> Path:
    """Resolve a run ID, prefix, directory, or file path to a transcript JSON file."""
    if branch is not None:
        _validate_branch_slug(branch)
    if check is not None:
        _validate_check_selector(check)
    ws = workspace.resolve()
    primary_runs_dir = (runs_dir or resolve_runs_dir(ws)).resolve()
    candidates = candidate_runs_dirs(ws, primary_runs_dir)

    if target is None:
        run_dir = resolve_run_dir(None, workspace=ws, runs_dir=primary_runs_dir)
        if run_dir is not None:
            found = _resolve_in_run_dir(run_dir, attempt, branch, check=check)
            if found is not None:
                return found
        # Preserve the historical `latest` symlink fallback when no run record
        # could be resolved to a transcript.
        for candidate_dir in candidates:
            latest = candidate_dir / "latest"
            if latest.is_dir():
                found = _resolve_in_run_dir(latest, attempt, branch, check=check)
                if found is not None:
                    return found
        raise FileNotFoundError(
            f"No transcript found for attempt-{attempt} under {primary_runs_dir}."
        )

    explicit = Path(target).expanduser()
    if explicit.is_file():
        if branch is not None:
            raise FileNotFoundError(
                f"Cannot use --branch {branch!r} with transcript file {explicit}."
            )
        if check is not None:
            raise FileNotFoundError(
                f"Cannot use --check {check!r} with transcript file {explicit}."
            )
        return explicit
    if explicit.is_dir():
        if branch is not None:
            return _resolve_branch_transcript(explicit, branch, attempt, check=check)
        if check is not None:
            if (
                explicit.name.startswith("attempt-")
                or _pick_transcript_in_attempt(explicit) is not None
            ):
                return _resolve_check_transcript(explicit, check)
            nested_attempt = explicit / f"attempt-{attempt}"
            if nested_attempt.is_dir():
                return _resolve_check_transcript(nested_attempt, check)
            found = _resolve_in_run_dir(explicit, attempt, None, check=check)
            if found is not None:
                return found
            raise FileNotFoundError(f"No prompt-check transcripts found in {explicit}.")
        direct = _pick_transcript_in_attempt(explicit)
        if direct is not None:
            return direct
        nested = _pick_transcript_in_attempt(explicit / f"attempt-{attempt}")
        if nested is not None:
            return nested
        found = _resolve_in_run_dir(explicit, attempt, branch)
        if found is not None:
            return found
        raise FileNotFoundError(f"No transcript JSON found in {explicit}.")

    run_dir = resolve_run_dir(target, workspace=ws, runs_dir=primary_runs_dir)
    if run_dir is not None:
        found = _resolve_in_run_dir(run_dir, attempt, branch, check=check)
        if found is not None:
            return found

    raise FileNotFoundError(
        f"No transcript found for {target!r} (attempt-{attempt}) under {primary_runs_dir}."
    )


def load_transcript(path: Path) -> dict[str, Any]:
    """Load a `transcript.json` or `transcript.summary.json` file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(data).__name__}.")
    return data


def extract_tool_exit_code(tc: dict[str, Any]) -> int | None:
    """Return the integer exit code from `raw_output.metadata.exit`, if present."""
    raw_output = tc.get("raw_output")
    if isinstance(raw_output, dict):
        meta = raw_output.get("metadata")
        if isinstance(meta, dict):
            exit_val = meta.get("exit")
            if isinstance(exit_val, int) and not isinstance(exit_val, bool):
                return exit_val
    return None


def extract_tool_output(tc: dict[str, Any]) -> str:
    """Return the best available output text for a tool call entry."""
    for key in ("content", "output_preview"):
        val = tc.get(key)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, list) and val:
            return "\n".join(str(item) for item in val)
    raw_output = tc.get("raw_output")
    if isinstance(raw_output, dict):
        output = raw_output.get("output")
        if isinstance(output, str) and output:
            return output
        return json.dumps(raw_output, indent=2)
    if raw_output is not None:
        return str(raw_output)
    return ""


def filter_tool_calls(
    tool_calls: list[dict[str, Any]],
    *,
    kind: str | None = None,
    failed: bool = False,
    grep: str | None = None,
) -> list[tuple[int, dict[str, Any]]]:
    """Filter tool calls by kind, failure/non-zero exit, and optional regex."""
    regex = re.compile(grep, re.IGNORECASE) if grep else None
    results: list[tuple[int, dict[str, Any]]] = []
    for idx, tc in enumerate(tool_calls):
        if kind and str(tc.get("kind", "")).lower() != kind.lower():
            continue
        exit_code = extract_tool_exit_code(tc)
        status = str(tc.get("status", ""))
        if failed and status == "completed" and (exit_code is None or exit_code == 0):
            continue
        if regex is not None:
            haystack = "\n".join(
                [
                    str(tc.get("title", "")),
                    str(tc.get("name") or ""),
                    str(tc.get("kind", "")),
                    json.dumps(tc.get("raw_input")) if tc.get("raw_input") else "",
                    extract_tool_output(tc),
                ]
            )
            if not regex.search(haystack):
                continue
        results.append((idx, tc))
    return results


def extract_tool_duration(tc: dict[str, Any]) -> float | None:
    """Return `duration_seconds` for a tool call if recorded as a finite number."""
    val = tc.get("duration_seconds")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def search_text_lines(text: str, pattern: str) -> list[tuple[int, str]]:
    """Return 1-based `(line_number, line)` pairs matching `pattern` (case-insensitive)."""
    regex = re.compile(pattern, re.IGNORECASE)
    return [
        (lineno, line)
        for lineno, line in enumerate(text.splitlines(), start=1)
        if regex.search(line)
    ]


def _new_kind_bucket(kind: str) -> dict[str, Any]:
    """Return an empty per-kind aggregation bucket."""
    return {
        "kind": kind,
        "count": 0,
        "failed": 0,
        "total_duration_seconds": 0.0,
        "timed_count": 0,
        "max_duration_seconds": None,
        "total_output_chars": 0,
    }


def _is_tool_call_failed(tc: dict[str, Any]) -> bool:
    exit_code = extract_tool_exit_code(tc)
    status = str(tc.get("status", ""))
    return status != "completed" or (exit_code is not None and exit_code != 0)


def compute_transcript_stats(data: dict[str, Any], *, top: int = 10) -> dict[str, Any]:
    """Compute per-kind, slowest, and largest tool-call stats for a single transcript."""
    raw_calls = data.get("tool_calls")
    tool_calls: list[dict[str, Any]] = (
        [tc for tc in raw_calls if isinstance(tc, dict)]
        if isinstance(raw_calls, list)
        else []
    )

    by_kind_map: dict[str, dict[str, Any]] = {}
    call_rows: list[dict[str, Any]] = []
    total_output_chars = 0
    failed_count = 0

    for idx, tc in enumerate(tool_calls):
        kind = str(tc.get("kind") or "other")
        title = str(tc.get("title") or "-")
        dur = extract_tool_duration(tc)
        out_len = len(extract_tool_output(tc))
        failed = _is_tool_call_failed(tc)
        if failed:
            failed_count += 1
        total_output_chars += out_len

        bucket = by_kind_map.setdefault(kind, _new_kind_bucket(kind))
        bucket["count"] += 1
        if failed:
            bucket["failed"] += 1
        bucket["total_output_chars"] += out_len
        if dur is not None:
            bucket["total_duration_seconds"] = round(
                bucket["total_duration_seconds"] + dur, 3
            )
            bucket["timed_count"] += 1
            prev_max = bucket["max_duration_seconds"]
            bucket["max_duration_seconds"] = (
                dur if prev_max is None else max(prev_max, dur)
            )

        call_rows.append(
            {
                "index": idx,
                "kind": kind,
                "name": tc.get("name"),
                "status": str(tc.get("status") or "-"),
                "exit": extract_tool_exit_code(tc),
                "duration_seconds": dur,
                "output_chars": out_len,
                "title": title,
            }
        )

    for bucket in by_kind_map.values():
        bucket["estimated_tokens"] = bucket["total_output_chars"] // 4

    by_kind = sorted(by_kind_map.values(), key=lambda x: x["count"], reverse=True)
    timed = [c for c in call_rows if c["duration_seconds"] is not None]
    slowest_calls = sorted(
        timed, key=lambda c: float(c["duration_seconds"]), reverse=True
    )[:top]
    largest_calls = sorted(
        call_rows, key=lambda c: int(c["output_chars"]), reverse=True
    )[:top]

    summary_block = data.get("summary") or {}
    tokens, cost_usd = extract_usage_metrics(data.get("usage"))
    if tokens == 0 and isinstance(summary_block.get("tokens"), int):
        tokens = summary_block["tokens"]
    if cost_usd == 0.0 and isinstance(summary_block.get("cost_usd"), (int, float)):
        cost_usd = float(summary_block["cost_usd"])

    prompt_chars = len(str(data.get("prompt") or data.get("prompt_preview") or ""))
    thought_chars = len(
        str(data.get("thought_text") or data.get("thought_preview") or "")
    )
    response_chars = len(
        str(data.get("response_text") or data.get("response_preview") or "")
    )
    estimated_tokens_breakdown = {
        "prompt": prompt_chars // 4,
        "thought": thought_chars // 4,
        "response": response_chars // 4,
        "tool_output": total_output_chars // 4,
    }
    estimated_tokens = (
        prompt_chars + thought_chars + response_chars + total_output_chars
    ) // 4

    return {
        "duration_seconds": data.get("duration_seconds")
        or summary_block.get("duration_seconds"),
        "tokens": tokens,
        "cost_usd": round(cost_usd, 6),
        "estimated_tokens": estimated_tokens,
        "estimated_tokens_breakdown": estimated_tokens_breakdown,
        "tool_call_count": len(tool_calls),
        "failed_count": failed_count,
        "total_output_chars": total_output_chars,
        "by_kind": by_kind,
        "slowest_calls": slowest_calls,
        "largest_calls": largest_calls,
    }


def compute_attempt_stats(transcript_path: Path, *, top: int = 10) -> dict[str, Any]:
    """Aggregate an attempt transcript with persisted prompt-check transcripts."""
    data = load_transcript(transcript_path)
    base = compute_transcript_stats(data, top=top)
    attempt_dir = transcript_path.parent
    checks = discover_attempt_checks(attempt_dir)
    if not checks:
        return base

    sources: list[tuple[str | None, dict[str, Any]]] = [(None, base)]
    check_transcripts: list[str] = []
    for check_entry in checks:
        try:
            check_data = load_transcript(check_entry.transcript_path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.debug(
                "Skipping unreadable prompt-check transcript %s: %s",
                check_entry.transcript_path,
                exc,
            )
            continue
        sources.append(
            (check_entry.dir_name, compute_transcript_stats(check_data, top=top))
        )
        check_transcripts.append(
            check_entry.transcript_path.relative_to(attempt_dir).as_posix()
        )

    if len(sources) == 1:
        return {**base, "check_transcripts": []}

    durations: list[float] = []
    total_tokens = 0
    total_cost = 0.0
    total_estimated = 0
    total_tool_calls = 0
    total_failed = 0
    total_output_chars = 0
    breakdown = {"prompt": 0, "thought": 0, "response": 0, "tool_output": 0}
    by_kind_map: dict[str, dict[str, Any]] = {}
    slowest_calls: list[dict[str, Any]] = []
    largest_calls: list[dict[str, Any]] = []

    for check_name, stats in sources:
        dur = stats.get("duration_seconds")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool):
            durations.append(float(dur))
        total_tokens += int(stats["tokens"])
        total_cost += float(stats["cost_usd"])
        total_estimated += int(stats["estimated_tokens"])
        total_tool_calls += int(stats["tool_call_count"])
        total_failed += int(stats["failed_count"])
        total_output_chars += int(stats["total_output_chars"])
        for key, value in stats["estimated_tokens_breakdown"].items():
            breakdown[key] += int(value)
        for row in stats["slowest_calls"]:
            tagged = {**row}
            if check_name is not None:
                tagged["check"] = check_name
            slowest_calls.append(tagged)
        for row in stats["largest_calls"]:
            tagged = {**row}
            if check_name is not None:
                tagged["check"] = check_name
            largest_calls.append(tagged)
        for kind_row in stats["by_kind"]:
            kind = str(kind_row["kind"])
            bucket = by_kind_map.setdefault(kind, _new_kind_bucket(kind))
            bucket["count"] += int(kind_row["count"])
            bucket["failed"] += int(kind_row["failed"])
            bucket["total_duration_seconds"] = round(
                bucket["total_duration_seconds"]
                + float(kind_row["total_duration_seconds"]),
                3,
            )
            bucket["timed_count"] += int(kind_row["timed_count"])
            max_dur = kind_row["max_duration_seconds"]
            if max_dur is not None:
                prev_max = bucket["max_duration_seconds"]
                bucket["max_duration_seconds"] = (
                    float(max_dur)
                    if prev_max is None
                    else max(float(prev_max), float(max_dur))
                )
            bucket["total_output_chars"] += int(kind_row["total_output_chars"])

    for bucket in by_kind_map.values():
        bucket["estimated_tokens"] = bucket["total_output_chars"] // 4

    return {
        "duration_seconds": round(sum(durations), 3) if durations else None,
        "tokens": total_tokens,
        "cost_usd": round(total_cost, 6),
        "estimated_tokens": total_estimated,
        "estimated_tokens_breakdown": breakdown,
        "tool_call_count": total_tool_calls,
        "failed_count": total_failed,
        "total_output_chars": total_output_chars,
        "by_kind": sorted(by_kind_map.values(), key=lambda x: x["count"], reverse=True),
        "slowest_calls": sorted(
            (row for row in slowest_calls if row["duration_seconds"] is not None),
            key=lambda row: float(row["duration_seconds"]),
            reverse=True,
        )[:top],
        "largest_calls": sorted(
            largest_calls, key=lambda row: int(row["output_chars"]), reverse=True
        )[:top],
        "check_transcripts": check_transcripts,
    }


def compute_branched_run_stats(
    run_dir: Path, *, attempt: int | None = None, top: int = 10
) -> dict[str, Any]:
    """Aggregate stats across every branch session in a branched run directory."""
    branch_slugs = discover_run_branches(run_dir)
    if not branch_slugs:
        raise FileNotFoundError(f"No branched transcripts found in {run_dir}.")

    durations: list[float] = []
    total_tokens = 0
    total_cost = 0.0
    total_estimated_tokens = 0
    total_tool_calls = 0
    total_failed = 0
    total_output_chars = 0
    estimated_breakdown = {"prompt": 0, "thought": 0, "response": 0, "tool_output": 0}
    by_kind_map: dict[str, dict[str, Any]] = {}
    slowest_calls: list[dict[str, Any]] = []
    largest_calls: list[dict[str, Any]] = []
    transcripts: list[str] = []
    branch_rows: list[dict[str, Any]] = []

    for slug in branch_slugs:
        branch_dir = run_dir / slug
        attempt_dirs = _branch_attempt_dirs(branch_dir)
        if attempt is not None:
            attempt_dirs = [p for p in attempt_dirs if p.name == f"attempt-{attempt}"]
        branch_durations: list[float] = []
        branch_tokens = 0
        branch_cost = 0.0
        branch_estimated = 0
        branch_tool_calls = 0
        branch_failed = 0
        branch_output_chars = 0
        loaded_attempts: list[str] = []

        for attempt_dir in attempt_dirs:
            sources: list[tuple[Path, str | None]] = []
            t_path = _pick_transcript_in_attempt(attempt_dir)
            if t_path is not None:
                sources.append((t_path, None))
            for check_entry in discover_attempt_checks(attempt_dir):
                sources.append((check_entry.transcript_path, check_entry.dir_name))

            attempt_loaded = False
            for src_path, check_name in sources:
                try:
                    data = load_transcript(src_path)
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    logger.debug("Skipping unreadable transcript %s: %s", src_path, exc)
                    continue
                stats = compute_transcript_stats(data, top=top)
                transcripts.append(str(src_path))
                if not attempt_loaded:
                    loaded_attempts.append(attempt_dir.name)
                    attempt_loaded = True

                dur = stats["duration_seconds"]
                if isinstance(dur, (int, float)) and not isinstance(dur, bool):
                    branch_durations.append(float(dur))
                branch_tokens += int(stats["tokens"])
                branch_cost += float(stats["cost_usd"])
                branch_estimated += int(stats["estimated_tokens"])
                branch_tool_calls += int(stats["tool_call_count"])
                branch_failed += int(stats["failed_count"])
                branch_output_chars += int(stats["total_output_chars"])

                for key, value in stats["estimated_tokens_breakdown"].items():
                    estimated_breakdown[key] += int(value)
                attempt_label = (
                    attempt_dir.name
                    if check_name is None
                    else f"{attempt_dir.name}/{check_name}"
                )
                for row in stats["slowest_calls"]:
                    slowest_calls.append(
                        {**row, "branch": slug, "attempt": attempt_label}
                    )
                for row in stats["largest_calls"]:
                    largest_calls.append(
                        {**row, "branch": slug, "attempt": attempt_label}
                    )
                for kind_row in stats["by_kind"]:
                    kind = str(kind_row["kind"])
                    bucket = by_kind_map.setdefault(kind, _new_kind_bucket(kind))
                    bucket["count"] += int(kind_row["count"])
                    bucket["failed"] += int(kind_row["failed"])
                    bucket["total_duration_seconds"] = round(
                        bucket["total_duration_seconds"]
                        + float(kind_row["total_duration_seconds"]),
                        3,
                    )
                    bucket["timed_count"] += int(kind_row["timed_count"])
                    max_dur = kind_row["max_duration_seconds"]
                    if max_dur is not None:
                        prev_max = bucket["max_duration_seconds"]
                        bucket["max_duration_seconds"] = (
                            float(max_dur)
                            if prev_max is None
                            else max(float(prev_max), float(max_dur))
                        )
                    bucket["total_output_chars"] += int(kind_row["total_output_chars"])

        if not loaded_attempts:
            continue
        durations.extend(branch_durations)
        total_tokens += branch_tokens
        total_cost += branch_cost
        total_estimated_tokens += branch_estimated
        total_tool_calls += branch_tool_calls
        total_failed += branch_failed
        total_output_chars += branch_output_chars
        branch_rows.append(
            {
                "branch": slug,
                "attempts": loaded_attempts,
                "duration_seconds": round(sum(branch_durations), 3)
                if branch_durations
                else None,
                "tokens": branch_tokens,
                "cost_usd": round(branch_cost, 6),
                "estimated_tokens": branch_estimated,
                "tool_call_count": branch_tool_calls,
                "failed_count": branch_failed,
                "total_output_chars": branch_output_chars,
            }
        )

    if not transcripts:
        if attempt is not None:
            raise FileNotFoundError(
                f"No transcripts found for attempt-{attempt} in branched run {run_dir}."
            )
        raise FileNotFoundError(f"No branched transcripts found in {run_dir}.")

    for bucket in by_kind_map.values():
        bucket["estimated_tokens"] = bucket["total_output_chars"] // 4

    return {
        "run_dir": str(run_dir),
        "transcripts": transcripts,
        "branches": branch_rows,
        "duration_seconds": round(sum(durations), 3) if durations else None,
        "tokens": total_tokens,
        "cost_usd": round(total_cost, 6),
        "estimated_tokens": total_estimated_tokens,
        "estimated_tokens_breakdown": estimated_breakdown,
        "tool_call_count": total_tool_calls,
        "failed_count": total_failed,
        "total_output_chars": total_output_chars,
        "by_kind": sorted(by_kind_map.values(), key=lambda x: x["count"], reverse=True),
        "slowest_calls": sorted(
            (row for row in slowest_calls if row["duration_seconds"] is not None),
            key=lambda row: float(row["duration_seconds"]),
            reverse=True,
        )[:top],
        "largest_calls": sorted(
            largest_calls, key=lambda row: int(row["output_chars"]), reverse=True
        )[:top],
    }


def compute_runs_stats(
    workspace: Path,
    *,
    limit: int = 20,
    top: int = 10,
    runs_dir: Path | None = None,
) -> dict[str, Any]:
    """Aggregate run-level and tool-call stats across recent resolved/legacy runs."""
    ws = workspace.resolve()
    primary_runs_dir = (runs_dir or resolve_runs_dir(ws)).resolve()
    candidates = candidate_runs_dirs(ws, primary_runs_dir)
    records = list_run_history(ws, runs_dir=primary_runs_dir)[:limit]

    total_duration = 0.0
    total_tokens = 0
    total_estimated_tokens = 0
    total_cost = 0.0
    telemetry_runs = 0
    succeeded_runs = 0
    failed_runs = 0
    stage_map: dict[str, dict[str, Any]] = {}
    run_rows: list[dict[str, Any]] = []
    all_calls: list[dict[str, Any]] = []
    skill_map: dict[str, dict[str, int]] = {}

    for rec in records:
        run_id = str(rec.get("run_id") or "-")
        stage = str(rec.get("stage") or "-")
        dur = rec.get("duration_seconds")
        dur_val = (
            float(dur)
            if isinstance(dur, (int, float)) and not isinstance(dur, bool)
            else 0.0
        )
        attempts = rec.get("attempts_used")
        attempts_val = (
            int(attempts)
            if isinstance(attempts, int) and not isinstance(attempts, bool)
            else 0
        )
        succ = rec.get("succeeded")
        if succ is True:
            succeeded_runs += 1
        elif succ is False:
            failed_runs += 1

        usage = rec.get("usage") or {}
        telemetry = usage.get("telemetry_available") is True
        run_tokens = 0
        run_cost = 0.0
        if telemetry:
            telemetry_runs += 1
            tok = usage.get("total_tokens")
            cost = usage.get("total_cost_usd")
            if isinstance(tok, (int, float)) and not isinstance(tok, bool):
                run_tokens = int(tok)
                total_tokens += run_tokens
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                run_cost = float(cost)
                total_cost += run_cost

        # Legacy records without a `used_skills` list are excluded from the
        # adoption denominators so pre-feature runs cannot deflate usage rates.
        recorded_used = rec.get("used_skills")
        if isinstance(recorded_used, list):
            used_in_run = {
                skill.strip()
                for skill in recorded_used
                if isinstance(skill, str) and skill.strip()
            }
            offered_in_run = set(used_in_run)
            for key in ("skills", "discovered_skills"):
                values = rec.get(key)
                if isinstance(values, list):
                    offered_in_run.update(
                        skill.strip()
                        for skill in values
                        if isinstance(skill, str) and skill.strip()
                    )
            for skill in offered_in_run:
                skill_map.setdefault(skill, {"offered_runs": 0, "used_runs": 0})[
                    "offered_runs"
                ] += 1
            for skill in used_in_run:
                skill_map[skill]["used_runs"] += 1

        run_estimated_tokens = 0
        run_dir = next(
            (
                candidate_dir / run_id
                for candidate_dir in candidates
                if (candidate_dir / run_id).is_dir()
            ),
            None,
        )
        if run_dir is not None:
            for branch_slug, attempt_label, t_path in _iter_run_transcripts(run_dir):
                try:
                    t_data = load_transcript(t_path)
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    logger.debug("Skipping unreadable transcript %s: %s", t_path, exc)
                    continue
                t_stats = compute_transcript_stats(t_data, top=top)
                run_estimated_tokens += int(t_stats["estimated_tokens"])
                call_rows = t_stats["slowest_calls"] or t_stats["largest_calls"]
                for row in call_rows:
                    entry = {
                        "run_id": run_id,
                        "attempt": attempt_label,
                        **row,
                    }
                    if branch_slug is not None:
                        entry["branch"] = branch_slug
                    all_calls.append(entry)

        total_estimated_tokens += run_estimated_tokens
        total_duration += dur_val
        sb = stage_map.setdefault(
            stage,
            {
                "stage": stage,
                "runs": 0,
                "succeeded": 0,
                "total_duration_seconds": 0.0,
                "total_attempts": 0,
                "total_tokens": 0,
                "total_estimated_tokens": 0,
                "total_cost_usd": 0.0,
                "telemetry_runs": 0,
            },
        )
        sb["runs"] += 1
        if succ is True:
            sb["succeeded"] += 1
        sb["total_duration_seconds"] += dur_val
        sb["total_attempts"] += attempts_val
        sb["total_tokens"] += run_tokens
        sb["total_estimated_tokens"] += run_estimated_tokens
        sb["total_cost_usd"] += run_cost
        if telemetry:
            sb["telemetry_runs"] += 1

        run_rows.append(
            {
                "run_id": run_id,
                "stage": stage,
                "model": str(rec.get("model") or "-"),
                "issue_number": rec.get("issue_number"),
                "attempts_used": attempts_val,
                "duration_seconds": round(dur_val, 3),
                "tokens": run_tokens,
                "estimated_tokens": run_estimated_tokens,
                "cost_usd": round(run_cost, 6),
                "telemetry_available": telemetry,
                "succeeded": succ,
            }
        )

    by_stage = [
        {
            "stage": sb["stage"],
            "runs": sb["runs"],
            "succeeded": sb["succeeded"],
            "avg_duration_seconds": round(sb["total_duration_seconds"] / sb["runs"], 2),
            "avg_attempts": round(sb["total_attempts"] / sb["runs"], 2),
            "total_tokens": sb["total_tokens"],
            "avg_tokens": round(sb["total_tokens"] / sb["runs"]),
            "total_estimated_tokens": sb["total_estimated_tokens"],
            "avg_estimated_tokens": round(sb["total_estimated_tokens"] / sb["runs"]),
            "total_cost_usd": round(sb["total_cost_usd"], 6),
            "telemetry_runs": sb["telemetry_runs"],
        }
        for sb in sorted(stage_map.values(), key=lambda x: x["runs"], reverse=True)
    ]

    slowest_runs = sorted(
        run_rows, key=lambda r: float(r["duration_seconds"]), reverse=True
    )[:top]
    top_token_runs = sorted(
        run_rows,
        key=lambda r: (
            int(r["tokens"]) if int(r["tokens"]) > 0 else int(r["estimated_tokens"])
        ),
        reverse=True,
    )[:top]
    timed_calls = [c for c in all_calls if c.get("duration_seconds") is not None]
    slowest_calls = sorted(
        timed_calls, key=lambda c: float(c["duration_seconds"]), reverse=True
    )[:top]
    largest_calls = sorted(
        all_calls, key=lambda c: int(c["output_chars"]), reverse=True
    )[:top]
    skills = [
        {
            "skill": skill,
            "offered_runs": counts["offered_runs"],
            "used_runs": counts["used_runs"],
            "usage_rate": round(counts["used_runs"] / counts["offered_runs"], 4),
        }
        for skill, counts in sorted(
            skill_map.items(),
            key=lambda item: (
                -item[1]["used_runs"],
                -item[1]["offered_runs"],
                item[0],
            ),
        )
    ]

    return {
        "total_runs": len(records),
        "succeeded_runs": succeeded_runs,
        "failed_runs": failed_runs,
        "total_duration_seconds": round(total_duration, 2),
        "avg_duration_seconds": round(total_duration / len(records), 2)
        if records
        else 0.0,
        "total_tokens": total_tokens,
        "total_estimated_tokens": total_estimated_tokens,
        "avg_tokens_per_run": round(total_tokens / len(records)) if records else 0,
        "avg_estimated_tokens_per_run": round(total_estimated_tokens / len(records))
        if records
        else 0,
        "telemetry_runs": telemetry_runs,
        "total_cost_usd": round(total_cost, 6),
        "by_stage": by_stage,
        "skills": skills,
        "slowest_runs": slowest_runs,
        "top_token_runs": top_token_runs,
        "slowest_calls": slowest_calls,
        "largest_calls": largest_calls,
    }

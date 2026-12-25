"""Stage-verdict state machine: parse an agent response into the next label transition."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

from pydantic import BaseModel, field_validator

from .config import DEFAULT_PR_FLOW, FlowConfig, TransitionAction
from .task import (
    LABEL_COMPLETED,
    MAX_REVIEW_ROUNDS,
    BlockingFindingsSummary,
    _mask_code_blocks,
    format_blocking_findings_meta,
    format_seen_trees,
    parse_blocking_findings_meta,
    parse_factory_meta,
    parse_review_round,
    parse_seen_trees,
    replace_factory_findings,
    set_factory_meta,
    strip_factory_findings,
)


class StageVerdict(BaseModel):
    """Structured outcome parsed from a stage agent's final response."""

    stage: str
    status: str
    target_label: str
    updated_factory_block: str
    summary: str = ""
    action: TransitionAction = "none"
    publish_pr: bool = False
    review_report: str = ""


class BranchReport(BaseModel):
    """A single executed branch's response, labeled for combined report rendering."""

    name: str
    response_text: str
    title: str | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("branch name must be a non-empty string")
        return stripped

    @field_validator("title")
    @classmethod
    def _normalize_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class AggregatedBranchVerdict(BaseModel):
    """Merged verdict and combined headed report for a multi-branch stage run."""

    status: str
    branch_statuses: dict[str, str]
    report_body: str
    combined_response: str


_ESCALATION_TOKENS = frozenset(
    {
        "NEEDS_HUMAN",
        "HUMAN_DECISION_NEEDED",
        "STOP",
        "NEEDS_INPUT",
        "OPEN_QUESTIONS",
        "SPLIT_NEEDED",
        "TOO_BIG",
    }
)
_ACCEPTANCE_TOKENS = frozenset(
    {"ACCEPTED", "PASS", "APPROVED", "OK", "READY", "SPEC_READY"}
)
_BRANCH_HEADING_DEFAULTS = {
    "code-reviewer": "Code Review",
    "security-auditor": "Security Audit",
}
_ATX_HEADING_RE = re.compile(r"^( {0,3})(#{1,6})(?!#)[ \t]+\S", re.MULTILINE)
_BRANCH_STATUS_LINE_RE = re.compile(
    r"^[ \t]*(?:\*\*?)?(?:STATUS|VERDICT)(?:\*\*?)?\s*:\s*[A-Z_]+[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


# Horizontal-only leading whitespace keeps a masked code fence (spaces preserving
# offsets) from being absorbed into the STATUS/VERDICT span when it precedes one.
_STATUS_LINE_RE = re.compile(
    r"^[ \t]*(?:\*\*?)?STATUS(?:\*\*?)?\s*:\s*([A-Z_]+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_VERDICT_LINE_RE = re.compile(
    r"^[ \t]*(?:\*\*?)?VERDICT(?:\*\*?)?\s*:\s*([A-Z_]+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_OPEN_QUESTIONS_RE = re.compile(
    r"^##+\s+Open\s+Questions\b",
    re.IGNORECASE | re.MULTILINE,
)

_HEADING_START_RE = re.compile(r"^#{1,3}\s+\S", re.MULTILINE)


def _find_terminal_status_or_verdict(text: str) -> tuple[re.Match[str] | None, str]:
    """Find the trailing non-fenced STATUS: or VERDICT: match.

    Returns (match, raw_token_upper). Matches inside markdown code blocks are ignored.
    If multiple matches exist outside code fences, the last one wins.
    """
    masked = _mask_code_blocks(text)
    all_matches: list[tuple[re.Match[str], str]] = []
    for m in _STATUS_LINE_RE.finditer(masked):
        all_matches.append((m, m.group(1).upper()))
    for m in _VERDICT_LINE_RE.finditer(masked):
        all_matches.append((m, m.group(1).upper()))

    if not all_matches:
        return None, ""

    all_matches.sort(key=lambda item: item[0].start())
    return all_matches[-1]


def _clean_markdown_stage_body(text: str) -> str:
    """Strip conversational preamble before the first heading and any postscript after STATUS/VERDICT."""
    trimmed = text
    terminal_match, _ = _find_terminal_status_or_verdict(trimmed)
    if terminal_match:
        trimmed = trimmed[: terminal_match.start()]

    heading_match = _HEADING_START_RE.search(trimmed)
    if heading_match:
        trimmed = trimmed[heading_match.start() :]

    # Remove trailing horizontal rules left behind before STATUS
    trimmed = re.sub(r"(?:\n\s*---+\s*)+\Z", "", trimmed.strip())
    return trimmed.strip()


def _stage_slug_from_label(label: str) -> str:
    """Derive the metadata stage name from a `factory:<stage>` label."""
    return label.removeprefix("factory:")


def format_branch_heading(name: str, title: str | None = None) -> str:
    """Return the single-line `##` heading text for one branch report section."""
    stripped_name = name.strip()
    if not stripped_name:
        raise ValueError("branch name must be a non-empty string")

    if title:
        sanitized_title = " ".join(title.split()).lstrip("#").strip()
        if sanitized_title:
            return sanitized_title

    default_heading = _BRANCH_HEADING_DEFAULTS.get(stripped_name)
    if default_heading is not None:
        return default_heading

    humanized = re.sub(r"[-_]+", " ", stripped_name)
    return " ".join(humanized.split()).title()


def _branch_tier(token: str) -> int:
    """Classify a branch token into escalation (3), revision/fail-closed (2), or acceptance (1)."""
    if token in _ESCALATION_TOKENS:
        return 3
    if token in _ACCEPTANCE_TOKENS:
        return 1
    return 2


def _merge_branch_statuses(tokens: Sequence[str]) -> str:
    """Pick the strictest tier; only an all-acceptance run can emit an acceptance token.

    Identical non-``PASS`` acceptance tokens (e.g. ``OK``, ``SPEC_READY``) are
    preserved verbatim for non-review stages. Branches running on the default
    ``review`` stage must emit ``ACCEPTED`` or ``PASS``; other acceptance tokens
    fail closed to ``revision_needed`` when parsed by ``parse_stage_verdict``.
    """
    tiers = [_branch_tier(token) for token in tokens]
    if 3 in tiers:
        return "NEEDS_HUMAN"
    if 2 in tiers:
        return "REVISION_NEEDED"

    if len(set(tokens)) == 1 and tokens[0] != "PASS":
        return tokens[0]
    return "ACCEPTED"


def _strip_branch_status_lines(text: str) -> str:
    """Remove standalone non-fenced STATUS/VERDICT lines left after preamble trimming."""
    spans = [
        _line_span(text, match.start(), match.end())
        for match in _BRANCH_STATUS_LINE_RE.finditer(_mask_code_blocks(text))
    ]
    for start, end in reversed(spans):
        text = text[:start] + text[end:]
    return text


def _line_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Expand a match span to the whole line, including its trailing newline."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    return (line_start, len(text) if line_end == -1 else line_end + 1)


def _demote_atx_headings(text: str) -> str:
    """Shift non-fenced ATX headings under `##` while preserving fenced code verbatim."""
    masked = _mask_code_blocks(text)
    matches = list(_ATX_HEADING_RE.finditer(masked))
    if not matches:
        return text

    min_level = min(len(match.group(2)) for match in matches)
    if min_level > 2:
        return text

    shift = 3 - min_level
    for match in reversed(matches):
        level = len(match.group(2))
        new_level = min(level + shift, 6)
        marker_start = match.start(2)
        marker_end = match.end(2)
        text = text[:marker_start] + "#" * new_level + text[marker_end:]
    return text


def _render_branch_section(report: BranchReport) -> str:
    """Render one cleaned branch body under its level-2 heading."""
    body = _clean_markdown_stage_body(report.response_text)
    body = _strip_branch_status_lines(body).strip()
    body = _demote_atx_headings(body).strip()
    if not body:
        body = "_No report output._"
    heading = format_branch_heading(report.name, report.title)
    return f"## {heading}\n\n{body}"


def aggregate_branch_responses(
    branches: Sequence[BranchReport],
) -> AggregatedBranchVerdict:
    """Merge branch verdicts and compose a combined headed report with one STATUS line."""
    reports = list(branches)
    if not reports:
        raise ValueError(
            "aggregate_branch_responses requires at least one branch report"
        )

    names = [report.name for report in reports]
    if len(set(names)) != len(names):
        raise ValueError("branch report names must be unique")

    branch_statuses = {
        report.name: _find_terminal_status_or_verdict(report.response_text)[1]
        for report in reports
    }
    status = _merge_branch_statuses(list(branch_statuses.values()))
    report_body = "\n\n".join(_render_branch_section(report) for report in reports)
    return AggregatedBranchVerdict(
        status=status,
        branch_statuses=branch_statuses,
        report_body=report_body,
        combined_response=f"{report_body}\n\nSTATUS: {status}",
    )


_L2_BRANCH_HEADING_RE = re.compile(r"^##(?!#)[ \t]+(?P<title>.+?)[ \t]*#*[ \t]*$")
_SECURITY_SUBHEADING_RE = re.compile(
    r"^#{3,}[ \t]+(?:Security Audit Summary|Security Findings)\b",
    re.IGNORECASE,
)
_BLOCKING_ITEM_RE = re.compile(
    r"^[ \t]*(?:[-*]|\d+[.)])[ \t]+"
    r"(?:`\[blocking\]`|\[blocking\])[ \t]*(?P<rest>.*)$",
    re.IGNORECASE,
)
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?(?::\d+)?$")
_FILE_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_OPTIONAL_TAG_RE = re.compile(r"^\s*`?\[[^\]]+\]`?\s*")
_SURROUNDING_PUNCTUATION = "`'\"()[]{}<>,;:!?*"


def _branch_slug(title: str) -> str:
    """Convert a heading title into a lowercase kebab-case branch slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.strip().lower()).strip("-")
    return slug or "review"


def _normalize_path_token(token: str) -> str | None:
    """Return a normalized path from a finding token, or None if it is not a path."""
    cleaned = token.strip(_SURROUNDING_PUNCTUATION)
    if not cleaned:
        return None
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip(".,;:!?")
    if not cleaned:
        return None
    has_line_suffix = bool(_LINE_SUFFIX_RE.search(cleaned))
    path = _LINE_SUFFIX_RE.sub("", cleaned)
    if not path:
        return None
    if "/" not in path and not has_line_suffix and not _FILE_EXT_RE.search(path):
        return None
    return path


def extract_blocking_findings(text: str) -> BlockingFindingsSummary:
    """Extract normalized blocking-finding fingerprints from a review report."""
    branch = "review"
    count = 0
    fingerprints: set[str] = set()
    for line in _mask_code_blocks(text).splitlines():
        heading_match = _L2_BRANCH_HEADING_RE.match(line)
        if heading_match:
            branch = _branch_slug(heading_match.group("title"))
            continue
        if branch == "review" and _SECURITY_SUBHEADING_RE.match(line):
            branch = "security-audit"
            continue
        item_match = _BLOCKING_ITEM_RE.match(line)
        if not item_match:
            continue
        count += 1
        rest = item_match.group("rest")
        path = None
        for token in rest.split():
            path = _normalize_path_token(token)
            if path is not None:
                break
        if path is not None:
            fingerprints.add(f"{branch}:{path}")
            continue
        remaining = _OPTIONAL_TAG_RE.sub("", rest, count=1)
        normalized = " ".join(remaining.split()).lower()
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
        fingerprints.add(f"{branch}:#{digest}")
    return BlockingFindingsSummary(
        count=count, fingerprints=tuple(sorted(fingerprints))
    )


def parse_stage_verdict(
    stage: str,
    response_text: str,
    current_factory_block: str = "",
    *,
    reviewed_sha: str | None = None,
    reviewed_tree: str | None = None,
    max_review_rounds: int | None = None,
    flow: FlowConfig | None = None,
) -> StageVerdict:
    """Determine the next GitHub label, action, and updated Issue Body block for a completed stage."""
    cleaned_body = _clean_markdown_stage_body(response_text)
    _, raw_token = _find_terminal_status_or_verdict(response_text)

    active_flow = flow or DEFAULT_PR_FLOW
    stage_transitions = active_flow.transitions.get(stage)
    if not stage_transitions:
        return StageVerdict(
            stage=stage,
            status="completed",
            target_label=LABEL_COMPLETED,
            updated_factory_block=current_factory_block,
            summary=cleaned_body,
        )

    status_key = raw_token
    if stage in active_flow.open_questions_stages:
        has_open_questions = bool(
            _OPEN_QUESTIONS_RE.search(_mask_code_blocks(cleaned_body))
        )
        if (
            has_open_questions
            and status_key not in ("SPEC_READY", "READY")
            and "NEEDS_HUMAN" in stage_transitions
        ):
            status_key = "NEEDS_HUMAN"

    transition = stage_transitions.get(status_key) or stage_transitions.get("DEFAULT")
    if transition is None:
        return StageVerdict(
            stage=stage,
            status=status_key.lower() if status_key else "completed",
            target_label=LABEL_COMPLETED,
            updated_factory_block=current_factory_block,
            summary=cleaned_body,
        )

    display_token = status_key or "OK"
    review_report = cleaned_body if transition.record_review_report else ""
    summary = (
        transition.summary.format(token=display_token)
        if transition.summary
        else (
            cleaned_body
            or (
                "Build & verification checks passed -> ready for review"
                if stage == "build"
                else ""
            )
        )
    )
    status = transition.status or (status_key.lower() if status_key else "completed")

    if transition.block_mode == "preserve":
        updated_block = (
            current_factory_block.strip() if stage != "done" else current_factory_block
        )
        return StageVerdict(
            stage=stage,
            status=status,
            target_label=transition.label,
            updated_factory_block=updated_block,
            summary=summary,
            action=transition.action,
            publish_pr=transition.action == "publish_pr",
            review_report=review_report,
        )

    if transition.block_mode == "replace":
        return StageVerdict(
            stage=stage,
            status=status,
            target_label=transition.label,
            updated_factory_block=cleaned_body or current_factory_block,
            summary=summary,
            action=transition.action,
            publish_pr=transition.action == "publish_pr",
            review_report=review_report,
        )

    if transition.block_mode == "append_section":
        heading = (
            transition.section_title.format(token=display_token)
            if transition.section_title
            else f"## {stage.title()} Update"
        )
        if transition.replace_existing:
            updated_block = f"{heading}\n\n{cleaned_body}"
        else:
            base = strip_factory_findings(current_factory_block)
            updated_block = f"{base}\n\n{heading}\n{cleaned_body}".strip()
            if transition.record_review_report:
                meta = parse_factory_meta(current_factory_block)
                review_round = parse_review_round(meta)
                updated_block = set_factory_meta(
                    updated_block,
                    stage=_stage_slug_from_label(transition.label),
                    review_round=str(review_round),
                    last_reviewed_sha=reviewed_sha or meta.get("last_reviewed_sha", ""),
                )
        return StageVerdict(
            stage=stage,
            status=status,
            target_label=transition.label,
            updated_factory_block=updated_block,
            summary=summary,
            action=transition.action,
            publish_pr=transition.action == "publish_pr",
            review_report=review_report,
        )

    if transition.block_mode == "clear_findings":
        meta = parse_factory_meta(current_factory_block)
        review_round = parse_review_round(meta)
        clean_block = strip_factory_findings(current_factory_block)
        if reviewed_sha:
            clean_block = set_factory_meta(
                clean_block,
                stage=_stage_slug_from_label(transition.label),
                review_round=str(review_round),
                last_reviewed_sha=reviewed_sha,
                seen_trees="",
                blocking_findings="",
            )
        else:
            clear_updates: dict[str, str] = {}
            if "seen_trees" in meta:
                clear_updates["seen_trees"] = ""
            if "blocking_findings" in meta:
                clear_updates["blocking_findings"] = ""
            if clear_updates:
                clean_block = set_factory_meta(clean_block, **clear_updates)
        return StageVerdict(
            stage=stage,
            status=status,
            target_label=transition.label,
            updated_factory_block=clean_block,
            summary=summary,
            action=transition.action,
            publish_pr=transition.action == "publish_pr",
            review_report=review_report,
        )

    # block_mode == "findings": replace findings in-place, increment round, and trip circuit breaker
    meta = parse_factory_meta(current_factory_block)
    review_round = parse_review_round(meta)
    effective_cap = (
        max_review_rounds
        if max_review_rounds is not None
        else (transition.max_rounds or MAX_REVIEW_ROUNDS)
    )
    new_round = review_round + 1
    prev_blocking = parse_blocking_findings_meta(meta)
    curr_blocking = extract_blocking_findings(cleaned_body)
    blocking_meta = format_blocking_findings_meta(curr_blocking)
    updated_seen_trees = list(parse_seen_trees(meta))
    if reviewed_tree and reviewed_tree not in updated_seen_trees:
        updated_seen_trees.append(reviewed_tree)
    seen_trees_value = format_seen_trees(updated_seen_trees)
    findings_block = replace_factory_findings(
        current_factory_block,
        cleaned_body,
        round_num=new_round,
        max_rounds=effective_cap,
    )
    if new_round >= effective_cap:
        escalation = (
            "\n\n## Review Loop Escalation\n"
            f"The {effective_cap}-round review limit was reached with unresolved findings. "
            "A human must decide whether to accept, fix manually, or close."
        )
        block = set_factory_meta(
            findings_block + escalation,
            stage=_stage_slug_from_label(transition.on_max_rounds_label),
            review_round=str(new_round),
            last_reviewed_sha=reviewed_sha or "",
            seen_trees=seen_trees_value,
            blocking_findings=blocking_meta,
        )
        return StageVerdict(
            stage=stage,
            status="needs_human",
            target_label=transition.on_max_rounds_label,
            updated_factory_block=block,
            summary=(
                f"Review loop hit the {effective_cap}-round circuit breaker -> "
                "waiting for human decision"
            ),
            action=transition.action,
            publish_pr=False,
            review_report=review_report,
        )

    repeated = sorted(set(prev_blocking.fingerprints) & set(curr_blocking.fingerprints))
    if (
        new_round >= 2
        and prev_blocking.count > 0
        and curr_blocking.count >= prev_blocking.count
        and repeated
    ):
        repeated_lines = "\n".join(f"- `{fingerprint}`" for fingerprint in repeated)
        stagnation = (
            "\n\n## Review Stagnation Escalation\n"
            f"Blocking findings failed to converge on round {new_round} "
            f"({prev_blocking.count} -> {curr_blocking.count}). "
            f"Repeated blocking findings ({len(repeated)}):\n"
            f"{repeated_lines}"
        )
        block = set_factory_meta(
            findings_block + stagnation,
            stage=_stage_slug_from_label(transition.on_max_rounds_label),
            review_round=str(new_round),
            last_reviewed_sha=reviewed_sha or "",
            seen_trees=seen_trees_value,
            blocking_findings=blocking_meta,
        )
        return StageVerdict(
            stage=stage,
            status="needs_human",
            target_label=transition.on_max_rounds_label,
            updated_factory_block=block,
            summary=(
                f"Review stagnation on round {new_round}: {len(repeated)} repeated "
                "blocking finding(s) failed to converge -> waiting for human decision"
            ),
            action=transition.action,
            publish_pr=False,
            review_report=review_report,
        )

    block = set_factory_meta(
        findings_block,
        stage=_stage_slug_from_label(transition.label),
        review_round=str(new_round),
        last_reviewed_sha=reviewed_sha or "",
        seen_trees=seen_trees_value,
        blocking_findings=blocking_meta,
    )
    return StageVerdict(
        stage=stage,
        status=status,
        target_label=transition.label,
        updated_factory_block=block,
        summary=summary,
        action=transition.action,
        publish_pr=transition.action == "publish_pr",
        review_report=review_report,
    )

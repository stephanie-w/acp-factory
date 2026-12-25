"""TaskContext model and in-place Issue Body parser/renderer for GitHub label workflows."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

from .acp.events import UsageTotals
from .env import FACTORY_BOT_EMAIL as FACTORY_BOT_EMAIL
from .env import FACTORY_BOT_NAME as FACTORY_BOT_NAME

if TYPE_CHECKING:
    from .config import FactoryConfig

FACTORY_BLOCK_START = "<!-- factory:start -->"
FACTORY_BLOCK_END = "<!-- factory:end -->"

_ATTRIBUTION_BANNER_RE = re.compile(
    r"^[ \t]*>\s*🤖\s*\*\*acp-factory\*\*\s*\|[^\n]*\n*",
    re.MULTILINE,
)

FACTORY_META_RE = re.compile(
    r"<!--\s*factory:meta\s+(.*?)-->",
    re.DOTALL,
)
FACTORY_FINDINGS_START = "<!-- factory:findings:start -->"
FACTORY_FINDINGS_END = "<!-- factory:findings:end -->"
_FACTORY_FINDINGS_RE = re.compile(
    rf"{re.escape(FACTORY_FINDINGS_START)}(.*?){re.escape(FACTORY_FINDINGS_END)}",
    re.DOTALL,
)
_FACTORY_FINDINGS_START_RE = re.compile(re.escape(FACTORY_FINDINGS_START))

FACTORY_REVIEW_START = "<!-- factory:review:start -->"
FACTORY_REVIEW_END = "<!-- factory:review:end -->"
_FACTORY_REVIEW_RE = re.compile(
    rf"{re.escape(FACTORY_REVIEW_START)}(.*?){re.escape(FACTORY_REVIEW_END)}",
    re.DOTALL,
)
_FACTORY_REVIEW_START_RE = re.compile(re.escape(FACTORY_REVIEW_START))
_FACTORY_REVIEW_END_RE = re.compile(re.escape(FACTORY_REVIEW_END))
_FACTORY_REVIEW_MARKER_RE = re.compile(
    rf"({re.escape(FACTORY_REVIEW_START)}|{re.escape(FACTORY_REVIEW_END)})"
)

FACTORY_PR_DESCRIPTION_START = "<!-- factory:pr-description:start -->"
FACTORY_PR_DESCRIPTION_END = "<!-- factory:pr-description:end -->"
_FACTORY_PR_DESCRIPTION_RE = re.compile(
    rf"{re.escape(FACTORY_PR_DESCRIPTION_START)}(.*?){re.escape(FACTORY_PR_DESCRIPTION_END)}",
    re.DOTALL,
)

MAX_REVIEW_ROUNDS = 3
MAX_DIRTY_BOUNCES = 2
MAX_DIRTY_FILES_DISPLAY = 20

LABEL_TRIAGE = "factory:triage"
LABEL_SPEC = "factory:spec"
LABEL_SPEC_READY = "factory:spec-ready"
LABEL_BUILD = "factory:build"
LABEL_REVIEW = "factory:review"
LABEL_PR_READY = "factory:pr-ready"
LABEL_DONE = "factory:done"
LABEL_COMPLETED = "factory:completed"
LABEL_NEEDS_HUMAN = "factory:needs-human"
FLOW_LABEL_PREFIX = "flow:"

ACTIONABLE_LABEL_TO_STAGE: dict[str, str] = {
    LABEL_TRIAGE: "triage",
    LABEL_SPEC: "spec",
    LABEL_BUILD: "build",
    LABEL_REVIEW: "review",
    LABEL_DONE: "done",
}

ALL_FACTORY_STAGE_LABELS: tuple[str, ...] = (
    LABEL_TRIAGE,
    LABEL_SPEC,
    LABEL_SPEC_READY,
    LABEL_BUILD,
    LABEL_REVIEW,
    LABEL_PR_READY,
    LABEL_DONE,
    LABEL_COMPLETED,
    LABEL_NEEDS_HUMAN,
)

_FACTORY_BLOCK_RE = re.compile(
    rf"{re.escape(FACTORY_BLOCK_START)}(.*?){re.escape(FACTORY_BLOCK_END)}",
    re.DOTALL,
)

_CODE_BLOCK_RE = re.compile(
    r"(?P<fence>`{3,}|~{3,})[\s\S]*?(?P=fence)",
)

_PROSE_HASH_REF_RE = re.compile(
    r"(?P<code_fence>`{3,}|~{3,})[\s\S]*?(?P=code_fence)"
    r"|(?P<inline_code>`+)[^`\n]*?(?P=inline_code)"
    r"|(?P<label>\b(?:ac|assumption|attempt|behavior|case|check|column|criteria|criterion|"
    r"decision|example|finding|item|line|option|part|phase|point|requirement|round|rule|"
    r"section|stage|step|test)s?)\s+#(?P<num>\d+)\b",
    re.IGNORECASE,
)


def _neutralize_prose_hash_refs(text: str) -> str:
    """Strip `#` from prose ordinal labels like `Behavior #1` so GitHub does not auto-link them."""

    def _replace(match: re.Match[str]) -> str:
        label = match.group("label")
        if label is None:
            return match.group(0)
        return f"{label} {match.group('num')}"

    return _PROSE_HASH_REF_RE.sub(_replace, text)


def _mask_code_blocks(text: str) -> str:
    """Replace content inside markdown code fences with spaces to preserve character offsets."""
    return _CODE_BLOCK_RE.sub(lambda m: " " * len(m.group(0)), text)


def _remove_unfenced_matches(pattern: re.Pattern[str], text: str) -> str:
    """Delete `pattern` matches that occur outside markdown code fences."""
    spans = [match.span() for match in pattern.finditer(_mask_code_blocks(text))]
    for start, end in reversed(spans):
        text = text[:start] + text[end:]
    return text


def parse_factory_meta(factory_block: str) -> dict[str, str]:
    """Parse `<!-- factory:meta k=v ... -->` key/value fields from a factory block."""
    match = FACTORY_META_RE.search(_mask_code_blocks(factory_block))
    if not match:
        return {}
    fields: dict[str, str] = {}
    raw_fields = factory_block[match.start(1) : match.end(1)]
    for token in raw_fields.split():
        if "=" in token:
            key, value = token.split("=", 1)
            fields[key] = value
    return fields


def render_factory_meta(**fields: str) -> str:
    """Render a `<!-- factory:meta ... -->` comment from key/value fields."""
    inner = " ".join(f"{key}={value}" for key, value in fields.items() if value)
    return f"<!-- factory:meta {inner} -->"


def parse_seen_trees(meta: dict[str, str]) -> tuple[str, ...]:
    """Parse comma-separated reviewed Git tree hashes from factory meta."""
    raw = meta.get("seen_trees", "")
    return tuple(token.strip() for token in raw.split(",") if token.strip())


def format_seen_trees(trees: Sequence[str]) -> str:
    """Format reviewed Git tree hashes for storage in `factory:meta`."""
    return ",".join(tree.strip() for tree in trees if tree.strip())


def set_factory_meta(factory_block: str, **updates: str) -> str:
    """Merge `updates` into the factory block's meta comment, replacing it in place."""
    existing = parse_factory_meta(factory_block)
    merged = {key: value for key, value in {**existing, **updates}.items() if value}
    body = _remove_unfenced_matches(FACTORY_META_RE, factory_block).strip()
    if not merged:
        return body
    meta = render_factory_meta(**merged)
    return f"{meta}\n{body}" if body else meta


def strip_factory_meta(factory_block: str) -> str:
    """Remove the `<!-- factory:meta ... -->` comment from a factory block."""
    return _remove_unfenced_matches(FACTORY_META_RE, factory_block).strip()


def _banner_field(value: str, *, label: str) -> str:
    """Normalize a banner field, rejecting empty values and neutralizing separators."""
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ValueError(f"Attribution banner requires a non-empty {label}")
    return cleaned.replace("|", "/")


def render_attribution_banner(stage: str, agent: str) -> str:
    """Render the bot attribution banner for a factory stage and agent."""
    stage_field = _banner_field(stage, label="stage")
    agent_field = _banner_field(agent, label="agent")
    return f"> 🤖 **acp-factory** | Stage: {stage_field} | Agent: {agent_field}"


def strip_attribution_banner(factory_block: str) -> str:
    """Remove the bot attribution banner from a factory block."""
    return _remove_unfenced_matches(_ATTRIBUTION_BANNER_RE, factory_block).strip()


def set_attribution_banner(factory_block: str, *, stage: str, agent: str) -> str:
    """Replace the attribution banner, placing it after factory meta or at block start."""
    banner = render_attribution_banner(stage, agent)
    body = strip_attribution_banner(factory_block)

    meta_match = FACTORY_META_RE.search(_mask_code_blocks(body))
    if meta_match is None:
        return f"{banner}\n\n{body}".strip() if body else banner

    before = body[: meta_match.end()].rstrip()
    after = body[meta_match.end() :].lstrip("\n").strip()
    if after:
        return f"{before}\n{banner}\n\n{after}"
    return f"{before}\n{banner}"


def _parse_non_negative_int(value: str | None) -> int:
    """Parse a non-negative int from meta text, returning 0 on missing/bad input."""
    if value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def parse_dirty_bounces(meta: dict[str, str]) -> int:
    """Parse the consecutive dirty-worktree bounce counter, defaulting to 0."""
    return _parse_non_negative_int(meta.get("dirty_bounces"))


def _parse_non_negative_float(value: str | None) -> float:
    """Parse a non-negative float from meta text, returning 0.0 on missing/bad input."""
    if value is None:
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed):
        return 0.0
    return parsed if parsed > 0.0 else 0.0


def budget_usage_from_meta(factory_block: str) -> UsageTotals:
    """Parse cumulative budget usage counters seeded in the factory meta comment."""
    meta = parse_factory_meta(factory_block)
    return UsageTotals(
        tokens=_parse_non_negative_int(meta.get("tokens")),
        cost_usd=_parse_non_negative_float(meta.get("cost")),
        turns=_parse_non_negative_int(meta.get("turns")),
    )


def format_cost_usd(value: float) -> str:
    """Format a cumulative USD cost for meta persistence, trimming float noise."""
    return str(round(value, 6))


def render_budget_escalation(
    *,
    reason: str,
    total_tokens: int,
    total_cost_usd: float,
    turns_used: int,
) -> str:
    """Render a `## Budget Escalation` markdown section for a breached run."""
    return (
        "## Budget Escalation\n"
        "Execution halted because an execution budget cap was breached:\n"
        f"- **Reason:** {reason}\n"
        f"- **Cumulative Tokens:** {total_tokens:,}\n"
        f"- **Cumulative Cost (USD):** ${total_cost_usd:.2f}\n"
        f"- **Turns Completed:** {turns_used}"
    )


def render_diff_blast_radius_escalation(
    *,
    reason: str,
    details: str,
    max_chars: int = 4000,
) -> str:
    """Render a bounded `## Diff Blast-Radius Escalation` markdown section."""
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    reason_text = " ".join(reason.split()) or "Diff blast-radius limit exceeded"
    details_text = details.strip()
    body = (
        "## Diff Blast-Radius Escalation\n"
        "Execution halted because the post-build diff blast-radius guardrail failed:\n"
        f"- **Reason:** {reason_text}"
    )
    if details_text:
        body = f"{body}\n\n{details_text}"
    if len(body) <= max_chars:
        return body
    suffix = "\n... (truncated)"
    if max_chars <= len(suffix):
        return body[:max_chars]
    return body[: max_chars - len(suffix)].rstrip() + suffix


def strip_factory_findings(factory_block: str) -> str:
    """Remove the delimited findings section (including a dangling start marker) from a factory block."""
    cleaned = _remove_unfenced_matches(_FACTORY_FINDINGS_RE, factory_block)
    cleaned = _remove_unfenced_matches(_FACTORY_FINDINGS_START_RE, cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def replace_factory_findings(
    factory_block: str,
    findings_body: str,
    *,
    round_num: int,
    max_rounds: int,
) -> str:
    """Replace the delimited findings section in-place with `## Latest Review Findings (Round N/3)`."""
    base = strip_factory_findings(factory_block).strip()
    section = (
        f"{FACTORY_FINDINGS_START}\n"
        f"## Latest Review Findings (Round {round_num}/{max_rounds})\n"
        f"{findings_body.strip()}\n"
        f"{FACTORY_FINDINGS_END}"
    )
    return f"{base}\n\n{section}" if base else section


def format_dirty_files_block(
    dirty_files: Sequence[str],
    *,
    max_items: int = MAX_DIRTY_FILES_DISPLAY,
) -> str:
    """Render a capped fenced block of `git status --porcelain` lines.

    Args:
        dirty_files: Raw porcelain status lines, preserving status columns.
        max_items: Maximum number of lines to render before summarizing the rest.

    Returns:
        A fenced `text` block, or a fallback sentence when no files are listed.

    Raises:
        ValueError: If `max_items` is negative.
    """
    if max_items < 0:
        raise ValueError("max_items must be non-negative")
    if not dirty_files:
        return "No dirty files were reported."
    shown = list(dirty_files[:max_items])
    remaining = len(dirty_files) - len(shown)
    lines = [*shown]
    if remaining > 0:
        lines.append(f"... and {remaining} more")
    return "```text\n" + "\n".join(lines) + "\n```"


def replace_dirty_worktree_note(
    factory_block: str,
    *,
    dirty_files: Sequence[str],
    bounce_count: int,
    max_bounces: int,
    escalated: bool,
) -> str:
    """Replace the findings section with a dirty-worktree bounce or escalation note."""
    base = strip_factory_findings(factory_block).strip()
    dirty_block = format_dirty_files_block(dirty_files)
    if escalated:
        heading = "## Dirty Worktree Escalation"
        body = (
            f"The consecutive dirty-worktree bounce limit "
            f"({bounce_count}/{max_bounces}) was reached. Human intervention is "
            "required to resolve the recurring uncommitted files before this "
            f"issue can proceed.\n\n{dirty_block}"
        )
    else:
        heading = f"## Dirty Worktree Abort (Bounce {bounce_count}/{max_bounces})"
        body = (
            "The worktree was dirty before review. Commit or clean the "
            "uncommitted changes listed below before exiting this builder "
            f"stage.\n\n{dirty_block}"
        )
    section = f"{FACTORY_FINDINGS_START}\n{heading}\n{body}\n{FACTORY_FINDINGS_END}"
    return f"{base}\n\n{section}" if base else section


def extract_factory_findings(factory_block: str) -> str:
    """Return the content between the findings delimiters, without the markers."""
    match = _FACTORY_FINDINGS_RE.search(_mask_code_blocks(factory_block))
    if not match:
        return ""
    return factory_block[match.start(1) : match.end(1)].strip()


def extract_pr_review_section(pr_body: str) -> str:
    """Return the content between the managed PR review markers, without the markers."""
    match = _FACTORY_REVIEW_RE.search(_mask_code_blocks(pr_body))
    if not match:
        return ""
    return pr_body[match.start(1) : match.end(1)].strip()


def _sanitize_review_report(report: str) -> str:
    """Neutralize unfenced review markers inside a report so they cannot split the section."""
    spans = [
        (match.start(), match.end(), match.group(0))
        for match in _FACTORY_REVIEW_MARKER_RE.finditer(_mask_code_blocks(report))
    ]
    for start, end, marker in reversed(spans):
        escaped = (
            "<!-- factory:review:start (escaped) -->"
            if marker == FACTORY_REVIEW_START
            else "<!-- factory:review:end (escaped) -->"
        )
        report = f"{report[:start]}{escaped}{report[end:]}"
    return _neutralize_prose_hash_refs(report)


def render_pr_body_with_review(pr_body: str, review_report: str) -> str:
    """Splice `review_report` into the managed PR review section, preserving all other text.

    An existing managed section is replaced in place. When the body has no complete
    section, dangling start/end markers (and any text after a dangling start) are
    discarded before appending a fresh managed section, so stale review text or
    stray markers cannot linger. Any trailing dangling markers after an existing
    complete section are also cleaned up.
    """
    raw_report = review_report.strip()
    if not raw_report:
        raise ValueError("review_report must be non-empty")
    report = _sanitize_review_report(raw_report)
    section = f"{FACTORY_REVIEW_START}\n{report}\n{FACTORY_REVIEW_END}"

    masked = _mask_code_blocks(pr_body)
    match = _FACTORY_REVIEW_RE.search(masked)
    if match is not None:
        prefix = _remove_unfenced_matches(
            _FACTORY_REVIEW_END_RE, pr_body[: match.start()]
        )
        suffix = _remove_unfenced_matches(_FACTORY_REVIEW_RE, pr_body[match.end() :])
        suffix = _remove_unfenced_matches(_FACTORY_REVIEW_END_RE, suffix)
        dangling_suffix = _FACTORY_REVIEW_START_RE.search(_mask_code_blocks(suffix))
        if dangling_suffix is not None:
            suffix = suffix[: dangling_suffix.start()].rstrip()
        return f"{prefix}{section}{suffix}"

    # With no complete section every end marker is dangling; drop them so the
    # freshly appended section is the only review block.
    base = _remove_unfenced_matches(_FACTORY_REVIEW_END_RE, pr_body)
    masked = _mask_code_blocks(base)
    dangling = _FACTORY_REVIEW_START_RE.search(masked)
    base = base[: dangling.start()].rstrip() if dangling is not None else base
    if not base.strip():
        return section
    return f"{base.rstrip()}\n\n{section}\n"


def strip_pr_review_section(pr_body: str) -> str:
    """Remove the managed PR review section (and any dangling markers) from a PR body."""
    cleaned = _remove_unfenced_matches(_FACTORY_REVIEW_RE, pr_body)
    masked = _mask_code_blocks(cleaned)
    dangling = _FACTORY_REVIEW_START_RE.search(masked)
    if dangling is not None:
        cleaned = cleaned[: dangling.start()]
    cleaned = _remove_unfenced_matches(_FACTORY_REVIEW_END_RE, cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def extract_pr_description_section(pr_body: str) -> str:
    """Return the content between the managed PR description markers, without the markers."""
    match = _FACTORY_PR_DESCRIPTION_RE.search(_mask_code_blocks(pr_body))
    if not match:
        return ""
    return pr_body[match.start(1) : match.end(1)].strip()


def render_pr_description_section(description: str) -> str:
    """Wrap factory-managed PR description text in its managed markers."""
    clean = _neutralize_prose_hash_refs(description.strip())
    if not clean:
        raise ValueError("description must be non-empty")
    return f"{FACTORY_PR_DESCRIPTION_START}\n{clean}\n{FACTORY_PR_DESCRIPTION_END}"


def render_pr_body_with_managed_sections(
    pr_body: str,
    *,
    description: str,
    review_report: str | None = None,
) -> str:
    """Refresh the managed PR description (and optional review) sections in-place.

    Only content between the managed markers is replaced; every other byte of
    human-written text is preserved. Legacy bodies without description markers are
    left untouched (the review section is still spliced) to avoid duplicating the
    description on the next publish.
    """
    if not description.strip():
        raise ValueError("description must be non-empty")

    updated = pr_body
    match = _FACTORY_PR_DESCRIPTION_RE.search(_mask_code_blocks(updated))
    if match is not None:
        section = render_pr_description_section(description)
        updated = f"{updated[: match.start()]}{section}{updated[match.end() :]}"
    elif not updated.strip():
        updated = render_pr_description_section(description)

    if review_report is not None:
        updated = render_pr_body_with_review(updated, review_report)
    return updated


def clean_spec_block(factory_block: str) -> str:
    """Return the specification content with internal meta, findings, and banner removed."""
    return strip_attribution_banner(
        strip_factory_meta(strip_factory_findings(factory_block))
    ).strip()


def parse_review_round(meta: dict[str, str]) -> int:
    """Parse `review_round` from factory meta, defaulting to 0 on missing/non-numeric values."""
    raw = meta.get("review_round", "0") or "0"
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


MAX_BLOCKING_FINGERPRINTS = 20


@dataclass(frozen=True)
class BlockingFindingsSummary:
    """Compact summary of blocking findings for one review round."""

    count: int
    fingerprints: tuple[str, ...]


def _sanitize_blocking_fingerprint(fingerprint: str) -> str:
    """Strip meta delimiters and whitespace from a blocking finding fingerprint."""
    cleaned = re.sub(r"\s+", "", fingerprint)
    cleaned = cleaned.replace(",", "")
    return re.sub(r"-+>", "-", cleaned)


def format_blocking_findings_meta(summary: BlockingFindingsSummary) -> str:
    """Format a blocking findings summary for `factory:meta`, or empty to clear it."""
    if summary.count <= 0:
        return ""
    fingerprints: list[str] = []
    seen: set[str] = set()
    for fingerprint in summary.fingerprints:
        cleaned = _sanitize_blocking_fingerprint(fingerprint)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        fingerprints.append(cleaned)
        if len(fingerprints) >= MAX_BLOCKING_FINGERPRINTS:
            break
    if not fingerprints:
        return ""
    return f"{summary.count}:{','.join(fingerprints)}"


def parse_blocking_findings_meta(meta: dict[str, str]) -> BlockingFindingsSummary:
    """Parse `blocking_findings` from factory meta, returning an empty summary if malformed."""
    raw = (meta.get("blocking_findings") or "").strip()
    if not raw or ":" not in raw:
        return BlockingFindingsSummary(count=0, fingerprints=())
    count_raw, fingerprints_raw = raw.split(":", 1)
    try:
        count = int(count_raw)
    except (TypeError, ValueError):
        return BlockingFindingsSummary(count=0, fingerprints=())
    if count <= 0 or not fingerprints_raw.strip():
        return BlockingFindingsSummary(count=0, fingerprints=())
    parts = fingerprints_raw.split(",")
    if any(
        not part or any(char.isspace() for char in part) or "-->" in part
        for part in parts
    ):
        return BlockingFindingsSummary(count=0, fingerprints=())
    if count < len(parts):
        return BlockingFindingsSummary(count=0, fingerprints=())
    return BlockingFindingsSummary(count=count, fingerprints=tuple(parts))


class IssueComment(BaseModel):
    """A human comment, PR conversation comment, or PR review submission."""

    author: str = Field(default="unknown")
    body: str = Field(default="")
    created_at: str = Field(default="")
    kind: str = Field(default="issue_comment")
    review_state: str | None = Field(default=None)


def _gh_author_login(raw_author: object) -> str:
    """Extract a login from a `gh` author object, tolerating malformed payloads."""
    if isinstance(raw_author, dict):
        return str(raw_author.get("login") or "unknown")
    return str(raw_author) if raw_author else "unknown"


def _parse_feedback_comment(
    raw: object,
    *,
    kind: str,
    review_state: str | None = None,
    timestamp_field: str = "createdAt",
) -> IssueComment | None:
    """Parse one `gh pr view` comment/review entry, returning None when malformed.

    PR comments expose their time as `createdAt`; PR reviews use `submittedAt`.
    """
    if not isinstance(raw, dict):
        return None
    return IssueComment(
        author=_gh_author_login(raw.get("author")),
        body=str(raw.get("body") or ""),
        created_at=str(raw.get(timestamp_field) or raw.get("createdAt") or ""),
        kind=kind,
        review_state=review_state,
    )


class IssueBlocker(BaseModel):
    """Read-only reference to another GitHub Issue that blocks a task."""

    issue_number: int
    repo_slug: str | None = None
    state: str | None = None
    title: str = ""
    url: str = ""

    @field_validator("repo_slug")
    @classmethod
    def _normalize_repo_slug(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        return normalized or None

    @field_validator("state")
    @classmethod
    def _normalize_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        return normalized or None

    @property
    def canonical_key(self) -> tuple[str | None, int]:
        """Return the repository-scoped identity used to deduplicate blockers."""
        return (self.repo_slug, self.issue_number)

    @property
    def is_resolved(self) -> bool:
        """Return True only when the blocking issue is explicitly closed."""
        return self.state == "CLOSED"

    @property
    def ref(self) -> str:
        """Return the canonical `owner/repo#N` or `#N` reference string."""
        if self.repo_slug:
            return f"{self.repo_slug}#{self.issue_number}"
        return f"#{self.issue_number}"


def format_blocker_ref(
    blocker: IssueBlocker, *, current_repo_slug: str | None = None
) -> str:
    """Render a blocker as `#N` for the current repo or `owner/repo#N` otherwise."""
    if blocker.repo_slug is None or _normalized_repo_slug(
        blocker.repo_slug
    ) == _normalized_repo_slug(current_repo_slug):
        return f"#{blocker.issue_number}"
    return blocker.ref


def extract_repo_slug(url: str) -> str | None:
    """Extract a lowercased `owner/repo` slug from a GitHub or GHES URL."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    parts = parsed.path.removeprefix("/").split("/")
    if len(parts) >= 2 and parts[0] and parts[1]:
        return f"{parts[0]}/{parts[1]}".lower()
    return None


def _normalized_repo_slug(repo_slug: str | None) -> str | None:
    if not isinstance(repo_slug, str):
        return None
    normalized = repo_slug.strip().lower()
    return normalized or None


def _repo_slug_from_node(node: dict[str, Any]) -> str | None:
    """Resolve a blocker node's repository from its URL or nested repository object."""
    slug = extract_repo_slug(str(node.get("url") or ""))
    if slug:
        return slug

    repository = node.get("repository")
    if not isinstance(repository, dict):
        return None
    name_with_owner = repository.get("nameWithOwner")
    if isinstance(name_with_owner, str):
        slug = _normalized_repo_slug(name_with_owner)
        if slug:
            return slug

    owner = repository.get("owner")
    if isinstance(owner, dict):
        owner = owner.get("login")
    name = repository.get("name")
    if isinstance(owner, str) and isinstance(name, str):
        return _normalized_repo_slug(f"{owner}/{name}")
    return None


def _parse_native_blockers(
    data: dict[str, Any],
    *,
    task_repo_slug: str | None,
    issue_number: int,
) -> list[IssueBlocker]:
    """Parse native `gh` `blockedBy` payloads into canonical blockers."""
    raw = data.get("blockedBy")
    if isinstance(raw, dict):
        nodes: object = raw.get("nodes") or []
    elif isinstance(raw, list):
        nodes = raw
    else:
        nodes = []
    if not isinstance(nodes, list):
        return []

    blockers: list[IssueBlocker] = []
    seen: set[tuple[str | None, int]] = set()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        number = node.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            continue
        blocker = IssueBlocker(
            issue_number=number,
            repo_slug=_repo_slug_from_node(node) or task_repo_slug,
            state=node.get("state") if isinstance(node.get("state"), str) else None,
            title=str(node.get("title") or ""),
            url=str(node.get("url") or ""),
        )
        key = blocker.canonical_key
        if key == (task_repo_slug, issue_number) or key in seen:
            continue
        seen.add(key)
        blockers.append(blocker)
    return blockers


def resolve_open_blockers(
    tasks: Sequence[TaskContext],
    *,
    known_states: Mapping[tuple[str | None, int], str] | None = None,
) -> dict[tuple[str | None, int], list[IssueBlocker]]:
    """Return unresolved blockers per task using only in-memory task state.

    A blocker is unresolved when its effective state is `OPEN` or unknown;
    only an explicit `CLOSED` state resolves it. Returned copies carry the state
    resolved from the batch or `known_states` without mutating the input tasks.
    """
    number_counts = Counter(task.issue_number for task in tasks)
    state_index: dict[tuple[str | None, int], str] = {}
    for task in tasks:
        state = task.state.strip().upper()
        slug = extract_repo_slug(task.url)
        state_index[(slug, task.issue_number)] = state
        if number_counts[task.issue_number] == 1:
            state_index[(None, task.issue_number)] = state

    for (repo_slug, number), state in (known_states or {}).items():
        normalized_slug = _normalized_repo_slug(repo_slug)
        normalized_state = state.strip().upper() if isinstance(state, str) else ""
        if normalized_state:
            state_index[(normalized_slug, number)] = normalized_state

    unresolved: dict[tuple[str | None, int], list[IssueBlocker]] = {}
    for task in tasks:
        slug = extract_repo_slug(task.url)
        pending: list[IssueBlocker] = []
        for blocker in task.blocked_by:
            effective = blocker.state
            if effective is None:
                effective = state_index.get(blocker.canonical_key)
            if effective == "CLOSED":
                continue
            pending.append(
                blocker
                if blocker.state == effective
                else blocker.model_copy(update={"state": effective})
            )
        unresolved[(slug, task.issue_number)] = pending
    return unresolved


class TaskContext(BaseModel):
    """Stateful work item backed by a GitHub Issue."""

    issue_number: int
    title: str
    state: str = "OPEN"
    url: str = ""
    original_body: str = ""
    factory_block: str = ""
    labels: list[str] = Field(default_factory=list)
    comments: list[IssueComment] = Field(default_factory=list)
    branch: str = ""
    worktree_path: Path | None = None
    pr_url: str | None = None
    pr_body: str = ""
    pr_review_body: str = ""
    blocked_by: list[IssueBlocker] = Field(default_factory=list)

    def model_post_init(self, __context: object) -> None:
        if not self.branch:
            self.branch = f"factory/issue-{self.issue_number}"

    @property
    def current_stage(self) -> str | None:
        """Return the actionable stage determined by the issue's state and `factory:*` labels."""
        if self.state.upper() == "CLOSED":
            if LABEL_COMPLETED in self.labels:
                return None
            return "done"
        return resolve_stage_from_labels(self.labels)

    def stage_for_config(self, config: FactoryConfig | None) -> str | None:
        """Return the actionable stage using all flows declared in `config` (or PR defaults)."""
        if self.state.upper() == "CLOSED":
            if LABEL_COMPLETED in self.labels:
                return None
            return "done"
        actionable = config.actionable_stage_labels() if config is not None else None
        return resolve_stage_from_labels(self.labels, actionable_labels=actionable)

    @property
    def flow_label(self) -> str | None:
        """Return the explicit `flow:<name>` selector on this issue, if present."""
        return extract_flow_from_labels(self.labels)

    @classmethod
    def from_gh_json(
        cls, data: dict[str, Any], *, repo_slug: str | None = None
    ) -> TaskContext:
        """Construct a TaskContext from `gh issue view --json` output."""
        number = int(data["number"])
        state = str(data.get("state") or "OPEN").upper()
        raw_body = data.get("body") or ""
        orig_body, fac_block = split_issue_body(raw_body)
        task_repo_slug = _normalized_repo_slug(repo_slug) or extract_repo_slug(
            str(data.get("url") or "")
        )

        raw_labels = data.get("labels") or []
        labels = [
            lbl["name"] if isinstance(lbl, dict) else str(lbl) for lbl in raw_labels
        ]

        raw_comments = data.get("comments") or []
        comments: list[IssueComment] = []
        for c in raw_comments:
            if not isinstance(c, dict):
                continue
            author_obj = c.get("author") or {}
            author_login = (
                author_obj.get("login", "unknown")
                if isinstance(author_obj, dict)
                else str(author_obj)
            )
            comments.append(
                IssueComment(
                    author=author_login,
                    body=str(c.get("body") or ""),
                    created_at=str(c.get("createdAt") or ""),
                )
            )

        blocked_by = _parse_native_blockers(
            data, task_repo_slug=task_repo_slug, issue_number=number
        )

        return cls(
            issue_number=number,
            title=str(data.get("title") or ""),
            state=state,
            url=str(data.get("url") or ""),
            original_body=orig_body,
            factory_block=fac_block,
            labels=labels,
            comments=comments,
            blocked_by=blocked_by,
        )

    def merge_pr_feedback(
        self,
        comments_data: list[object],
        reviews_data: list[object],
    ) -> None:
        """Append PR comments and reviews, then sort all feedback chronologically."""
        for raw in comments_data:
            comment = _parse_feedback_comment(raw, kind="pr_comment")
            if comment is not None:
                self.comments.append(comment)
        for raw in reviews_data:
            state = raw.get("state") if isinstance(raw, dict) else None
            review = _parse_feedback_comment(
                raw,
                kind="pr_review",
                review_state=str(state) if state else None,
                timestamp_field="submittedAt",
            )
            if review is not None:
                self.comments.append(review)
        self.comments.sort(key=lambda comment: comment.created_at)


def split_issue_body(full_body: str) -> tuple[str, str]:
    """Split a GitHub Issue body into `(original_body, factory_block)`.

    Everything outside `<!-- factory:start --> ... <!-- factory:end -->` is preserved
    as `original_body`.
    """
    match = _FACTORY_BLOCK_RE.search(_mask_code_blocks(full_body))
    if not match:
        return full_body.strip(), ""

    factory_content = full_body[match.start(1) : match.end(1)].strip()
    before = full_body[: match.start()].rstrip()
    after = full_body[match.end() :].lstrip()
    if before and after:
        original = f"{before}\n\n{after}".strip()
    else:
        original = (before or after).strip()
    return original, factory_content


def render_issue_body(original_body: str, factory_block: str) -> str:
    """Combine `original_body` and `factory_block` using `<!-- factory:start/end -->` markers."""
    clean_orig = original_body.strip()
    clean_block = _neutralize_prose_hash_refs(factory_block.strip())
    if not clean_block:
        return clean_orig

    managed_section = f"{FACTORY_BLOCK_START}\n{clean_block}\n{FACTORY_BLOCK_END}"
    if not clean_orig:
        return managed_section
    return f"{clean_orig}\n\n{managed_section}\n"


def extract_flow_from_labels(labels: list[str]) -> str | None:
    """Return the flow name from a `flow:<name>` label, or None when absent."""
    for label in labels:
        if label.startswith(FLOW_LABEL_PREFIX):
            name = label.removeprefix(FLOW_LABEL_PREFIX).strip()
            if name:
                return name
    return None


def resolve_stage_from_labels(
    labels: list[str],
    *,
    actionable_labels: dict[str, str] | None = None,
) -> str | None:
    """Determine the active factory stage from a list of GitHub labels."""
    if LABEL_DONE in labels:
        return "done"
    lookup = (
        actionable_labels
        if actionable_labels is not None
        else ACTIONABLE_LABEL_TO_STAGE
    )
    for label, stage in lookup.items():
        if label in labels:
            return stage
    return None


def format_task_prompt_context(
    task: TaskContext,
    *,
    base_branch: str | None = None,
    base_ref: str | None = None,
) -> str:
    """Render the full GitHub Issue context (description, living spec, and human comments)."""
    lines: list[str] = [
        f"# GitHub Issue #{task.issue_number}: {task.title}",
    ]
    if task.url:
        lines.append(f"- **URL:** {task.url}")
    if task.pr_url:
        lines.append(f"- **PR URL:** {task.pr_url}")
    if task.labels:
        lines.append(f"- **Labels:** {', '.join(task.labels)}")
    lines.append(f"- **Target Branch:** `{task.branch}`")
    if base_branch and base_branch.strip():
        lines.append(f"- **Base Branch:** `{base_branch.strip()}`")
    if base_ref and base_ref.strip():
        lines.append(f"- **Base Ref:** `{base_ref.strip()}`")
    lines.append("")
    lines.append("## Original Issue Description")
    lines.append(task.original_body or "(empty)")
    lines.append("")

    if task.factory_block:
        lines.append("## Current Factory Specification / Status Block")
        lines.append(task.factory_block)
        lines.append("")

    if task.pr_review_body.strip():
        lines.append("## Latest PR Review Findings")
        lines.append(task.pr_review_body.strip())
        lines.append("")

    if task.comments:
        lines.append("## Human Comments (Chronological)")
        issue_idx = 0
        for comment in task.comments:
            if comment.kind == "pr_review":
                state = comment.review_state or "UNKNOWN"
                header = f"### PR Review by @{comment.author} ({state})"
                body = comment.body.strip() or "*(no review body provided)*"
            elif comment.kind == "pr_comment":
                header = f"### PR Comment by @{comment.author}"
                body = comment.body.strip()
            else:
                issue_idx += 1
                header = f"### Comment #{issue_idx} by @{comment.author}"
                body = comment.body.strip()
            if comment.created_at:
                header += f" ({comment.created_at})"
            lines.append(header)
            lines.append(body)
            lines.append("")

    return "\n".join(lines).strip()

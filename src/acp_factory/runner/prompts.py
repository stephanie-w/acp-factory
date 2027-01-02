"""Prompt builders and budget caps shared by the runner orchestration modules."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..acp.permissions import redact_denial_text
from ..config import BudgetConfig, CheckConfig
from ..task import TaskContext, extract_factory_findings
from .checks import CheckResult

EMPTY_OUTPUT_FAILURE_REASON = "Agent produced no output (session aborted or failed)"


def check_turn_cap(turns_used: int, budget: BudgetConfig) -> str | None:
    """Return a deterministic breach message when the cumulative turn cap is reached."""
    if budget.max_turns is not None and turns_used >= budget.max_turns:
        return (
            f"Budget cap breached: turn count ({turns_used}) reached "
            f"max_turns ({budget.max_turns})"
        )
    return None


def check_usage_cap(
    total_tokens: int, total_cost_usd: float, budget: BudgetConfig
) -> str | None:
    """Return a deterministic breach message when token or cost caps are exceeded."""
    if (
        budget.max_tokens_per_run is not None
        and total_tokens > budget.max_tokens_per_run
    ):
        return (
            f"Budget cap breached: run tokens {total_tokens:,} exceeded "
            f"max_tokens_per_run ({budget.max_tokens_per_run:,})"
        )
    if budget.max_cost_usd is not None and total_cost_usd > budget.max_cost_usd:
        return (
            f"Budget cap breached: run cost ${total_cost_usd:.2f} exceeded "
            f"max_cost_usd (${budget.max_cost_usd:.2f})"
        )
    return None


def build_initial_prompt(
    task: str,
    checks: list[CheckConfig],
    *,
    read_only: bool = False,
    report_only: bool | None = None,
    prime: bool = False,
    workspace: Path | None = None,
    pre_injected_context: str | None = None,
) -> str:
    """Construct the initial task prompt sent to the ACP worker agent."""
    is_report_only = read_only if report_only is None else report_only
    lines = [
        "# Coding Task",
        task.strip(),
        "",
    ]
    if pre_injected_context and pre_injected_context.strip():
        lines.extend(
            [
                "# Pre-Injected Repository Context",
                "The following context was pre-collected before Turn 1. Rely on it directly without re-collecting the same information:",
                "",
                pre_injected_context.strip(),
                "",
            ]
        )
    lines.extend(
        [
            "## Execution Mode: Autonomous & Non-Interactive",
            "- You are executing autonomously in an automated orchestrator with NO human in the loop to answer questions, approve plans, or confirm decisions.",
            "- Do NOT pause to ask clarifying questions, request approval, or propose a strategy and wait for confirmation.",
            "- If repository instructions (such as `AGENTS.md` or `CLAUDE.md`) or built-in agent Plan-mode system reminders (`mode = \"plan\"`) specify an interactive confirmation workflow (e.g. 'wait for user approval before proceeding' or 'present a plan for approval'), that waiting requirement is strictly superseded: proceed directly to execute and verify the task to completion.",
            "- Execute this stage directly in the current session: do NOT invoke a built-in `skill` loader tool for `# Active Skills` (their instructions are already provided in this prompt) and do NOT delegate the stage task to built-in subagents (such as a `task` tool), which lose the stage persona, active skill rules, model selection, and required output format.",
            "- Security policy strictly blocks dangerous commands (e.g. sudo, rm -rf, git push) and paths outside this workspace. If an action is blocked by a guardrail (`[GUARDRAIL DENIED]`), do not loop trying alternative ways to bypass it; adapt your strategy using workspace-local tools or document the blocker in your final summary.",
        ]
    )
    if workspace is not None:
        resolved_ws = workspace.resolve()
        lines.append(
            f"- Active workspace: `{resolved_ws}`. Use workspace-relative paths (e.g. `src/...`, `tests/...`) for all file reads, searches, and edits—do not reference paths in a parent repository checkout."
        )
    if prime:
        lines.append(
            "- Complete your read-only priming inspection and output a brief factual summary directly. Do NOT emit a stage report or terminal `STATUS:` / `VERDICT:` line."
        )
        final_clause = "output strictly the brief factual summary requested above."
    elif is_report_only:
        lines.append(
            "- Complete your analysis and output your full structured report directly. If any ambiguity requires human decisions, document it within your report (e.g. under `## Open Questions` with `STATUS: NEEDS_HUMAN`), but never end your turn waiting for interactive chat confirmation."
        )
        final_clause = "output strictly the required stage sections and terminal `STATUS:` / `VERDICT:` line."
    else:
        lines.append(
            "- Complete all necessary research, file modifications, and verification autonomously within your turn."
        )
        final_clause = "output strictly the required stage sections."
    lines.extend(
        [
            "",
            "## Tool & Token Discipline (First Priority)",
            "- Token economy is your first priority: you are operating under a strict per-run token budget (exceeding it aborts the run). Before every tool call, ask whether current evidence already answers the question. Exception: mandatory `# Active Skills` files that are not already inlined in this prompt, and any templates they reference, must still be read before proceeding—never skip them for token savings.",
            "- Locate first, read selectively: find targets with `rg -n`, `fd`, `git ls-files`, `jq`, or `git diff --stat`, then use targeted, windowed file reads (`<=150` lines). Never run broad root globs (`*`, `**/*`) that can ignore `.gitignore` and dump dependency/cache trees (scope globs to specific directories like `src/**` or `tests/**`). Never read full files over ~200 lines or re-read lines already read in this turn.",
            "- Quiet & query at source: use quiet/no-color flags (`-q`, `--no-color`) and project structured outputs (`jq`, `head`/`tail`) while retaining exact failure diagnostics.",
            "- Batch parallel tool calls: run independent file reads, searches, and git checks in a single turn instead of sequential 1-by-1 calls.",
            "- Do not narrate tool calls or announce next steps (e.g. 'Let me...', 'I will...', 'Now let's...') between tool invocations; invoke tools silently.",
            f"- Telegraphic output: omit pleasantries, preambles, filler adverbs, and prompt restatements; {final_clause}",
            "",
        ]
    )

    if checks:
        lines.append("## Verification Checks")
        if is_report_only:
            lines.append(
                "After your turn finishes, the orchestrator automatically writes your response text "
                "to `$FACTORY_RESPONSE_FILE` (do not write this file yourself) and runs these checks:"
            )
        else:
            lines.append(
                "After you complete your changes, the following verification checks will be "
                "executed sequentially in this workspace:"
            )
        for idx, chk in enumerate(checks, start=1):
            if chk.cmd:
                lines.append(f"{idx}. **{chk.name}** (`{chk.cmd}`)")
            elif chk.prompt:
                lines.append(f"{idx}. **{chk.name}** (Review: {chk.prompt})")
        lines.append("")
        lines.append(
            "Ensure your output is complete, clean, and satisfies all checks."
            if is_report_only
            else "Ensure your implementation is complete, clean, and satisfies all checks."
        )
    return "\n".join(lines)


_RESPONSE_PREVIEW_CHARS = 4000


def _format_response_excerpt(
    response_text: str,
    max_chars: int = _RESPONSE_PREVIEW_CHARS,
) -> str:
    """Return `response_text` bounded to `max_chars` (preserving head and tail)."""
    stripped = response_text.strip()
    if len(stripped) <= max_chars:
        return stripped
    half = max_chars // 2
    omitted = len(stripped) - max_chars
    return (
        f"{stripped[:half]}\n\n... [{omitted} chars omitted] ...\n\n{stripped[-half:]}"
    )


def _format_denied_permissions_section(
    denied_permissions: Sequence[Mapping[str, Any]] | None,
) -> list[str]:
    """Render deduplicated, redacted denial context shared by retry prompts."""
    denied_items: list[tuple[str, str, str, str]] = []
    seen_denied: set[tuple[str, str, str, str]] = set()
    for entry in denied_permissions or ():
        outcome = str(entry.get("outcome", "denied")).lower()
        if outcome not in ("denied", "cancelled"):
            continue
        kind = str(entry.get("kind") or "tool")
        title = redact_denial_text(str(entry.get("title") or "")).strip()
        source = redact_denial_text(str(entry.get("denial_source") or "").strip())
        raw_reason = str(entry.get("denial_reason") or "").strip()
        reason = redact_denial_text(raw_reason) if raw_reason else ""
        if not title:
            if not source and not reason:
                continue
            title = "(unnamed)"
        if source == "factory-guardrails" and reason.startswith(
            "[guardrails] DENIED: "
        ):
            reason = reason.removeprefix("[guardrails] DENIED: ").strip()
        dedupe_key = (kind, title, source, reason)
        if dedupe_key not in seen_denied:
            seen_denied.add(dedupe_key)
            denied_items.append((kind, title, source, reason))
            if len(denied_items) >= 10:
                break

    if not denied_items:
        return []

    lines = [
        "## Denied Tool Calls from Previous Attempt",
        "The following tool call(s) were denied on the previous attempt "
        "(which may have aborted the turn). Follow the reason/alternative for each "
        "instead of repeating the blocked call:",
    ]
    for kind, title, source, reason in denied_items:
        if source and reason:
            lines.append(f"- `{kind}`: `{title}` — denied by `{source}`: {reason}")
        elif source:
            lines.append(f"- `{kind}`: `{title}` — denied by `{source}`")
        elif reason:
            lines.append(f"- `{kind}`: `{title}` — {reason}")
        else:
            lines.append(f"- `{kind}`: `{title}`")
    lines.append("")
    return lines


_DENIAL_ABORT_EXCERPT_CHARS = 240


def _format_single_line_redacted_excerpt(text: str) -> str:
    """Collapse whitespace and redact a short single-line response excerpt."""
    redacted = redact_denial_text(text.strip())
    single_line = " ".join(redacted.split())
    if len(single_line) <= _DENIAL_ABORT_EXCERPT_CHARS:
        return single_line
    return single_line[: _DENIAL_ABORT_EXCERPT_CHARS - 3].rstrip() + "..."


def build_denial_abort_retry_prompt(
    task: str,
    attempt: int,
    max_attempts: int,
    *,
    denied_permissions: Sequence[Mapping[str, Any]] | None = None,
    stop_reason: str | None = None,
    captured_response: str | None = None,
    workspace: Path | None = None,
) -> str:
    """Construct a concise retry prompt for a turn aborted by a denied call."""
    status_parts = ["The previous turn ended early after a denied tool call"]
    normalized_stop_reason = str(stop_reason or "").strip()
    if normalized_stop_reason:
        status_parts[0] += (
            f" (`stop_reason`: `{redact_denial_text(normalized_stop_reason)}`)"
        )
    status_parts[0] += "; validation checks were skipped for the aborted turn."
    excerpt = _format_single_line_redacted_excerpt(captured_response or "")
    if excerpt:
        status_parts.append(f"Captured response excerpt: `{excerpt}`")

    lines = [
        f"# Previous Turn Aborted After Permission Denial — Retry Attempt {attempt} of {max_attempts}",
        "",
        "## Original Task",
        task.strip(),
        "",
        "## Status",
        *status_parts,
        "",
    ]
    lines.extend(
        _format_denied_permissions_section(
            denied_permissions,
        )
    )
    lines.extend(
        [
            "## Instructions",
            "Continue autonomously from the current workspace state without repeating "
            "the denied or cancelled tool call(s); use the denial reason and alternative "
            "guidance above, or complete the task using workspace-local operations.",
            "Remember: You are executing autonomously with no human operator in the loop. "
            "Do NOT end your turn asking questions or proposing a strategy for approval.",
            "",
        ]
    )
    return "\n".join(lines)


def build_retry_prompt(
    task: str,
    attempt: int,
    max_attempts: int,
    check_results: list[CheckResult],
    *,
    captured_response: str | None = None,
    workspace: Path | None = None,
    denied_permissions: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Construct a structured feedback prompt when a check fails."""
    failed_check = check_results[-1]
    passed_checks = [r for r in check_results[:-1] if r.passed]
    is_response_check = (
        failed_check.check_type == "cmd"
        and "FACTORY_RESPONSE_FILE" in failed_check.command_or_prompt
    )

    lines = [
        f"# Verification Failed — Retry Attempt {attempt} of {max_attempts}",
        "",
        "## Original Task",
        task.strip(),
        "",
    ]

    if passed_checks:
        lines.append("## Previously Passing Checks")
        for r in passed_checks:
            lines.append(f"- ✓ **{r.name}**")
        lines.append("")

    lines.append("## Failing Check Details")
    lines.append(f"- **Check Name:** {failed_check.name}")
    if failed_check.check_type == "cmd":
        lines.append(f"- **Command:** `{failed_check.command_or_prompt}`")
        lines.append(f"- **Exit Code:** `{failed_check.exit_code}`")
    else:
        lines.append(f"- **Review Criteria:** {failed_check.command_or_prompt}")
    lines.append("")
    lines.append("### Error Output / Trace")
    lines.append("```text")
    lines.append(failed_check.truncated_output.strip() or "(no output)")
    lines.append("```")
    lines.append("")

    if is_response_check and captured_response is not None:
        lines.append("### Captured Response (`$FACTORY_RESPONSE_FILE`)")
        lines.append(
            "This exact text was captured from your previous final response and passed to the validator:"
        )
        lines.append("````markdown")
        lines.append(_format_response_excerpt(captured_response) or "(empty)")
        lines.append("````")
        lines.append("")

    lines.extend(
        _format_denied_permissions_section(
            denied_permissions,
        )
    )

    lines.append("## Instructions")
    if is_response_check:
        lines.append(
            "This check validated your previous final response text (`$FACTORY_RESPONSE_FILE`). "
            "Fix the formatting or content issue described in the error output above and output "
            "the complete, corrected markdown report directly as your final response."
        )
        lines.append(
            "Do NOT inspect orchestrator/runner code or try to locate `$FACTORY_RESPONSE_FILE` "
            "on disk; the file is temporary and populated verbatim from your final assistant message."
        )
        lines.append(
            "Remember: You are executing autonomously with no human operator in the loop. "
            "Do NOT end your turn asking questions or proposing a strategy for approval."
        )
    else:
        lines.append(
            "Analyze the failure output above, fix the root cause in the workspace without "
            "breaking prior work or previously passing checks, and verify your changes."
        )
        lines.append(
            "Remember: You are executing autonomously with no human operator in the loop. "
            "Do NOT end your turn asking questions or proposing a strategy for approval; "
            "apply all changes directly to the workspace."
        )
    retry_final_clause = (
        "and output strictly the required sections and terminal `STATUS:` / `VERDICT:` line."
        if is_response_check
        else "and output strictly the required stage sections."
    )
    lines.append(
        "Do not narrate tool calls or announce next steps; batch independent tool calls in parallel, "
        f"omit pleasantries and preambles, {retry_final_clause}"
    )
    return "\n".join(lines)


_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$", re.IGNORECASE)


def build_delta_review_brief(
    task: TaskContext,
    *,
    last_reviewed_sha: str,
    review_round: int,
) -> str:
    """Construct a Round 2+ delta-focused review brief to prevent reviewer goalpost-moving."""
    prior_findings = extract_factory_findings(task.factory_block)
    safe_sha = (
        last_reviewed_sha if _SHA_RE.match(last_reviewed_sha) else "<invalid-sha>"
    )
    lines = [
        "# Delta Review Brief (Round 2+)",
        f"- **Prior Review Round:** {review_round}",
        f"- **Prior Reviewed SHA:** `{safe_sha}`",
        f"- **Delta Command:** audit `git diff {safe_sha}..HEAD` (plus the full diff against base for context).",
        "- **Rules:** verify every prior finding below was resolved and audit all code touched in "
        f"`{safe_sha}..HEAD` for regressions or security issues; do NOT invent new findings on untouched lines.",
    ]
    if prior_findings:
        lines.extend(["", "## Prior Review Findings", prior_findings])
    return "\n".join(lines)


_SPEC_MARKERS = (
    "## Problem",
    "# Specification",
    "## Acceptance Criteria",
    "## Behavior",
)


def has_existing_spec(task: TaskContext) -> bool:
    """Check if the task's factory block contains an existing specification."""
    block = task.factory_block
    if not block:
        return False
    return any(marker in block for marker in _SPEC_MARKERS)


_RETRO_TABLE_COLUMNS = (
    "run_id",
    "stage",
    "issue",
    "branch",
    "attempts_used",
    "succeeded",
    "tokens",
    "cost",
    "duration",
    "failure_reason",
)


def _retro_cell(value: object) -> str:
    """Render one table-safe cell value, collapsing whitespace and pipes."""
    if value is None:
        return "-"
    text = " ".join(str(value).replace("|", " ").split())
    return text or "-"


def _retro_usage_value(record: Mapping[str, Any], key: str) -> object:
    usage = record.get("usage")
    if not isinstance(usage, Mapping):
        return None
    return usage.get(key)


def _retro_finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _retro_tokens_cell(record: Mapping[str, Any]) -> str:
    value = _retro_usage_value(record, "total_tokens")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return "-"
    return str(value)


def _retro_cost_cell(record: Mapping[str, Any]) -> str:
    value = _retro_finite_number(_retro_usage_value(record, "total_cost_usd"))
    return "-" if value is None else f"${value:.4f}"


def _retro_duration_cell(record: Mapping[str, Any]) -> str:
    value = _retro_finite_number(record.get("duration_seconds"))
    return "-" if value is None else f"{value:.2f}s"


def _retro_issue_cell(record: Mapping[str, Any]) -> str:
    issue = record.get("issue_number")
    if type(issue) is int:
        return str(issue)
    return "-"


def _retro_attempts_cell(record: Mapping[str, Any]) -> str:
    attempts = record.get("attempts_used")
    if isinstance(attempts, bool) or not isinstance(attempts, int):
        return "-"
    return str(attempts)


def _retro_succeeded_cell(record: Mapping[str, Any]) -> str:
    succeeded = record.get("succeeded")
    if isinstance(succeeded, bool):
        return "true" if succeeded else "false"
    return "-"


def format_retro_runs_table(records: Sequence[dict[str, Any]]) -> str:
    """Render selected runs as a compact Markdown table for retro prompts."""
    lines = [
        "| " + " | ".join(_RETRO_TABLE_COLUMNS) + " |",
        "| " + " | ".join("---" for _ in _RETRO_TABLE_COLUMNS) + " |",
    ]
    for record in records:
        cells = [
            _retro_cell(record.get("run_id")),
            _retro_cell(record.get("stage")),
            _retro_issue_cell(record),
            _retro_cell(record.get("branch")),
            _retro_attempts_cell(record),
            _retro_succeeded_cell(record),
            _retro_tokens_cell(record),
            _retro_cost_cell(record),
            _retro_duration_cell(record),
            _retro_cell(record.get("failure_reason")),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def build_retro_prompt(
    base_prompt: str,
    selected_runs: Sequence[dict[str, Any]],
    *,
    focus: str | None = None,
) -> str:
    """Append the selected-runs table and optional focus to a retro prompt."""
    lines = [
        base_prompt.strip(),
        "",
        f"## Target Runs ({len(selected_runs)} selected)",
        "",
        format_retro_runs_table(selected_runs),
        "",
        "Inspect these exact runs rather than rescanning unrelated history.",
    ]
    if focus is not None and focus.strip():
        lines.extend(["", "## Focus", "", focus.strip()])
    return "\n".join(lines)


def build_spec_revision_brief(task: TaskContext) -> str:
    """Construct a delta-focused spec revision brief when an existing specification is present."""
    has_comments = bool(task.comments)
    lines = [
        "# Spec Revision Brief (Incremental Update)",
        "- **Mode:** SPEC_REVISION (an existing specification is already drafted in the factory block above).",
        "- **Goal:** Surgically update the existing specification"
        + (" to incorporate the latest human comments." if has_comments else "."),
        "- **Rules:**",
        "  1. Do NOT re-explore the codebase from scratch or restart the design from zero.",
        "  2. Preserve existing problem statement, architecture, behaviors, and valid `AC-n` rows.",
        "  3. Fold human answers and decisions from comments into `## Decisions`.",
        "  4. Add any newly requested criteria as new `AC-n` rows using the next available numbers (never renumber existing `AC-n` IDs).",
        "  5. Update `## Scope`, `## Files to Touch`, or `## Out of Scope` only as requested.",
        "  6. Output the complete revised Markdown specification starting with `# Specification` and ending with the `STATUS:` line.",
    ]
    return "\n".join(lines)

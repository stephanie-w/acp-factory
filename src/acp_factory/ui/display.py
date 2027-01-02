"""Rich panels, spinners, and log formatting for acp-factory."""

from __future__ import annotations

import re
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING

from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

if TYPE_CHECKING:
    from ..config import FactoryConfig
    from ..github import DryRunPlan
    from ..history import IssueLifecycleSummary
    from ..runner.artifacts import BranchRunOutcome
    from ..runner.checks import CheckResult


console = Console(highlight=False)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _sanitize_terminal_text(value: str) -> str:
    """Strip C0/C1 terminal control characters (including ANSI/OSC escapes)."""
    return _CONTROL_CHARS_RE.sub("", value)


def _safe_markup(value: str) -> str:
    """Sanitize terminal control characters and escape Rich markup brackets."""
    return escape(_sanitize_terminal_text(value))


def _branch_status_line(
    name: str,
    *,
    succeeded: bool,
    attempts_used: int,
    failure_reason: str | None = None,
) -> str:
    """Format the shared single-line pass/fail status for a completed stage branch."""
    prefix = _safe_markup(f"[{name}]")
    attempts = f"{attempts_used} attempt{'' if attempts_used == 1 else 's'}"
    if succeeded:
        line = f"[bold green]{prefix} ✓ passed[/bold green] ({attempts})"
    else:
        line = f"[bold red]{prefix} ✗ failed[/bold red] ({attempts})"
    if failure_reason:
        line += f": {_safe_markup(failure_reason)}"
    return line


_STATUS_LINE_RE = re.compile(r"(?m)^STATUS:\s*([A-Z][A-Z0-9_]*)\b")
_RISK_LINE_RE = re.compile(r"(?m)^###\s+Risk Classification:\s*(.+?)\s*$")
_FINDINGS_COUNT_RE = re.compile(r"(?m)^-\s+\*\*Findings Count\*\*:\s*(.+?)\s*$")
_FINDINGS_HEADING_RE = re.compile(r"(?m)^###\s+(?:Security\s+)?Findings\s*$")
_SECTION_BOUNDARY_RE = re.compile(r"(?m)^(?:###\s+|STATUS:\s*)")


def _extract_status_token(response_text: str) -> str | None:
    """Return the final line-anchored `STATUS: <TOKEN>` value, if present."""
    matches = _STATUS_LINE_RE.findall(response_text)
    return matches[-1] if matches else None


def _extract_branch_review_summary(response_text: str) -> str | None:
    """Extract verdict, risk/counts, and findings from a structured review report.

    Returns ``None`` when ``response_text`` does not look like a structured
    review/security report so callers can fall back to generic truncation.
    """
    status = _extract_status_token(response_text)
    findings_match = _FINDINGS_HEADING_RE.search(response_text)
    risk_match = _RISK_LINE_RE.search(response_text)
    count_match = _FINDINGS_COUNT_RE.search(response_text)
    if findings_match is None and risk_match is None and count_match is None:
        return None

    header_parts: list[str] = []
    if status is not None:
        header_parts.append(f"Status: {status}")

    if risk_match is not None:
        header_parts.append(f"Risk: {risk_match.group(1).strip()}")

    if count_match is not None:
        header_parts.append(f"Findings: {count_match.group(1).strip()}")

    lines: list[str] = []
    if header_parts:
        lines.append(" | ".join(header_parts))

    if findings_match is not None:
        section_start = findings_match.end()
        tail = response_text[section_start:]
        boundary = _SECTION_BOUNDARY_RE.search(tail)
        raw_section = tail[: boundary.start()] if boundary is not None else tail
        section_body = raw_section.strip()
        if not section_body or section_body.casefold() in {
            "- none.",
            "- none",
            "none",
            "none.",
        }:
            if count_match is None:
                lines.append("Findings: None")
        else:
            if lines:
                lines.append("")
            lines.append(findings_match.group(0).strip())
            lines.append(section_body)

    if not lines:
        return None

    sanitized = [
        _sanitize_terminal_text(line) for line in "\n".join(lines).splitlines()
    ]
    return "\n".join(sanitized).strip()


class FactoryDisplay:
    """Renders structured Rich terminal UI for the acp-factory orchestration loop."""

    def __init__(
        self, custom_console: Console | None = None, *, quiet: bool = False
    ) -> None:
        self.console = custom_console or console
        self.quiet = quiet

    def show_run_header(
        self,
        config: FactoryConfig,
        workspace: Path,
        worktree_branch: str | None = None,
        *,
        repo_slug: str | None = None,
        issue_number: int | None = None,
        issue_title: str | None = None,
    ) -> None:
        """Display the initial run configuration summary panel."""
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold cyan", justify="right")
        grid.add_column()

        if repo_slug:
            grid.add_row(
                "Repository:",
                f"[bold magenta]{_safe_markup(repo_slug)}[/bold magenta]",
            )
        if issue_number is not None:
            title_suffix = f" — {_safe_markup(issue_title)}" if issue_title else ""
            grid.add_row(
                "Issue:",
                f"[bold yellow]#{issue_number}[/bold yellow][bold]{title_suffix}[/bold]",
            )
        if config.active_stage:
            stage_style = (
                "bold blue" if config.active_stage == "review" else "bold green"
            )
            ro_tag = " [yellow][read-only][/yellow]" if config.agent.read_only else ""
            grid.add_row(
                "Stage:",
                f"[{stage_style}]{_safe_markup(config.active_stage)}[/{stage_style}]{ro_tag}",
            )
        if config.dry_run:
            grid.add_row(
                "Dry Run:",
                "[bold yellow]YES (no automatic GitHub writes; commands printed for human)[/bold yellow]",
            )
        if worktree_branch:
            grid.add_row(
                "Worktree Branch:",
                f"[magenta]{_safe_markup(worktree_branch)}[/magenta]",
            )

        grid.add_row("Workspace:", Text(str(workspace)))

        agent_desc = (
            _safe_markup(" ".join(config.agent.command))
            if config.agent.command
            else f"{_safe_markup(config.agent.name)} (via acpterm)"
        )
        if config.agent.model:
            agent_desc += f" [dim](model: {_safe_markup(config.agent.model)})[/dim]"
        if config.agent.mode:
            agent_desc += f" [dim](mode: {_safe_markup(config.agent.mode)})[/dim]"
        if config.agent.thought_level:
            agent_desc += f" [dim](thought_level: {_safe_markup(config.agent.thought_level)})[/dim]"
        if config.agent.read_only and not config.active_stage:
            agent_desc += " [yellow][read-only][/yellow]"

        grid.add_row("Agent:", agent_desc)
        if config.agent.persona:
            grid.add_row("Persona:", Text(config.agent.persona))
        if config.agent.skills:
            grid.add_row("Skills:", Text(", ".join(config.agent.skills)))
        grid.add_row("Max Attempts:", str(config.retry.max_attempts))
        grid.add_row("Setup Steps:", str(len(config.setup)))
        grid.add_row("Checks:", str(len(config.checks)))
        task_text = config.task.strip()
        grid.add_row("Task:", Text(task_text) if task_text else "[dim](none)[/dim]")

        self.console.print(
            Panel(
                grid,
                title="[bold white]acp-factory[/bold white]",
                border_style="cyan",
                expand=False,
            )
        )

    def show_phase_banner(self, title: str, style: str = "cyan") -> None:
        """Print a horizontal rule announcing a workflow phase."""
        self.console.print()
        self.console.print(Rule(f"[bold {style}]{title}[/bold {style}]", style=style))

    def show_attempt_banner(
        self,
        attempt: int,
        max_attempts: int,
        context: str | None = None,
    ) -> None:
        """Print a banner for the current agent attempt."""
        self.console.print()
        tag = f" ({context})" if context else ""
        self.console.print(
            Rule(
                f"[bold yellow]Worker Attempt {attempt} / {max_attempts}{tag}[/bold yellow]",
                style="yellow",
            )
        )

    def show_setup_step(
        self, cmd: str, passed: bool, duration: float, output: str = ""
    ) -> None:
        """Display the result of a pre-setup shell command."""
        status_icon = (
            "[bold green]✓[/bold green]" if passed else "[bold red]✗[/bold red]"
        )
        self.console.print(
            f"  {status_icon} [bold]{_safe_markup(cmd)}[/bold] [dim]({duration:.2f}s)[/dim]"
        )
        if not passed and output.strip():
            self.console.print(
                Panel(
                    Text(output.strip()),
                    title="[bold red]Setup Command Failed[/bold red]",
                    border_style="red",
                )
            )

    def show_check_result(self, result: CheckResult) -> None:
        """Render a pass/fail panel or status line for a single validation check."""
        kind_badge = (
            "[dim cyan][review][/dim cyan]"
            if result.check_type == "prompt"
            else "[dim blue][cmd][/dim blue]"
        )
        safe_name = _safe_markup(result.name)
        if result.passed:
            self.console.print(
                f"  [bold green]✓ PASS[/bold green] {kind_badge} [bold]{safe_name}[/bold] "
                f"[dim]({result.duration_seconds:.2f}s)[/dim]"
            )
            return

        self.console.print(
            f"  [bold red]✗ FAIL[/bold red] {kind_badge} [bold]{safe_name}[/bold] "
            f"[dim](exit={result.exit_code}, {result.duration_seconds:.2f}s)[/dim]"
        )
        body = result.truncated_output.strip() or "(no output captured)"
        self.console.print(
            Panel(
                Text(body),
                title=f"[bold red]Check Failed: {safe_name}[/bold red]",
                subtitle=f"[dim]{_safe_markup(result.command_or_prompt)}[/dim]",
                border_style="red",
            )
        )

    def show_final_summary(
        self,
        *,
        succeeded: bool,
        attempts_used: int,
        max_attempts: int,
        total_duration: float,
        kept_worktree_path: Path | None = None,
        failure_reason: str | None = None,
        report_path: Path | None = None,
        build_notes_path: Path | None = None,
        retro_report_path: Path | None = None,
        failure_kind: str | None = None,
    ) -> None:
        """Display the final outcome panel at the end of the factory run."""
        self.console.print()
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold", justify="right")
        grid.add_column()

        deferred_kind = str(failure_kind) if failure_kind is not None else None
        deferred = not succeeded and deferred_kind in (
            "rate_limited",
            "quota_exhausted",
        )
        if succeeded:
            status_text = "[bold green]SUCCESS (All Checks Passed)[/bold green]"
        elif deferred:
            label = (
                "DEFERRED (Provider Rate Limit)"
                if deferred_kind == "rate_limited"
                else "DEFERRED (Provider Quota Exhausted)"
            )
            status_text = f"[bold yellow]{label}[/bold yellow]"
        else:
            status_text = "[bold red]FAILED[/bold red]"
        grid.add_row("Status:", status_text)
        grid.add_row("Attempts:", f"{attempts_used} / {max_attempts}")
        grid.add_row("Total Time:", f"{total_duration:.2f}s")
        if failure_reason:
            reason_style = "yellow" if deferred else "red"
            grid.add_row(
                "Reason:",
                f"[{reason_style}]{_safe_markup(failure_reason)}[/{reason_style}]",
            )
        if kept_worktree_path:
            grid.add_row("Worktree Saved:", f"[yellow]{kept_worktree_path}[/yellow]")
        if report_path:
            grid.add_row("Report:", f"[cyan]{report_path}[/cyan]")
        if build_notes_path:
            grid.add_row("Build Notes:", f"[cyan]{build_notes_path}[/cyan]")
        if retro_report_path:
            grid.add_row("Retro Report:", f"[cyan]{retro_report_path}[/cyan]")

        if succeeded:
            border = "green"
            title = "[bold green]Factory Run Complete[/bold green]"
        elif deferred:
            border = "yellow"
            title = "[bold yellow]Factory Run Deferred[/bold yellow]"
        else:
            border = "red"
            title = "[bold red]Factory Run Failed[/bold red]"
        self.console.print(Panel(grid, title=title, border_style=border, expand=False))

    def show_issue_lifecycle_summary(self, summary: IssueLifecycleSummary) -> None:
        """Render per-stage and cumulative issue lifecycle statistics."""
        self.console.print()
        if summary.source == "meta":
            grid = Table.grid(padding=(0, 2))
            grid.add_column(style="bold", justify="right")
            grid.add_column()
            grid.add_row("Turns:", str(summary.total_turns))
            grid.add_row(
                "Tokens:",
                f"{summary.total_tokens:,}" if summary.telemetry_available else "-",
            )
            grid.add_row(
                "Cost:",
                f"${summary.total_cost_usd:.4f}"
                if summary.telemetry_available
                else "-",
            )
            grid.add_row(
                "Note:",
                "[dim]Local run history was unavailable; totals come from issue metadata.[/dim]",
            )
            self.console.print(
                Panel(
                    grid,
                    title=(
                        f"[bold cyan]Issue #{summary.issue_number} Lifecycle Summary "
                        "(from issue metadata)[/bold cyan]"
                    ),
                    border_style="cyan",
                    expand=False,
                )
            )
            return

        show_skills = bool(summary.used_skills)
        table = Table(
            title=f"[bold]Issue #{summary.issue_number} Lifecycle Summary[/bold]",
            header_style="bold cyan",
        )
        table.add_column("Stage")
        table.add_column("Runs", justify="right")
        table.add_column("Attempts", justify="right")
        table.add_column("Duration", justify="right")
        table.add_column("Turns", justify="right")
        table.add_column("Tokens", justify="right")
        table.add_column("Cost", justify="right")
        if show_skills:
            table.add_column("Skills")

        last_index = len(summary.stages) - 1
        for index, stage in enumerate(summary.stages):
            tokens_cell = f"{stage.tokens:,}" if stage.telemetry_available else "-"
            cost_cell = f"${stage.cost_usd:.4f}" if stage.telemetry_available else "-"
            row: list[str | Text] = [
                Text(_sanitize_terminal_text(stage.stage)),
                str(stage.runs),
                str(stage.attempts),
                f"{stage.duration_seconds:.1f}s",
                str(stage.turns),
                tokens_cell,
                cost_cell,
            ]
            if show_skills:
                skills_text = (
                    ", ".join(_sanitize_terminal_text(s) for s in stage.used_skills)
                    or "-"
                )
                row.append(Text(skills_text))
            table.add_row(*row, end_section=index == last_index)

        total_row: list[str | Text] = [
            "[bold]Total[/bold]",
            f"[bold]{summary.total_runs}[/bold]",
            f"[bold]{summary.total_attempts}[/bold]",
            f"[bold]{summary.total_duration_seconds:.1f}s[/bold]",
            f"[bold]{summary.total_turns}[/bold]",
            (
                f"[bold]{summary.total_tokens:,}[/bold]"
                if summary.telemetry_available
                else "[bold]-[/bold]"
            ),
            (
                f"[bold]${summary.total_cost_usd:.4f}[/bold]"
                if summary.telemetry_available
                else "[bold]-[/bold]"
            ),
        ]
        if show_skills:
            total_skills = ", ".join(
                _sanitize_terminal_text(s) for s in summary.used_skills
            )
            total_row.append(Text(total_skills, style="bold"))
        table.add_row(*total_row)
        self.console.print(table)

    def show_dry_run_plan(self, plan: DryRunPlan) -> None:
        """Render the generated Issue/PR Body preview and manual `gh` commands in --dry-run mode."""
        self.console.print()
        if plan.updated_factory_block:
            panel_title = (
                f"[bold cyan]Dry-Run Preview: Issue #{plan.issue_number} Factory Block[/bold cyan]"
                if plan.issue_number > 0
                else "[bold cyan]Dry-Run Preview: Standalone Branch Review[/bold cyan]"
            )
            saved_file = plan.issue_body_file or plan.pr_body_file
            self.console.print(
                Panel(
                    Text(plan.updated_factory_block),
                    title=panel_title,
                    subtitle=(
                        f"[dim]Saved to {_safe_markup(str(saved_file))}[/dim]"
                        if saved_file
                        else None
                    ),
                    border_style="cyan",
                )
            )

        # A standalone review that did not accept the change has nothing to publish.
        # (Issue-based reviews still carry label-transition commands that must be shown.)
        if plan.stage == "review" and plan.issue_number == 0 and not plan.publish_pr:
            status = plan.verdict_status or "unknown"
            self.console.print(
                Panel(
                    Text(
                        f"Review verdict: {status}\n\n"
                        "No publish commands were generated. Fix the findings above "
                        "and re-run the review."
                    ),
                    title="[bold red]Dry-Run: Review Not Accepted[/bold red]",
                    border_style="red",
                )
            )
            return

        cmd_lines = [
            "# Run these commands manually when you are satisfied with the output:",
            *plan.commands,
        ]
        self.console.print(
            Panel(
                Text("\n".join(cmd_lines)),
                title="[bold yellow]Dry-Run: Manual GitHub Commands (Human Action)[/bold yellow]",
                border_style="yellow",
            )
        )

    def concurrent_branches(
        self, branch_names: Sequence[str]
    ) -> ConcurrentBranchDisplay:
        """Coordinate isolated display output for concurrently running branches."""
        return ConcurrentBranchDisplay(self, branch_names)

    def agent_turn_status(
        self,
        *,
        enabled: bool = True,
        message: str = "Running agent turn...",
    ) -> AbstractContextManager[object]:
        """Return a Rich status spinner in quiet mode while an agent turn runs."""
        if not enabled or not self.quiet:
            return nullcontext()
        return self.console.status(message, spinner="dots")

    def show_response_preview(
        self,
        response_text: str,
        *,
        max_lines: int = 12,
        max_chars: int = 800,
        title: str | None = None,
    ) -> None:
        """Render a compact truncated preview of the agent response for quiet mode."""
        stripped = response_text.strip()
        if not stripped:
            return

        lines = stripped.splitlines()
        truncated = False
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            truncated = True

        preview = "\n".join(lines)
        if len(preview) > max_chars:
            preview = preview[:max_chars].rstrip()
            truncated = True

        if truncated:
            preview = f"{preview}\n... (truncated)"

        self.console.print(
            Panel(
                Text(preview),
                title=title or "[dim]Agent Response (truncated)[/dim]",
                border_style="dim",
                expand=False,
            )
        )

    def show_branch_summaries(self, outcomes: Sequence[BranchRunOutcome]) -> None:
        """Render declared-order status summaries and response previews after a run."""
        if not outcomes:
            return

        self.console.print()
        for outcome in outcomes:
            self.console.print(
                _branch_status_line(
                    outcome.name,
                    succeeded=outcome.succeeded,
                    attempts_used=outcome.attempts_used,
                    failure_reason=outcome.failure_reason,
                )
            )

            if not outcome.succeeded and outcome.check_history:
                for result in outcome.check_history[-1]:
                    if not result.passed:
                        self.show_check_result(result)

            if outcome.last_response_text.strip():
                structured_summary = _extract_branch_review_summary(
                    outcome.last_response_text
                )
                if structured_summary is not None:
                    self.show_response_preview(
                        structured_summary,
                        max_lines=24,
                        max_chars=1600,
                        title=f"[dim]{_safe_markup(outcome.name)} — Summary[/dim]",
                    )
                else:
                    self.show_response_preview(
                        outcome.last_response_text,
                        title=(
                            f"[dim]{_safe_markup(outcome.name)} — Response (truncated)[/dim]"
                        ),
                    )


@dataclass
class _BranchState:
    """Mutable status of one branch in the concurrent display table."""

    name: str
    status: str = "pending"
    attempt: int = 0
    max_attempts: int = 0
    detail: str = ""


class ConcurrentBranchDisplay:
    """Coordinate non-interleaved output for concurrently executing branches.

    Atomic ``[branch-name]`` lines are emitted for every state change. On an
    interactive terminal a single Rich ``Live`` table shows declared-order branch
    status; non-TTY output falls back to plain prefixed lines without cursor
    control sequences.
    """

    def __init__(self, display: FactoryDisplay, branch_names: Sequence[str]) -> None:
        self.console = display.console
        self._states = [_BranchState(name=name) for name in branch_names]
        self._state_by_name = {state.name: state for state in self._states}
        self._live: Live | None = None

    def __enter__(self) -> ConcurrentBranchDisplay:
        if self.console.is_terminal and not self.console.is_dumb_terminal:
            self._live = Live(
                self._render_table(),
                console=self.console,
                auto_refresh=False,
                transient=True,
            )
            self._live.start(refresh=True)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        had_live = self._live is not None
        try:
            if exc_type is None:
                for state in self._states:
                    if state.status in {"pending", "running", "checking"}:
                        state.status = "skipped"
                        if not had_live:
                            self._emit(
                                f"[dim]{_safe_markup(f'[{state.name}]')} skipped[/dim]"
                            )
                self._refresh()
        finally:
            if self._live is not None:
                self._live.stop()
                self._live = None
        if had_live and exc_type is None:
            self.console.print(self._render_table())

    def for_branch(self, branch_name: str) -> FactoryDisplay:
        """Return a quiet, branch-scoped display that emits atomic event lines."""
        if branch_name not in self._state_by_name:
            raise ValueError(
                f"Branch '{branch_name}' was not declared for concurrent display."
            )
        return _BranchDisplay(self, branch_name)

    def mark_completed(self, outcome: BranchRunOutcome) -> None:
        """Record a finished branch and emit its final atomic status line."""
        state = self._state_by_name.get(outcome.name)
        if state is None:
            raise ValueError(
                f"Branch '{outcome.name}' was not declared for concurrent display."
            )

        state.status = "passed" if outcome.succeeded else "failed"
        state.attempt = outcome.attempts_used
        state.max_attempts = max(state.max_attempts, outcome.attempts_used)
        if outcome.failure_reason:
            state.detail = outcome.failure_reason
        elif outcome.succeeded:
            verdict_status = _extract_status_token(outcome.last_response_text)
            if verdict_status is not None:
                state.detail = verdict_status

        line = _branch_status_line(
            outcome.name,
            succeeded=outcome.succeeded,
            attempts_used=outcome.attempts_used,
            failure_reason=outcome.failure_reason,
        )

        self._emit(line)
        self._refresh()

    def _record_attempt(
        self, branch_name: str, attempt: int, max_attempts: int
    ) -> None:
        state = self._state_by_name[branch_name]
        state.status = "running"
        state.attempt = attempt
        state.max_attempts = max_attempts
        state.detail = f"attempt {attempt}/{max_attempts}"

    def _record_checking(self, branch_name: str, detail: str) -> None:
        state = self._state_by_name[branch_name]
        state.status = "checking"
        state.detail = detail

    def _emit(self, line: str) -> None:
        if self._live is not None:
            return
        self.console.print(line)

    def _refresh(self) -> None:
        if self._live is not None:
            self._live.update(self._render_table(), refresh=True)

    def _render_table(self) -> Table:
        table = Table(
            title="[bold]Stage Branches[/bold]",
            header_style="bold cyan",
            expand=False,
        )
        table.add_column("Branch", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Attempt", justify="right", no_wrap=True)
        table.add_column("Detail", no_wrap=True, overflow="ellipsis", max_width=32)
        for state in self._states:
            attempt = (
                f"{state.attempt}/{state.max_attempts}" if state.max_attempts else "-"
            )
            table.add_row(
                _safe_markup(state.name),
                state.status,
                attempt,
                _safe_markup(state.detail),
            )
        return table


class _BranchDisplay(FactoryDisplay):
    """Branch-scoped display that never writes multi-line panels mid-flight.

    Runs quiet so the shared ACP client suppresses token streaming, and always
    uses a null-status context so concurrent branches cannot nest Rich ``Live``
    spinners on the same console.
    """

    def __init__(self, coordinator: ConcurrentBranchDisplay, branch_name: str) -> None:
        super().__init__(custom_console=coordinator.console, quiet=True)
        self._coordinator = coordinator
        self._branch_name = branch_name

    @property
    def _prefix(self) -> str:
        return _safe_markup(f"[{self._branch_name}]")

    def agent_turn_status(
        self,
        *,
        enabled: bool = True,
        message: str = "Running agent turn...",
    ) -> AbstractContextManager[object]:
        """Never nest a Rich status spinner inside concurrent branch execution."""
        return nullcontext()

    def show_attempt_banner(
        self,
        attempt: int,
        max_attempts: int,
        context: str | None = None,
    ) -> None:
        """Emit one atomic attempt-start line for this branch."""
        self._coordinator._record_attempt(self._branch_name, attempt, max_attempts)
        self._coordinator._emit(
            f"{self._prefix} attempt {attempt}/{max_attempts} started"
        )
        self._coordinator._refresh()

    def show_phase_banner(self, title: str, style: str = "cyan") -> None:
        """Emit one atomic phase/check line for this branch."""
        self._coordinator._record_checking(self._branch_name, title)
        self._coordinator._emit(f"{self._prefix} {_safe_markup(title)}")
        self._coordinator._refresh()

    def show_check_result(self, result: CheckResult) -> None:
        """Emit a one-line check result without a multi-line failure panel."""
        kind = "review" if result.check_type == "prompt" else "cmd"
        self._coordinator._record_checking(self._branch_name, result.name)
        if result.passed:
            line = (
                f"{self._prefix} [bold green]✓ PASS[/bold green] "
                f"{escape(f'[{kind}]')} [bold]{_safe_markup(result.name)}[/bold] "
                f"[dim]({result.duration_seconds:.2f}s)[/dim]"
            )
        else:
            line = (
                f"{self._prefix} [bold red]✗ FAIL[/bold red] "
                f"{escape(f'[{kind}]')} [bold]{_safe_markup(result.name)}[/bold] "
                f"[dim](exit={result.exit_code}, "
                f"{result.duration_seconds:.2f}s)[/dim]"
            )
        self._coordinator._emit(line)
        self._coordinator._refresh()

    def show_response_preview(
        self,
        response_text: str,
        *,
        max_lines: int = 12,
        max_chars: int = 800,
        title: str | None = None,
    ) -> None:
        """Defer response previews to the declared-order post-run summaries."""

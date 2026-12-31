"""Tests for concurrent branch display isolation and post-run summaries."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from io import StringIO
from typing import Literal

import pytest
from rich.console import Console

from acp_factory.runner.artifacts import BranchRunOutcome
from acp_factory.runner.checks import CheckResult
from acp_factory.ui.display import ConcurrentBranchDisplay, FactoryDisplay


def _display(*, terminal: bool) -> tuple[FactoryDisplay, StringIO]:
    buffer = StringIO()
    console = Console(
        file=buffer,
        width=200,
        force_terminal=terminal,
        highlight=False,
        # Pin terminal semantics so ambient TERM=dumb (common in CI) does not
        # suppress Rich Live refresh frames.
        _environ={"TERM": "xterm-256color"},
    )
    return FactoryDisplay(console), buffer


def _check(
    name: str,
    *,
    passed: bool,
    check_type: Literal["cmd", "prompt"] = "cmd",
) -> CheckResult:
    return CheckResult(
        name=name,
        check_type=check_type,
        command_or_prompt="true",
        passed=passed,
        exit_code=0 if passed else 1,
        raw_output="" if passed else "boom",
        truncated_output="" if passed else "boom",
        duration_seconds=0.25,
    )


def _outcome(
    name: str,
    *,
    succeeded: bool = True,
    attempts_used: int = 1,
    response_text: str = "",
    failure_reason: str | None = None,
    checks: list[CheckResult] | None = None,
) -> BranchRunOutcome:
    return BranchRunOutcome(
        name=name,
        agent="opencode",
        succeeded=succeeded,
        attempts_used=attempts_used,
        last_response_text=response_text,
        failure_reason=failure_reason,
        check_history=[checks] if checks is not None else [],
    )


def test_concurrent_branch_display_non_tty_emits_atomic_prefixed_lines() -> None:
    """AC-2: non-TTY output is plain, prefixed, markup-safe, and cursor-free."""
    display, buffer = _display(terminal=False)
    coordinator = display.concurrent_branches(["code-reviewer", "security-auditor"])

    with coordinator:
        branch = coordinator.for_branch("code-reviewer")
        assert branch.quiet is True
        assert isinstance(branch.agent_turn_status(enabled=True), nullcontext)
        branch.show_attempt_banner(1, 2, context="ignored")
        branch.show_phase_banner("Validation Checks (Attempt 1/2)")
        branch.show_check_result(_check("validate-review", passed=False))
        coordinator.mark_completed(
            _outcome(
                "code-reviewer",
                succeeded=False,
                failure_reason="[red]check exploded[/red]",
                checks=[_check("validate-review", passed=False)],
            )
        )

    output = buffer.getvalue()
    lines = [line for line in output.splitlines() if line.strip()]
    assert lines
    assert all(line.startswith("[code-reviewer]") for line in lines[:-1])
    assert lines[-1] == "[security-auditor] skipped"
    assert "Validation Checks (Attempt 1/2)" in output
    assert "✓ PASS" not in output
    assert "✗ FAIL" in output
    assert "[cmd]" in output
    assert "[red]check exploded[/red]" in output
    assert "\x1b[" not in output


def test_concurrent_branch_display_escapes_branch_markup() -> None:
    """AC-2: branch names and check text cannot inject Rich markup."""
    display, buffer = _display(terminal=False)
    name = "[bold]evil[/bold]"
    coordinator = display.concurrent_branches([name])

    with coordinator:
        branch = coordinator.for_branch(name)
        branch.show_attempt_banner(1, 1)
        branch.show_check_result(_check("[red]validate[/red]", passed=True))

    output = buffer.getvalue()
    assert f"[{name}] attempt 1/1 started" in output
    assert "[red]validate[/red]" in output
    assert "\x1b[1m" not in output


def test_concurrent_branch_display_rejects_undeclared_branches() -> None:
    """AC-2: only declared branches can render or complete."""
    display, _ = _display(terminal=False)
    coordinator = display.concurrent_branches(["known"])

    with pytest.raises(ValueError, match="not declared"):
        coordinator.for_branch("missing")
    with pytest.raises(ValueError, match="not declared"):
        coordinator.mark_completed(_outcome("missing"))


def test_concurrent_branch_display_tty_live_status_table() -> None:
    """AC-3: TTY mode renders one declared-order Live table with clean teardown."""
    display, buffer = _display(terminal=True)
    coordinator = display.concurrent_branches(["first", "second"])

    with coordinator:
        live = coordinator._live
        assert live is not None
        assert live.is_started
        branch = coordinator.for_branch("first")
        branch.show_attempt_banner(1, 2)
        branch.show_phase_banner("Validation Checks (Attempt 1/2)")
        coordinator.mark_completed(_outcome("first"))

    assert not live.is_started
    output = buffer.getvalue()
    assert "Stage Branches" in output
    assert "Branch" in output
    assert "Status" in output
    assert "running" in output
    assert "checking" in output
    assert "passed" in output

    final_frame = output[output.rfind("Stage Branches") :]
    assert final_frame.index("first") < final_frame.index("second")
    assert "skipped" in final_frame


def test_concurrent_branch_display_dumb_terminal_falls_back_to_plain_lines() -> None:
    """AC-3: dumb terminals cannot render Live control frames, so use plain lines."""
    buffer = StringIO()
    console = Console(
        file=buffer,
        width=200,
        force_terminal=True,
        highlight=False,
        _environ={"TERM": "dumb"},
    )
    coordinator = FactoryDisplay(console).concurrent_branches(["first"])

    with coordinator:
        coordinator.for_branch("first").show_attempt_banner(1, 1)

    output = buffer.getvalue()
    assert "[first] attempt 1/1 started" in output
    assert "Stage Branches" not in output
    assert "\x1b[" not in output


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_concurrent_branch_display_tty_stops_live_on_error(
    error_type: type[BaseException],
) -> None:
    """AC-3: Live is stopped even when the body raises or is cancelled."""
    display, _ = _display(terminal=True)
    coordinator = display.concurrent_branches(["first"])
    live = None

    with pytest.raises(error_type):
        with coordinator:
            live = coordinator._live
            assert live is not None and live.is_started
            coordinator.for_branch("first").show_attempt_banner(1, 1)
            raise error_type("boom")

    assert live is not None and not live.is_started


def test_show_branch_summaries_declared_order_and_failure_details() -> None:
    """AC-4: summaries render in declared order with failure and preview context."""
    display, buffer = _display(terminal=False)
    outcomes = [
        _outcome("branch-a", response_text="alpha response"),
        _outcome(
            "branch-b",
            succeeded=False,
            attempts_used=2,
            failure_reason="[red]boom[/red]",
            response_text="beta response",
            checks=[
                _check("validate-a", passed=True),
                _check("validate-b", passed=False, check_type="prompt"),
            ],
        ),
    ]

    display.show_branch_summaries(outcomes)

    output = buffer.getvalue()
    assert "[branch-a] ✓ passed (1 attempt)" in output
    assert "[branch-b] ✗ failed (2 attempts): [red]boom[/red]" in output
    assert "Check Failed: validate-b" in output
    assert "alpha response" in output
    assert "beta response" in output
    assert output.index("alpha response") < output.index("beta response")
    assert output.index("[branch-a]") < output.index("[branch-b]")


def test_show_branch_summaries_empty_is_a_noop() -> None:
    """AC-4: no outcomes produce no output."""
    display, buffer = _display(terminal=False)

    display.show_branch_summaries([])

    assert buffer.getvalue() == ""


def test_concurrent_branch_display_exported_from_ui_package() -> None:
    """The coordinator is importable from the public ui package."""
    from acp_factory.ui import ConcurrentBranchDisplay as Exported

    assert Exported is ConcurrentBranchDisplay


def test_concurrent_branch_display_emits_skipped_in_non_tty() -> None:
    """Pending branches emit an atomic skipped line on exit in non-TTY mode."""
    display, buffer = _display(terminal=False)
    with ConcurrentBranchDisplay(
        display, ["code-reviewer", "security-auditor"]
    ) as coord:
        coord.mark_completed(
            BranchRunOutcome(
                name="code-reviewer",
                agent="opencode",
                succeeded=False,
                attempts_used=1,
                failure_reason="Budget cap breached",
            )
        )

    output = buffer.getvalue()
    assert "[code-reviewer] ✗ failed (1 attempt): Budget cap breached" in output
    assert "[security-auditor] skipped" in output


def test_display_sanitizes_control_chars_and_rich_markup() -> None:
    """Untrusted stage/skill/branch strings cannot inject OSC escapes or Rich links."""
    from acp_factory.history import IssueLifecycleSummary, StageLifecycleStats

    display, buffer = _display(terminal=True)
    summary = IssueLifecycleSummary(
        issue_number=161,
        source="history",
        stages=(
            StageLifecycleStats(
                stage="[link=https://evil.example]spec[/link]\x1b]52;c;ZGF0YQ==\x07",
                runs=1,
                attempts=1,
                duration_seconds=1.0,
                turns=1,
                tokens=100,
                cost_usd=0.001,
                telemetry_available=True,
                used_skills=("[reverse]skill-a[/reverse]\x1b[31m",),
            ),
        ),
        total_runs=1,
        total_attempts=1,
        total_duration_seconds=1.0,
        total_turns=1,
        total_tokens=100,
        total_cost_usd=0.001,
        telemetry_available=True,
        used_skills=("[reverse]skill-a[/reverse]\x1b[31m",),
    )
    display.show_issue_lifecycle_summary(summary)

    rendered = buffer.getvalue()
    assert "\x1b]8;" not in rendered
    assert "\x1b]52;" not in rendered
    assert "[link=https://evil.example]spec[/link]" in rendered

    display2, buffer2 = _display(terminal=False)
    with ConcurrentBranchDisplay(display2, ["rev\x1b]52;c;abc\x07"]) as coord:
        branch_ui = coord.for_branch("rev\x1b]52;c;abc\x07")
        branch_ui.show_attempt_banner(1, 2)
        coord.mark_completed(
            BranchRunOutcome(
                name="rev\x1b]52;c;abc\x07",
                agent="opencode",
                succeeded=False,
                attempts_used=1,
                failure_reason="err\x1b]52;c;def\x07",
            )
        )

    out2 = buffer2.getvalue()
    assert "\x1b]52;" not in out2
    assert "\x07" not in out2


def test_concurrent_branch_display_tty_suppresses_interleaved_lines_and_shows_verdict() -> (
    None
):
    """TTY Live mode updates the table in place without interleaving prefixed lines."""
    display, buffer = _display(terminal=True)
    coordinator = display.concurrent_branches(["code-reviewer", "security-auditor"])

    review_text = (
        "### Risk Classification: MEDIUM\n"
        "- **Reason**: Touches config and runner.\n\n"
        "### Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n"
    )

    with coordinator:
        branch = coordinator.for_branch("code-reviewer")
        branch.show_attempt_banner(1, 3)
        branch.show_phase_banner("Validation Checks (Attempt 1/3)")
        branch.show_check_result(_check("validate-review", passed=True))
        coordinator.mark_completed(_outcome("code-reviewer", response_text=review_text))

    output = buffer.getvalue()
    assert "[code-reviewer] attempt 1/3 started" not in output
    assert "[code-reviewer] ✓ PASS" not in output
    assert "[code-reviewer] ✓ passed" not in output
    final_frame = output[output.rfind("Stage Branches") :]
    assert "ACCEPTED" in final_frame


def test_show_branch_summaries_renders_findings_first_for_review_and_security() -> None:
    """Structured review and security reports show verdict and findings instead of preamble."""
    display, buffer = _display(terminal=False)
    long_ac_table = "\n".join(
        f"| AC-{i} | PASS | `src/acp_factory/mod.py:{i}` long evidence text here |"
        for i in range(1, 20)
    )
    code_review = (
        "### Risk Classification: MEDIUM\n"
        "- **Reason**: Ordinary feature change.\n\n"
        "### Acceptance Criteria Verification\n"
        "| ID | Status | Evidence |\n"
        "| :--- | :--- | :--- |\n"
        f"{long_ac_table}\n\n"
        "### Findings\n"
        "1. `[major]` `src/acp_factory/cli.py:42`\n"
        "   - **Problem**: Missing validation on --base.\n\n"
        "STATUS: REVISION_NEEDED\n"
    )
    security_review = (
        "### Security Audit Summary\n"
        "- **Untrusted Inputs Traced**: `base_branch`, `FACTORY_BASE_BRANCH`\n"
        "- **Findings Count**: 0 blocking, 0 major, 1 minor\n\n"
        "### Security Findings\n"
        "1. `[minor]` `src/acp_factory/runner/loop.py:443`\n"
        "   - **Problem**: Validate CLI --base like config base_branch.\n\n"
        "STATUS: ACCEPTED\n"
    )
    clean_review = (
        "### Risk Classification: LOW\n"
        "- **Reason**: Docs only.\n\n"
        "### Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n"
    )

    display.show_branch_summaries(
        [
            _outcome("code-reviewer", response_text=code_review),
            _outcome("security-auditor", response_text=security_review),
            _outcome("refactor-reviewer", response_text=clean_review),
        ]
    )

    output = buffer.getvalue()
    assert "code-reviewer — Summary" in output
    assert "Status: REVISION_NEEDED | Risk: MEDIUM" in output
    assert "Missing validation on --base." in output
    assert "AC-10" not in output  # AC table preamble skipped in favor of findings

    assert "security-auditor — Summary" in output
    assert "Status: ACCEPTED | Findings: 0 blocking, 0 major, 1 minor" in output
    assert "Validate CLI --base like config base_branch." in output

    assert "refactor-reviewer — Summary" in output
    assert "Status: ACCEPTED | Risk: LOW" in output
    assert "Findings: None" in output


def test_display_and_inspect_render_closing_bracket_markup_safely(
    tmp_path: object,
) -> None:
    """Literal closing-tag text like '[/{rev}]' must not trigger Rich MarkupError."""
    from pathlib import Path

    from acp_factory.cli import _build_tool_calls_table
    from acp_factory.config import FactoryConfig
    from acp_factory.github import DryRunPlan

    tricky = "Route /repos/{owner}/{repo}/commits[/{rev}] must validate refs"
    display, buffer = _display(terminal=True)
    cfg = FactoryConfig(task=f"Fix issue body containing {tricky}")
    display.show_run_header(
        cfg,
        Path(str(tmp_path)),
        repo_slug="acme/demo",
        issue_number=42,
        issue_title=f"Support {tricky}",
    )
    display.show_setup_step(f"echo {tricky}", passed=False, duration=0.1, output=tricky)
    display.show_dry_run_plan(
        DryRunPlan(
            issue_number=42,
            stage="spec",
            target_label="factory:spec-ready",
            updated_factory_block=f"Spec for {tricky}",
            commands=[f"gh issue edit 42 --title '{tricky}'"],
            issue_body_file=Path(str(tmp_path)) / "issue-42.md",
        )
    )
    table = _build_tool_calls_table(
        "Tool Calls (1/1)",
        [
            (
                0,
                {
                    "kind": "execute",
                    "name": "bash",
                    "status": "completed",
                    "title": tricky,
                },
            )
        ],
    )
    display.console.print(table)

    rendered = buffer.getvalue()
    assert "[/{rev}]" in rendered

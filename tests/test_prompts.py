"""Architecture tests for the extracted prompt-builder seam."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from acp_factory.runner import loop, prompts

_REEXPORTED_SYMBOLS = (
    "EMPTY_OUTPUT_FAILURE_REASON",
    "build_delta_review_brief",
    "build_initial_prompt",
    "build_retry_prompt",
    "build_spec_revision_brief",
    "check_turn_cap",
    "check_usage_cap",
    "has_existing_spec",
)


@pytest.mark.parametrize("name", _REEXPORTED_SYMBOLS)
def test_loop_reexports_prompt_symbols(name: str) -> None:
    assert getattr(loop, name) is getattr(prompts, name)


def test_format_response_excerpt_lives_in_prompts() -> None:
    assert callable(prompts._format_response_excerpt)


def test_prompts_does_not_import_loop() -> None:
    """The shared prompt module must not depend on the orchestration loop."""
    source = Path(prompts.__file__).read_text(encoding="utf-8")
    imported_modules = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert not any(name.endswith("runner.loop") for name in imported_modules)


def test_build_initial_prompt_report_only_overrides_writable_read_only_flag() -> None:
    """Non-mutating stages keep report-only framing even when ACP read_only=False."""
    from acp_factory.config import CheckConfig

    checks = [CheckConfig(name="validate-review", cmd="true")]

    report_prompt = prompts.build_initial_prompt(
        "Review diff",
        checks,
        read_only=False,
        report_only=True,
    )
    assert "output your full structured report directly" in report_prompt
    assert "$FACTORY_RESPONSE_FILE" in report_prompt
    assert "file modifications" not in report_prompt

    writable_prompt = prompts.build_initial_prompt(
        "Implement feature",
        checks,
        read_only=False,
    )
    assert "file modifications" in writable_prompt
    assert "$FACTORY_RESPONSE_FILE" not in writable_prompt


def test_build_initial_prompt_prime_omits_report_and_verdict_boilerplate() -> None:
    """Prime turns must not contradict review-prime.md with report/verdict boilerplate."""
    prime_prompt = prompts.build_initial_prompt(
        "Perform a short, read-only priming turn.",
        [],
        read_only=True,
        report_only=True,
        prime=True,
    )
    assert "output your full structured report directly" not in prime_prompt
    assert (
        "required stage sections and terminal `STATUS:` / `VERDICT:` line"
        not in prime_prompt
    )
    assert (
        "Do NOT emit a stage report or terminal `STATUS:` / `VERDICT:` line"
        in prime_prompt
    )
    assert 'Plan-mode system reminders (`mode = "plan"`)' in prime_prompt


def test_build_initial_prompt_exempts_active_skills_from_token_discipline() -> None:
    """AC-3: mandatory non-inlined Active Skills reads are exempt from token economy."""
    prompt = prompts.build_initial_prompt("Implement feature", [])
    discipline = prompt.split("## Tool & Token Discipline (First Priority)", 1)[
        1
    ].split("\n## ", 1)[0]

    assert "# Active Skills" in discipline
    assert "not already inlined" in discipline
    assert "templates they reference" in discipline


def test_build_initial_prompt_forbids_skill_tool_and_subagent_delegation() -> None:
    """Autonomous prompts must prohibit built-in skill loaders and subagent delegation."""
    prompt = prompts.build_initial_prompt("Review diff", [], report_only=True)
    exec_mode = prompt.split("## Execution Mode: Autonomous & Non-Interactive", 1)[
        1
    ].split("\n## ", 1)[0]

    assert "built-in `skill` loader tool" in exec_mode
    assert "built-in subagents" in exec_mode
    assert "`task` tool" in exec_mode


def test_build_initial_prompt_warns_against_broad_root_globs() -> None:
    """Tool discipline warns against root globs that ignore .gitignore and dump .venv."""
    prompt = prompts.build_initial_prompt("Review diff", [], report_only=True)
    discipline = prompt.split("## Tool & Token Discipline (First Priority)", 1)[
        1
    ].split("\n## ", 1)[0]

    assert "Never run broad root globs" in discipline
    assert ".gitignore" in discipline
    assert "git ls-files" in discipline


def test_build_initial_prompt_includes_pre_injected_context() -> None:
    """build_initial_prompt renders pre-collected repository context before execution rules."""
    from acp_factory.runner.prompts import build_initial_prompt

    prompt = build_initial_prompt(
        "Implement feature X",
        [],
        pre_injected_context="## Context: `code-indexer outline cli.py`\n```\nL1-10 def main()\n```",
    )
    assert "# Pre-Injected Repository Context" in prompt
    assert "L1-10 def main()" in prompt
    assert prompt.index("# Pre-Injected Repository Context") < prompt.index(
        "## Execution Mode"
    )


async def test_run_factory_pre_injects_context_commands(tmp_path: Path) -> None:
    """context_commands stdout is pre-injected into the Turn 1 prompt."""
    from _fakes import FakeACPSpawner

    from acp_factory.config import FactoryConfig, RetryConfig
    from acp_factory.runner.orchestrator import run_factory

    cfg = FactoryConfig(
        task="Inspect repo",
        context_commands=["printf 'L1-5 def hello()\\n'"],
        retry=RetryConfig(max_attempts=1),
    )
    spawner = FakeACPSpawner(lambda _prompt: ("done", {"total_tokens": 1}))

    outcome = await run_factory(cfg, tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert len(spawner.agents) == 1
    assert "# Pre-Injected Repository Context" in spawner.agents[0].prompts[0]
    assert "L1-5 def hello()" in spawner.agents[0].prompts[0]


async def test_collect_context_commands_strict_budget_and_skips_failures(
    tmp_path: Path,
) -> None:
    """_collect_context_commands skips failing commands and strictly enforces max_total_chars."""
    from acp_factory.runner.orchestrator import _collect_context_commands

    result = await _collect_context_commands(
        ["exit 1", "printf '%0.sA' {1..200}"],
        tmp_path,
        max_total_chars=80,
    )
    assert result is not None
    assert len(result) <= 80
    assert "... [truncated]" in result


async def test_run_factory_branched_context_commands_forked_vs_fresh(
    tmp_path: Path,
) -> None:
    """Prime and fresh (non-forked) branches receive context_commands; forked branches inherit it once."""
    from _fakes import FakeACPSpawner

    from acp_factory.config import (
        AgentConfig,
        FactoryConfig,
        RetryConfig,
        StageBranchConfig,
    )
    from acp_factory.runner.orchestrator import run_factory

    cfg = FactoryConfig(
        task="Review diff",
        agent=AgentConfig(name="opencode", read_only=True),
        context_commands=["printf 'L1-9 def target()\\n'"],
        branches=[
            StageBranchConfig(name="forked-reviewer", prompt="Review code."),
            StageBranchConfig(
                name="fresh-auditor", agent="other-agent", prompt="Audit security."
            ),
        ],
        retry=RetryConfig(max_attempts=1),
    )
    spawner = FakeACPSpawner(lambda _prompt: ("done", {"total_tokens": 1}))

    outcome = await run_factory(cfg, tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert len(spawner.agents) == 3
    # Prime (agent 0) receives pre-injected context
    assert "# Pre-Injected Repository Context" in spawner.agents[0].prompts[0]
    assert "L1-9 def target()" in spawner.agents[0].prompts[0]
    # Forked branch (agent 1) inherits prime context — does not duplicate it
    assert "# Pre-Injected Repository Context" not in spawner.agents[1].prompts[0]
    # Fresh agent-overridden branch (agent 2) does not inherit prime — receives it
    assert "# Pre-Injected Repository Context" in spawner.agents[2].prompts[0]
    assert "L1-9 def target()" in spawner.agents[2].prompts[0]


async def test_collect_context_commands_structured_name_and_description(
    tmp_path: Path,
) -> None:
    """Structured ContextCommandConfig renders custom heading + description and accepts `command` alias."""
    from acp_factory.config import ContextCommandConfig
    from acp_factory.runner.orchestrator import _collect_context_commands

    entry = ContextCommandConfig.model_validate(
        {
            "name": "Changed Python outlines",
            "description": "Use these line ranges for targeted reads.",
            "command": "printf 'L1-4 def foo()\\n'",
        }
    )
    result = await _collect_context_commands([entry], tmp_path, max_total_chars=500)
    assert result is not None
    assert result.startswith(
        "## Changed Python outlines\nUse these line ranges for targeted reads.\n```\nL1-4 def foo()\n```"
    )
    assert len(result) <= 500


def test_build_denial_abort_retry_prompt_formats_attribution_and_redaction(
    tmp_path: Path,
) -> None:
    """AC-5: denial-abort retry renders attributed, redacted denials without check-failure noise."""
    secret = "ghp_" + "a" * 30
    prompt = prompts.build_denial_abort_retry_prompt(
        "Read the external config.",
        attempt=2,
        max_attempts=3,
        denied_permissions=[
            {
                "kind": "read",
                "title": "",
                "outcome": "denied",
                "denial_source": "factory-guardrails",
                "denial_category": "outside_workspace",
                "denial_reason": f"[guardrails] DENIED: path {secret} is outside workspace",
            },
            {
                "kind": "execute",
                "title": "grep -rn needle .",
                "outcome": "denied",
                "denial_source": "factory-guardrails",
                "denial_category": "grep_redirect",
                "denial_reason": "[guardrails] DENIED: use 'rg' instead",
            },
            {
                "kind": "edit",
                "title": "Write file",
                "outcome": "denied",
                "denial_source": "factory-guardrails",
                "denial_reason": "No token here",
            },
            {"kind": "edit", "title": "", "outcome": "denied"},
            {"kind": "edit", "title": "Write file", "outcome": "approved"},
        ],
        stop_reason="end_turn",
        captured_response=f"Operation canceled by the user\n{secret}",
        workspace=tmp_path,
    )

    assert (
        "# Previous Turn Aborted After Permission Denial — Retry Attempt 2 of 3"
        in prompt
    )
    assert "## Original Task\nRead the external config." in prompt
    assert "`stop_reason`: `end_turn`" in prompt
    assert "Operation canceled by the user" in prompt
    assert (
        "\n" not in prompt.split("Captured response excerpt:", 1)[1].split("\n", 1)[0]
    )
    assert secret not in prompt
    assert "[REDACTED]" in prompt
    assert "## Denied Tool Calls from Previous Attempt" in prompt
    assert "`read`: `(unnamed)` — denied by `factory-guardrails`" in prompt
    assert "path [REDACTED] is outside workspace" in prompt
    assert (
        "`execute`: `grep -rn needle .` — denied by `factory-guardrails`: use 'rg' instead"
        in prompt
    )
    assert (
        "`edit`: `Write file` — denied by `factory-guardrails`: No token here" in prompt
    )
    assert f"Active workspace: `{tmp_path.resolve()}`" in prompt
    assert "## Instructions" in prompt
    assert "without repeating" in prompt.lower()
    assert "## Failing Check Details" not in prompt
    assert "### Error Output / Trace" not in prompt


def test_build_retry_prompt_preserves_denial_section_and_check_details(
    tmp_path: Path,
) -> None:
    """AC-5: build_retry_prompt retains check failure details plus shared denial formatting."""
    from acp_factory.runner.checks import CheckResult

    result = CheckResult(
        name="lint",
        check_type="cmd",
        command_or_prompt="ruff check",
        passed=False,
        exit_code=1,
        raw_output="lint failed",
        truncated_output="lint failed",
        duration_seconds=0.1,
    )
    prompt = prompts.build_retry_prompt(
        "Implement feature",
        attempt=2,
        max_attempts=2,
        check_results=[result],
        denied_permissions=[
            {
                "kind": "read",
                "title": "",
                "outcome": "denied",
                "denial_source": "factory-guardrails",
                "denial_category": "outside_workspace",
                "denial_reason": "outside workspace",
            }
        ],
        workspace=tmp_path,
    )

    assert "## Failing Check Details" in prompt
    assert "### Error Output / Trace" in prompt
    assert "## Denied Tool Calls from Previous Attempt" in prompt
    assert (
        "`read`: `(unnamed)` — denied by `factory-guardrails`: outside workspace"
        in prompt
    )
    assert f"Active workspace: `{tmp_path.resolve()}`" in prompt

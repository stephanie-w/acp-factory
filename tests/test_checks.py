"""Unit and integration tests for acp_factory.runner (checks, truncation, and retry loop)."""

from __future__ import annotations

import importlib.util
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from _fakes import FakeACPSpawner

from acp_factory.acp.client import TurnResult
from acp_factory.acp.events import TurnSummary, UsageTotals
from acp_factory.acp.spawn import SpawnSpec
from acp_factory.config import (
    AgentConfig,
    BudgetConfig,
    CheckConfig,
    FactoryConfig,
    RetryConfig,
    StageBranchConfig,
)
from acp_factory.runner.checks import (
    parse_review_verdict,
    run_checks_sequential,
    run_shell_command,
    run_single_check,
    truncate_check_output,
)
from acp_factory.runner.loop import build_retry_prompt
from acp_factory.runner.orchestrator import run_factory


def test_truncate_check_output_preserves_head_and_tail() -> None:
    lines = [f"line {i}" for i in range(1, 301)]
    raw = "\n".join(lines)
    truncated = truncate_check_output(raw, max_lines=50)

    assert "line 1" in truncated
    assert "line 300" in truncated
    assert "truncated 250 lines" in truncated
    assert "line 100" not in truncated


def test_truncate_check_output_caps_chars_on_wide_lines() -> None:
    wide = "A" * 8000 + "MIDDLE_NOISE" + "Z" * 8000
    truncated = truncate_check_output(wide, max_lines=150, max_chars=1000)

    assert truncated.startswith("A" * 600)
    assert truncated.endswith("Z" * 400)
    assert "truncated" in truncated
    assert "characters of output" in truncated
    assert "MIDDLE_NOISE" not in truncated


def test_truncate_check_output_spill_on_lines(tmp_path: Path) -> None:
    lines = [f"line {i}" for i in range(1, 301)]
    raw = "\n".join(lines)

    truncated = truncate_check_output(raw, max_lines=50, spill_dir=tmp_path)

    spill_files = list(tmp_path.iterdir())
    assert len(spill_files) == 1
    spill_path = spill_files[0]
    assert spill_path.read_text(encoding="utf-8") == raw
    assert stat.S_IMODE(spill_path.stat().st_mode) == 0o600
    assert f"Full output saved to {spill_path}" in truncated
    assert "use rg/read to inspect omitted lines" in truncated


def test_truncate_check_output_spill_on_chars(tmp_path: Path) -> None:
    raw = "A" * 8000 + "MIDDLE_NOISE" + "Z" * 8000

    truncated = truncate_check_output(
        raw, max_lines=150, max_chars=1000, spill_dir=tmp_path
    )

    spill_files = list(tmp_path.iterdir())
    assert len(spill_files) == 1
    spill_path = spill_files[0]
    assert spill_path.read_text(encoding="utf-8") == raw
    assert stat.S_IMODE(spill_path.stat().st_mode) == 0o600
    assert f"Full output saved to {spill_path}" in truncated


def test_truncate_check_output_no_spill_when_within_bounds(tmp_path: Path) -> None:
    within_bounds = "\n".join(f"line {i}" for i in range(1, 6))

    result = truncate_check_output(
        within_bounds, max_lines=50, max_chars=1000, spill_dir=tmp_path
    )

    assert result == within_bounds
    assert list(tmp_path.iterdir()) == []

    large = "\n".join(f"line {i}" for i in range(1, 301))
    no_spill_dir = truncate_check_output(large, max_lines=50, spill_dir=None)
    assert "Full output saved to" not in no_spill_dir


async def test_run_checks_sequential_populates_spill_path(tmp_path: Path) -> None:
    script = tmp_path / "big_failure.py"
    script.write_text(
        "import sys\nfor i in range(200):\n    print(f'line {i}')\nsys.exit(3)\n",
        encoding="utf-8",
    )
    checks = [CheckConfig(name="Big Fail", cmd=f"python3 {script}")]
    spill_dir = tmp_path / "spill"

    all_passed, results = await run_checks_sequential(
        checks, tmp_path, max_output_lines=10, spill_dir=spill_dir
    )

    assert all_passed is False
    result = results[0]
    assert result.passed is False
    assert result.spill_path is not None
    assert result.spill_path.is_file()
    assert result.spill_path.parent == spill_dir
    assert "line 199" in result.spill_path.read_text(encoding="utf-8")
    assert f"Full output saved to {result.spill_path}" in result.truncated_output


def test_parse_review_verdict() -> None:
    assert parse_review_verdict("All requirements met.\nVERDICT: PASS") is True
    assert parse_review_verdict("Missing unit test.\nVERDICT: FAIL") is False
    assert parse_review_verdict("Everything looks good.\nPASS") is True
    assert parse_review_verdict("Broken import.\nFAIL") is False


async def test_run_checks_sequential_fail_fast(tmp_path: Path) -> None:
    marker_file = tmp_path / "third_ran.txt"
    checks = [
        CheckConfig(name="Pass 1", cmd="python3 -c 'print(\"ok 1\")'"),
        CheckConfig(
            name="Fail 2",
            cmd="python3 -c 'import sys; print(\"boom\"); sys.exit(2)'",
        ),
        CheckConfig(
            name="Should Not Run 3",
            cmd=f"python3 -c 'from pathlib import Path; Path({str(marker_file)!r}).write_text(\"ran\")'",
        ),
    ]

    all_passed, results = await run_checks_sequential(checks, tmp_path)
    assert all_passed is False
    # Fail-fast: stops at check #2 and never executes check #3
    assert len(results) == 2
    assert results[0].passed is True
    assert results[1].passed is False
    assert results[1].exit_code == 2
    assert "boom" in results[1].raw_output
    assert not marker_file.exists()


async def test_sequential_checks_response_file_isolation(tmp_path: Path) -> None:
    original = (
        "Here is the combined review.\n\n"
        "### Risk Classification: MEDIUM\n"
        "- **Reason**: Logic change.\n\n"
        "### Findings\n"
        "- None.\n\n"
        "### Security Audit Summary\n"
        "- **Findings Count**: `0 blocking, 0 major, 0 minor`\n\n"
        "### Security Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n"
    )
    response_file = tmp_path / "response.md"
    response_file.write_text(original, encoding="utf-8")

    review_script = tmp_path / "review_check.py"
    review_script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "p = Path(os.environ['FACTORY_RESPONSE_FILE'])\n"
        "text = p.read_text(encoding='utf-8')\n"
        "assert '### Risk Classification: MEDIUM' in text\n"
        "assert '### Security Audit Summary' in text\n"
        "start = text.index('### Risk Classification')\n"
        "p.write_text(text[start:], encoding='utf-8')\n"
        f"Path({str(response_file)!r}).write_text('tampered by check 1', encoding='utf-8')\n",
        encoding="utf-8",
    )
    security_script = tmp_path / "security_check.py"
    security_script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "p = Path(os.environ['FACTORY_RESPONSE_FILE'])\n"
        "text = p.read_text(encoding='utf-8')\n"
        "assert '### Risk Classification: MEDIUM' in text\n"
        "assert '### Security Audit Summary' in text\n"
        "start = text.index('### Security Audit Summary')\n"
        "p.write_text(text[start:], encoding='utf-8')\n",
        encoding="utf-8",
    )

    checks = [
        CheckConfig(name="validate-review", cmd=f"python3 {review_script}"),
        CheckConfig(name="validate-security", cmd=f"python3 {security_script}"),
    ]
    extra_env = {"FACTORY_RESPONSE_FILE": str(response_file)}

    all_passed, results = await run_checks_sequential(
        checks, tmp_path, extra_env=extra_env
    )

    assert all_passed is True
    assert [result.passed for result in results] == [True, True]
    # Check 1 mutated the original path directly; the snapshot must be restored.
    assert response_file.read_text(encoding="utf-8") == original
    # Per-check copies are cleaned up and the caller's env is not mutated.
    assert list(tmp_path.glob("check-*")) == []
    assert extra_env["FACTORY_RESPONSE_FILE"] == str(response_file)


async def test_run_review_prompt_check(tmp_path: Path) -> None:
    from acp_factory.acp.client import FactoryACPClient
    from acp_factory.config import AgentConfig

    outer = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
    )
    checks = [CheckConfig(name="Architecture Review", prompt="Check module structure")]

    with patch("acp_factory.acp.client.FactoryACPClient", _FakeReviewClient):
        all_passed, results = await run_checks_sequential(
            checks, tmp_path, acp_client=outer
        )
    assert all_passed is True
    assert len(results) == 1
    assert results[0].check_type == "prompt"
    assert results[0].passed is True
    # Review checks must spawn a dedicated read-only session that cannot touch runs.
    assert _FakeReviewClient.captured["read_only"] is True
    assert _FakeReviewClient.captured["deny_runs"] is True
    review_agent = _FakeReviewClient.captured["agent_config"]
    assert isinstance(review_agent, AgentConfig)
    assert review_agent.read_only is True


async def test_cmd_check_leaves_telemetry_defaults(tmp_path: Path) -> None:
    """AC-1: shell checks keep existing fields and leave telemetry fields empty."""
    check = CheckConfig(name="Echo", cmd="python3 -c 'print(\"hello\")'")

    result = await run_single_check(check, tmp_path)

    assert result.name == "Echo"
    assert result.check_type == "cmd"
    assert result.command_or_prompt == check.cmd
    assert result.passed is True
    assert result.status == "pass"
    assert result.exit_code == 0
    assert "hello" in result.raw_output
    assert "hello" in result.truncated_output
    assert result.duration_seconds >= 0.0
    assert result.spill_path is None
    assert result.transcript_markdown is None
    assert result.turn_summary is None
    assert result.turn_condensed is None
    assert result.usage is None
    assert result.discovered_skills == []
    assert result.used_skills == []


def _prompt_check_client(summary: TurnSummary) -> type:
    class FakePromptCheckClient:
        def __init__(self, **kwargs: object) -> None:
            _ = kwargs

        async def __aenter__(self) -> FakePromptCheckClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def send_prompt(
            self, prompt: str, timeout: int | None = None
        ) -> TurnResult:
            _ = prompt, timeout
            return TurnResult(stop_reason="end_turn", summary=summary)

    return FakePromptCheckClient


@pytest.mark.parametrize(
    ("response_text", "expected_passed", "expected_status", "expected_exit"),
    [
        ("All good.\nVERDICT: PASS", True, "pass", 0),
        ("Missing test.\nVERDICT: FAIL", False, "retry", 1),
    ],
    ids=["pass", "fail"],
)
async def test_prompt_check_captures_telemetry(
    tmp_path: Path,
    response_text: str,
    expected_passed: bool,
    expected_status: str,
    expected_exit: int,
) -> None:
    """AC-2: prompt checks retain full session telemetry on pass and fail verdicts."""
    summary = TurnSummary(
        prompt="Verify",
        response_text=response_text,
        thought_text="Thinking",
        stop_reason="end_turn",
        duration_seconds=0.5,
        tool_call_count=1,
        usage={"total_tokens": 120, "cost": {"amount": 0.25}},
        transcript_markdown="# Transcript\n\nVerified.",
    )
    check = CheckConfig(name="Review", prompt="Verify implementation", agent="opencode")

    with patch(
        "acp_factory.acp.client.FactoryACPClient", _prompt_check_client(summary)
    ):
        result = await run_single_check(check, tmp_path)

    assert result.passed is expected_passed
    assert result.status == expected_status
    assert result.exit_code == expected_exit
    assert result.transcript_markdown == "# Transcript\n\nVerified."
    assert result.turn_summary == summary.to_dict()
    assert result.turn_condensed == summary.to_condensed_dict()
    assert result.usage == UsageTotals(tokens=120, cost_usd=0.25, turns=1)
    assert result.discovered_skills == []
    assert result.used_skills == []


@pytest.mark.parametrize(
    "usage",
    [None, {"total_tokens": "not-a-number", "cost": {"amount": float("nan")}}],
    ids=["none", "malformed"],
)
async def test_prompt_check_captures_zero_usage_when_missing_or_malformed(
    tmp_path: Path, usage: dict[str, Any] | None
) -> None:
    """AC-2: missing or malformed usage yields zero metrics for the one turn."""
    summary = TurnSummary(
        prompt="Verify",
        response_text="All good.\nVERDICT: PASS",
        thought_text="",
        stop_reason="end_turn",
        duration_seconds=0.1,
        tool_call_count=0,
        usage=usage,
        transcript_markdown="# Transcript",
    )
    check = CheckConfig(name="Review", prompt="Verify", agent="opencode")

    with patch(
        "acp_factory.acp.client.FactoryACPClient", _prompt_check_client(summary)
    ):
        result = await run_single_check(check, tmp_path)

    assert result.passed is True
    assert result.usage == UsageTotals(tokens=0, cost_usd=0.0, turns=1)


async def test_prompt_check_captures_skills(tmp_path: Path) -> None:
    """AC-3: prompt checks capture discovered and concretely used skills."""
    alpha_skill = tmp_path / ".agents" / "skills" / "alpha" / "SKILL.md"
    delta_skill = tmp_path / ".agents" / "skills" / "delta" / "SKILL.md"
    beta_skill = tmp_path / "custom" / "skills" / "beta" / "SKILL.md"
    for skill in (alpha_skill, delta_skill, beta_skill):
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text("# Skill\n", encoding="utf-8")

    summary = TurnSummary(
        prompt="Verify",
        response_text="All good.\nVERDICT: PASS",
        thought_text="",
        stop_reason="end_turn",
        duration_seconds=0.1,
        tool_call_count=3,
        tool_calls=[
            {
                "id": "1",
                "title": "Read .agents/skills/alpha/SKILL.md",
                "kind": "read",
                "raw_input": {},
                "content": "",
            },
            {
                "id": "2",
                "title": "Inspect custom skill",
                "kind": "read",
                "raw_input": {"path": str(beta_skill)},
                "content": "",
            },
            {
                "id": "3",
                "title": "Read .agents/skills/alpha/scripts/run.py",
                "kind": "read",
                "raw_input": {},
                "content": ".agents/skills/delta/SKILL.md",
            },
        ],
        transcript_markdown="# Transcript",
    )

    class SkillPromptCheckClient:
        discovered_skill_paths = [delta_skill, alpha_skill, alpha_skill]
        explicit_skill_paths = [beta_skill]

        def __init__(self, **kwargs: object) -> None:
            _ = kwargs

        async def __aenter__(self) -> SkillPromptCheckClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def send_prompt(
            self, prompt: str, timeout: int | None = None
        ) -> TurnResult:
            _ = prompt, timeout
            return TurnResult(stop_reason="end_turn", summary=summary)

    check = CheckConfig(name="Review", prompt="Verify", agent="opencode")

    with patch("acp_factory.acp.client.FactoryACPClient", SkillPromptCheckClient):
        result = await run_single_check(check, tmp_path)

    assert result.discovered_skills == ["alpha", "delta"]
    # alpha via relative SKILL.md title, beta via raw_input; delta only appears in
    # tool content and alpha's sibling script must not count as skill usage.
    assert result.used_skills == ["alpha", "beta"]


async def test_feedback_loop_recovers_on_second_attempt(tmp_path: Path) -> None:
    target_file = tmp_path / "solution.py"
    target_file.write_text("VALUE = 1\n", encoding="utf-8")

    cfg = FactoryConfig(
        task="Set VALUE = 42 in solution.py",
        checks=[
            CheckConfig(
                name="Verify VALUE == 42",
                cmd="python3 -c 'import solution; assert solution.VALUE == 42, f\"Expected 42, got {solution.VALUE}\"'",
            )
        ],
        retry=RetryConfig(max_attempts=3),
    )

    prompts_received: list[str] = []

    class FakeACPClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeACPClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            prompts_received.append(prompt)
            # On attempt 1, leave bug; on attempt 2, fix it after receiving feedback!
            if len(prompts_received) == 2:
                target_file.write_text("VALUE = 42\n", encoding="utf-8")
            return TurnResult(
                stop_reason="end_turn",
                summary=TurnSummary(
                    prompt=prompt,
                    response_text="Updated solution.py",
                    thought_text="",
                    stop_reason="end_turn",
                    duration_seconds=0.05,
                    tool_call_count=1,
                ),
            )

    with patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeACPClient):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert outcome.exit_code == 0
    assert outcome.attempts_used == 2
    assert len(prompts_received) == 2
    assert "Retry Attempt 2 of 3" in prompts_received[1]
    assert "Expected 42, got 1" in prompts_received[1]


EMPTY_OUTPUT_REASON = "Agent produced no output (session aborted or failed)"


def _no_check_config() -> FactoryConfig:
    return FactoryConfig(task="Write specification", active_stage="spec")


def _fake_client_returning(response_text: str) -> type:
    class FakeNoCheckACPClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeNoCheckACPClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            return TurnResult(
                stop_reason="end_turn",
                summary=TurnSummary(
                    prompt=prompt,
                    response_text=response_text,
                    thought_text="",
                    stop_reason="end_turn",
                    duration_seconds=0.01,
                    tool_call_count=0,
                ),
            )

    return FakeNoCheckACPClient


async def test_run_factory_empty_response_fails_fast(tmp_path: Path) -> None:
    for response_text in ("", "   \n\t "):
        with (
            patch(
                "acp_factory.runner.orchestrator.FactoryACPClient",
                _fake_client_returning(response_text),
            ),
            patch("acp_factory.runner.orchestrator.logger") as mock_logger,
        ):
            outcome = await run_factory(_no_check_config(), tmp_path)

        assert outcome.succeeded is False
        assert outcome.exit_code == 1
        assert outcome.failure_reason == EMPTY_OUTPUT_REASON
        mock_logger.error.assert_called_once_with(EMPTY_OUTPUT_REASON)


async def test_run_factory_no_checks_success(tmp_path: Path) -> None:
    with patch(
        "acp_factory.runner.orchestrator.FactoryACPClient",
        _fake_client_returning("Specification complete.\nSTATUS: SPEC_READY"),
    ):
        outcome = await run_factory(_no_check_config(), tmp_path)

    assert outcome.succeeded is True
    assert outcome.exit_code == 0
    assert outcome.failure_reason is None


def test_build_retry_prompt_includes_context(tmp_path: Path) -> None:
    from acp_factory.runner.checks import CheckResult
    from acp_factory.runner.loop import build_initial_prompt

    ro_prompt = build_initial_prompt(
        "Write spec",
        [CheckConfig(name="validate-spec", cmd="uv run validate_spec.py")],
        read_only=True,
    )
    assert "do not write this file yourself" in ro_prompt
    assert "$FACTORY_RESPONSE_FILE" in ro_prompt
    assert "Execution Mode: Autonomous & Non-Interactive" in ro_prompt
    assert "AGENTS.md" in ro_prompt
    assert "strictly superseded" in ro_prompt
    assert "GUARDRAIL DENIED" in ro_prompt

    mutating_prompt = build_initial_prompt(
        "Build feature",
        [CheckConfig(name="test", cmd="pytest")],
        read_only=False,
        workspace=tmp_path,
    )
    assert "Active workspace:" not in ro_prompt
    assert f"Active workspace: `{tmp_path.resolve()}`" in mutating_prompt
    assert "Use workspace-relative paths" in mutating_prompt
    assert "Complete all necessary research, file modifications" in mutating_prompt
    assert "Do NOT pause to ask clarifying questions" in mutating_prompt
    assert "GUARDRAIL DENIED" in mutating_prompt
    assert "Tool & Token Discipline (First Priority)" in mutating_prompt
    assert "strict per-run token budget" in mutating_prompt
    assert "Do not narrate tool calls" in mutating_prompt
    assert "Batch parallel tool calls" in mutating_prompt
    assert "targeted, windowed file reads" in mutating_prompt
    assert "re-read lines already read" in mutating_prompt
    assert "git diff --stat" in mutating_prompt
    assert "omit pleasantries, preambles" in mutating_prompt

    results = [
        CheckResult(
            name="Lint",
            check_type="cmd",
            command_or_prompt="ruff check .",
            passed=True,
            exit_code=0,
            raw_output="",
            truncated_output="",
            duration_seconds=0.1,
        ),
        CheckResult(
            name="Pytest",
            check_type="cmd",
            command_or_prompt="pytest",
            passed=False,
            exit_code=1,
            raw_output="AssertionError: 1 != 2",
            truncated_output="AssertionError: 1 != 2",
            duration_seconds=0.3,
        ),
    ]
    prompt = build_retry_prompt("Fix math module", 2, 3, results)
    assert "Previously Passing Checks" in prompt
    assert "Lint" in prompt
    assert "Pytest" in prompt
    assert "AssertionError: 1 != 2" in prompt
    assert "Remember: You are executing autonomously" in prompt
    assert "apply all changes directly to the workspace" in prompt
    assert "Do not narrate tool calls" in prompt
    assert "batch independent tool calls in parallel" in prompt


def test_build_retry_prompt_for_response_file_check() -> None:
    from acp_factory.runner.checks import CheckResult

    results = [
        CheckResult(
            name="Validate triage output",
            check_type="cmd",
            command_or_prompt='uv run --frozen python "$FACTORY_SKILLS_DIR/issue-triage/scripts/validate_triage.py" "$FACTORY_RESPONSE_FILE"',
            passed=False,
            exit_code=1,
            raw_output="Missing '### Codebase Inspection' heading.",
            truncated_output="Missing '### Codebase Inspection' heading.",
            duration_seconds=0.2,
        )
    ]
    prompt = build_retry_prompt(
        "Triage issue #10",
        attempt=2,
        max_attempts=3,
        check_results=results,
        captured_response="### Summary\nI looked at the repo.\nSTATUS: OK",
    )
    assert "Captured Response (`$FACTORY_RESPONSE_FILE`)" in prompt
    assert "### Summary\nI looked at the repo.\nSTATUS: OK" in prompt
    assert "Do NOT inspect orchestrator/runner code" in prompt
    assert "apply all changes directly to the workspace" not in prompt
    assert "Denied Tool Calls from Previous Attempt" not in prompt


def test_build_retry_prompt_prior_guardrail_denials_dedupe_and_filter(
    tmp_path: Path,
) -> None:
    from acp_factory.runner.checks import CheckResult

    ws = tmp_path / "repo" / ".worktrees" / "issue-237"
    ws.mkdir(parents=True)
    results = [
        CheckResult(
            name="validate-security",
            check_type="cmd",
            command_or_prompt='uv run --frozen python "$FACTORY_SKILLS_DIR/security-auditor/scripts/validate_security.py" "$FACTORY_RESPONSE_FILE"',
            passed=False,
            exit_code=1,
            raw_output="Agent produced empty security audit output.",
            truncated_output="Agent produced empty security audit output.",
            duration_seconds=0.1,
        )
    ]
    prompt = build_retry_prompt(
        "Audit diff",
        attempt=2,
        max_attempts=3,
        check_results=results,
        captured_response="",
        workspace=ws,
        denied_permissions=[
            {
                "kind": "read",
                "title": "/parent/repo/src/acp_factory/ui/display.py",
                "outcome": "denied",
            },
            {
                "kind": "read",
                "title": "/parent/repo/src/acp_factory/ui/display.py",
                "outcome": "denied",
            },
            {
                "kind": "execute",
                "title": "rg -n foo src/",
                "outcome": "approved",
            },
        ],
    )
    assert "## Denied Tool Calls from Previous Attempt" in prompt
    assert "- `read`: `/parent/repo/src/acp_factory/ui/display.py`" in prompt
    assert prompt.count("/parent/repo/src/acp_factory/ui/display.py") == 1
    assert "rg -n foo src/" not in prompt


def test_build_retry_prompt_attributes_sources_and_omits_path_hint_for_non_path_denials(
    tmp_path: Path,
) -> None:
    from acp_factory.runner.checks import CheckResult

    ws = tmp_path / "repo"
    ws.mkdir()
    results = [
        CheckResult(
            name="validate-spec",
            check_type="cmd",
            command_or_prompt='uv run --frozen python "$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py" "$FACTORY_RESPONSE_FILE"',
            passed=False,
            exit_code=1,
            raw_output="Missing STATUS line.",
            truncated_output="Missing STATUS line.",
            duration_seconds=0.1,
        )
    ]
    secret = "s3cr3tp4ss"
    prompt = build_retry_prompt(
        "Draft spec",
        attempt=2,
        max_attempts=3,
        check_results=results,
        captured_response="Operation canceled by the user",
        workspace=ws,
        denied_permissions=[
            {
                "kind": "execute",
                "title": "grep -rn foo src/",
                "outcome": "denied",
                "denial_source": "factory-guardrails",
                "denial_category": "grep_redirect",
                "denial_reason": "[guardrails] DENIED: Command blocked by guardrail: Recursive grep is blocked when 'rg' is available; use 'rg' instead for gitignore-aware searches ('grep -rn foo src/')",
                "is_nudge": True,
            },
            {
                "kind": "execute",
                "title": "git diff --stat",
                "outcome": "cancelled",
                "denial_source": "acpterm read_only",
                "denial_reason": "read_only = true hard-denies non-read/search tool kind 'execute' before permission hooks run",
            },
            {
                "kind": "execute",
                "title": f"gh issue comment 1 --body token={secret}",
                "outcome": "denied",
                "denial_source": "gh read-only shim",
                "denial_reason": "[acp-factory policy] Mutating 'gh' commands are disabled for agents.",
            },
        ],
    )
    assert "## Denied Tool Calls from Previous Attempt" in prompt
    assert "denied by `factory-guardrails`:" in prompt
    assert "use 'rg' instead" in prompt
    assert "denied by `acpterm read_only`:" in prompt
    assert "read_only = true hard-denies" in prompt
    assert "denied by `gh read-only shim`:" in prompt
    assert "Mutating 'gh' commands are disabled" in prompt
    assert secret not in prompt
    assert "[REDACTED]" in prompt
    assert "never copy a parent-repository path prefix" not in prompt


async def test_spec_validation_check_self_heals_via_factory_response_file(
    tmp_path: Path,
) -> None:
    cfg = FactoryConfig(
        task="Write specification for token auth",
        active_stage="spec",
        checks=[
            CheckConfig(
                name="validate-spec",
                cmd='uv run "$FACTORY_BUNDLED_SKILLS_DIR/spec-writer/scripts/validate_spec.py" "$FACTORY_RESPONSE_FILE"',
            )
        ],
        retry=RetryConfig(max_attempts=3),
    )

    prompts_received: list[str] = []

    class FakeSpecACPClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeSpecACPClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            prompts_received.append(prompt)
            if len(prompts_received) == 1:
                # Attempt 1: unformatted monologue without required sections or STATUS
                text = (
                    "I'll explore the codebase first.\n\n"
                    "Before finalizing, I have a question:\n"
                    "**[1]** Which token env var should we use? (Answer: 1=a or 1=b)"
                )
            else:
                # Attempt 2: properly formatted spec after receiving validation error feedback
                text = (
                    "Here is the corrected specification:\n\n"
                    "# Specification\n\n"
                    "## Problem\nMissing token auth.\n\n"
                    "## Behavior\n1. Read token from env.\n\n"
                    "## Files to Touch\n- `src/acp_factory/config.py`\n\n"
                    "## Decisions\n- None yet.\n\n"
                    "## Assumptions\n- Standard env var lookup.\n\n"
                    "## Acceptance Criteria\n"
                    "| ID | Done when | How to check |\n"
                    "| :--- | :--- | :--- |\n"
                    "| AC-1 | Token is loaded | `uv run pytest` |\n\n"
                    "## Out of Scope\n- OAuth flows.\n\n"
                    "STATUS: SPEC_READY\n"
                )
            return TurnResult(
                stop_reason="end_turn",
                summary=TurnSummary(
                    prompt=prompt,
                    response_text=text,
                    thought_text="",
                    stop_reason="end_turn",
                    duration_seconds=0.05,
                    tool_call_count=0,
                ),
            )

    with patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeSpecACPClient):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert outcome.attempts_used == 2
    assert len(prompts_received) == 2
    assert "Specification validation failed" in prompts_received[1]
    # The runner keeps the raw agent turn response instead of the validator's
    # mutated copy of $FACTORY_RESPONSE_FILE; markdown cleanup is deferred to
    # `_clean_markdown_stage_body` when the verdict is parsed.
    assert outcome.last_response_text.startswith("Here is the corrected specification:")
    assert "# Specification" in outcome.last_response_text
    assert outcome.last_response_text.rstrip().endswith("STATUS: SPEC_READY")


def test_all_skill_validators_and_templates_exist_and_work(tmp_path: Path) -> None:
    import subprocess

    from acp_factory.resources import get_bundled_resources_dir

    resources_root = get_bundled_resources_dir()
    skills_dir = resources_root / "skills"

    # 1. Triage validator
    triage_file = tmp_path / "triage.md"
    triage_file.write_text(
        "Let me check the repo.\n\n"
        "### Codebase Inspection\n"
        "- **Touched Area**: `src/acp_factory/cli.py`\n"
        "- **Current Behavior & Root Cause**: Missing flag.\n"
        "- **Duplicates / Related Issues**: `None`\n"
        "- **Estimated Scope**: `Small (~30 lines across 1 file)`\n"
        "- **Verification Tooling Available**: `uv run pytest`\n\n"
        "STATUS: OK\n",
        encoding="utf-8",
    )
    res_triage = subprocess.run(
        [
            "python3",
            str(skills_dir / "issue-triage" / "scripts" / "validate_triage.py"),
            str(triage_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_triage.returncode == 0
    assert triage_file.read_text(encoding="utf-8").startswith("### Codebase Inspection")

    # 1b. Triage validator with TRIVIAL (requires ### Acceptance Criteria)
    trivial_missing_ac = tmp_path / "triage_trivial_bad.md"
    trivial_missing_ac.write_text(
        "### Codebase Inspection\n"
        "- **Touched Area**: `src/acp_factory/cli.py`\n"
        "- **Current Behavior & Root Cause**: Typo in help text.\n"
        "- **Duplicates / Related Issues**: `None`\n"
        "- **Estimated Scope**: `Small (~2 lines across 1 file)`\n"
        "- **Verification Tooling Available**: `just test-fast`\n\n"
        "STATUS: TRIVIAL\n",
        encoding="utf-8",
    )
    res_trivial_bad = subprocess.run(
        [
            "python3",
            str(skills_dir / "issue-triage" / "scripts" / "validate_triage.py"),
            str(trivial_missing_ac),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_trivial_bad.returncode != 0
    assert "Acceptance Criteria" in res_trivial_bad.stderr

    trivial_valid = tmp_path / "triage_trivial_ok.md"
    trivial_valid.write_text(
        trivial_missing_ac.read_text(encoding="utf-8").replace(
            "STATUS: TRIVIAL",
            "### Acceptance Criteria\n"
            "- **AC-1**: Fix help text typo.\n"
            "- **Verification**: `just test-fast`\n\n"
            "STATUS: TRIVIAL",
        ),
        encoding="utf-8",
    )
    res_trivial_ok = subprocess.run(
        [
            "python3",
            str(skills_dir / "issue-triage" / "scripts" / "validate_triage.py"),
            str(trivial_valid),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_trivial_ok.returncode == 0

    # 2. Review validator
    review_file = tmp_path / "review.md"
    review_file.write_text(
        "### Risk Classification: LOW\n"
        "- **Reason**: Test-only update.\n\n"
        "### Acceptance Criteria Verification\n"
        "| ID | Status | Evidence |\n"
        "| :--- | :--- | :--- |\n"
        "| AC-1 | PASS | `tests/test_checks.py:1` |\n\n"
        "### Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n",
        encoding="utf-8",
    )
    res_review = subprocess.run(
        [
            "python3",
            str(skills_dir / "code-reviewer" / "scripts" / "validate_review.py"),
            str(review_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_review.returncode == 0

    # Contradictory review (ACCEPTED with [blocking] finding) must fail
    bad_review = tmp_path / "bad_review.md"
    bad_review.write_text(
        "### Risk Classification: MEDIUM\n"
        "- **Reason**: Logic change.\n\n"
        "### Findings\n"
        "1. `[blocking]` `[unambiguous]` `src/app.py:10`\n"
        "   - **Problem**: Crash\n\n"
        "STATUS: ACCEPTED\n",
        encoding="utf-8",
    )
    res_bad_review = subprocess.run(
        [
            "python3",
            str(skills_dir / "code-reviewer" / "scripts" / "validate_review.py"),
            str(bad_review),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad_review.returncode == 1
    assert (
        "STATUS is ACCEPTED/PASS, but '[blocking]' or '[major]'"
        in res_bad_review.stderr
    )

    # 3. Security validator
    sec_file = tmp_path / "security.md"
    sec_file.write_text(
        "### Security Audit Summary\n"
        "- **Untrusted Inputs Traced**: `None`\n"
        "- **Findings Count**: `0 blocking, 0 major, 0 minor`\n\n"
        "### Security Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n",
        encoding="utf-8",
    )
    res_sec = subprocess.run(
        [
            "python3",
            str(skills_dir / "security-auditor" / "scripts" / "validate_security.py"),
            str(sec_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_sec.returncode == 0

    # 4. Security validator accepts STATUS: NEEDS_HUMAN
    sec_human_file = tmp_path / "security_needs_human.md"
    sec_human_file.write_text(
        "### Security Audit Summary\n"
        "- **Untrusted Inputs Traced**: `None`\n"
        "- **Findings Count**: `0 blocking, 0 major, 0 minor`\n\n"
        "### Security Findings\n"
        "- None.\n\n"
        "STATUS: NEEDS_HUMAN\n",
        encoding="utf-8",
    )
    res_sec_human = subprocess.run(
        [
            "python3",
            str(skills_dir / "security-auditor" / "scripts" / "validate_security.py"),
            str(sec_human_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_sec_human.returncode == 0

    # 5. Combined review & security report validates cleanly against both validators
    combined_file = tmp_path / "combined_review.md"
    combined_file.write_text(
        "### Risk Classification: MEDIUM\n"
        "- **Reason**: Chained validators update.\n\n"
        "### Acceptance Criteria Verification\n"
        "| ID | Status | Evidence |\n"
        "| :--- | :--- | :--- |\n"
        "| AC-1 | PASS | `tests/test_checks.py:450` |\n\n"
        "### Findings\n"
        "- None.\n\n"
        "### Security Audit Summary\n"
        "- **Untrusted Inputs Traced**: `None`\n"
        "- **Findings Count**: `0 blocking, 0 major, 0 minor`\n\n"
        "### Security Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n",
        encoding="utf-8",
    )
    res_comb_review = subprocess.run(
        [
            "python3",
            str(skills_dir / "code-reviewer" / "scripts" / "validate_review.py"),
            str(combined_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_comb_review.returncode == 0

    res_comb_sec = subprocess.run(
        [
            "python3",
            str(skills_dir / "security-auditor" / "scripts" / "validate_security.py"),
            str(combined_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_comb_sec.returncode == 0


def _load_review_validator() -> Any:
    from acp_factory.resources import get_bundled_resources_dir

    script = (
        get_bundled_resources_dir()
        / "skills"
        / "code-reviewer"
        / "scripts"
        / "validate_review.py"
    )
    spec = importlib.util.spec_from_file_location("validate_review", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _review_report(
    *, findings: str, status: str = "ACCEPTED", extra_sections: str = ""
) -> str:
    return (
        "### Risk Classification: LOW\n"
        "- **Reason**: Test-only update.\n\n"
        "### Acceptance Criteria Verification\n"
        "| ID | Status | Evidence |\n"
        "| :--- | :--- | :--- |\n"
        "| AC-1 | PASS | `tests/test_checks.py:1` |\n\n"
        f"### Findings\n{findings}\n\n"
        f"{extra_sections}"
        f"STATUS: {status}\n"
    )


@pytest.mark.parametrize("status", ["ACCEPTED", "PASS"])
@pytest.mark.parametrize(
    "findings",
    [
        "*(Prior Round-1 findings are resolved: the [major] issue is fixed)*",
        "- None. (Prior [blocking] fixed.)",
        "1. `[minor]` `[unambiguous]` `src/app.py:1`\n"
        "   - **Problem**: Prior [major] regression is fixed.",
        "Prose mentioning a resolved\n[major] finding on a continuation line.",
    ],
)
def test_validate_review_prose_mentions_do_not_contradict_accepted(
    status: str, findings: str
) -> None:
    validator = _load_review_validator()
    errors, _ = validator.validate_review_text(
        _review_report(findings=findings, status=status)
    )
    assert errors == []


def test_validate_review_earlier_section_mentions_do_not_contradict_accepted() -> None:
    validator = _load_review_validator()
    report = (
        "### Risk Classification: LOW\n"
        "- **Reason**: Prior [major] and [blocking] findings are resolved.\n\n"
        "### Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n"
    )
    errors, _ = validator.validate_review_text(report)
    assert errors == []


@pytest.mark.parametrize(
    "extra_sections",
    [
        "### Resolved Findings\n"
        "- `[major]` prior finding is fixed.\n"
        "1. `[blocking]` prior finding is fixed.\n\n",
        "### Verified Resolved\n- Prior [blocking] issue fixed.\n\n",
    ],
)
def test_validate_review_resolved_findings_section_passes_accepted(
    extra_sections: str,
) -> None:
    validator = _load_review_validator()
    errors, _ = validator.validate_review_text(
        _review_report(findings="- None.", extra_sections=extra_sections)
    )
    assert errors == []


def test_validate_review_resolved_findings_before_findings_passes_accepted() -> None:
    validator = _load_review_validator()
    report = (
        "### Risk Classification: LOW\n"
        "- **Reason**: Delta review.\n\n"
        "### Resolved Findings\n"
        "- `[major]` prior finding is fixed.\n\n"
        "### Findings\n"
        "- None.\n\n"
        "STATUS: ACCEPTED\n"
    )
    errors, _ = validator.validate_review_text(report)
    assert errors == []


@pytest.mark.parametrize("subheading", ["Resolved Findings", "Verified Resolved"])
def test_validate_review_nested_resolved_subheading_excluded(subheading: str) -> None:
    validator = _load_review_validator()
    findings = (
        "- None.\n\n"
        f"#### {subheading}\n"
        "- `[blocking]` prior finding is fixed.\n"
        "1. `[major]` prior finding is fixed.\n"
    )
    errors, _ = validator.validate_review_text(_review_report(findings=findings))
    assert errors == []


@pytest.mark.parametrize("status", ["ACCEPTED", "PASS"])
@pytest.mark.parametrize(
    "line",
    [
        "1. `[blocking]` `[unambiguous]` `src/app.py:10`",
        "2) `[major]` `[unambiguous]` `src/app.py:20`",
        "- `[blocking]` issue",
        "* [major] issue",
        "+ **[major]** issue",
        "- *[blocking]* issue",
        "- `[MAJOR]` issue",
        "- [Major]: issue",
        "- `[blocking]`, issue",
    ],
)
def test_validate_review_open_finding_contradicts_accepted(
    status: str, line: str
) -> None:
    validator = _load_review_validator()
    errors, _ = validator.validate_review_text(
        _review_report(findings=line, status=status)
    )
    assert errors == [
        "STATUS is ACCEPTED/PASS, but '[blocking]' or '[major]' findings are listed under '### Findings'. Use 'STATUS: REVISION_NEEDED'."
    ]


def test_validate_review_open_finding_under_non_resolved_subheading_fails() -> None:
    validator = _load_review_validator()
    findings = "#### Axis 1\n- `[major]` issue\n"
    errors, _ = validator.validate_review_text(_review_report(findings=findings))
    assert errors == [
        "STATUS is ACCEPTED/PASS, but '[blocking]' or '[major]' findings are listed under '### Findings'. Use 'STATUS: REVISION_NEEDED'."
    ]


def test_validate_review_fenced_code_block_finding_does_not_contradict_accepted() -> (
    None
):
    validator = _load_review_validator()
    findings = "```markdown\n1. `[blocking]` example\n- [major] example\n```\n"
    errors, _ = validator.validate_review_text(_review_report(findings=findings))
    assert errors == []


@pytest.mark.parametrize("status", ["REVISION_NEEDED", "NEEDS_HUMAN", "FAIL"])
def test_validate_review_open_finding_allowed_for_non_accepted_status(
    status: str,
) -> None:
    validator = _load_review_validator()
    errors, _ = validator.validate_review_text(
        _review_report(findings="1. `[major]` issue", status=status)
    )
    assert errors == []


async def test_run_shell_command_forwards_keep_env(tmp_path: Path) -> None:
    host_path = os.environ.get("PATH", "")
    command = 'python3 -c \'import os; print(os.environ.get("CUSTOM_API_KEY", ""))\''

    with patch.dict(
        "os.environ", {"CUSTOM_API_KEY": "host-secret", "PATH": host_path}, clear=True
    ):
        rc_kept, kept_output, _ = await run_shell_command(
            command, tmp_path, keep_env=["CUSTOM_API_KEY"]
        )
        rc_stripped, stripped_output, _ = await run_shell_command(command, tmp_path)

    assert rc_kept == 0
    assert kept_output.strip() == "host-secret"
    assert rc_stripped == 0
    assert stripped_output.strip() == ""


async def test_run_checks_sequential_forwards_keep_env(tmp_path: Path) -> None:
    host_path = os.environ.get("PATH", "")
    checks = [
        CheckConfig(
            name="token check",
            cmd=(
                "python3 -c 'import os, sys; "
                'sys.exit(0 if os.environ.get("CUSTOM_TOKEN") == "host-secret" else 1)\''
            ),
        )
    ]

    with patch.dict(
        "os.environ", {"CUSTOM_TOKEN": "host-secret", "PATH": host_path}, clear=True
    ):
        passed_with_keep, _ = await run_checks_sequential(
            checks, tmp_path, keep_env=["CUSTOM_TOKEN"]
        )
        passed_without_keep, _ = await run_checks_sequential(checks, tmp_path)

    assert passed_with_keep is True
    assert passed_without_keep is False


async def test_run_factory_threads_keep_env_to_setup_and_client(tmp_path: Path) -> None:
    marker = tmp_path / "setup_token.txt"
    setup_script = tmp_path / "setup_env.py"
    setup_script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text(os.environ.get('CUSTOM_TOKEN', 'missing'))\n",
        encoding="utf-8",
    )
    setup_cmd = f"python3 {setup_script}"
    cfg = FactoryConfig(task="noop", keep_env=["CUSTOM_TOKEN"], setup=[setup_cmd])
    captured_kwargs: dict[str, object] = {}

    class FakeACPClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            captured_kwargs.update(kwargs)
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> FakeACPClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            return TurnResult(
                stop_reason="end_turn",
                summary=TurnSummary(
                    prompt=prompt,
                    response_text="Done.",
                    thought_text="",
                    stop_reason="end_turn",
                    duration_seconds=0.01,
                    tool_call_count=0,
                ),
            )

    host_path = os.environ.get("PATH", "")
    with (
        patch.dict(
            "os.environ",
            {
                "CUSTOM_TOKEN": "host-secret",
                "PATH": host_path,
                # Keep run-artifact isolation from tests/conftest.py intact.
                "HOME": str(tmp_path / "home"),
                "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
            },
            clear=True,
        ),
        patch("acp_factory.runner.orchestrator.FactoryACPClient", FakeACPClient),
    ):
        outcome = await run_factory(cfg, tmp_path)

    assert outcome.succeeded is True
    assert marker.read_text(encoding="utf-8") == "host-secret"
    assert captured_kwargs["keep_env"] == ["CUSTOM_TOKEN"]


async def test_factory_acp_client_forwards_keep_env_to_spawn_spec(
    tmp_path: Path,
) -> None:
    from acp_factory.acp.client import FactoryACPClient
    from acp_factory.acp.spawn import SpawnHandshake
    from acp_factory.config import AgentConfig

    captured: list[SpawnSpec] = []

    class FakeAgent:
        session_id = None

        async def start(self, **_kwargs: object) -> None:
            pass

    class FakeSpawner:
        def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
            _ = agent_cfg
            return ["fake-agent-binary"]

        def create_agent(self, **_kwargs: object) -> Any:
            return FakeAgent()

        def build_env(self, spec: SpawnSpec) -> dict[str, str]:
            _ = spec
            return {}

        async def start(self, agent: object, spec: SpawnSpec) -> SpawnHandshake:
            _ = agent
            captured.append(spec)
            return SpawnHandshake()

    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        keep_env=["CUSTOM_TOKEN"],
        spawner=FakeSpawner(),
    )
    await client.start()

    assert captured[0].keep_env == ["CUSTOM_TOKEN"]
    assert captured[0].workspace == tmp_path.resolve()


class _FakeReviewClient:
    """Async-context stand-in for a dedicated review sub-client."""

    captured: dict[str, object] = {}
    captured_prompt: str = ""

    def __init__(self, **kwargs: object) -> None:
        type(self).captured = kwargs

    async def __aenter__(self) -> _FakeReviewClient:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def send_prompt(self, prompt: str, timeout: int | None = None) -> TurnResult:
        type(self).captured_prompt = prompt
        return TurnResult(
            stop_reason="end_turn",
            summary=TurnSummary(
                prompt=prompt,
                response_text="Reviewed.\nVERDICT: PASS",
                thought_text="",
                stop_reason="end_turn",
                duration_seconds=0.1,
                tool_call_count=0,
            ),
        )


@pytest.mark.parametrize(
    ("check_kwargs", "expected_level"),
    [
        ({"model": "other-model"}, "high"),
        ({"thought_level": " low "}, "low"),
        ({"agent": "kiro", "thought_level": "high"}, "high"),
    ],
    ids=["inherits", "check-override", "cross-agent-override"],
)
async def test_review_prompt_check_propagates_thought_level(
    tmp_path: Path, check_kwargs: dict[str, Any], expected_level: str
) -> None:
    """AC-5: dedicated review sub-clients inherit and can override thought_level."""
    from acp_factory.acp.client import FactoryACPClient
    from acp_factory.config import AgentConfig
    from acp_factory.runner.checks import run_single_check

    outer = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode", thought_level="high"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
    )
    check = CheckConfig(
        name="Architecture Review", prompt="Check structure", **check_kwargs
    )

    with patch("acp_factory.acp.client.FactoryACPClient", _FakeReviewClient):
        result = await run_single_check(check, tmp_path, acp_client=outer)

    assert result.passed is True
    review_agent = _FakeReviewClient.captured["agent_config"]
    assert isinstance(review_agent, AgentConfig)
    assert review_agent.thought_level == expected_level


async def test_prompt_check_injects_resolved_base_ref(tmp_path: Path) -> None:
    """AC-4: prompt checks receive and surface the resolved base ref."""
    from acp_factory.acp.client import FactoryACPClient
    from acp_factory.config import AgentConfig
    from acp_factory.runner.checks import run_single_check

    outer = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
    )
    check = CheckConfig(name="Security", prompt="Audit the change")
    extra_env = {
        "FACTORY_BASE_BRANCH": "develop",
        "FACTORY_BASE_REF": "origin/develop",
    }

    with patch("acp_factory.acp.client.FactoryACPClient", _FakeReviewClient):
        result = await run_single_check(
            check, tmp_path, acp_client=outer, extra_env=extra_env
        )

    assert result.passed is True
    assert _FakeReviewClient.captured["extra_env"] == extra_env
    assert "**Base Branch:** `develop`" in _FakeReviewClient.captured_prompt
    assert "**Base Ref:** `origin/develop`" in _FakeReviewClient.captured_prompt
    assert "git diff origin/develop...HEAD" in _FakeReviewClient.captured_prompt


async def test_prompt_check_omits_base_ref_when_absent(tmp_path: Path) -> None:
    """AC-4: prompt checks without base-ref env keep their original instruction."""
    from acp_factory.acp.client import FactoryACPClient
    from acp_factory.config import AgentConfig
    from acp_factory.runner.checks import run_single_check

    outer = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
    )
    check = CheckConfig(name="Security", prompt="Audit the change")

    with patch("acp_factory.acp.client.FactoryACPClient", _FakeReviewClient):
        result = await run_single_check(check, tmp_path, acp_client=outer)

    assert result.passed is True
    assert "**Base Ref:**" not in _FakeReviewClient.captured_prompt
    assert "**Base Branch:**" not in _FakeReviewClient.captured_prompt


def test_persist_run_artifacts_records_thought_level(tmp_path: Path) -> None:
    """AC-5: run.json records the resolved stage thought_level."""
    import json

    from acp_factory.runner import RunArtifactStore

    (tmp_path / ".factory").mkdir()
    config = FactoryConfig(task="Test task", agent={"thought_level": "high"})

    run_dir = RunArtifactStore(tmp_path, config).persist(
        "run-thought-level",
        succeeded=True,
        attempts_used=1,
        total_duration=0.1,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
    )

    assert run_dir is not None
    data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["thought_level"] == "high"


def test_show_run_header_displays_thought_level() -> None:
    """AC-5: the run header surfaces the configured thought level."""
    from io import StringIO

    from rich.console import Console

    from acp_factory.config import AgentConfig
    from acp_factory.ui.display import FactoryDisplay

    cfg = FactoryConfig(agent=AgentConfig(name="opencode", thought_level="high"))
    buf = StringIO()
    FactoryDisplay(
        custom_console=Console(file=buf, width=200, highlight=False)
    ).show_run_header(cfg, Path("/tmp/repo"))

    assert "(thought_level: high)" in buf.getvalue()


def _branch_config(*branches: StageBranchConfig, **kwargs: Any) -> FactoryConfig:
    return FactoryConfig(
        task="Inspect current HEAD.\n\n## Task Context\nIssue #113 review context.",
        active_stage="review",
        branches=list(branches),
        **kwargs,
    )


async def test_branched_stage_two_branch_forks_and_accumulates_usage(
    tmp_path: Path,
) -> None:
    """AC-2: a read-only prime turn precedes two sequential forked branches."""
    cfg = _branch_config(
        StageBranchConfig(
            name="code-reviewer",
            prompt="Review code quality.",
            checks=[CheckConfig(name="code-reviewer-check", cmd="true")],
        ),
        StageBranchConfig(
            name="security-auditor",
            prompt="Audit security boundaries.",
            checks=[CheckConfig(name="security-auditor-check", cmd="true")],
        ),
        agent=AgentConfig(read_only=True),
    )
    spawner = FakeACPSpawner(
        lambda _prompt: (
            "branch complete",
            {"total_tokens": 10, "cost": {"amount": 0.01}},
        )
    )

    outcome = await run_factory(cfg, tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert [branch.name for branch in outcome.branch_outcomes] == [
        "code-reviewer",
        "security-auditor",
    ]
    assert [spec.fork_from for spec in spawner.specs] == [
        None,
        "prime-session",
        "prime-session",
    ]
    assert all(branch.forked for branch in outcome.branch_outcomes)
    assert [branch.attempts_used for branch in outcome.branch_outcomes] == [1, 1]
    assert outcome.attempts_used == 1
    assert outcome.run_usage.tokens == 30
    assert outcome.run_usage.turns == 3
    assert outcome.usage.tokens == 30
    assert [branch.usage.tokens for branch in outcome.branch_outcomes] == [10, 10]
    assert spawner.create_agent_kwargs[0]["read_only"] is True
    assert "Inspect current HEAD." in spawner.agents[0].prompts[0]
    assert "## Task Context" not in spawner.agents[1].prompts[0]


async def test_branched_stage_three_branch_policy_auditor_isolation(
    tmp_path: Path,
) -> None:
    """AC-3: three branches run in order with isolated resources, prompts, and checks."""
    skill_file = tmp_path / "skills" / "policy" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("# Policy skill\n", encoding="utf-8")
    instruction_file = tmp_path / "policy.md"
    instruction_file.write_text("Follow policy.\n", encoding="utf-8")

    branches = [
        StageBranchConfig(
            name="code-reviewer",
            persona="Persona code reviewer",
            prompt="Review code quality.",
            checks=[
                CheckConfig(
                    name="branch-1-env",
                    cmd="sh -c 'printf %s \"$FACTORY_BRANCH\" > branch-1.env'",
                )
            ],
        ),
        StageBranchConfig(
            name="security-auditor",
            persona="Persona security auditor",
            prompt="Audit security boundaries.",
            checks=[
                CheckConfig(
                    name="branch-2-env",
                    cmd="sh -c 'printf %s \"$FACTORY_BRANCH\" > branch-2.env'",
                )
            ],
        ),
        StageBranchConfig(
            name="policy-auditor",
            persona="Persona policy auditor",
            skills=[str(skill_file)],
            instructions=[str(instruction_file)],
            prompt="Audit policy compliance.",
            checks=[
                CheckConfig(
                    name="branch-3-env",
                    cmd="sh -c 'printf %s \"$FACTORY_BRANCH\" > branch-3.env'",
                )
            ],
        ),
    ]
    spawner = FakeACPSpawner(lambda _prompt: ("audit complete", {"total_tokens": 5}))

    outcome = await run_factory(_branch_config(*branches), tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert [branch.name for branch in outcome.branch_outcomes] == [
        "code-reviewer",
        "security-auditor",
        "policy-auditor",
    ]
    assert len(spawner.agents) == 4
    branch_prompts = [agent.prompts[0] for agent in spawner.agents[1:]]
    for prompt, branch in zip(branch_prompts, branches, strict=True):
        assert branch.persona
        assert branch.persona in prompt
        assert branch.prompt
        assert branch.prompt in prompt
    assert str(skill_file.resolve()) in branch_prompts[2]
    assert str(instruction_file.resolve()) in branch_prompts[2]
    assert (tmp_path / "branch-1.env").read_text() == "code-reviewer"
    assert (tmp_path / "branch-2.env").read_text() == "security-auditor"
    assert (tmp_path / "branch-3.env").read_text() == "policy-auditor"


async def test_branched_stage_isolated_branch_retries(tmp_path: Path) -> None:
    """AC-4: per-branch attempts and checks are isolated from sibling branches."""
    branch_one_check = (
        'sh -c \'printf %s "$FACTORY_BRANCH" > branch-1.env; '
        "if [ -f branch-1.done ]; then exit 0; fi; "
        "touch branch-1.done; exit 1'"
    )
    cfg = _branch_config(
        StageBranchConfig(
            name="code-reviewer",
            prompt="Review code quality.",
            checks=[CheckConfig(name="branch-one", cmd=branch_one_check)],
        ),
        StageBranchConfig(
            name="security-auditor",
            prompt="Audit security boundaries.",
            checks=[
                CheckConfig(
                    name="branch-two",
                    cmd="sh -c 'printf %s \"$FACTORY_BRANCH\" > branch-2.env; exit 0'",
                )
            ],
        ),
        retry=RetryConfig(max_attempts=3),
    )
    spawner = FakeACPSpawner(lambda _prompt: ("done", {"total_tokens": 1}))

    outcome = await run_factory(cfg, tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert [branch.attempts_used for branch in outcome.branch_outcomes] == [2, 1]
    assert outcome.attempts_used == 2
    assert [len(branch.check_history) for branch in outcome.branch_outcomes] == [2, 1]
    assert len(spawner.agents[1].prompts) == 2
    assert len(spawner.agents[2].prompts) == 1
    assert "Retry Attempt 2 of 3" in spawner.agents[1].prompts[1]
    assert (tmp_path / "branch-1.env").read_text() == "code-reviewer"
    assert (tmp_path / "branch-2.env").read_text() == "security-auditor"


@pytest.mark.parametrize(
    ("budget", "reason_fragment"),
    [
        (BudgetConfig(max_turns=2), "max_turns"),
        (BudgetConfig(max_tokens_per_run=10), "max_tokens_per_run"),
        (BudgetConfig(max_cost_usd=0.01), "max_cost_usd"),
    ],
    ids=["turns", "tokens", "cost"],
)
async def test_branch_budget_halts_remaining_branches(
    tmp_path: Path, budget: BudgetConfig, reason_fragment: str
) -> None:
    """AC-7: shared budget caps halt remaining branches immediately."""
    cfg = _branch_config(
        StageBranchConfig(
            name="code-reviewer",
            prompt="Review code quality.",
            checks=[CheckConfig(name="ok-one", cmd="true")],
        ),
        StageBranchConfig(
            name="security-auditor",
            prompt="Audit security boundaries.",
            checks=[CheckConfig(name="ok-two", cmd="true")],
        ),
        budget=budget,
    )
    spawner = FakeACPSpawner(
        lambda _prompt: ("done", {"total_tokens": 10, "cost": {"amount": 0.01}})
    )

    outcome = await run_factory(cfg, tmp_path, spawner=spawner)

    assert outcome.succeeded is False
    assert outcome.exit_code == 1
    assert outcome.budget_breached is True
    assert reason_fragment in (outcome.failure_reason or "")
    assert [branch.name for branch in outcome.branch_outcomes] == ["code-reviewer"]
    assert len(spawner.specs) == 2


async def test_resource_dirs_overlay_falls_back_to_bundled_skills_dir_for_validator(
    tmp_path: Path,
) -> None:
    """Issue #229: additive resource_dirs overlay must not break bundled $FACTORY_SKILLS_DIR checks."""
    from acp_factory.resources import get_bundled_resources_dir
    from acp_factory.runner.checks import (
        resolve_skills_dir_for_command,
        run_single_check,
    )

    overlay = tmp_path / "extra-skills-repo"
    (overlay / "skills" / "code-indexer-cli").mkdir(parents=True)
    (overlay / "skills" / "code-indexer-cli" / "SKILL.md").write_text(
        "---\nname: code-indexer-cli\n---\n", encoding="utf-8"
    )

    cmd = 'test -f "$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py"'
    resolved = resolve_skills_dir_for_command(cmd, resource_dirs=[overlay])
    assert resolved == (get_bundled_resources_dir() / "skills").resolve()

    result = await run_single_check(
        CheckConfig(name="validate-spec", cmd=cmd),
        tmp_path,
        resource_dirs=[overlay],
        extra_env={"FACTORY_SKILLS_DIR": str((overlay / "skills").resolve())},
    )
    assert result.passed is True, result.raw_output


async def test_resource_dirs_overlay_script_overrides_bundled_validator(
    tmp_path: Path,
) -> None:
    """Issue #229: an overlay that provides the referenced validator script wins over bundled."""
    import sys

    from acp_factory.runner.checks import run_single_check

    overlay = tmp_path / "override-skills-repo"
    override_script = (
        overlay / "skills" / "spec-writer" / "scripts" / "validate_spec.py"
    )
    override_script.parent.mkdir(parents=True)
    override_script.write_text("print('FROM_OVERLAY')\n", encoding="utf-8")

    result = await run_single_check(
        CheckConfig(
            name="validate-spec",
            cmd=f'"{sys.executable}" "$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py"',
        ),
        tmp_path,
        resource_dirs=[overlay],
    )
    assert result.passed is True, result.raw_output
    assert "FROM_OVERLAY" in result.raw_output


async def test_run_factory_with_additive_resource_dirs_preserves_bundled_skills_env(
    tmp_path: Path,
) -> None:
    """Issue #229: run_factory keeps FACTORY_BUNDLED_SKILLS_DIR bundled and resolves layered validator scripts."""
    from acp_factory.resources import get_bundled_resources_dir

    overlay = tmp_path / "extra-skills-repo"
    (overlay / "skills" / "extra-skill").mkdir(parents=True)
    (overlay / "skills" / "extra-skill" / "SKILL.md").write_text(
        "---\nname: extra-skill\n---\n", encoding="utf-8"
    )
    env_dump = tmp_path / "skills_env.txt"
    cfg = FactoryConfig(
        task="Run validator with additive resource_dirs",
        resource_dirs=[str(overlay)],
        checks=[
            CheckConfig(
                name="check-validator-and-bundled-env",
                cmd=(
                    'test -f "$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py" && '
                    f'printf "%s\\n%s" "$FACTORY_SKILLS_DIR" "$FACTORY_BUNDLED_SKILLS_DIR" > "{env_dump}"'
                ),
            )
        ],
        retry=RetryConfig(max_attempts=1),
    )
    spawner = FakeACPSpawner(lambda _prompt: ("done", {"total_tokens": 1}))

    outcome = await run_factory(cfg, tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    expected_bundled = str((get_bundled_resources_dir() / "skills").resolve())
    lines = env_dump.read_text(encoding="utf-8").splitlines()
    assert lines == [expected_bundled, expected_bundled]

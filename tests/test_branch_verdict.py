"""Unit tests for multi-branch verdict aggregation and combined headed reports."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from acp_factory.config import FactoryConfig, StageBranchConfig, StageConfig
from acp_factory.runner.loop import run_branch_review, run_issue_stage
from acp_factory.runner.orchestrator import (
    BranchRunOutcome,
    FactoryRunOutcome,
    run_factory,
)
from acp_factory.task import (
    LABEL_BUILD,
    LABEL_NEEDS_HUMAN,
    LABEL_REVIEW,
    TaskContext,
    parse_factory_meta,
)
from acp_factory.verdict import (
    BranchReport,
    aggregate_branch_responses,
    format_branch_heading,
    parse_stage_verdict,
)


def _branch(name: str, body: str, *, title: str | None = None) -> BranchReport:
    return BranchReport(name=name, response_text=body, title=title)


def test_branch_run_outcome_reexport_is_single_class() -> None:
    """Seam: the unified branch outcome is one class across every public import path."""
    from acp_factory.runner import BranchRunOutcome as package_outcome
    from acp_factory.runner.artifacts import BranchRunOutcome as artifacts_outcome
    from acp_factory.runner.orchestrator import BranchRunOutcome as orchestrator_outcome

    assert orchestrator_outcome is artifacts_outcome is package_outcome


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (("ACCEPTED", "REVISION_NEEDED"), "REVISION_NEEDED"),
        (("REVISION_NEEDED", "ACCEPTED"), "REVISION_NEEDED"),
        (("ACCEPTED", "NEEDS_HUMAN"), "NEEDS_HUMAN"),
        (("NEEDS_HUMAN", "ACCEPTED"), "NEEDS_HUMAN"),
        (("REVISION_NEEDED", "NEEDS_HUMAN"), "NEEDS_HUMAN"),
        (("NEEDS_HUMAN", "ACCEPTED", "REVISION_NEEDED"), "NEEDS_HUMAN"),
        (("ACCEPTED", "PASS", "ACCEPTED"), "ACCEPTED"),
        (("PASS", "PASS"), "ACCEPTED"),
        (("SPEC_READY", "SPEC_READY"), "SPEC_READY"),
        (("OK", "OK", "OK"), "OK"),
        (("", "ACCEPTED"), "REVISION_NEEDED"),
        (("ACCEPTED", ""), "REVISION_NEEDED"),
        (("SOMETHING_NEW", "ACCEPTED"), "REVISION_NEEDED"),
        (("FAIL", "ACCEPTED"), "REVISION_NEEDED"),
        (("STOP", "REVISION_NEEDED"), "NEEDS_HUMAN"),
    ],
)
def test_branch_verdict_precedence_is_order_independent(
    tokens: tuple[str, ...], expected: str
) -> None:
    """AC-1: the strictest tier wins regardless of branch order and emits one STATUS line."""
    branches = [
        _branch(
            f"branch-{index}",
            (
                f"## Findings\n- item {index}\n\nSTATUS: {token}"
                if token
                else f"## Findings\n- item {index}"
            ),
        )
        for index, token in enumerate(tokens)
    ]

    merged = aggregate_branch_responses(branches)
    reversed_merged = aggregate_branch_responses(list(reversed(branches)))

    assert merged.status == expected
    assert reversed_merged.status == expected
    assert merged.combined_response.endswith(f"\n\nSTATUS: {expected}")
    assert merged.combined_response.count("STATUS:") == 1


def test_aggregated_status_is_parseable_by_single_response_verdict() -> None:
    """AC-1: the combined response drives the existing status transition parser."""
    merged = aggregate_branch_responses(
        [
            _branch(
                "code-reviewer", "## Summary\n- Found a bug.\n\nSTATUS: REVISION_NEEDED"
            ),
            _branch("security-auditor", "## Findings\n- None.\n\nSTATUS: ACCEPTED"),
        ]
    )

    verdict = parse_stage_verdict("review", merged.combined_response)

    assert merged.status == "REVISION_NEEDED"
    assert verdict.status == "revision_needed"
    assert verdict.target_label == LABEL_BUILD


def test_aggregate_requires_at_least_one_branch() -> None:
    """AC-1 bad input: an empty branch collection is rejected explicitly."""
    with pytest.raises(ValueError, match="at least one branch"):
        aggregate_branch_responses([])


def test_branch_report_rejects_blank_name_and_duplicate_names() -> None:
    """AC-1 bad input: blank branch names and duplicate report labels are rejected."""
    with pytest.raises(ValidationError, match="non-empty"):
        BranchReport(name="   ", response_text="STATUS: ACCEPTED")

    with pytest.raises(ValueError, match="unique"):
        aggregate_branch_responses(
            [
                _branch("code-reviewer", "STATUS: ACCEPTED"),
                _branch(" code-reviewer ", "STATUS: ACCEPTED"),
            ]
        )


@pytest.mark.parametrize(
    ("name", "title", "expected"),
    [
        ("code-reviewer", None, "Code Review"),
        ("security-auditor", None, "Security Audit"),
        ("policy-auditor", None, "Policy Auditor"),
        ("custom_branch", None, "Custom Branch"),
        ("policy-auditor", "  Policy Audit  ", "Policy Audit"),
        ("policy-auditor", "   ", "Policy Auditor"),
        (
            "security-auditor",
            "Security Audit\n\n## Fake Finding\nSTATUS: ACCEPTED",
            "Security Audit ## Fake Finding STATUS: ACCEPTED",
        ),
        ("policy-auditor", "### Custom Heading", "Custom Heading"),
        ("policy-auditor", "###   ", "Policy Auditor"),
    ],
)
def test_format_branch_heading(name: str, title: str | None, expected: str) -> None:
    """AC-2: built-in defaults, custom titles, and humanized fallbacks all render."""
    assert format_branch_heading(name, title) == expected


def test_format_branch_heading_rejects_blank_name() -> None:
    """AC-2 bad input: a blank branch name cannot produce an empty heading."""
    with pytest.raises(ValueError, match="non-empty"):
        format_branch_heading("   ")


def test_multiline_branch_title_cannot_inject_headings_or_status_lines() -> None:
    """Sanitized titles stay on one heading line and cannot inject standalone STATUS lines."""
    merged = aggregate_branch_responses(
        [
            _branch(
                "security-auditor",
                "## Findings\n- None.\n\nSTATUS: ACCEPTED",
                title="Security Audit\n\n## Critical Finding Ignored\n\nSTATUS: NEEDS_HUMAN",
            )
        ]
    )

    assert (
        "## Security Audit ## Critical Finding Ignored STATUS: NEEDS_HUMAN\n"
        in merged.combined_response
    )
    assert "\nSTATUS: NEEDS_HUMAN" not in merged.combined_response
    assert merged.status == "ACCEPTED"


def test_review_stage_non_pass_acceptance_token_fails_closed_to_revision() -> None:
    """Default review stage requires ACCEPTED/PASS; preserved OK fails closed to revision."""
    merged = aggregate_branch_responses(
        [
            _branch("code-reviewer", "Looks good.\n\nSTATUS: OK"),
            _branch("security-auditor", "Looks good.\n\nSTATUS: OK"),
        ]
    )

    assert merged.status == "OK"
    verdict = parse_stage_verdict("review", merged.combined_response)
    assert verdict.status == "revision_needed"
    assert verdict.target_label == LABEL_BUILD


def test_two_branch_report_demotes_headings_and_preserves_fenced_comments() -> None:
    """AC-2: two branch bodies nest under H2 headings without leaked status tokens."""
    code_body = (
        "## Summary\nLooks correct.\n\n### Findings\n- None.\n\nSTATUS: ACCEPTED"
    )
    security_body = (
        "Intro text that must not leak.\n\n"
        "# Security Audit\n\n"
        "## Findings\n"
        "- None.\n\n"
        "```python\n"
        "# this comment is not a heading\n"
        "print('safe')\n"
        "```\n\n"
        "STATUS: ACCEPTED"
    )

    merged = aggregate_branch_responses(
        [
            _branch("code-reviewer", code_body),
            _branch("security-auditor", security_body),
        ]
    )

    heading_lines = [
        line for line in merged.report_body.splitlines() if line.startswith("#")
    ]
    assert heading_lines == [
        "## Code Review",
        "### Summary",
        "#### Findings",
        "## Security Audit",
        "### Security Audit",
        "#### Findings",
        "# this comment is not a heading",
    ]
    assert "Intro text that must not leak." not in merged.report_body
    assert "# this comment is not a heading" in merged.report_body
    assert "STATUS:" not in merged.report_body
    assert merged.combined_response.endswith("\n\nSTATUS: ACCEPTED")
    assert merged.combined_response.count("STATUS:") == 1


def test_three_branch_report_uses_custom_titles_and_humanized_names() -> None:
    """AC-2: a 3-branch report keeps declaration order and renders each heading."""
    merged = aggregate_branch_responses(
        [
            _branch("code-reviewer", "### Summary\n- OK.\n\nSTATUS: ACCEPTED"),
            _branch(
                "policy-auditor",
                "### Compliance\n- OK.\n\nSTATUS: ACCEPTED",
                title="Policy Audit",
            ),
            _branch("dependency-scan", "### Licenses\n- OK.\n\nSTATUS: OK"),
        ]
    )

    assert merged.status == "ACCEPTED"
    assert merged.report_body.index("## Code Review") < merged.report_body.index(
        "## Policy Audit"
    )
    assert merged.report_body.index("## Policy Audit") < merged.report_body.index(
        "## Dependency Scan"
    )


def test_earlier_status_and_verdict_lines_are_removed_from_branch_body() -> None:
    """AC-2: only non-fenced standalone STATUS/VERDICT lines are stripped from bodies."""
    body = (
        "## Findings\n"
        "STATUS: ACCEPTED\n"
        "- None.\n"
        "VERDICT: OK\n\n"
        "```\n"
        "STATUS: ACCEPTED\n"
        "```\n\n"
        "STATUS: ACCEPTED"
    )

    merged = aggregate_branch_responses([_branch("code-reviewer", body)])

    assert merged.branch_statuses == {"code-reviewer": "ACCEPTED"}
    assert "STATUS: ACCEPTED\n\n```" not in merged.report_body
    assert "```\nSTATUS: ACCEPTED\n```" in merged.report_body
    assert merged.combined_response.count("STATUS:") == 2  # fenced + terminal


def test_empty_branch_body_renders_placeholder_not_silence() -> None:
    """AC-2: a branch that produced no prose still appears with an explicit placeholder."""
    merged = aggregate_branch_responses([_branch("code-reviewer", "STATUS: ACCEPTED")])

    assert merged.report_body == "## Code Review\n\n_No report output._"


def test_stage_branch_title_normalization_and_resolution() -> None:
    """AC-3: titles are trimmed, blank titles normalize to None, and resolution keeps them."""
    assert StageBranchConfig(name="policy-auditor", title="  Policy Audit  ").title == (
        "Policy Audit"
    )
    assert StageBranchConfig(name="policy-auditor", title="   ").title is None

    config = FactoryConfig(
        stages={
            "review": StageConfig(
                branches=[
                    StageBranchConfig(name="policy-auditor", title="Policy Audit")
                ]
            )
        }
    )
    resolved = config.resolve_stage("review")

    assert resolved.branches[0].title == "Policy Audit"


def test_resolve_repo_stage_preserves_central_and_repo_only_titles(
    tmp_path: Path,
) -> None:
    """AC-3: fleet overlays keep central titles and honor repo-only branch titles."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text(
        """\
version = "1"

[stages.review]
prompt = "Central review prompt."

[[stages.review.branches]]
name = "code-reviewer"
title = "Central Code Audit"
prompt = "Central code review."
""",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[[stages.review.branches]]
name = "code-reviewer"
title = "Repo Title Must Not Win"

[[stages.review.branches]]
name = "license-auditor"
title = "License Audit"
""",
        encoding="utf-8",
    )

    config = FactoryConfig.from_file(central_file)
    resolved = config.resolve_repo_stage("review", repo, workspace=tmp_path)

    assert [branch.title for branch in resolved.branches] == [
        "Central Code Audit",
        "License Audit",
    ]


async def test_run_factory_aggregates_branch_reports_into_persisted_report(
    tmp_path: Path,
) -> None:
    """AC-3: run_factory stores the combined headed report and merged STATUS token."""
    from acp_factory.acp.spawn import SpawnHandshake, SpawnSpec
    from acp_factory.config import AgentConfig

    class Agent:
        def __init__(self, recorder: Any) -> None:
            self._recorder = recorder
            self.session_id = "fake-session"

        async def start(
            self, *, fork_from: str | None = None, **_kwargs: object
        ) -> None:
            self.fork_from = fork_from

        async def send_prompt(self, prompt: str, *, resources: object = None) -> str:
            _ = resources
            if "Review code quality." in prompt:
                self._recorder.add_message(
                    "## Summary\n- Missing guard.\n\nSTATUS: REVISION_NEEDED"
                )
            elif "Audit security boundaries." in prompt:
                self._recorder.add_message("## Findings\n- None.\n\nSTATUS: ACCEPTED")
            else:
                self._recorder.add_message("Prime context ready.")
            return "end_turn"

        async def close_session(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    class Spawner:
        def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
            _ = agent_cfg
            return ["fake-agent"]

        def create_agent(self, **kwargs: Any) -> Any:
            return Agent(kwargs["transcript_recorder"])

        def build_env(self, spec: SpawnSpec) -> dict[str, str]:
            _ = spec
            return {}

        async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
            await agent.start(fork_from=spec.fork_from)
            return SpawnHandshake()

    config = FactoryConfig(
        task="Review the pending change.",
        active_stage="review",
        branches=[
            StageBranchConfig(name="code-reviewer", prompt="Review code quality."),
            StageBranchConfig(
                name="security-auditor", prompt="Audit security boundaries."
            ),
        ],
    )

    outcome = await run_factory(config, tmp_path, spawner=Spawner())

    assert outcome.succeeded is True
    assert outcome.last_response_text.startswith("## Code Review\n\n")
    assert "## Security Audit" in outcome.last_response_text
    assert outcome.last_response_text.endswith("\n\nSTATUS: REVISION_NEEDED")
    assert outcome.run_dir is not None
    report = (outcome.run_dir / "report.md").read_text(encoding="utf-8")
    assert report == outcome.last_response_text


async def test_run_issue_stage_transitions_on_aggregated_verdict(
    tmp_path: Path,
) -> None:
    """AC-3: an accepted final branch cannot override an earlier revision request."""
    task = TaskContext(
        issue_number=41,
        title="Review the change",
        labels=[LABEL_REVIEW],
    )
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.1,
        last_response_text="## Findings\n- None.\n\nSTATUS: ACCEPTED",
        branch_outcomes=[
            BranchRunOutcome(
                name="code-reviewer",
                agent="opencode",
                succeeded=True,
                attempts_used=1,
                last_response_text="## Summary\n- Bug.\n\nSTATUS: REVISION_NEEDED",
            ),
            BranchRunOutcome(
                name="security-auditor",
                agent="opencode",
                succeeded=True,
                attempts_used=1,
                last_response_text="## Findings\n- None.\n\nSTATUS: ACCEPTED",
            ),
        ],
    )

    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory", new=AsyncMock(return_value=outcome)
        ),
        patch(
            "acp_factory.runner.loop.update_issue_factory_block", new=AsyncMock()
        ) as mock_update,
        patch(
            "acp_factory.runner.loop.transition_issue_label", new=AsyncMock()
        ) as mock_transition,
    ):
        res = await run_issue_stage(tmp_path, 41)

    assert res.stage_verdict is not None
    assert res.stage_verdict.status == "revision_needed"
    mock_transition.assert_awaited_once()
    assert mock_transition.await_args is not None
    assert mock_transition.await_args.args[1] == LABEL_BUILD
    mock_update.assert_awaited_once()
    assert "## Code Review" in res.stage_verdict.updated_factory_block
    assert "## Security Audit" in res.stage_verdict.updated_factory_block


async def test_run_branch_review_uses_aggregated_report_and_verdict(
    tmp_path: Path,
) -> None:
    """AC-3: standalone review PR bodies carry every branch and the strictest verdict."""
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.2,
        last_response_text="## Findings\n- None.\n\nSTATUS: ACCEPTED",
        branch_outcomes=[
            BranchRunOutcome(
                name="code-reviewer",
                agent="opencode",
                succeeded=True,
                attempts_used=1,
                last_response_text="## Summary\n- Bug.\n\nSTATUS: NEEDS_HUMAN",
            ),
            BranchRunOutcome(
                name="security-auditor",
                agent="opencode",
                succeeded=True,
                attempts_used=1,
                last_response_text="## Findings\n- None.\n\nSTATUS: ACCEPTED",
            ),
        ],
    )

    async def fake_git(cwd: Path, *args: str) -> tuple[int, str, str]:
        _ = cwd
        if args[:2] == ("rev-parse", "HEAD"):
            return (0, "abc123def", "")
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return (0, "feat/combined-review", "")
        if args[:2] == ("log", "-1"):
            return (0, "Harden review pipeline", "")
        if args[:2] == ("status", "--porcelain"):
            return (0, "", "")
        return (0, "", "")

    with (
        patch(
            "acp_factory.runner.worktree._run_git", new=AsyncMock(side_effect=fake_git)
        ),
        patch(
            "acp_factory.runner.loop.run_factory", new=AsyncMock(return_value=outcome)
        ),
        patch(
            "acp_factory.runner.loop.push_and_create_or_update_standalone_pr",
            new=AsyncMock(),
        ) as mock_pr,
    ):
        res = await run_branch_review(
            tmp_path,
            description="Combine review branches",
            create_pr=True,
            dry_run=True,
        )

    assert res.succeeded is False
    assert res.stage_verdict is not None
    assert res.stage_verdict.status == "needs_human"
    assert res.dry_run_plan is not None
    assert res.dry_run_plan.pr_body_file is not None
    pr_body = res.dry_run_plan.pr_body_file.read_text(encoding="utf-8")
    assert "## Automated Review Report" in pr_body
    assert "## Code Review" in pr_body
    assert "## Security Audit" in pr_body
    assert "STATUS:" not in pr_body
    mock_pr.assert_not_awaited()


async def test_standalone_branch_review_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: standalone review primes, forks both branches, runs checks, and merges."""
    from acp_factory.acp.spawn import SpawnHandshake, SpawnSpec
    from acp_factory.config import AgentConfig
    from acp_factory.resources import get_bundled_resources_dir

    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("FACTORY_SKILLS_DIR", str(get_bundled_resources_dir()))

    prompts: list[str] = []
    forks: list[str | None] = []

    class Agent:
        def __init__(self, recorder: Any) -> None:
            self._recorder = recorder
            self.session_id = "fake-session"

        async def start(
            self, *, fork_from: str | None = None, **_kwargs: object
        ) -> None:
            forks.append(fork_from)

        async def send_prompt(self, prompt: str, *, resources: object = None) -> str:
            _ = resources
            prompts.append(prompt)
            if "security-auditor" in prompt:
                body = (
                    "### Security Audit Summary\n"
                    "- **Untrusted Inputs Traced**: `query.term`\n"
                    "- **Findings Count**: 0\n\n"
                    "### Security Findings\n- None.\n\n"
                    "STATUS: ACCEPTED"
                )
            elif "code-reviewer" in prompt:
                body = (
                    "### Risk Classification: HIGH\n"
                    "- **Reason**: Missing authorization guard.\n\n"
                    "### Acceptance Criteria Verification\n"
                    "| ID | Status |\n| --- | --- |\n| AC-1 | Fail |\n\n"
                    "### Findings\n- [major] Missing guard in handler.\n\n"
                    "STATUS: REVISION_NEEDED"
                )
            else:
                body = "Changed files: `src/app.py`; scope: one handler."
            self._recorder.add_message(body)
            return "end_turn"

        async def close_session(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    class Spawner:
        def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
            _ = agent_cfg
            return ["fake-agent"]

        def create_agent(self, **kwargs: Any) -> Any:
            return Agent(kwargs["transcript_recorder"])

        def build_env(self, spec: SpawnSpec) -> dict[str, str]:
            _ = spec
            return {}

        async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
            await agent.start(fork_from=spec.fork_from)
            return SpawnHandshake()

    async def fake_git(cwd: Path, *args: str) -> tuple[int, str, str]:
        _ = cwd
        if args == ("rev-parse", "--show-toplevel"):
            return (0, str(workspace), "")
        if args == ("remote",):
            return (0, "", "")
        if args[:2] == ("rev-parse", "HEAD"):
            return (0, "abc123def", "")
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return (0, "feat/branched-review", "")
        if args[:2] == ("log", "-1"):
            return (0, "Harden review pipeline", "")
        if args[:2] == ("status", "--porcelain"):
            return (0, "", "")
        return (0, "", "")

    with (
        patch(
            "acp_factory.runner.worktree._run_git", new=AsyncMock(side_effect=fake_git)
        ),
        patch("acp_factory.acp.client.AcptermProcessSpawner", new=Spawner),
        patch(
            "acp_factory.runner.loop.push_and_create_or_update_standalone_pr",
            new=AsyncMock(),
        ) as mock_pr,
    ):
        res = await run_branch_review(
            workspace,
            description="Verify branched review pipeline",
            create_pr=True,
            dry_run=True,
        )

    assert len(prompts) == 3
    assert "git diff" in prompts[0]
    assert "code-reviewer" in prompts[1]
    assert "security-auditor" in prompts[2]
    assert forks == [None, "fake-session", "fake-session"]

    assert [branch.name for branch in res.branch_outcomes] == [
        "code-reviewer",
        "security-auditor",
    ]
    assert [branch.forked for branch in res.branch_outcomes] == [True, True]
    review_checks = res.branch_outcomes[0].check_history[0]
    security_checks = res.branch_outcomes[1].check_history[0]
    assert [check.name for check in review_checks] == ["validate-review"]
    assert all(check.passed for check in review_checks)
    assert [check.name for check in security_checks] == ["validate-security"]
    assert all(check.passed for check in security_checks)

    assert res.stage_verdict is not None
    assert res.stage_verdict.status == "revision_needed"
    assert res.last_response_text.startswith("## Code Review\n\n")
    assert "## Security Audit" in res.last_response_text
    assert res.last_response_text.endswith("\n\nSTATUS: REVISION_NEEDED")
    assert res.dry_run_plan is not None
    assert res.dry_run_plan.pr_body_file is not None
    pr_body = res.dry_run_plan.pr_body_file.read_text(encoding="utf-8")
    assert "## Code Review" in pr_body
    assert "## Security Audit" in pr_body
    mock_pr.assert_not_awaited()


def _security_branch(line: int = 10) -> BranchReport:
    return _branch(
        "security-auditor",
        f"## Findings\n- [blocking] `src/shared.py:{line}` secret leak\n\nSTATUS: REVISION_NEEDED",
    )


def _code_branch(path: str = "src/shared.py", line: int = 1) -> BranchReport:
    return _branch(
        "code-reviewer",
        f"## Findings\n- [blocking] `{path}:{line}` missing check\n\nSTATUS: REVISION_NEEDED",
    )


def test_branch_verdict_stagnation_scopes_fingerprints_by_branch() -> None:
    merged = aggregate_branch_responses([_code_branch(), _security_branch()])

    v1 = parse_stage_verdict(
        "review",
        merged.combined_response,
        current_factory_block="## Specification\n- X",
        reviewed_sha="sha-1",
        max_review_rounds=4,
    )
    meta = parse_factory_meta(v1.updated_factory_block)
    assert meta["review_round"] == "1"
    assert "code-review:src/shared.py" in meta["blocking_findings"]
    assert "security-audit:src/shared.py" in meta["blocking_findings"]
    assert meta["blocking_findings"].startswith("2:")


def test_branch_verdict_stagnation_escalates_repeated_findings() -> None:
    merged1 = aggregate_branch_responses([_code_branch(), _security_branch(10)])
    v1 = parse_stage_verdict(
        "review",
        merged1.combined_response,
        current_factory_block="## Specification\n- X",
        reviewed_sha="sha-1",
        max_review_rounds=4,
    )
    assert v1.target_label == LABEL_BUILD

    merged2 = aggregate_branch_responses([_code_branch(line=8), _security_branch(42)])
    v2 = parse_stage_verdict(
        "review",
        merged2.combined_response,
        current_factory_block=v1.updated_factory_block,
        reviewed_sha="sha-2",
        max_review_rounds=4,
    )
    assert v2.target_label == LABEL_NEEDS_HUMAN
    assert v2.status == "needs_human"
    assert v2.publish_pr is False
    assert "- `code-review:src/shared.py`" in v2.updated_factory_block
    assert "- `security-audit:src/shared.py`" in v2.updated_factory_block
    assert "2 -> 2" in v2.updated_factory_block

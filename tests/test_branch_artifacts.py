"""Tests for prime-and-fork branch artifact persistence and lineage."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from acp_factory.acp.client import TurnResult
from acp_factory.acp.events import TurnSummary, UsageTotals
from acp_factory.acp.spawn import SpawnHandshake, SpawnSpec
from acp_factory.config import (
    AgentConfig,
    CheckConfig,
    FactoryConfig,
    StageBranchConfig,
)
from acp_factory.runner.artifacts import (
    BranchRunOutcome,
    PrimeArtifacts,
    RunArtifactStore,
)
from acp_factory.runner.checks import CheckResult
from acp_factory.runner.orchestrator import run_factory
from acp_factory.runner.redact import REDACTED_PLACEHOLDER

RUN_ID = "run-1"


def _check(name: str, output: str) -> CheckResult:
    return CheckResult(
        name=name,
        check_type="cmd",
        command_or_prompt=name,
        passed=True,
        exit_code=0,
        raw_output=output,
        truncated_output=output,
        duration_seconds=0.1,
    )


def _prompt_check(
    name: str,
    *,
    output: str = "All good.\nVERDICT: PASS",
    transcript_markdown: str | None = None,
    turn_summary: dict[str, Any] | None = None,
    turn_condensed: dict[str, Any] | None = None,
    usage: UsageTotals | None = None,
    discovered_skills: list[str] | None = None,
    used_skills: list[str] | None = None,
) -> CheckResult:
    return CheckResult(
        name=name,
        check_type="prompt",
        command_or_prompt="Verify",
        passed=True,
        exit_code=0,
        raw_output=output,
        truncated_output=output,
        duration_seconds=0.1,
        status="pass",
        transcript_markdown=transcript_markdown,
        turn_summary=turn_summary,
        turn_condensed=turn_condensed,
        usage=usage,
        discovered_skills=list(discovered_skills or []),
        used_skills=list(used_skills or []),
    )


def _prime(
    *,
    session_id: str = "prime-session",
    usage: UsageTotals | None = None,
    transcripts: list[str] | None = None,
    discovered_skills: list[str] | None = None,
    used_skills: list[str] | None = None,
) -> PrimeArtifacts:
    return PrimeArtifacts(
        session_id=session_id,
        session_title="Prime context",
        agent="fake-agent",
        succeeded=True,
        attempts_used=1,
        turn_transcripts=transcripts or ["prime transcript"],
        turn_summaries=[{"turn": "prime"}],
        turn_condensed=[{"turn": "prime", "condensed": True}],
        usage=usage or UsageTotals(tokens=100, cost_usd=0.01, turns=1),
        discovered_skills=discovered_skills or [],
        used_skills=used_skills or [],
    )


def _branch(
    name: str,
    *,
    session_id: str = "branch-session",
    parent_session_id: str | None = None,
    forked: bool = True,
    transcripts: list[str] | None = None,
    checks: list[list[CheckResult]] | None = None,
    usage: UsageTotals | None = None,
    discovered_skills: list[str] | None = None,
    used_skills: list[str] | None = None,
) -> BranchRunOutcome:
    return BranchRunOutcome(
        name=name,
        agent="fake-agent",
        succeeded=True,
        attempts_used=1,
        session_id=session_id,
        parent_session_id=parent_session_id,
        forked=forked,
        turn_transcripts=transcripts or [f"{name} transcript"],
        turn_summaries=[{"turn": name}],
        turn_condensed=[{"turn": name, "condensed": True}],
        check_history=checks or [[_check("validate", f"{name} check output")]],
        usage=usage or UsageTotals(tokens=200, cost_usd=0.02, turns=1),
        discovered_skills=discovered_skills or [],
        used_skills=used_skills or [],
    )


def _persist(
    tmp_path: Path,
    *,
    prime: PrimeArtifacts | None = None,
    branches: list[BranchRunOutcome] | None = None,
    usage: UsageTotals | None = None,
    turn_transcripts: list[str] | None = None,
    turn_summaries: list[dict[str, Any]] | None = None,
    turn_condensed: list[dict[str, Any]] | None = None,
    check_history: list[list[CheckResult]] | None = None,
    setup_logs: list[str] | None = None,
    last_response_text: str = "",
    stage: str = "review",
    agent_skills: list[str] | None = None,
    checks: list[CheckConfig] | None = None,
    named_checks: dict[str, CheckConfig] | None = None,
    stage_branches: list[StageBranchConfig] | None = None,
) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config = FactoryConfig(
        runs_dir=str(tmp_path / "runs"),
        active_stage=stage,
        agent=AgentConfig(skills=list(agent_skills or [])),
        checks=checks or [],
        named_checks=named_checks or {},
        branches=stage_branches or [],
    )
    return RunArtifactStore(workspace, config).persist(
        RUN_ID,
        succeeded=True,
        attempts_used=1,
        total_duration=0.5,
        setup_logs=setup_logs or [],
        turn_transcripts=turn_transcripts or [],
        turn_summaries=turn_summaries,
        turn_condensed=turn_condensed,
        check_history=check_history or [],
        failure_reason=None,
        usage=usage,
        prime=prime,
        branches=branches,
        last_response_text=last_response_text,
    )


def _run_json(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "run.json").read_text(encoding="utf-8"))


def test_branched_layout_uses_prime_and_sanitized_branch_dirs(tmp_path: Path) -> None:
    """AC-1: N branches write isolated, sanitized dirs with no top-level attempts."""
    names = [
        "code-reviewer",
        "Policy Auditor / v2",
        "../escape",
        "prime",
        "Policy/Auditor",
        "policy auditor",
    ]
    branches = [
        _branch(name, session_id=f"session-{index}", parent_session_id="prime-session")
        for index, name in enumerate(names)
    ]

    run_dir = _persist(tmp_path, prime=_prime(), branches=branches)

    expected_dirs = [
        "code-reviewer",
        "policy-auditor-v2",
        "escape",
        "prime-2",
        "policy-auditor",
        "policy-auditor-2",
    ]
    assert not list(run_dir.glob("attempt-*"))
    assert (run_dir / "prime" / "attempt-1" / "transcript.md").is_file()
    for slug in expected_dirs:
        branch_dir = run_dir / slug / "attempt-1"
        assert (branch_dir / "transcript.md").is_file()
        assert (branch_dir / "transcript.json").is_file()
        assert (branch_dir / "transcript.summary.json").is_file()
        assert (branch_dir / "check-1-validate.log").is_file()

    recorded = _run_json(run_dir)["branches"]
    assert [item["dir"] for item in recorded] == expected_dirs
    assert [item["name"] for item in recorded] == names


@pytest.mark.parametrize(
    ("name", "expected_dir"),
    [
        ("..", "branch"),
        ("../escape", "escape"),
        ("/etc/passwd", "etc-passwd"),
        ("   ", "branch"),
    ],
)
def test_branch_slug_rejects_path_traversal_and_blank_names(
    tmp_path: Path, name: str, expected_dir: str
) -> None:
    """AC-1: traversal and blank branch names cannot escape or collide on disk."""
    run_dir = _persist(
        tmp_path,
        prime=_prime(),
        branches=[
            _branch("kept", transcripts=["first"]),
            _branch(name, transcripts=["second"]),
        ],
    )

    assert (run_dir / expected_dir / "attempt-1" / "transcript.md").is_file()
    assert Path(run_dir / expected_dir).resolve().parent == run_dir.resolve()


def test_branch_transcripts_exclude_prime_turns_and_latest_updates(
    tmp_path: Path,
) -> None:
    """AC-2: branch transcripts hold only their own turns and refresh `latest`."""
    run_dir = _persist(
        tmp_path,
        prime=_prime(transcripts=["PRIME-ONLY-CONTEXT"]),
        branches=[
            _branch("code-reviewer", transcripts=["BRANCH-ONE-REPORT"]),
            _branch("security-auditor", transcripts=["BRANCH-TWO-REPORT"]),
        ],
    )

    prime_text = (run_dir / "prime" / "attempt-1" / "transcript.md").read_text(
        encoding="utf-8"
    )
    code_text = (run_dir / "code-reviewer" / "attempt-1" / "transcript.md").read_text(
        encoding="utf-8"
    )
    security_text = (
        run_dir / "security-auditor" / "attempt-1" / "transcript.md"
    ).read_text(encoding="utf-8")

    assert prime_text == "PRIME-ONLY-CONTEXT"
    assert code_text == "BRANCH-ONE-REPORT"
    assert security_text == "BRANCH-TWO-REPORT"
    assert "PRIME-ONLY-CONTEXT" not in code_text
    assert "PRIME-ONLY-CONTEXT" not in security_text
    assert json.loads(
        (run_dir / "code-reviewer" / "attempt-1" / "transcript.json").read_text(
            encoding="utf-8"
        )
    ) == {"turn": "code-reviewer"}
    assert json.loads(
        (
            run_dir / "security-auditor" / "attempt-1" / "transcript.summary.json"
        ).read_text(encoding="utf-8")
    ) == {"turn": "security-auditor", "condensed": True}

    latest = tmp_path / "runs" / "latest"
    assert latest.is_symlink()
    assert latest.resolve() == run_dir.resolve()


def test_run_json_records_prime_and_branch_lineage(tmp_path: Path) -> None:
    """AC-3: fork lineage records parent session only for actually forked branches."""
    run_dir = _persist(
        tmp_path,
        prime=_prime(session_id="prime-session"),
        branches=[
            _branch(
                "code-reviewer",
                session_id="forked-session",
                parent_session_id="prime-session",
                forked=True,
            ),
            _branch(
                "security-auditor",
                session_id="fresh-session",
                parent_session_id=None,
                forked=False,
            ),
        ],
    )

    meta = _run_json(run_dir)
    assert meta["session_id"] == "prime-session"
    assert meta["prime"]["dir"] == "prime"
    assert meta["prime"]["session_id"] == "prime-session"
    assert meta["prime"]["session_title"] == "Prime context"
    assert meta["prime"]["agent"] == "fake-agent"
    assert meta["prime"]["succeeded"] is True

    forked, fresh = meta["branches"]
    assert forked["name"] == "code-reviewer"
    assert forked["dir"] == "code-reviewer"
    assert forked["agent"] == "fake-agent"
    assert forked["session_id"] == "forked-session"
    assert forked["parent_session_id"] == "prime-session"
    assert forked["forked"] is True
    assert fresh["parent_session_id"] is None
    assert fresh["forked"] is False


def test_prime_failure_before_branch_records_empty_branches(tmp_path: Path) -> None:
    """AC-3 edge: a failed prime still records lineage with an empty branch list."""
    prime = PrimeArtifacts(
        session_id="prime-session",
        agent="fake-agent",
        succeeded=False,
        attempts_used=1,
        failure_reason="Prime turn failed: empty output",
        turn_transcripts=["prime transcript"],
        usage=UsageTotals(tokens=50, cost_usd=0.005, turns=1),
    )

    run_dir = _persist(tmp_path, prime=prime, branches=[])
    meta = _run_json(run_dir)

    assert meta["prime"]["succeeded"] is False
    assert meta["prime"]["failure_reason"] == "Prime turn failed: empty output"
    assert meta["branches"] == []
    assert meta["usage"]["total_tokens"] == 50


def test_persist_aggregates_usage_across_prime_and_branches(tmp_path: Path) -> None:
    """AC-4: usage=None aggregates prime plus every branch's token/cost/turn totals."""
    run_dir = _persist(
        tmp_path,
        prime=_prime(usage=UsageTotals(tokens=100, cost_usd=0.5, turns=1)),
        branches=[
            _branch(
                "code-reviewer", usage=UsageTotals(tokens=200, cost_usd=1.0, turns=2)
            ),
            _branch(
                "security-auditor",
                usage=UsageTotals(tokens=300, cost_usd=1.5, turns=3),
            ),
        ],
        usage=None,
    )

    meta = _run_json(run_dir)
    assert meta["usage"] == {
        "total_tokens": 600,
        "total_cost_usd": 3.0,
        "total_turns": 6,
        "telemetry_available": True,
    }
    assert meta["prime"]["usage"]["total_tokens"] == 100
    assert [item["usage"]["total_tokens"] for item in meta["branches"]] == [200, 300]
    assert [item["usage"]["total_turns"] for item in meta["branches"]] == [2, 3]


def test_non_branched_run_keeps_flat_layout_and_omits_lineage(tmp_path: Path) -> None:
    """AC-5: non-branched runs keep flat attempts and omit prime/branches keys."""
    run_dir = _persist(
        tmp_path,
        turn_transcripts=["flat transcript"],
        check_history=[[_check("validate", "flat check")]],
        usage=UsageTotals(tokens=10, cost_usd=0.1, turns=1),
    )

    meta = _run_json(run_dir)
    assert (run_dir / "attempt-1" / "transcript.md").is_file()
    assert (run_dir / "attempt-1" / "check-1-validate.log").is_file()
    assert not (run_dir / "prime").exists()
    assert "prime" not in meta
    assert "branches" not in meta
    assert meta["usage"]["total_tokens"] == 10


def test_persist_redacts_standard_attempt_report_and_setup_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: flat runs persist no plaintext env secrets or tokens."""
    secret = "env-secret-value-123"
    token = f"ghp_{'a' * 24}"
    monkeypatch.setenv("FACTORY_REDACT_TEST_TOKEN", secret)
    run_dir = _persist(
        tmp_path,
        turn_transcripts=[f"transcript {secret} {token}"],
        turn_summaries=[{"text": f"summary {secret}"}],
        turn_condensed=[{"text": f"condensed {token}"}],
        check_history=[
            [_check("lint", f"check {secret} Authorization: Bearer {token}")]
        ],
        setup_logs=[f"setup {secret}"],
        last_response_text=f"## Review\nFound {secret}\n\nSTATUS: ACCEPTED",
    )

    for path in run_dir.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert secret not in text
            assert token not in text
    redacted_files = [
        run_dir / "attempt-1" / "transcript.md",
        run_dir / "attempt-1" / "transcript.json",
        run_dir / "attempt-1" / "transcript.summary.json",
        run_dir / "attempt-1" / "check-1-lint.log",
        run_dir / "setup.log",
        run_dir / "report.md",
    ]
    for path in redacted_files:
        assert REDACTED_PLACEHOLDER in path.read_text(encoding="utf-8")
    for name in ("transcript.json", "transcript.summary.json"):
        json.loads((run_dir / "attempt-1" / name).read_text(encoding="utf-8"))


def test_persist_redacts_prime_and_branch_session_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: prime and branched sessions redact every persisted session file."""
    secret = "branched-secret-value-123"
    monkeypatch.setenv("BRANCH_API_KEY", secret)
    prime = _prime(transcripts=[f"prime {secret}"])
    branches = [
        _branch(
            "security-auditor",
            transcripts=[f"branch {secret}"],
            checks=[[_check("audit", f"audit {secret}")]],
        )
    ]

    run_dir = _persist(tmp_path, prime=prime, branches=branches)

    paths = [
        run_dir / "prime" / "attempt-1" / "transcript.md",
        run_dir / "security-auditor" / "attempt-1" / "transcript.md",
        run_dir / "security-auditor" / "attempt-1" / "check-1-audit.log",
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert secret not in text
        assert REDACTED_PLACEHOLDER in text


def test_persist_redacts_implementation_notes_and_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: build notes and their latest pointer contain only redacted text."""
    secret = "build-secret-value-123"
    monkeypatch.setenv("BUILD_PASSWORD", secret)
    run_dir = _persist(
        tmp_path,
        stage="build",
        last_response_text=(
            f"### Implementation Summary\n\nCredential: {secret}\n\nSTATUS: DONE"
        ),
    )

    notes = (run_dir / "implementation-notes.md").read_text(encoding="utf-8")
    pointer = (run_dir.parent / "latest-build-notes.md").read_text(encoding="utf-8")
    assert secret not in notes
    assert secret not in pointer
    assert REDACTED_PLACEHOLDER in notes


async def test_run_factory_export_transcript_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: exported transcripts match the redacted on-disk transcript."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    secret = "export-secret-value-123"
    token = f"sk-{'b' * 24}"
    monkeypatch.setenv("EXPORT_TEST_SECRET", secret)

    class Agent:
        def __init__(self, recorder: Any) -> None:
            self._recorder = recorder
            self.session_id = "session-1"

        async def start(
            self, *, fork_from: str | None = None, **_kwargs: object
        ) -> None:
            _ = fork_from

        async def send_prompt(self, prompt: str, *, resources: object = None) -> str:
            _ = prompt, resources
            self._recorder.add_message(f"secret {secret} token {token}")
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

    config = FactoryConfig(task="Export the transcript.", active_stage="review")
    export_path = tmp_path / "export.md"
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    outcome = await run_factory(
        config, workspace, spawner=Spawner(), export_transcript=export_path
    )

    exported = export_path.read_text(encoding="utf-8")
    assert outcome.run_dir is not None
    assert secret not in exported
    assert token not in exported
    assert REDACTED_PLACEHOLDER in exported


async def test_run_factory_persists_branch_lineage_and_aggregated_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4 end-to-end: run_factory records each session and sums its usage."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))

    sessions: list[str] = []

    class Agent:
        def __init__(self, recorder: Any) -> None:
            self._recorder = recorder
            self.session_id = "unset"

        async def start(
            self, *, fork_from: str | None = None, **_kwargs: object
        ) -> None:
            self.fork_from = fork_from

        async def send_prompt(self, prompt: str, *, resources: object = None) -> str:
            _ = resources
            if "Review code quality." in prompt:
                body = "## Code Review\nNo issues."
                self._recorder.set_usage(
                    {"total_tokens": 200, "cost": {"amount": 0.02}}
                )
            elif "Audit security boundaries." in prompt:
                body = "## Security Audit\nNo issues."
                self._recorder.set_usage(
                    {"total_tokens": 300, "cost": {"amount": 0.03}}
                )
            else:
                body = "Prime context ready."
                self._recorder.set_usage(
                    {"total_tokens": 100, "cost": {"amount": 0.01}}
                )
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
            agent.session_id = f"session-{len(sessions) + 1}"
            sessions.append(agent.session_id)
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

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outcome = await run_factory(config, workspace, spawner=Spawner())

    assert outcome.succeeded is True
    assert outcome.run_dir is not None
    meta = _run_json(outcome.run_dir)
    assert meta["session_id"] == "session-1"
    assert meta["prime"]["session_id"] == "session-1"
    assert [item["session_id"] for item in meta["branches"]] == [
        "session-2",
        "session-3",
    ]
    assert [item["parent_session_id"] for item in meta["branches"]] == [
        "session-1",
        "session-1",
    ]
    assert [item["forked"] for item in meta["branches"]] == [True, True]
    assert meta["usage"] == {
        "total_tokens": 600,
        "total_cost_usd": 0.06,
        "total_turns": 3,
        "telemetry_available": True,
    }
    assert (outcome.run_dir / "code-reviewer" / "attempt-1" / "transcript.md").is_file()
    assert (
        outcome.run_dir / "security-auditor" / "attempt-1" / "transcript.md"
    ).is_file()
    prime_text = (outcome.run_dir / "prime" / "attempt-1" / "transcript.md").read_text(
        encoding="utf-8"
    )
    code_text = (
        outcome.run_dir / "code-reviewer" / "attempt-1" / "transcript.md"
    ).read_text(encoding="utf-8")
    assert "Prime context ready." in prime_text
    assert "Prime context ready." not in code_text


def test_persist_unions_skills_across_prime_and_branches(tmp_path: Path) -> None:
    """AC-3: top-level skill lists union prime and branch skills, keeping `skills`."""
    prime = _prime(
        discovered_skills=["html2md", "spec-writer"],
        used_skills=["html2md"],
    )
    branches = [
        _branch(
            "code-reviewer",
            discovered_skills=["html2md", "security-audit"],
            used_skills=["security-audit", "html2md"],
        ),
        _branch(
            "security-auditor",
            discovered_skills=["spec-writer"],
            used_skills=["missing-from-prime"],
        ),
    ]

    run_dir = _persist(tmp_path, prime=prime, branches=branches)
    meta = _run_json(run_dir)

    assert meta["skills"] == []
    assert meta["discovered_skills"] == [
        "html2md",
        "security-audit",
        "spec-writer",
    ]
    assert meta["used_skills"] == [
        "html2md",
        "missing-from-prime",
        "security-audit",
    ]


def test_prompt_check_transcript_files_are_written_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: prompt check transcripts are persisted beside the log with redaction."""
    secret = "prompt-check-secret-123"
    token = f"ghp_{'c' * 24}"
    monkeypatch.setenv("PROMPT_CHECK_SECRET", secret)
    prompt = _prompt_check(
        "Architecture Review",
        output=f"output {secret}",
        transcript_markdown=f"# Transcript\n{secret} {token}",
        turn_summary={"text": f"summary {secret}"},
        turn_condensed={"text": f"condensed {token}"},
    )

    run_dir = _persist(
        tmp_path,
        check_history=[[_check("lint", "clean"), prompt]],
    )

    attempt = run_dir / "attempt-1"
    assert (attempt / "check-1-lint.log").is_file()
    assert (attempt / "check-2-architecture-review.log").is_file()
    assert not (attempt / "check-1-lint").exists()
    check_dir = attempt / "check-2-architecture-review"
    markdown = (check_dir / "transcript.md").read_text(encoding="utf-8")
    summary_text = (check_dir / "transcript.json").read_text(encoding="utf-8")
    condensed_text = (check_dir / "transcript.summary.json").read_text(encoding="utf-8")
    assert REDACTED_PLACEHOLDER in markdown
    assert secret not in markdown
    assert token not in markdown
    assert secret not in summary_text
    assert token not in condensed_text
    assert REDACTED_PLACEHOLDER in summary_text
    assert REDACTED_PLACEHOLDER in condensed_text
    assert json.loads(summary_text)["text"] != f"summary {secret}"
    assert json.loads(condensed_text)["text"] != f"condensed {token}"
    latest = tmp_path / "runs" / "latest"
    assert latest.is_symlink()
    assert latest.resolve() == run_dir.resolve()


def test_prompt_check_transcript_files_are_written_for_branched_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1 branched: per-branch prompt check transcripts are redacted on disk."""
    secret = "branched-prompt-secret-123"
    monkeypatch.setenv("BRANCHED_PROMPT_SECRET", secret)
    prompt = _prompt_check(
        "Security Review",
        output=f"output {secret}",
        transcript_markdown=f"# Security\n{secret}",
        turn_summary={"text": f"summary {secret}"},
        turn_condensed={"text": f"condensed {secret}"},
    )

    run_dir = _persist(
        tmp_path,
        prime=_prime(),
        branches=[_branch("security-auditor", checks=[[prompt]])],
    )

    attempt = run_dir / "security-auditor" / "attempt-1"
    assert (attempt / "check-1-security-review.log").is_file()
    check_dir = attempt / "check-1-security-review"
    for name in ("transcript.md", "transcript.json", "transcript.summary.json"):
        text = (check_dir / name).read_text(encoding="utf-8")
        assert secret not in text
        assert REDACTED_PLACEHOLDER in text


@pytest.mark.parametrize(
    ("check", "log_name"),
    [
        (_check("shell", "ok"), "check-1-shell.log"),
        (_prompt_check("no-telemetry"), "check-1-no-telemetry.log"),
    ],
    ids=["shell", "prompt-without-transcript"],
)
def test_shell_check_log_only(
    tmp_path: Path, check: CheckResult, log_name: str
) -> None:
    """AC-2: shell checks and transcript-less prompt checks write only a log."""
    run_dir = _persist(
        tmp_path,
        turn_transcripts=["attempt transcript"],
        check_history=[[check]],
    )
    attempt = run_dir / "attempt-1"
    assert (attempt / log_name).is_file()
    assert not [
        path
        for path in attempt.iterdir()
        if path.is_dir() and path.name.startswith("check-")
    ]


def test_prompt_check_skills_rollup_flat(tmp_path: Path) -> None:
    """AC-3 flat: prompt check skills merge into skills and skill unions."""
    run_dir = _persist(
        tmp_path,
        agent_skills=["core", "shared"],
        checks=[
            CheckConfig(
                name="Review", prompt="Verify", skills=["shared", "review-skill"]
            ),
            CheckConfig(name="Lint", cmd="true", skills=["ignored-shell"]),
        ],
        turn_transcripts=["attempt transcript"],
        check_history=[
            [
                _prompt_check(
                    "Review",
                    discovered_skills=["beta", "alpha", "alpha"],
                    used_skills=["used-z", "used-a", "used-z"],
                )
            ]
        ],
    )
    meta = _run_json(run_dir)

    assert meta["skills"] == ["core", "shared", "review-skill"]
    assert meta["discovered_skills"] == ["alpha", "beta"]
    assert meta["used_skills"] == ["used-a", "used-z"]


def test_prompt_check_skills_rollup_branched(tmp_path: Path) -> None:
    """AC-3 branched: branch/named prompt checks supply skills; flat checks ignored."""
    run_dir = _persist(
        tmp_path,
        agent_skills=["core", "shared"],
        prime=_prime(),
        branches=[
            _branch(
                "code-reviewer",
                checks=[
                    [
                        _prompt_check(
                            "Review",
                            discovered_skills=["zeta", "alpha"],
                            used_skills=["used-b", "used-a"],
                        )
                    ]
                ],
            ),
            _branch(
                "security-auditor",
                checks=[
                    [
                        _prompt_check(
                            "Audit",
                            discovered_skills=["alpha"],
                            used_skills=["used-b"],
                        )
                    ]
                ],
            ),
        ],
        stage_branches=[
            StageBranchConfig(
                name="code-reviewer",
                checks=[
                    CheckConfig(
                        name="Review",
                        prompt="Verify",
                        skills=["shared", "branch-skill"],
                    )
                ],
            ),
            StageBranchConfig(
                name="security-auditor",
                checks=["named-audit", "echo hi"],
            ),
        ],
        named_checks={
            "named-audit": CheckConfig(
                name="Named Audit", prompt="Audit", skills=["named-skill"]
            )
        },
        check_history=[
            [
                _prompt_check(
                    "Flat",
                    discovered_skills=["flat-leak"],
                    used_skills=["flat-used"],
                )
            ]
        ],
    )
    meta = _run_json(run_dir)

    assert meta["skills"] == ["core", "shared", "branch-skill", "named-skill"]
    assert meta["discovered_skills"] == ["alpha", "zeta"]
    assert meta["used_skills"] == ["used-a", "used-b"]


def test_run_json_skills_unchanged_without_prompt_checks(tmp_path: Path) -> None:
    """AC-3: shell-only configured checks do not alter the skills list."""
    run_dir = _persist(
        tmp_path,
        agent_skills=["core", "extra"],
        checks=[CheckConfig(name="Lint", cmd="true", skills=["ignored"])],
        turn_transcripts=["attempt transcript"],
        check_history=[[_check("Lint", "ok")]],
    )

    assert _run_json(run_dir)["skills"] == ["core", "extra"]


def test_prompt_check_usage_rollup_flat(tmp_path: Path) -> None:
    """AC-4 flat: prompt check usage adds once and keeps the 4-key schema."""
    base = UsageTotals(tokens=100, cost_usd=0.5, turns=2)
    run_dir = _persist(
        tmp_path,
        turn_transcripts=["attempt transcript"],
        check_history=[
            [
                _prompt_check(
                    "Review", usage=UsageTotals(tokens=40, cost_usd=0.25, turns=1)
                ),
                _prompt_check("NoUsage", usage=None),
            ]
        ],
        usage=base,
    )
    meta = _run_json(run_dir)

    assert meta["usage"] == {
        "total_tokens": 140,
        "total_cost_usd": 0.75,
        "total_turns": 3,
        "telemetry_available": True,
    }
    assert meta["check_usage"] == {
        "total_tokens": 40,
        "total_cost_usd": 0.25,
        "total_turns": 1,
        "telemetry_available": True,
    }
    assert base == UsageTotals(tokens=100, cost_usd=0.5, turns=2)


@pytest.mark.parametrize(
    "check_usage",
    [None, UsageTotals(tokens=0, cost_usd=0.0, turns=0)],
    ids=["none", "zero"],
)
def test_prompt_check_usage_omitted_when_no_prompt_check_usage(
    tmp_path: Path, check_usage: UsageTotals | None
) -> None:
    """AC-4: check_usage is omitted when prompt checks report zero usage."""
    run_dir = _persist(
        tmp_path,
        turn_transcripts=["attempt transcript"],
        check_history=[[_prompt_check("Review", usage=check_usage)]],
        usage=UsageTotals(tokens=10, cost_usd=0.1, turns=1),
    )
    meta = _run_json(run_dir)

    assert "check_usage" not in meta
    assert meta["usage"] == {
        "total_tokens": 10,
        "total_cost_usd": 0.1,
        "total_turns": 1,
        "telemetry_available": True,
    }


def test_prompt_check_usage_rollup_branched_without_double_counting(
    tmp_path: Path,
) -> None:
    """AC-4 branched: branch checks roll up once despite flattened check_history."""
    check_one = _prompt_check(
        "Review", usage=UsageTotals(tokens=40, cost_usd=0.2, turns=1)
    )
    check_two = _prompt_check(
        "Audit", usage=UsageTotals(tokens=60, cost_usd=0.3, turns=2)
    )
    run_dir = _persist(
        tmp_path,
        prime=_prime(usage=UsageTotals(tokens=100, cost_usd=0.1, turns=1)),
        branches=[
            _branch(
                "code-reviewer",
                checks=[[check_one]],
                usage=UsageTotals(tokens=200, cost_usd=0.5, turns=1),
            ),
            _branch(
                "security-auditor",
                checks=[[check_two]],
                usage=UsageTotals(tokens=300, cost_usd=0.7, turns=1),
            ),
        ],
        check_history=[[check_one, check_two]],
        usage=None,
    )
    meta = _run_json(run_dir)

    assert meta["usage"] == {
        "total_tokens": 700,
        "total_cost_usd": 1.8,
        "total_turns": 6,
        "telemetry_available": True,
    }
    assert meta["check_usage"] == {
        "total_tokens": 100,
        "total_cost_usd": 0.5,
        "total_turns": 3,
        "telemetry_available": True,
    }
    assert [item["usage"]["total_tokens"] for item in meta["branches"]] == [240, 360]
    assert [item["usage"]["total_turns"] for item in meta["branches"]] == [2, 3]
    assert [item["usage"]["total_cost_usd"] for item in meta["branches"]] == [0.7, 1.0]


async def test_prompt_check_usage_matches_orchestrator_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4 end-to-end: outcome usage matches run.json after prompt check rollup."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))

    class Agent:
        def __init__(self, recorder: Any) -> None:
            self._recorder = recorder
            self.session_id = "session-1"

        async def start(
            self, *, fork_from: str | None = None, **_kwargs: object
        ) -> None:
            _ = fork_from

        async def send_prompt(self, prompt: str, *, resources: object = None) -> str:
            _ = prompt, resources
            self._recorder.add_message("Implemented.")
            self._recorder.set_usage({"total_tokens": 100, "cost": {"amount": 0.01}})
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

    summary = TurnSummary(
        prompt="Verify",
        response_text="All good.\nVERDICT: PASS",
        thought_text="",
        stop_reason="end_turn",
        duration_seconds=0.1,
        tool_call_count=1,
        usage={"total_tokens": 120, "cost": {"amount": 0.25}},
        transcript_markdown="# Prompt Check Transcript",
    )

    class ReviewClient:
        def __init__(self, **kwargs: object) -> None:
            _ = kwargs

        async def __aenter__(self) -> ReviewClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def send_prompt(
            self, prompt: str, timeout: int | None = None
        ) -> TurnResult:
            _ = prompt, timeout
            return TurnResult(stop_reason="end_turn", summary=summary)

    config = FactoryConfig(
        task="Implement the change.",
        active_stage="review",
        checks=[CheckConfig(name="Review", prompt="Verify", agent="opencode")],
    )

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with patch("acp_factory.acp.client.FactoryACPClient", ReviewClient):
        outcome = await run_factory(config, workspace, spawner=Spawner())

    assert outcome.succeeded is True
    assert outcome.run_dir is not None
    meta = _run_json(outcome.run_dir)
    expected = {
        "total_tokens": 220,
        "total_cost_usd": 0.26,
        "total_turns": 2,
        "telemetry_available": True,
    }
    assert meta["usage"] == expected
    assert outcome.run_usage == UsageTotals(tokens=220, cost_usd=0.26, turns=2)
    assert outcome.usage == outcome.run_usage
    assert meta["check_usage"] == {
        "total_tokens": 120,
        "total_cost_usd": 0.25,
        "total_turns": 1,
        "telemetry_available": True,
    }
    assert (
        outcome.run_dir / "attempt-1" / "check-1-review" / "transcript.md"
    ).is_file()

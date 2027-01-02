"""Unit and CLI tests for retro report artifacts and targeted retro selection."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from acp_factory.acp.client import TurnResult
from acp_factory.acp.events import TurnSummary
from acp_factory.cli import app
from acp_factory.config import FactoryConfig
from acp_factory.history import (
    DEFAULT_RETRO_LIMIT,
    select_retro_runs,
)
from acp_factory.runner import (
    FactoryRunOutcome,
    RunArtifactStore,
    orchestrator,
    run_factory,
)
from acp_factory.runner.orchestrator import _SessionLoopOutcome
from acp_factory.runner.prompts import build_retro_prompt, format_retro_runs_table
from acp_factory.runner.redact import REDACTED_PLACEHOLDER


def _record(
    run_id: str,
    *,
    stage: str = "build",
    succeeded: bool | None = True,
    issue_number: int | None = None,
    branch: str | None = None,
    attempts_used: int | None = 1,
    usage: dict[str, Any] | None = None,
    duration_seconds: float | None = 12.5,
    failure_reason: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "run_id": run_id,
        "stage": stage,
        "succeeded": succeeded,
        "attempts_used": attempts_used,
        "usage": usage
        if usage is not None
        else {"total_tokens": 1200, "total_cost_usd": 0.25},
        "duration_seconds": duration_seconds,
        "failure_reason": failure_reason,
    }
    if issue_number is not None:
        record["issue_number"] = issue_number
    if branch is not None:
        record["branch"] = branch
    return record


def _write_config(workspace: Path, content: str) -> None:
    factory_dir = workspace / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    (factory_dir / "config.toml").write_text(content, encoding="utf-8")


def _outcome(**kwargs: Any) -> FactoryRunOutcome:
    defaults: dict[str, Any] = {
        "succeeded": True,
        "exit_code": 0,
        "attempts_used": 1,
        "total_duration_seconds": 0.1,
    }
    defaults.update(kwargs)
    return FactoryRunOutcome(**defaults)


# ---------------------------------------------------------------------------
# AC-1: Persisted retro report artifacts
# ---------------------------------------------------------------------------


def test_retro_report_artifact_persisted_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completed retro runs persist a secret-redacted retro-report.md."""
    secret = "retro-secret-value-123"
    token = f"ghp_{'b' * 24}"
    monkeypatch.setenv("FACTORY_RETRO_SECRET", secret)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    cfg = FactoryConfig(
        active_stage="retro",
        runs_dir=str(runs_dir),
    )
    store = RunArtifactStore(workspace, cfg)

    run_dir = store.persist(
        "retro-run-1",
        succeeded=True,
        attempts_used=1,
        total_duration=1.0,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        last_response_text=f"# Retro\nLeaked {secret} and {token}\n",
    )

    report_path = run_dir / "retro-report.md"
    assert report_path.is_file()
    report = report_path.read_text(encoding="utf-8")
    assert secret not in report
    assert token not in report
    assert REDACTED_PLACEHOLDER in report
    assert "# Retro" in report


def test_retro_report_artifact_skips_empty_and_non_retro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty retro responses and non-retro stages never write retro-report.md."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"

    retro_cfg = FactoryConfig(active_stage="retro", runs_dir=str(runs_dir))
    retro_run = RunArtifactStore(workspace, retro_cfg).persist(
        "retro-empty",
        succeeded=True,
        attempts_used=1,
        total_duration=1.0,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        last_response_text="   \n\t ",
    )
    assert not (retro_run / "retro-report.md").exists()

    build_cfg = FactoryConfig(active_stage="build", runs_dir=str(runs_dir))
    build_run = RunArtifactStore(workspace, build_cfg).persist(
        "build-run",
        succeeded=True,
        attempts_used=1,
        total_duration=1.0,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        last_response_text="### Implementation Summary\nDid work.",
    )
    assert not (build_run / "retro-report.md").exists()
    assert not (runs_dir / "latest-retro.md").exists()


def test_latest_retro_pointer_symlink_and_copy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """latest-retro.md symlinks to the report and falls back to a plain copy."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    cfg = FactoryConfig(active_stage="retro", runs_dir=str(runs_dir))
    store = RunArtifactStore(workspace, cfg)

    run_dir = store.persist(
        "retro-run-2",
        succeeded=True,
        attempts_used=1,
        total_duration=1.0,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        last_response_text="# Retro Report\nAll good.",
    )
    pointer = runs_dir / "latest-retro.md"
    assert pointer.is_symlink()
    assert pointer.resolve() == (run_dir / "retro-report.md").resolve()
    assert "All good." in pointer.read_text(encoding="utf-8")

    def _no_symlink(self: Path, *args: object, **kwargs: object) -> None:
        raise OSError("symlinks unsupported")

    monkeypatch.setattr(Path, "symlink_to", _no_symlink)
    run_dir_2 = store.persist(
        "retro-run-3",
        succeeded=True,
        attempts_used=1,
        total_duration=1.0,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        last_response_text="# Retro Report\nCopy fallback.",
    )
    assert pointer.is_file() and not pointer.is_symlink()
    assert "Copy fallback." in pointer.read_text(encoding="utf-8")
    assert (run_dir_2 / "retro-report.md").is_file()


async def test_run_stage_retro_persists_artifact_and_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retro run writes retro-report.md and surfaces it on the outcome."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"

    async def fake_session_loop(**kwargs: Any) -> _SessionLoopOutcome:
        return _SessionLoopOutcome(
            succeeded=True,
            attempts_used=1,
            last_response_text="# Retro\nFindings here.",
            turns_used=1,
        )

    monkeypatch.setattr(orchestrator, "_run_session_loop", fake_session_loop)
    cfg = FactoryConfig(
        task="Run retro",
        active_stage="retro",
        runs_dir=str(runs_dir),
    )

    outcome = await run_factory(cfg, workspace)

    assert outcome.succeeded is True
    assert outcome.run_dir is not None
    assert outcome.retro_report_path == outcome.run_dir / "retro-report.md"
    assert outcome.retro_report_path.is_file()
    assert (runs_dir / "latest-retro.md").is_file()


def test_cli_run_stage_retro_prints_report_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI run --stage retro prints the saved Retro Report path."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _write_config(
        workspace,
        """\
version = "1"

[stages.retro]
agent = "opencode"
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
""",
    )
    report = tmp_path / "runs" / "r1" / "retro-report.md"

    with patch(
        "acp_factory.cli.run_factory",
        new_callable=AsyncMock,
        return_value=_outcome(retro_report_path=report),
    ) as mock_run_factory:
        result = CliRunner().invoke(
            app,
            ["run", "retro", "--stage", "retro", "--workspace", str(workspace)],
        )

    assert result.exit_code == 0, result.output
    assert mock_run_factory.await_count == 1
    assert "Retro Report:" in " ".join(result.output.split())
    assert str(report) in "".join(result.output.split())


# ---------------------------------------------------------------------------
# AC-2: Default retro window and zero-match fast exit
# ---------------------------------------------------------------------------


def test_default_window_selects_since_last_completed_retro() -> None:
    records = [
        _record("r4", stage="build"),
        _record("r3", stage="spec"),
        _record("r2", stage="retro", succeeded=True),
        _record("r1", stage="build"),
        _record("r0", stage="retro", succeeded=True),
    ]

    selected = select_retro_runs(records)

    assert [r["run_id"] for r in selected] == ["r4", "r3"]


def test_default_window_ignores_failed_retro() -> None:
    records = [
        _record("r3", stage="retro", succeeded=False),
        _record("r2", stage="build"),
        _record("r1", stage="retro", succeeded=True),
        _record("r0", stage="build"),
    ]

    selected = select_retro_runs(records)

    assert [r["run_id"] for r in selected] == ["r2"]


def test_default_window_falls_back_to_last_twenty_non_retro() -> None:
    records = [
        _record(
            f"run-{index:02d}",
            stage="retro" if index % 7 == 0 else "build",
            succeeded=index % 7 != 0,
        )
        for index in range(30)
    ]

    selected = select_retro_runs(records)

    expected = [r["run_id"] for r in records if r.get("stage") != "retro"][
        :DEFAULT_RETRO_LIMIT
    ]
    assert DEFAULT_RETRO_LIMIT == 20
    assert [r["run_id"] for r in selected] == expected
    assert len(selected) == 20


def test_default_window_stage_filter_can_select_retro() -> None:
    records = [
        _record("r2", stage="retro", succeeded=False),
        _record("r1", stage="retro", succeeded=True),
        _record("r0", stage="build"),
    ]

    selected = select_retro_runs(records, stage="retro")

    assert [r["run_id"] for r in selected] == ["r2"]


def test_zero_match_cli_exits_zero_without_run_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    records = [_record("r1", stage="retro", succeeded=True)]
    run_factory_mock = AsyncMock()

    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch("acp_factory.cli.run_factory", new=run_factory_mock),
        patch("acp_factory.cli.ensure_workspace_git_sync", new=AsyncMock()) as git_sync,
    ):
        result = CliRunner().invoke(app, ["retro", "--workspace", str(workspace)])

    assert result.exit_code == 0, result.output
    assert "No matching runs found for retrospective." in " ".join(
        result.output.split()
    )
    run_factory_mock.assert_not_awaited()
    git_sync.assert_not_awaited()


# ---------------------------------------------------------------------------
# AC-3: Explicit selectors, prompt injection, and error handling
# ---------------------------------------------------------------------------


def test_select_retro_runs_latest_and_records() -> None:
    records = [
        _record("r2", stage="retro", succeeded=True),
        _record("r1", stage="build"),
        _record("r0", stage="spec"),
    ]

    assert [r["run_id"] for r in select_retro_runs(records, targets=("latest",))] == [
        "r1"
    ]
    assert [r["run_id"] for r in select_retro_runs(records, targets=("r2",))] == ["r2"]
    assert [r["run_id"] for r in select_retro_runs(records, targets=("r0",))] == ["r0"]


def test_select_retro_runs_accepts_unambiguous_prefix() -> None:
    records = [
        _record("abc-1", stage="build"),
        _record("xyz-1", stage="build"),
    ]

    assert [r["run_id"] for r in select_retro_runs(records, targets=("xy",))] == [
        "xyz-1"
    ]


def test_select_retro_runs_prefix_errors_and_dedupe() -> None:
    records = [
        _record("abc-1", stage="build"),
        _record("abc-2", stage="build"),
        _record("xyz", stage="build"),
    ]

    with pytest.raises(ValueError, match="Ambiguous run ID prefix") as exc_info:
        select_retro_runs(records, targets=("abc",))
    assert "abc-1" in str(exc_info.value)
    assert "abc-2" in str(exc_info.value)

    with pytest.raises(ValueError, match="Run ID or prefix not found"):
        select_retro_runs(records, targets=("missing",))

    deduped = select_retro_runs(records, targets=("latest", "abc-1"))
    assert [r["run_id"] for r in deduped] == ["abc-1"]


def test_select_retro_runs_latest_without_non_retro() -> None:
    records = [_record("r1", stage="retro", succeeded=True)]

    assert select_retro_runs(records, targets=("latest",)) == []
    with pytest.raises(ValueError):
        select_retro_runs(records, targets=("latest", "r1"))


def test_select_retro_runs_rejects_conflicting_and_bad_selectors() -> None:
    records = [_record("r1", stage="build")]
    with pytest.raises(ValueError, match="positional targets"):
        select_retro_runs(records, targets=("r1",), last=1)
    with pytest.raises(ValueError, match="positional targets"):
        select_retro_runs(records, targets=("r1",), issue=1)
    with pytest.raises(ValueError, match="positional targets"):
        select_retro_runs(records, targets=("r1",), branch="main")
    with pytest.raises(ValueError, match="positional targets"):
        select_retro_runs(records, targets=("r1",), stage="build")

    with pytest.raises(ValueError):
        select_retro_runs(records, targets=("",))
    with pytest.raises(ValueError):
        select_retro_runs(records, last=0)
    with pytest.raises(ValueError):
        select_retro_runs(records, issue=0)


def test_select_retro_runs_filtered_selectors() -> None:
    bad_issue = _record("r1", stage="build", branch="feature/y")
    bad_issue["issue_number"] = "7"
    records = [
        _record("r5", stage="build", issue_number=7, branch="feature/x"),
        _record("r4", stage="review", issue_number=7, branch="feature/x"),
        _record("r3", stage="retro", issue_number=7, branch="feature/x"),
        _record("r2", stage="build", issue_number=8, branch="main"),
        bad_issue,
    ]

    assert [r["run_id"] for r in select_retro_runs(records, last=2)] == ["r5", "r4"]
    assert [r["run_id"] for r in select_retro_runs(records, last=2, stage="build")] == [
        "r5",
        "r2",
    ]
    assert [r["run_id"] for r in select_retro_runs(records, issue=7)] == [
        "r5",
        "r4",
    ]
    assert [
        r["run_id"] for r in select_retro_runs(records, issue=7, stage="retro")
    ] == ["r3"]
    assert [r["run_id"] for r in select_retro_runs(records, branch="feature/x")] == [
        "r5",
        "r4",
    ]


def test_select_retro_runs_issue_without_last_is_uncapped() -> None:
    records = [
        _record(f"issue-run-{index:02d}", issue_number=42) for index in range(25)
    ]

    selected = select_retro_runs(records, issue=42)

    assert len(selected) == 25


def test_format_retro_runs_table_columns_and_sanitization() -> None:
    records = [
        {
            "run_id": "run-1",
            "stage": "build",
            "issue_number": 42,
            "branch": "factory/issue-42",
            "attempts_used": 2,
            "succeeded": False,
            "duration_seconds": 12.5,
            "usage": {"total_tokens": 1500, "total_cost_usd": 0.1234},
            "failure_reason": "check failed\nwith pipe | inside",
        },
        {"run_id": "run-2"},
    ]

    table = format_retro_runs_table(records)

    assert (
        "| run_id | stage | issue | branch | attempts_used | succeeded | tokens | "
        "cost | duration | failure_reason |"
    ) in table
    assert "run-1" in table
    assert "factory/issue-42" in table
    assert "check failed with pipe" in table
    assert "\n" not in table.splitlines()[2]
    data_rows = table.splitlines()[2:]
    assert all(row.count("|") == 11 for row in data_rows)
    assert "-" in table.splitlines()[3]


def test_build_retro_prompt_injects_target_runs_and_focus() -> None:
    records = [_record("run-a", stage="build"), _record("run-b", stage="review")]

    prompt = build_retro_prompt("Base retro prompt.", records, focus="  Tool economy  ")

    assert prompt.startswith("Base retro prompt.")
    assert "## Target Runs (2 selected)" in prompt
    assert format_retro_runs_table(records) in prompt
    assert "run-a" in prompt
    assert "run-b" in prompt
    assert "rather than rescanning" in prompt
    assert "## Focus" in prompt
    assert "Tool economy" in prompt

    no_focus = build_retro_prompt("Base.", records, focus="   ")
    assert "## Focus" not in no_focus


def test_cli_retro_selectors_inject_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    records = [
        _record("r3", stage="build", issue_number=7, branch="feature/x"),
        _record("r2", stage="review", issue_number=7, branch="feature/x"),
        _record("r1", stage="build", issue_number=8, branch="main"),
    ]
    run_factory_mock = AsyncMock(return_value=_outcome())

    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch("acp_factory.cli.run_factory", new=run_factory_mock),
    ):
        result = CliRunner().invoke(
            app,
            [
                "retro",
                "--last",
                "2",
                "--stage",
                "build",
                "--focus",
                "Check retries",
                "--workspace",
                str(workspace),
            ],
        )

    assert result.exit_code == 0, result.output
    call = run_factory_mock.await_args
    assert call is not None
    cfg = call.args[0]
    assert cfg.active_stage == "retro"
    assert cfg.agent.read_only is True
    assert cfg.agent.persona == "agents/architect.agent.md"
    assert "retro" in cfg.agent.skills
    assert "## Target Runs (2 selected)" in cfg.task
    assert "r3" in cfg.task
    assert "r1" in cfg.task
    assert "r2" not in cfg.task
    assert "## Focus" in cfg.task
    assert "Check retries" in cfg.task


def test_cli_retro_targets_prefix_and_clean_selection_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    records = [_record("abc-1", stage="build"), _record("zzz", stage="build")]

    run_factory_mock = AsyncMock(return_value=_outcome())
    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch("acp_factory.cli.run_factory", new=run_factory_mock),
    ):
        ok = CliRunner().invoke(app, ["retro", "abc", "--workspace", str(workspace)])
    assert ok.exit_code == 0, ok.output
    call = run_factory_mock.await_args
    assert call is not None
    cfg = call.args[0]
    assert "## Target Runs (1 selected)" in cfg.task
    assert "abc-1" in cfg.task

    run_factory_mock.reset_mock()
    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch("acp_factory.cli.run_factory", new=run_factory_mock),
    ):
        bad = CliRunner().invoke(
            app, ["retro", "does-not-exist", "--workspace", str(workspace)]
        )
    assert bad.exit_code == 1
    assert "Selection Error" in " ".join(bad.output.split())
    run_factory_mock.assert_not_awaited()

    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch("acp_factory.cli.run_factory", new=run_factory_mock),
    ):
        conflict = CliRunner().invoke(
            app,
            ["retro", "abc", "--last", "1", "--workspace", str(workspace)],
        )
    assert conflict.exit_code == 1
    assert "Selection Error" in " ".join(conflict.output.split())
    run_factory_mock.assert_not_awaited()


def test_cli_retro_uses_configured_stage_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _write_config(
        workspace,
        """\
version = "1"

[stages.retro]
agent = "opencode"
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
read_only = false
""",
    )
    records = [_record("r1", stage="build")]
    run_factory_mock = AsyncMock(return_value=_outcome())
    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch("acp_factory.cli.run_factory", new=run_factory_mock),
    ):
        result = CliRunner().invoke(
            app,
            [
                "retro",
                "--agent",
                "kiro",
                "--model",
                "some-model",
                "--max-turns",
                "4",
                "--workspace",
                str(workspace),
            ],
        )

    assert result.exit_code == 0, result.output
    call = run_factory_mock.await_args
    assert call is not None
    cfg = call.args[0]
    assert cfg.active_stage == "retro"
    assert cfg.agent.name == "kiro"
    assert cfg.agent.model == "some-model"
    assert cfg.budget.max_turns == 4
    assert cfg.agent.read_only is False


# ---------------------------------------------------------------------------
# AC-4: No git fetch and sandbox allow_runs parity
# ---------------------------------------------------------------------------


def test_cli_retro_no_git_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    records = [_record("r1", stage="build")]
    git_sync = AsyncMock()
    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch("acp_factory.cli.run_factory", new=AsyncMock(return_value=_outcome())),
        patch("acp_factory.cli.ensure_workspace_git_sync", new=git_sync),
    ):
        result = CliRunner().invoke(
            app, ["retro", "latest", "--workspace", str(workspace)]
        )

    assert result.exit_code == 0, result.output
    git_sync.assert_not_awaited()


def test_cli_retro_prints_saved_report_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    records = [_record("r1", stage="build")]
    report = tmp_path / "runs" / "new-run" / "retro-report.md"
    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch(
            "acp_factory.cli.run_factory",
            new=AsyncMock(return_value=_outcome(retro_report_path=report)),
        ),
    ):
        result = CliRunner().invoke(
            app, ["retro", "latest", "--workspace", str(workspace)]
        )

    assert result.exit_code == 0, result.output
    assert "Retro Report:" in " ".join(result.output.split())
    assert str(report) in "".join(result.output.split())


def test_cli_retro_allow_runs_sandbox_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retro keeps active_stage='retro' so FactoryACPClient gets allow_runs=True."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    records = [_record("r1", stage="build")]
    captured: list[dict[str, object]] = []

    class _RecordingClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            _ = args
            captured.append(kwargs)
            self.tracker = AsyncMock()
            self.tracker.history = []

        async def __aenter__(self) -> _RecordingClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def send_prompt(self, prompt: str, **kwargs: object) -> TurnResult:
            _ = (prompt, kwargs)
            return TurnResult(
                stop_reason="end_turn",
                summary=TurnSummary(
                    prompt="",
                    response_text="# Retro Report\n\nSTATUS: RETRO_COMPLETE",
                    thought_text="",
                    stop_reason="end_turn",
                    duration_seconds=0.01,
                    tool_call_count=0,
                ),
            )

    with (
        patch("acp_factory.cli.list_run_history", return_value=records),
        patch(
            "acp_factory.runner.orchestrator.FactoryACPClient",
            new=_RecordingClient,
        ),
    ):
        result = CliRunner().invoke(
            app, ["retro", "latest", "--workspace", str(workspace)]
        )

    assert result.exit_code == 0, result.output
    assert captured
    assert captured[0]["allow_runs"] is True
    assert captured[0]["deny_runs"] is False

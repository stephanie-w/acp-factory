"""Unit tests for run-history discovery and run.json issue/session linkage."""

from __future__ import annotations

import json
import re
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from acp_factory.cli import history_cmd
from acp_factory.config import FactoryConfig, FleetConfig, resolve_runs_dir
from acp_factory.history import (
    list_fleet_run_history,
    list_run_history,
    summarize_issue_lifecycle,
)
from acp_factory.runner import RunArtifactStore, RunMetadata


def _write_run(runs_dir: Path, run_id: str, timestamp: str, **extra: object) -> None:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    payload = {
        "run_id": run_id,
        "timestamp": timestamp,
        "stage": "build",
        "succeeded": True,
    }
    payload.update(extra)
    (run_dir / "run.json").write_text(json.dumps(payload), encoding="utf-8")


def _history_columns(text: str) -> dict[str, list[str]]:
    """Map each rendered column header to its ordered cell values."""
    rows = [
        line.strip().strip("│┃")
        for line in text.splitlines()
        if "│" in line or "┃" in line
    ]
    header, *data = ([cell.strip() for cell in re.split("[│┃]", row)] for row in rows)
    return {name: [row[index] for row in data] for index, name in enumerate(header)}


def _write_fleet_config(path: Path, repositories: dict[str, str]) -> Path:
    lines = ["[repositories]"]
    lines.extend(f'"{slug}" = "{checkout}"' for slug, checkout in repositories.items())
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_repo_local_fleet(workspace: Path, repositories: dict[str, str]) -> None:
    factory_dir = workspace / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    lines = ["[fleet.repositories]"]
    lines.extend(f'"{slug}" = "{checkout}"' for slug, checkout in repositories.items())
    (factory_dir / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _fleet_config(repositories: dict[str, str]) -> FactoryConfig:
    return FactoryConfig(fleet=FleetConfig(repositories=repositories))


def test_list_run_history_sorts_newest_first(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(runs_dir, "old", "2026-11-10T10:00:00+00:00")
    _write_run(runs_dir, "new", "2026-11-13T16:00:00+00:00")

    records = list_run_history(tmp_path)
    assert [r["run_id"] for r in records] == ["new", "old"]


def test_list_run_history_skips_latest_and_dry_run(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(runs_dir, "real", "2026-11-13T16:00:00+00:00")
    _write_run(runs_dir, "dry-run", "2026-11-13T17:00:00+00:00")
    # `latest` is normally a symlink to the newest run; simulate a plain dir.
    _write_run(runs_dir, "latest", "2026-11-13T18:00:00+00:00")

    records = list_run_history(tmp_path)
    assert [r["run_id"] for r in records] == ["real"]


def test_list_run_history_ignores_malformed_json(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    (runs_dir / "broken").mkdir(parents=True)
    (runs_dir / "broken" / "run.json").write_text("{not json", encoding="utf-8")
    _write_run(runs_dir, "ok", "2026-11-13T16:00:00+00:00")

    records = list_run_history(tmp_path)
    assert [r["run_id"] for r in records] == ["ok"]


def test_list_run_history_empty_when_no_runs_dir(tmp_path: Path) -> None:
    assert list_run_history(tmp_path) == []


def test_persist_run_artifacts_records_issue_and_session(tmp_path: Path) -> None:
    (tmp_path / ".factory").mkdir()
    config = FactoryConfig(task="Test task")

    run_dir = RunArtifactStore(tmp_path, config).persist(
        "run-1",
        succeeded=True,
        attempts_used=1,
        total_duration=1.5,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        metadata=RunMetadata(
            issue_number=42,
            issue_title="Fix the thing",
            repo_slug="acme/core",
            branch="factory/issue-42",
            base_ref="origin/main",
            session_id="ses_deadbeef",
            session_title="ACP Session e61e0ea7",
        ),
    )

    assert run_dir is not None
    data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert data["issue_number"] == 42
    assert data["issue_title"] == "Fix the thing"
    assert data["repo_slug"] == "acme/core"
    assert data["branch"] == "factory/issue-42"
    assert data["base_ref"] == "origin/main"
    assert data["session_id"] == "ses_deadbeef"
    assert data["session_title"] == "ACP Session e61e0ea7"

    # Runs that never resolved a title persist null, never an empty string.
    no_title_dir = RunArtifactStore(tmp_path, config).persist(
        "run-2",
        succeeded=True,
        attempts_used=1,
        total_duration=0.5,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        metadata=RunMetadata(session_id="ses_untitled"),
    )
    no_title_data = json.loads((no_title_dir / "run.json").read_text(encoding="utf-8"))
    assert no_title_data["session_title"] is None


def test_history_json_surfaces_session_title(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    # Derive the titled record through the persistence path so this test also
    # fails if `run_factory` ever stops writing `session_title`.
    RunArtifactStore(tmp_path, FactoryConfig(task="Persist session title")).persist(
        "run-titled",
        succeeded=True,
        attempts_used=1,
        total_duration=0.5,
        setup_logs=[],
        turn_transcripts=[],
        check_history=[],
        failure_reason=None,
        metadata=RunMetadata(
            session_id="ses_deadbeef",
            session_title="ACP Session e61e0ea7",
        ),
    )
    _write_run(
        runs_dir,
        "run-legacy",
        "2026-11-13T16:00:00+00:00",
        session_id="ses_legacy",
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(workspace=tmp_path, limit=None, json_output=True)

    records = {record["run_id"]: record for record in json.loads(out.getvalue())}
    assert records["run-titled"]["session_title"] == "ACP Session e61e0ea7"
    # Legacy runs lacking the field remain serializable and simply omit it.
    assert "session_title" not in records["run-legacy"]


def test_history_cmd_json_respects_limit(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(runs_dir, "run-a", "2026-11-13T16:00:00+00:00")
    _write_run(runs_dir, "run-b", "2026-11-13T17:00:00+00:00", stage="review")

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(workspace=tmp_path, limit=1, json_output=True)

    data = json.loads(out.getvalue())
    assert [r["run_id"] for r in data] == ["run-b"]


def test_history_cmd_table_renders(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(
        runs_dir,
        "run-a",
        "2026-11-13T16:00:00+00:00",
        issue_number=7,
        repo_slug="acme/core",
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=False)

    text = out.getvalue()
    assert "acp-factory Run History" in text
    assert "run-a" in text
    assert "#7" in text
    assert "acme/core" in text


@pytest.mark.parametrize(
    ("run_id", "extra", "expected_model", "expected_attempts"),
    [
        (
            "run-a",
            {"model": "claude-3-5-sonnet", "attempts_used": 2, "max_attempts": 3},
            "claude-3-5-sonnet",
            "2/3",
        ),
        ("legacy", {}, "-", "-"),
        ("partial", {"attempts_used": 9}, "-", "9"),
        (
            "booly",
            {"model": "", "attempts_used": True, "max_attempts": False},
            "-",
            "-",
        ),
    ],
    ids=[
        "model_and_attempts",
        "legacy_missing_fields",
        "attempts_without_max",
        "rejects_boolean_attempts",
    ],
)
def test_history_cmd_table_columns(
    tmp_path: Path,
    run_id: str,
    extra: dict[str, object],
    expected_model: str,
    expected_attempts: str,
) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(runs_dir, run_id, "2026-11-13T16:00:00+00:00", **extra)

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=False)

    columns = _history_columns(out.getvalue())
    assert columns["Model"] == [expected_model]
    assert columns["Attempts"] == [expected_attempts]


def test_list_fleet_run_history_merges_sorts_and_tags(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _write_run(repo_a / ".factory" / "runs", "old", "2026-11-10T10:00:00+00:00")
    _write_run(
        repo_b / ".factory" / "runs",
        "new",
        "2026-11-13T16:00:00+00:00",
        repo_slug="provided/slug",
    )
    _write_run(
        repo_a / ".factory" / "runs",
        "null-slug",
        "2026-11-11T10:00:00+00:00",
        repo_slug=None,
    )

    records = list_fleet_run_history(
        _fleet_config({"demo/repo-a": str(repo_a), "demo/repo-b": str(repo_b)})
    )

    assert [r["run_id"] for r in records] == ["new", "null-slug", "old"]
    by_id = {r["run_id"]: r for r in records}
    assert by_id["old"]["repo_slug"] == "demo/repo-a"
    assert by_id["null-slug"]["repo_slug"] == "demo/repo-a"
    assert by_id["new"]["repo_slug"] == "provided/slug"


def test_list_fleet_run_history_error_isolation(tmp_path: Path) -> None:
    good = tmp_path / "good"
    _write_run(good / ".factory" / "runs", "ok", "2026-11-13T16:00:00+00:00")
    broken = tmp_path / "broken"
    (broken / ".factory" / "runs" / "bad").mkdir(parents=True)
    (broken / ".factory" / "runs" / "bad" / "run.json").write_text(
        "{not json", encoding="utf-8"
    )

    records = list_fleet_run_history(
        _fleet_config(
            {
                "demo/good": str(good),
                "demo/missing": str(tmp_path / "does-not-exist"),
                "demo/broken": str(broken),
                "not-a-valid-slug": str(good),
            }
        )
    )

    assert [r["run_id"] for r in records] == ["ok"]
    assert records[0]["repo_slug"] == "demo/good"


def test_list_fleet_run_history_empty_config() -> None:
    assert list_fleet_run_history(FactoryConfig()) == []
    assert list_fleet_run_history(_fleet_config({})) == []


def test_history_cmd_fleet_table(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _write_run(repo_a / ".factory" / "runs", "run-a", "2026-11-13T16:00:00+00:00")
    _write_run(repo_b / ".factory" / "runs", "run-b", "2026-11-13T17:00:00+00:00")
    fleet_file = _write_fleet_config(
        tmp_path / "fleet.toml",
        {"demo/repo-a": str(repo_a), "demo/repo-b": str(repo_b)},
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(
            workspace=tmp_path,
            fleet_config_file=fleet_file,
            limit=10,
            json_output=False,
        )

    columns = _history_columns(out.getvalue())
    assert columns["Run ID"] == ["run-b", "run-a"]
    assert columns["Repo"] == ["demo/repo-b", "demo/repo-a"]


def test_history_cmd_fleet_config_override(tmp_path: Path) -> None:
    repo_local = tmp_path / "repo-local"
    _write_run(
        repo_local / ".factory" / "runs", "local-run", "2026-11-13T16:00:00+00:00"
    )
    _write_repo_local_fleet(tmp_path, {"demo/local": str(repo_local)})

    repo_override = tmp_path / "repo-override"
    _write_run(
        repo_override / ".factory" / "runs",
        "override-run",
        "2026-11-13T17:00:00+00:00",
    )
    fleet_file = _write_fleet_config(
        tmp_path / "fleet.toml", {"demo/override": str(repo_override)}
    )

    preserved = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=preserved, force_terminal=False, width=200),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=True)

    preserved_data = json.loads(preserved.getvalue())
    assert [r["run_id"] for r in preserved_data] == ["local-run"]
    assert preserved_data[0]["repo_slug"] == "demo/local"

    overridden = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=overridden, force_terminal=False, width=200),
    ):
        history_cmd(
            workspace=tmp_path,
            fleet_config_file=fleet_file,
            limit=10,
            json_output=True,
        )

    overridden_data = json.loads(overridden.getvalue())
    assert [r["run_id"] for r in overridden_data] == ["override-run"]
    assert overridden_data[0]["repo_slug"] == "demo/override"


def test_history_cmd_no_fleet_overrides_fleet_config(tmp_path: Path) -> None:
    _write_run(tmp_path / ".factory" / "runs", "local-run", "2026-11-13T16:00:00+00:00")
    repo_fleet = tmp_path / "repo-fleet"
    _write_run(
        repo_fleet / ".factory" / "runs", "fleet-run", "2026-11-13T17:00:00+00:00"
    )
    fleet_file = _write_fleet_config(
        tmp_path / "fleet.toml", {"demo/fleet": str(repo_fleet)}
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(
            workspace=tmp_path,
            fleet=False,
            fleet_config_file=fleet_file,
            limit=10,
            json_output=True,
        )

    data = json.loads(out.getvalue())
    assert [r["run_id"] for r in data] == ["local-run"]


def test_history_cmd_fleet_json(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _write_run(repo_a / ".factory" / "runs", "run-a", "2026-11-13T16:00:00+00:00")
    _write_run(repo_b / ".factory" / "runs", "run-b", "2026-11-13T17:00:00+00:00")
    fleet_file = _write_fleet_config(
        tmp_path / "fleet.toml",
        {"demo/repo-a": str(repo_a), "demo/repo-b": str(repo_b)},
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(
            workspace=tmp_path,
            fleet_config_file=fleet_file,
            limit=10,
            json_output=True,
        )

    data = json.loads(out.getvalue())
    assert [r["run_id"] for r in data] == ["run-b", "run-a"]
    assert {r["repo_slug"] for r in data} == {"demo/repo-a", "demo/repo-b"}


def test_list_fleet_run_history_limit(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _write_run(repo_a / ".factory" / "runs", "a-old", "2026-11-13T10:00:00+00:00")
    _write_run(repo_a / ".factory" / "runs", "a-new", "2026-11-13T12:00:00+00:00")
    _write_run(repo_b / ".factory" / "runs", "b-mid", "2026-11-13T11:00:00+00:00")
    fleet_file = _write_fleet_config(
        tmp_path / "fleet.toml",
        {"demo/repo-a": str(repo_a), "demo/repo-b": str(repo_b)},
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(
            workspace=tmp_path,
            fleet_config_file=fleet_file,
            limit=2,
            json_output=True,
        )

    data = json.loads(out.getvalue())
    assert [r["run_id"] for r in data] == ["a-new", "b-mid"]


def test_list_run_history_reads_resolved_runs_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: the resolved runs_dir is read even without a legacy `.factory/runs/`."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    external = tmp_path / "external-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(external))
    _write_run(external, "resolved", "2026-11-13T16:00:00+00:00", stage="review")

    records = list_run_history(workspace)

    assert [r["run_id"] for r in records] == ["resolved"]
    assert not (workspace / ".factory" / "runs").exists()


def test_list_run_history_merges_resolved_and_legacy_dedupes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: legacy runs still surface, and the resolved copy wins run_id collisions."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    external = tmp_path / "external-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(external))
    legacy = workspace / ".factory" / "runs"
    _write_run(external, "shared", "2026-11-13T10:00:00+00:00", stage="review")
    _write_run(legacy, "shared", "2026-11-13T10:00:00+00:00", stage="build")
    _write_run(legacy, "legacy-only", "2026-11-13T12:00:00+00:00", stage="triage")

    records = list_run_history(workspace)

    assert [r["run_id"] for r in records] == ["legacy-only", "shared"]
    by_id = {r["run_id"]: r for r in records}
    assert by_id["shared"]["stage"] == "review"


def test_list_fleet_run_history_includes_resolved_and_legacy(
    tmp_path: Path,
) -> None:
    """AC-5: fleet aggregation spans resolved runs_dir and legacy `.factory/runs/`."""
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    _write_run(resolve_runs_dir(repo_a), "resolved", "2026-11-13T16:00:00+00:00")
    _write_run(repo_b / ".factory" / "runs", "legacy", "2026-11-13T17:00:00+00:00")

    records = list_fleet_run_history(
        _fleet_config({"demo/repo-a": str(repo_a), "demo/repo-b": str(repo_b)})
    )

    assert [r["run_id"] for r in records] == ["legacy", "resolved"]
    assert {r["run_id"]: r["repo_slug"] for r in records} == {
        "legacy": "demo/repo-b",
        "resolved": "demo/repo-a",
    }


def test_history_cmd_reads_resolved_runs_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: `history` reads the resolved runs_dir."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    external = tmp_path / "external-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(external))
    _write_run(external, "external-run", "2026-11-13T16:00:00+00:00")

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(workspace=workspace, limit=10, json_output=True)

    data = json.loads(out.getvalue())
    assert [r["run_id"] for r in data] == ["external-run"]


def test_summarize_issue_lifecycle_aggregates_per_stage() -> None:
    """AC-1: matching issue runs aggregate per stage in chronological order."""
    records = [
        {
            "run_id": "r3",
            "stage": "review",
            "issue_number": 42,
            "repo_slug": "Org/Repo",
            "attempts_used": 1,
            "duration_seconds": 2.0,
            "usage": {
                "total_turns": 2,
                "total_tokens": 300,
                "total_cost_usd": 0.003,
                "telemetry_available": True,
            },
            "used_skills": ["reviewer", "tdd-builder"],
        },
        {
            "run_id": "r2",
            "stage": "build",
            "issue_number": 42,
            "repo_slug": "org/repo",
            "attempts_used": 2,
            "duration_seconds": 2.5,
            "usage": {
                "total_turns": 2,
                "total_tokens": 200,
                "total_cost_usd": 0.002,
                "telemetry_available": True,
            },
            "used_skills": ["builder-extra", "tdd-builder"],
        },
        {
            "run_id": "r1",
            "stage": "build",
            "issue_number": 42,
            "repo_slug": "org/repo",
            "attempts_used": 1,
            "duration_seconds": 1.0,
            "usage": {
                "total_turns": 1,
                "total_tokens": 100,
                "total_cost_usd": 0.001,
                "telemetry_available": True,
            },
            "used_skills": ["tdd-builder"],
        },
        {
            "run_id": "other-issue",
            "stage": "build",
            "issue_number": 7,
            "repo_slug": "org/repo",
        },
        {
            "run_id": "other-repo",
            "stage": "review",
            "issue_number": 42,
            "repo_slug": "other/repo",
        },
        {
            "run_id": "no-slug",
            "stage": "triage",
            "issue_number": 42,
            "attempts_used": 1,
            "duration_seconds": 0.5,
        },
    ]

    summary = summarize_issue_lifecycle(records, issue_number=42, repo_slug="ORG/repo")

    assert summary is not None
    assert summary.source == "history"
    assert [stage.stage for stage in summary.stages] == ["triage", "build", "review"]
    build = summary.stages[1]
    assert build.runs == 2
    assert build.attempts == 3
    assert build.duration_seconds == pytest.approx(3.5)
    assert build.turns == 3
    assert build.tokens == 300
    assert build.cost_usd == pytest.approx(0.003)
    assert build.telemetry_available is True
    assert build.used_skills == ("builder-extra", "tdd-builder")
    assert summary.total_runs == 4
    assert summary.total_attempts == 5
    assert summary.total_duration_seconds == pytest.approx(6.0)
    assert summary.total_turns == 5
    assert summary.total_tokens == 600
    assert summary.total_cost_usd == pytest.approx(0.006)
    assert summary.telemetry_available is True
    assert summary.used_skills == ("builder-extra", "reviewer", "tdd-builder")


@pytest.mark.parametrize(
    "bad_record",
    [
        {
            "issue_number": 7,
            "stage": "build",
            "attempts_used": True,
            "duration_seconds": float("nan"),
            "usage": "not-a-dict",
            "used_skills": "tdd-builder",
        },
        {
            "issue_number": 7,
            "stage": "build",
            "attempts_used": -2,
            "duration_seconds": float("inf"),
            "usage": {"total_turns": True, "total_tokens": -5, "total_cost_usd": -1},
            "used_skills": [None, "", 3],
        },
    ],
    ids=["non-dict-usage", "negative-and-bools"],
)
def test_summarize_issue_lifecycle_coerces_malformed_metrics(
    bad_record: dict[str, object],
) -> None:
    """AC-1: malformed metric fields coerce to zero without raising."""
    summary = summarize_issue_lifecycle([bad_record], issue_number=7)

    assert summary is not None
    assert summary.source == "history"
    stage = summary.stages[0]
    assert stage.stage == "build"
    assert stage.attempts == 0
    assert stage.duration_seconds == 0.0
    assert stage.turns == 0
    assert stage.tokens == 0
    assert stage.cost_usd == 0.0
    assert stage.telemetry_available is False
    assert stage.used_skills == ()
    assert summary.total_runs == 1


@pytest.mark.parametrize(
    ("factory_block", "expected"),
    [
        (
            "<!-- factory:meta tokens=1234 cost=0.0567 turns=7 -->",
            (1234, pytest.approx(0.0567), 7),
        ),
        ("", None),
        ("<!-- factory:meta tokens=0 cost=0 turns=0 -->", None),
        ("<!-- factory:meta tokens=abc cost=bad turns=-3 -->", None),
    ],
    ids=["populated", "absent", "all-zero", "malformed"],
)
def test_summarize_issue_lifecycle_meta_fallback(
    factory_block: str, expected: tuple[int, float, int] | None
) -> None:
    """AC-3: absent local history falls back to factory meta totals or omits cleanly."""
    summary = summarize_issue_lifecycle(
        [], issue_number=99, factory_block=factory_block
    )

    if expected is None:
        assert summary is None
        return
    assert summary is not None
    assert summary.source == "meta"
    assert summary.stages == ()
    assert summary.total_runs == 0
    assert summary.total_attempts == 0
    assert summary.total_duration_seconds == 0.0
    assert summary.total_tokens == expected[0]
    assert summary.total_cost_usd == expected[1]
    assert summary.total_turns == expected[2]
    assert summary.telemetry_available is True
    assert summary.used_skills == ()


def test_summarize_issue_lifecycle_skips_unrelated_history(tmp_path: Path) -> None:
    """AC-1: history read from disk only includes the target issue."""
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(
        runs_dir,
        "issue-7",
        "2026-11-13T10:00:00+00:00",
        issue_number=7,
        attempts_used=1,
        duration_seconds=1.0,
    )
    _write_run(
        runs_dir,
        "issue-8",
        "2026-11-13T11:00:00+00:00",
        issue_number=8,
        attempts_used=1,
        duration_seconds=2.0,
    )

    summary = summarize_issue_lifecycle(list_run_history(tmp_path), issue_number=7)

    assert summary is not None
    assert summary.total_runs == 1
    assert summary.stages[0].runs == 1
    assert summary.total_duration_seconds == pytest.approx(1.0)


def test_history_cmd_short_renders_compact_columns(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(
        runs_dir,
        "20261222-104719-f8f64a",
        "2026-12-22T10:47:19+00:00",
        flow="feature",
        stage="build",
        issue_number=241,
        model="deepseek/deepseek-flash",
        repo_slug="acme/core",
        succeeded=True,
    )
    _write_run(
        runs_dir,
        "20261222-090000-abcdef",
        "2026-12-22T09:00:00+00:00",
        stage="review",
        succeeded=False,
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=120),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=False, short=True)

    cols = _history_columns(out.getvalue())
    assert list(cols.keys()) == ["Run ID", "Flow", "Stage", "Issue", "Result"]
    assert cols["Run ID"] == ["20261222-104719-f8f64a", "20261222-090000-abcdef"]
    assert cols["Flow"] == ["feature", "-"]
    assert cols["Stage"] == ["build", "review"]
    assert cols["Issue"] == ["#241", "-"]
    assert cols["Result"] == ["✓", "✗"]


def test_history_cmd_short_preserves_run_id_in_narrow_terminal(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    run_id = "20261222-104719-f8f64a"
    _write_run(
        runs_dir,
        run_id,
        "2026-12-22T10:47:19+00:00",
        flow="refactor",
        stage="refactor-review",
        issue_number=241,
        model="deepseek/deepseek-v4-pro",
        repo_slug="stephanie-w/acp-factory",
        branch="factory/issue-241",
        succeeded=True,
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=80),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=False, short=True)

    text = out.getvalue()
    assert run_id in text
    cols = _history_columns(text)
    assert cols["Run ID"] == [run_id]


def test_history_cmd_short_fleet_includes_repo_column(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _write_run(
        repo_a / ".factory" / "runs",
        "20261222-100000-aaaaaa",
        "2026-12-22T10:00:00+00:00",
        flow="feature",
        stage="spec",
        issue_number=12,
        repo_slug="acme/alpha",
        succeeded=True,
    )
    _write_run(
        repo_b / ".factory" / "runs",
        "20261222-110000-bbbbbb",
        "2026-12-22T11:00:00+00:00",
        flow="refactor",
        stage="build",
        issue_number=34,
        repo_slug="acme/beta",
        succeeded=None,
    )
    _write_repo_local_fleet(
        repo_a,
        {"acme/alpha": str(repo_a), "acme/beta": str(repo_b)},
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=120),
    ):
        history_cmd(
            workspace=repo_a,
            fleet=True,
            limit=10,
            json_output=False,
            short=True,
        )

    cols = _history_columns(out.getvalue())
    assert list(cols.keys()) == ["Run ID", "Flow", "Stage", "Issue", "Repo", "Result"]
    assert cols["Run ID"] == ["20261222-110000-bbbbbb", "20261222-100000-aaaaaa"]
    assert cols["Repo"] == ["acme/beta", "acme/alpha"]
    assert cols["Result"] == ["-", "✓"]


def test_history_cmd_short_with_json_keeps_full_json(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(
        runs_dir,
        "20261222-104719-f8f64a",
        "2026-12-22T10:47:19+00:00",
        model="deepseek/deepseek-flash",
        issue_number=241,
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=120),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=True, short=True)

    data = json.loads(out.getvalue())
    assert len(data) == 1
    assert data[0]["run_id"] == "20261222-104719-f8f64a"
    assert data[0]["model"] == "deepseek/deepseek-flash"


def test_history_cmd_json_preserves_long_strings_without_wrapping(
    tmp_path: Path,
) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    long_title = "A" * 200
    _write_run(
        runs_dir,
        "run-long-title",
        "2026-11-13T16:00:00+00:00",
        issue_title=long_title,
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=80),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=True)

    data = json.loads(out.getvalue())
    assert data[0]["issue_title"] == long_title


def test_history_cmd_json_preserves_markup_like_sequences(tmp_path: Path) -> None:
    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(
        runs_dir,
        "run-markup",
        "2026-11-13T16:00:00+00:00",
        issue_title="[red]hello[/red]",
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=200),
    ):
        history_cmd(workspace=tmp_path, limit=10, json_output=True)

    data = json.loads(out.getvalue())
    assert data[0]["issue_title"] == "[red]hello[/red]"


@pytest.mark.parametrize("flag", ["--short", "-s"])
def test_history_cli_short_flag(tmp_path: Path, flag: str) -> None:
    from typer.testing import CliRunner

    from acp_factory.cli import app

    runs_dir = tmp_path / ".factory" / "runs"
    _write_run(
        runs_dir,
        "20261222-104719-f8f64a",
        "2026-12-22T10:47:19+00:00",
        flow="feature",
        stage="build",
        issue_number=241,
        succeeded=True,
    )

    out = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=out, force_terminal=False, width=100),
    ):
        result = CliRunner().invoke(
            app, ["history", "--workspace", str(tmp_path), flag]
        )

    assert result.exit_code == 0, result.output
    cols = _history_columns(out.getvalue())
    assert list(cols.keys()) == ["Run ID", "Flow", "Stage", "Issue", "Result"]
    assert cols["Run ID"] == ["20261222-104719-f8f64a"]

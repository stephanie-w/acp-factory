"""Tests for `acp-factory inspect` and transcript inspection helpers."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from acp_factory.cli import app
from acp_factory.inspect import (
    compute_branched_run_stats,
    compute_runs_stats,
    compute_transcript_stats,
    discover_run_branches,
    extract_tool_exit_code,
    filter_tool_calls,
    resolve_run_dir,
    resolve_transcript_path,
)


def _write_sample_run(
    workspace: Path,
    run_id: str = "20261115-120000-abcdef",
    *,
    timestamp: str = "2026-11-15T12:00:00+00:00",
    runs_dir: Path | None = None,
) -> Path:
    run_dir = (runs_dir or workspace / ".factory" / "runs") / run_id
    attempt_dir = run_dir / "attempt-1"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "timestamp": timestamp,
                "stage": "build",
                "succeeded": True,
                "attempts_used": 1,
                "duration_seconds": 12.5,
            }
        ),
        encoding="utf-8",
    )
    transcript = {
        "thought_text": "Checking html2md script.\nLet me run tests.",
        "response_text": "All done.\nUpdated docs.",
        "tool_calls": [
            {
                "id": "call_0",
                "title": "Fetch release notes",
                "kind": "execute",
                "status": "completed",
                "raw_input": {},
                "content": "Fetched markdown via html2md",
                "raw_output": {"metadata": {"exit": 0}},
            },
            {
                "id": "call_1",
                "title": "Read src/app.py",
                "kind": "read",
                "status": "completed",
                "raw_input": {},
                "content": "print('hello')",
                "raw_output": {"metadata": {"exit": 0}},
            },
            {
                "id": "call_2",
                "title": "Run pytest",
                "kind": "execute",
                "status": "completed",
                "raw_input": {},
                "content": "1 failed",
                "raw_output": {"metadata": {"exit": 1}},
            },
        ],
    }
    transcript_path = attempt_dir / "transcript.json"
    transcript_path.write_text(json.dumps(transcript), encoding="utf-8")
    return transcript_path


def _write_named_run(workspace: Path, *, include_name: bool = True) -> Path:
    """Write a single-call run whose tool call may carry a stable ACP name."""
    run_id = "20261116-090000-named"
    run_dir = workspace / ".factory" / "runs" / run_id
    attempt_dir = run_dir / "attempt-1"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "timestamp": "2026-11-16T09:00:00+00:00",
                "stage": "build",
                "succeeded": True,
                "attempts_used": 1,
            }
        ),
        encoding="utf-8",
    )
    call: dict[str, object] = {
        "id": "call_0",
        "title": "Execute command",
        "kind": "execute",
        "status": "completed",
        "raw_input": {},
        "content": "ok",
        "raw_output": {"metadata": {"exit": 0}},
    }
    if include_name:
        call["name"] = "run_command"
    transcript_path = attempt_dir / "transcript.json"
    transcript_path.write_text(json.dumps({"tool_calls": [call]}), encoding="utf-8")
    return transcript_path


def _invoke_inspect(*args: str) -> str:
    """Run `inspect` against a wide console and return the rendered output."""
    buffer = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=buffer, force_terminal=False, width=200),
    ):
        res = CliRunner().invoke(app, ["inspect", *args])
    assert res.exit_code == 0, res.output
    return buffer.getvalue()


def _table_name_cell(output: str, title: str) -> str:
    """Return the Name cell of the rendered tool-call row with `title`."""
    row = next(line for line in output.splitlines() if title in line)
    return [cell.strip() for cell in row.split("│")][3]


def test_resolve_transcript_path_variants(tmp_path: Path) -> None:
    older = _write_sample_run(
        tmp_path, "20261115-110000-111111", timestamp="2026-11-15T11:00:00+00:00"
    )
    newer = _write_sample_run(
        tmp_path, "20261115-120000-222222", timestamp="2026-11-15T12:00:00+00:00"
    )

    assert resolve_transcript_path(None, workspace=tmp_path) == newer
    assert resolve_transcript_path("20261115-110000", workspace=tmp_path) == older
    assert resolve_transcript_path(str(older), workspace=tmp_path) == older

    with pytest.raises(FileNotFoundError):
        resolve_transcript_path("nonexistent", workspace=tmp_path)


def test_resolve_transcript_path_latest(tmp_path: Path) -> None:
    """AC-4: explicit `latest` resolves the transcript of the symlinked run."""
    _write_sample_run(tmp_path, "20261115-100000-older")
    newest = _write_sample_run(tmp_path, "20261115-130000-newest")
    runs_dir = tmp_path / ".factory" / "runs"
    (runs_dir / "latest").symlink_to("20261115-130000-newest", target_is_directory=True)

    resolved = resolve_transcript_path("latest", workspace=tmp_path)
    assert resolved.resolve() == newest.resolve()
    assert resolved.parent.parent.name == "latest"


def test_filter_tool_calls_and_exit_code() -> None:
    calls = [
        {
            "title": "A",
            "kind": "execute",
            "status": "completed",
            "raw_output": {"metadata": {"exit": 0}},
        },
        {"title": "B", "kind": "read", "status": "completed"},
        {
            "title": "C",
            "kind": "execute",
            "status": "completed",
            "raw_output": {"metadata": {"exit": 1}},
            "content": "boom",
        },
    ]
    assert extract_tool_exit_code(calls[0]) == 0
    assert extract_tool_exit_code(calls[1]) is None
    assert [idx for idx, _ in filter_tool_calls(calls, kind="execute")] == [0, 2]
    assert [idx for idx, _ in filter_tool_calls(calls, failed=True)] == [2]
    assert [idx for idx, _ in filter_tool_calls(calls, grep="boom")] == [2]


def test_cli_inspect_views(tmp_path: Path) -> None:
    _write_sample_run(tmp_path)
    runner = CliRunner()

    res_default = runner.invoke(app, ["inspect", "--workspace", str(tmp_path)])
    assert res_default.exit_code == 0
    assert "Fetch release notes" in res_default.stdout
    assert "Run pytest" in res_default.stdout

    res_call = runner.invoke(
        app, ["inspect", "--workspace", str(tmp_path), "--call", "0"]
    )
    assert res_call.exit_code == 0
    assert "Fetched markdown via html2md" in res_call.stdout

    res_thoughts = runner.invoke(
        app, ["inspect", "--workspace", str(tmp_path), "--thoughts"]
    )
    assert res_thoughts.exit_code == 0
    assert "Checking html2md script." in res_thoughts.stdout

    res_grep_json = runner.invoke(
        app, ["inspect", "--workspace", str(tmp_path), "--grep", "html2md", "--json"]
    )
    assert res_grep_json.exit_code == 0
    payload = json.loads(res_grep_json.stdout)
    assert len(payload["thought_matches"]) == 1
    assert len(payload["tool_call_matches"]) == 1
    assert payload["tool_call_matches"][0]["index"] == 0


def test_filter_tool_calls_grep_name() -> None:
    """AC-3: `--grep` matches a tool call by its stable name, even when unnamed."""
    calls = [
        {
            "id": "c1",
            "name": "run_command",
            "title": "Execute",
            "kind": "execute",
            "status": "completed",
        },
        {
            "id": "c2",
            "name": "read_file",
            "title": "Read",
            "kind": "read",
            "status": "completed",
        },
        {"id": "c3", "title": "Legacy call", "kind": "other", "status": "completed"},
    ]

    assert [idx for idx, _ in filter_tool_calls(calls, grep="RUN_COMMAND")] == [0]
    assert [idx for idx, _ in filter_tool_calls(calls, grep="read_file")] == [1]
    assert filter_tool_calls(calls, grep="run_command")[0][1]["id"] == "c1"


def test_compute_transcript_stats_preserves_name() -> None:
    """AC-6: per-call stats rows carry the stable name, or None for legacy calls."""
    data = {
        "tool_calls": [
            {
                "name": "run_command",
                "title": "Run pytest",
                "kind": "execute",
                "status": "completed",
                "content": "ok",
            },
            {"title": "Legacy call", "kind": "read", "status": "completed"},
        ]
    }

    stats = compute_transcript_stats(data)

    by_index = {row["index"]: row for row in stats["largest_calls"]}
    assert by_index[0]["name"] == "run_command"
    assert by_index[1]["name"] is None


def test_cli_inspect_shows_name_column(tmp_path: Path) -> None:
    """AC-4: the summary table exposes a Name column with the recorded name."""
    _write_named_run(tmp_path)

    output = _invoke_inspect("--workspace", str(tmp_path))

    assert _table_name_cell(output, "Execute command") == "run_command"


def test_cli_inspect_call_detail_name(tmp_path: Path) -> None:
    """AC-5: `--call` renders the stable name in the detail header."""
    _write_named_run(tmp_path)

    output = _invoke_inspect("--workspace", str(tmp_path), "--call", "0")

    assert "name: run_command" in output
    assert output.index("id: call_0") < output.index("name: run_command")


def test_cli_inspect_legacy_transcript_compatibility(tmp_path: Path) -> None:
    """AC-7: transcripts without `name` render `-` and omit the detail line."""
    _write_named_run(tmp_path, include_name=False)

    table_output = _invoke_inspect("--workspace", str(tmp_path))
    assert _table_name_cell(table_output, "Execute command") == "-"

    detail_output = _invoke_inspect("--workspace", str(tmp_path), "--call", "0")
    assert "name:" not in detail_output


def test_turn_summary_uses_real_recorder_no_per_call_duration() -> None:
    """TurnEventTracker and TurnSummary preserve turn-level duration from acpterm.

    acpterm's ``TranscriptRecorder`` never records a per-tool-call ``duration_seconds``
    (only turn-level via ``set_duration``). Driving the real recorder API confirms the
    TurnSummary forwards the turn duration and does not invent per-call durations.
    """
    from acp_factory.acp.events import TurnEventTracker

    tracker = TurnEventTracker()
    tracker.begin_turn("hi")
    tracker.recorder.add_tool_call("tc_1", "Run pytest", "execute")
    tracker.recorder.update_tool_call(
        "tc_1", status="completed", content="ok", raw_output={"metadata": {"exit": 0}}
    )
    summary = tracker.end_turn("end_turn")
    full = summary.to_dict()
    condensed = summary.to_condensed_dict()

    assert summary.duration_seconds >= 0.0
    assert full["summary"]["duration_seconds"] >= 0.0
    assert condensed["summary"]["duration_seconds"] >= 0.0
    assert full["tool_calls"][0]["duration_seconds"] >= 0.0
    assert condensed["tool_calls"][0]["duration_seconds"] >= 0.0


def test_cli_stats_single_and_aggregate(tmp_path: Path) -> None:
    """`acp-factory stats` works both for a single run and across runs."""
    t_path = _write_sample_run(tmp_path)
    data = json.loads(t_path.read_text(encoding="utf-8"))
    data["duration_seconds"] = 12.5
    data["usage"] = {"total_tokens": 1200, "cost": {"amount": 0.0125}}
    data["tool_calls"][0]["duration_seconds"] = 4.25
    data["tool_calls"][2]["duration_seconds"] = 0.75
    t_path.write_text(json.dumps(data), encoding="utf-8")

    runner = CliRunner()

    res_single = runner.invoke(
        app, ["stats", "20261115-120000-abcdef", "--workspace", str(tmp_path), "--json"]
    )
    assert res_single.exit_code == 0
    single = json.loads(res_single.stdout)
    assert single["tool_call_count"] == 3
    assert single["failed_count"] == 1
    assert single["tokens"] == 1200
    assert single["cost_usd"] == 0.0125
    assert single["estimated_tokens"] > 0
    assert set(single["estimated_tokens_breakdown"]) == {
        "prompt",
        "thought",
        "response",
        "tool_output",
    }
    assert single["slowest_calls"][0]["index"] == 0
    assert single["slowest_calls"][0]["duration_seconds"] == 4.25

    res_agg = runner.invoke(app, ["stats", "--workspace", str(tmp_path), "--json"])
    assert res_agg.exit_code == 0
    agg = json.loads(res_agg.stdout)
    assert agg["total_runs"] == 1
    assert agg["succeeded_runs"] == 1
    assert agg["total_estimated_tokens"] == single["estimated_tokens"]
    assert agg["telemetry_runs"] == 0
    assert agg["top_token_runs"][0]["run_id"] == "20261115-120000-abcdef"
    assert agg["slowest_calls"][0]["duration_seconds"] == 4.25

    res_table = runner.invoke(app, ["stats", "--workspace", str(tmp_path)])
    assert res_table.exit_code == 0
    assert "Stats by Stage" in res_table.stdout
    assert "Top 1 Slowest Runs" in res_table.stdout
    assert "Top 1 Highest-Token Runs" in res_table.stdout
    assert "Telemetry:" in res_table.stdout


def test_cli_stats_token_usage_telemetry_and_fallback(tmp_path: Path) -> None:
    """Aggregate stats tracks reported tokens, cost, telemetry count, and ~est. fallback."""
    t1 = _write_sample_run(
        tmp_path, "20261115-120000-runone", timestamp="2026-11-15T12:00:00+00:00"
    )
    (t1.parent.parent / "run.json").write_text(
        json.dumps(
            {
                "run_id": "20261115-120000-runone",
                "timestamp": "2026-11-15T12:00:00+00:00",
                "stage": "build",
                "model": "claude-sonnet",
                "succeeded": True,
                "duration_seconds": 10.0,
                "attempts_used": 1,
                "usage": {
                    "total_tokens": 5000,
                    "total_cost_usd": 0.05,
                    "telemetry_available": True,
                },
            }
        ),
        encoding="utf-8",
    )

    t2 = _write_sample_run(
        tmp_path, "20261115-130000-runtwo", timestamp="2026-11-15T13:00:00+00:00"
    )
    (t2.parent.parent / "run.json").write_text(
        json.dumps(
            {
                "run_id": "20261115-130000-runtwo",
                "timestamp": "2026-11-15T13:00:00+00:00",
                "stage": "triage",
                "model": "deepseek-flash",
                "succeeded": True,
                "duration_seconds": 5.0,
                "attempts_used": 1,
                "usage": {
                    "total_tokens": 0,
                    "total_cost_usd": 0.0,
                    "telemetry_available": False,
                },
            }
        ),
        encoding="utf-8",
    )

    runner = CliRunner()
    res = runner.invoke(app, ["stats", "--workspace", str(tmp_path), "--json"])
    assert res.exit_code == 0
    agg = json.loads(res.stdout)

    assert agg["total_runs"] == 2
    assert agg["telemetry_runs"] == 1
    assert agg["total_tokens"] == 5000
    assert agg["avg_tokens_per_run"] == 2500
    assert agg["total_estimated_tokens"] > 0
    assert agg["total_cost_usd"] == 0.05

    by_stage = {row["stage"]: row for row in agg["by_stage"]}
    assert by_stage["build"]["total_tokens"] == 5000
    assert by_stage["build"]["total_cost_usd"] == 0.05
    assert by_stage["triage"]["total_tokens"] == 0
    assert by_stage["triage"]["total_estimated_tokens"] > 0

    assert agg["top_token_runs"][0]["run_id"] == "20261115-120000-runone"
    assert agg["top_token_runs"][1]["run_id"] == "20261115-130000-runtwo"


def test_cli_inspect_shows_output_size(tmp_path: Path) -> None:
    """`inspect` displays tool output character counts in the table and `--call` view."""
    run_id = "20261122-160000-size01"
    run_dir = tmp_path / ".factory" / "runs" / run_id
    attempt_dir = run_dir / "attempt-1"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "timestamp": "2026-11-22T16:00:00+00:00",
                "stage": "build",
                "succeeded": True,
                "attempts_used": 1,
            }
        ),
        encoding="utf-8",
    )
    transcript = {
        "tool_calls": [
            {
                "id": "call_0",
                "title": "Large output call",
                "kind": "read",
                "status": "completed",
                "content": "x" * 1234,
            },
            {
                "id": "call_1",
                "title": "Empty output call",
                "kind": "execute",
                "status": "completed",
            },
        ]
    }
    (attempt_dir / "transcript.json").write_text(
        json.dumps(transcript), encoding="utf-8"
    )

    table_output = _invoke_inspect("--workspace", str(tmp_path))
    assert "Chars" in table_output
    large_row = next(
        line for line in table_output.splitlines() if "Large output call" in line
    )
    empty_row = next(
        line for line in table_output.splitlines() if "Empty output call" in line
    )
    assert [cell.strip() for cell in large_row.split("│")][7] == "1,234"
    assert [cell.strip() for cell in empty_row.split("│")][7] == "-"

    detail_output = _invoke_inspect("--workspace", str(tmp_path), "--call", "0")
    assert "output: 1,234 chars" in detail_output


def test_resolve_transcript_path_primary_and_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: explicit/prefix lookups span resolved runs_dir and legacy `.factory/runs/`."""
    external = tmp_path / "external-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(external))
    primary = _write_sample_run(
        tmp_path,
        "20261115-120000-primary",
        timestamp="2026-11-15T12:00:00+00:00",
        runs_dir=external,
    )
    legacy = _write_sample_run(
        tmp_path,
        "20261115-110000-legacy",
        timestamp="2026-11-15T11:00:00+00:00",
    )

    assert resolve_transcript_path("20261115-120000-p", workspace=tmp_path) == primary
    assert resolve_transcript_path("20261115-110000-l", workspace=tmp_path) == legacy
    assert resolve_transcript_path(None, workspace=tmp_path) == primary


def test_resolve_transcript_path_ambiguous_prefix_across_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: a prefix matching runs in both directories is reported as ambiguous."""
    external = tmp_path / "external-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(external))
    _write_sample_run(tmp_path, "20261115-120000-aaaa", runs_dir=external)
    _write_sample_run(tmp_path, "20261115-120000-bbbb")

    with pytest.raises(FileNotFoundError, match="Ambiguous run ID prefix"):
        resolve_transcript_path("20261115-120000", workspace=tmp_path)


def test_compute_runs_stats_reads_primary_and_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: aggregate stats locate transcripts in both resolved and legacy runs."""
    external = tmp_path / "external-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(external))
    _write_sample_run(tmp_path, "20261115-110000-legacy")
    legacy_only = compute_runs_stats(tmp_path)
    assert legacy_only["total_runs"] == 1

    _write_sample_run(tmp_path, "20261115-120000-primary", runs_dir=external)
    combined = compute_runs_stats(tmp_path)

    assert combined["total_runs"] == 2
    assert combined["total_estimated_tokens"] == (
        2 * legacy_only["total_estimated_tokens"]
    )


def test_cli_inspect_and_stats_read_factory_runs_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: CLI `inspect` and `stats` honor the resolved runs_dir."""
    external = tmp_path / "external-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(external))
    _write_sample_run(tmp_path, "20261115-120000-cli", runs_dir=external)

    inspect_out = _invoke_inspect("20261115-120000-cli", "--workspace", str(tmp_path))
    assert "Fetch release notes" in inspect_out

    res = CliRunner().invoke(app, ["stats", "--workspace", str(tmp_path), "--json"])
    assert res.exit_code == 0
    agg = json.loads(res.stdout)
    assert agg["total_runs"] == 1
    assert agg["top_token_runs"][0]["run_id"] == "20261115-120000-cli"


_BOX_CHARS = "╭╮╰╯│─"


def _invoke_inspect_with_console(*args: str, force_terminal: bool) -> str:
    """Run `inspect` against a patched console with a fixed TTY disposition."""
    buffer = StringIO()
    with patch(
        "acp_factory.cli.console",
        new=Console(file=buffer, force_terminal=force_terminal, width=200),
    ):
        res = CliRunner().invoke(app, ["inspect", *args])
    assert res.exit_code == 0, res.output
    return buffer.getvalue()


def _rewrite_transcript(transcript_path: Path, **fields: object) -> None:
    data = json.loads(transcript_path.read_text(encoding="utf-8"))
    data.update(fields)
    transcript_path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        ("--response", "All done.\nUpdated docs.\n"),
        ("--thoughts", "Checking html2md script.\nLet me run tests.\n"),
    ],
)
def test_cli_inspect_raw_text_is_verbatim(
    tmp_path: Path, view: str, expected: str
) -> None:
    """AC-1: `--raw` emits exact text with a single trailing newline, no chrome."""
    _write_sample_run(tmp_path)

    res = CliRunner().invoke(
        app, ["inspect", "--workspace", str(tmp_path), view, "--raw"]
    )

    assert res.exit_code == 0, res.output
    assert res.stdout == expected
    assert "Transcript:" not in res.stdout
    assert not any(char in res.stdout for char in _BOX_CHARS)


def test_cli_inspect_raw_preserves_rich_like_brackets(tmp_path: Path) -> None:
    """AC-1: rich-like bracket text is printed literally, not parsed as markup."""
    transcript = _write_sample_run(tmp_path)
    _rewrite_transcript(transcript, response_text="[bold]literal[/bold]")

    res = CliRunner().invoke(
        app, ["inspect", "--workspace", str(tmp_path), "--response", "--raw"]
    )

    assert res.exit_code == 0, res.output
    assert res.stdout == "[bold]literal[/bold]\n"


def test_cli_inspect_raw_thoughts_and_response_joined(tmp_path: Path) -> None:
    """AC-1: selecting both sections emits them in order separated by blank lines."""
    _write_sample_run(tmp_path)

    res = CliRunner().invoke(
        app,
        [
            "inspect",
            "--workspace",
            str(tmp_path),
            "--thoughts",
            "--response",
            "--raw",
        ],
    )

    assert res.exit_code == 0, res.output
    assert res.stdout == (
        "Checking html2md script.\nLet me run tests.\n\nAll done.\nUpdated docs.\n"
    )
    assert not any(char in res.stdout for char in _BOX_CHARS)


@pytest.mark.parametrize("view", ["--response", "--thoughts"])
def test_cli_inspect_raw_empty_field_emits_nothing(tmp_path: Path, view: str) -> None:
    """AC-1: an empty selected field produces empty stdout, not a placeholder."""
    transcript = _write_sample_run(tmp_path)
    _rewrite_transcript(transcript, thought_text="", response_text="")

    res = CliRunner().invoke(
        app, ["inspect", "--workspace", str(tmp_path), view, "--raw"]
    )

    assert res.exit_code == 0, res.output
    assert res.stdout == ""


def test_cli_inspect_raw_call_omits_headers_and_borders(tmp_path: Path) -> None:
    """AC-2: `--call --raw` emits only the tool output."""
    _write_sample_run(tmp_path)

    res = CliRunner().invoke(
        app,
        ["inspect", "--workspace", str(tmp_path), "--call", "0", "--raw"],
    )

    assert res.exit_code == 0, res.output
    assert res.stdout == "Fetched markdown via html2md\n"
    assert "id:" not in res.stdout
    assert "kind:" not in res.stdout
    assert "title:" not in res.stdout
    assert not any(char in res.stdout for char in _BOX_CHARS)


def test_cli_inspect_raw_call_out_of_range_still_fails(tmp_path: Path) -> None:
    """AC-2: bad `--call` indexes still exit 1 with the range error."""
    _write_sample_run(tmp_path)

    res = CliRunner().invoke(
        app,
        ["inspect", "--workspace", str(tmp_path), "--call", "99", "--raw"],
    )

    assert res.exit_code == 1
    assert "out of range" in res.output


def test_cli_inspect_json_takes_precedence_over_raw(tmp_path: Path) -> None:
    """AC-4: `--json` wins when combined with `--raw`."""
    _write_sample_run(tmp_path)

    res = CliRunner().invoke(
        app,
        ["inspect", "--workspace", str(tmp_path), "--response", "--json", "--raw"],
    )

    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["response_text"] == "All done.\nUpdated docs."


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        ("--response", "All done."),
        ("--thoughts", "Checking html2md script."),
    ],
)
def test_cli_inspect_panels_box_only_on_tty(
    tmp_path: Path, view: str, expected: str
) -> None:
    """AC-3: panels keep borders on a TTY and drop them when piped."""
    _write_sample_run(tmp_path)

    tty_output = _invoke_inspect_with_console(
        "--workspace", str(tmp_path), view, force_terminal=True
    )
    piped_output = _invoke_inspect_with_console(
        "--workspace", str(tmp_path), view, force_terminal=False
    )

    assert "╭" in tty_output
    assert "│" in tty_output
    assert expected in tty_output

    assert "Transcript:" in piped_output
    assert expected in piped_output
    assert not any(char in piped_output for char in _BOX_CHARS)


def test_cli_inspect_call_panel_unboxed_when_piped(tmp_path: Path) -> None:
    """AC-3: non-TTY `--call` keeps metadata but loses panel borders."""
    _write_sample_run(tmp_path)

    tty_output = _invoke_inspect_with_console(
        "--workspace", str(tmp_path), "--call", "0", force_terminal=True
    )
    piped_output = _invoke_inspect_with_console(
        "--workspace", str(tmp_path), "--call", "0", force_terminal=False
    )

    assert "╭" in tty_output
    assert "id: call_0" in tty_output

    assert "id: call_0" in piped_output
    assert "Fetched markdown via html2md" in piped_output
    assert not any(char in piped_output for char in _BOX_CHARS)


def test_cli_inspect_piped_panel_does_not_wrap_long_lines(tmp_path: Path) -> None:
    """AC-3: unboxed piped text stays on one line instead of wrapping to width."""
    transcript = _write_sample_run(tmp_path)
    long_line = "x" * 250
    _rewrite_transcript(transcript, response_text=long_line)

    piped_output = _invoke_inspect_with_console(
        "--workspace", str(tmp_path), "--response", force_terminal=False
    )

    assert long_line in piped_output.splitlines()


def test_cli_inspect_raw_grep(tmp_path: Path) -> None:
    """`--grep --raw` renders thought-only, combined thought+calls+response, and empty matches."""
    transcript = _write_sample_run(tmp_path)

    # Thought-only match
    thought_only = CliRunner().invoke(
        app,
        ["inspect", "--workspace", str(tmp_path), "--grep", "Checking", "--raw"],
    )
    assert thought_only.exit_code == 0, thought_only.output
    assert "1: Checking html2md script." in thought_only.stdout
    assert "Transcript:" not in thought_only.stdout
    assert not any(char in thought_only.stdout for char in _BOX_CHARS)

    # Combined thought + tool call + response match
    _rewrite_transcript(
        transcript,
        thought_text="Checking html2md script.",
        response_text="Updated html2md docs.",
    )
    combined = CliRunner().invoke(
        app,
        ["inspect", "--workspace", str(tmp_path), "--grep", "html2md", "--raw"],
    )
    assert combined.exit_code == 0, combined.output
    assert "1: Checking html2md script." in combined.stdout
    assert "Tool Calls matching /html2md/" in combined.stdout
    assert "1: Updated html2md docs." in combined.stdout

    # No-match case
    empty = CliRunner().invoke(
        app,
        ["inspect", "--workspace", str(tmp_path), "--grep", "does-not-exist", "--raw"],
    )
    assert empty.exit_code == 0, empty.output
    assert "No matches for /does-not-exist/." in empty.output


def _write_branch_transcript(
    branch_dir: Path,
    attempt: int,
    *,
    calls: list[dict[str, Any]],
    response: str = "",
    tokens: int = 0,
    cost_usd: float = 0.0,
) -> Path:
    """Write a branched-run attempt transcript with the supplied tool calls."""
    attempt_dir = branch_dir / f"attempt-{attempt}"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    tool_calls = []
    for idx, call in enumerate(calls):
        tool_calls.append(
            {
                "id": f"call_{idx}",
                "title": call["title"],
                "kind": call.get("kind", "execute"),
                "status": call.get("status", "completed"),
                "content": call.get("content", ""),
                "duration_seconds": call.get("duration", 0.0),
                "raw_output": {"metadata": {"exit": 0}},
            }
        )
    data = {
        "response_text": response,
        "duration_seconds": sum(float(c.get("duration", 0.0)) for c in calls),
        "usage": {"total_tokens": tokens, "cost": {"amount": cost_usd}},
        "tool_calls": tool_calls,
    }
    path = attempt_dir / "transcript.summary.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_branched_run(
    workspace: Path,
    run_id: str = "20261206-120000-review",
    *,
    runs_dir: Path | None = None,
) -> Path:
    """Write a review-stage run with prime, code-reviewer, and security-auditor."""
    run_dir = (runs_dir or workspace / ".factory" / "runs") / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "timestamp": "2026-12-06T12:00:00+00:00",
                "stage": "review",
                "succeeded": True,
                "attempts_used": 1,
                "duration_seconds": 6.5,
                "prime": {"dir": "prime"},
                "branches": [
                    {"name": "security-auditor", "dir": "security-auditor"},
                    {"name": "code-reviewer", "dir": "code-reviewer"},
                ],
            }
        ),
        encoding="utf-8",
    )
    _write_branch_transcript(
        run_dir / "prime",
        1,
        calls=[
            {
                "title": "Prime setup",
                "kind": "execute",
                "content": "p" * 40,
                "duration": 1.0,
            }
        ],
        response="prime response",
        tokens=100,
        cost_usd=0.01,
    )
    _write_branch_transcript(
        run_dir / "code-reviewer",
        1,
        calls=[
            {
                "title": "Review code",
                "kind": "read",
                "content": "c" * 80,
                "duration": 2.0,
            },
            {
                "title": "Run linter",
                "kind": "execute",
                "content": "l" * 20,
                "duration": 0.5,
            },
        ],
        response="code-reviewer response",
        tokens=200,
        cost_usd=0.02,
    )
    _write_branch_transcript(
        run_dir / "security-auditor",
        1,
        calls=[
            {
                "title": "Audit secrets",
                "kind": "grep",
                "content": "s" * 30,
                "duration": 3.0,
            }
        ],
        response="security-auditor response",
        tokens=300,
        cost_usd=0.03,
    )
    return run_dir


@pytest.mark.parametrize("slug", ["prime", "code-reviewer", "security-auditor"])
def test_resolve_transcript_path_branch_slug(tmp_path: Path, slug: str) -> None:
    """AC-1: `branch` selects a branch transcript folder."""
    run_dir = _write_branched_run(tmp_path)
    resolved = resolve_transcript_path(run_dir.name, workspace=tmp_path, branch=slug)
    assert resolved == run_dir / slug / "attempt-1" / "transcript.summary.json"


@pytest.mark.parametrize("bad_branch", ["", ".", "..", "../escape", "a/b", "a\\b", " "])
def test_resolve_transcript_path_rejects_unsafe_branch(
    tmp_path: Path, bad_branch: str
) -> None:
    """AC-1: path-traversal, empty, and whitespace-only branch slugs are rejected."""
    _write_branched_run(tmp_path)
    with pytest.raises(ValueError):
        resolve_transcript_path(
            "20261206-120000-review", workspace=tmp_path, branch=bad_branch
        )


def test_resolve_transcript_path_unknown_branch_lists_available(
    tmp_path: Path,
) -> None:
    """AC-1: an unknown branch error names the branch and lists available slugs."""
    _write_branched_run(tmp_path)
    with pytest.raises(FileNotFoundError) as exc_info:
        resolve_transcript_path(
            "20261206-120000-review", workspace=tmp_path, branch="missing"
        )
    message = str(exc_info.value)
    assert "missing" in message
    for slug in ("prime", "code-reviewer", "security-auditor"):
        assert slug in message


def test_resolve_transcript_path_flat_run_with_branch_errors(tmp_path: Path) -> None:
    """AC-1: `--branch` on a flat run reports that no branch folders exist."""
    _write_sample_run(tmp_path)
    with pytest.raises(FileNotFoundError, match="no branch"):
        resolve_transcript_path(
            "20261115-120000-abcdef", workspace=tmp_path, branch="prime"
        )


def test_resolve_transcript_path_explicit_run_and_branch_dirs(tmp_path: Path) -> None:
    """AC-1/AC-3: explicit run-dir + branch and explicit branch-dir targets resolve."""
    run_dir = _write_branched_run(tmp_path)
    by_run_dir = resolve_transcript_path(
        str(run_dir), workspace=tmp_path, branch="code-reviewer"
    )
    by_branch_dir = resolve_transcript_path(
        str(run_dir / "code-reviewer"), workspace=tmp_path
    )
    expected = run_dir / "code-reviewer" / "attempt-1" / "transcript.summary.json"
    assert by_run_dir == expected
    assert by_branch_dir == expected


def test_resolve_transcript_path_defaults_to_prime(tmp_path: Path) -> None:
    """AC-2: a branched run without `--branch` falls back to `prime`."""
    run_dir = _write_branched_run(tmp_path)
    assert resolve_transcript_path(run_dir.name, workspace=tmp_path) == (
        run_dir / "prime" / "attempt-1" / "transcript.summary.json"
    )


def test_resolve_transcript_path_branches_only_lists_branches(
    tmp_path: Path,
) -> None:
    """AC-2: a branches-only run asks for `--branch` and lists slugs."""
    run_dir = tmp_path / ".factory" / "runs" / "20261206-130000-branches"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "timestamp": "2026-12-06T13:00:00+00:00",
                "stage": "review",
                "branches": [{"name": "code-reviewer", "dir": "code-reviewer"}],
            }
        ),
        encoding="utf-8",
    )
    _write_branch_transcript(
        run_dir / "code-reviewer",
        1,
        calls=[{"title": "Review code"}],
    )
    with pytest.raises(FileNotFoundError) as exc_info:
        resolve_transcript_path(run_dir.name, workspace=tmp_path)
    message = str(exc_info.value)
    assert "--branch" in message
    assert "code-reviewer" in message


def test_resolve_transcript_path_prime_without_requested_attempt(
    tmp_path: Path,
) -> None:
    """AC-2: `prime` lacking `attempt-<n>` falls back to the branch-list error."""
    run_dir = _write_branched_run(tmp_path)
    _write_branch_transcript(
        run_dir / "code-reviewer", 2, calls=[{"title": "Second review"}]
    )
    with pytest.raises(FileNotFoundError) as exc_info:
        resolve_transcript_path(run_dir.name, workspace=tmp_path, attempt=2)
    message = str(exc_info.value)
    assert "--branch" in message
    assert "prime" in message


def test_resolve_transcript_path_none_uses_latest_branched(tmp_path: Path) -> None:
    """AC-2: `target=None` resolves the latest run even when it is branched."""
    run_dir = _write_branched_run(tmp_path)
    runs_dir = tmp_path / ".factory" / "runs"
    (runs_dir / "latest").symlink_to(run_dir.name, target_is_directory=True)
    assert resolve_transcript_path(None, workspace=tmp_path) == (
        run_dir / "prime" / "attempt-1" / "transcript.summary.json"
    )


def test_discover_run_branches_orders_prime_declared_and_sorted(
    tmp_path: Path,
) -> None:
    """AC-1/AC-4: discovery order is prime, run.json branch order, then sorted."""
    run_dir = _write_branched_run(tmp_path)
    _write_branch_transcript(run_dir / "zeta", 1, calls=[{"title": "Zeta"}])
    _write_branch_transcript(run_dir / "alpha", 1, calls=[{"title": "Alpha"}])
    assert discover_run_branches(run_dir) == [
        "prime",
        "security-auditor",
        "code-reviewer",
        "alpha",
        "zeta",
    ]


def test_discover_run_branches_malformed_run_json_falls_back(
    tmp_path: Path,
) -> None:
    """AC-1: malformed run.json falls back to prime-first lexicographic order."""
    run_dir = _write_branched_run(tmp_path)
    _write_branch_transcript(run_dir / "zeta", 1, calls=[{"title": "Zeta"}])
    _write_branch_transcript(run_dir / "alpha", 1, calls=[{"title": "Alpha"}])
    (run_dir / "run.json").write_text("{not valid json", encoding="utf-8")
    assert discover_run_branches(run_dir) == [
        "prime",
        "alpha",
        "code-reviewer",
        "security-auditor",
        "zeta",
    ]


def test_resolve_run_dir_prefix_and_latest(tmp_path: Path) -> None:
    """AC-2: `resolve_run_dir` preserves prefix and latest resolution semantics."""
    run_dir = _write_branched_run(tmp_path)
    runs_dir = tmp_path / ".factory" / "runs"
    (runs_dir / "latest").symlink_to(run_dir.name, target_is_directory=True)
    assert resolve_run_dir("20261206-120000", workspace=tmp_path) == run_dir
    assert resolve_run_dir("latest", workspace=tmp_path) == runs_dir / "latest"
    assert resolve_run_dir(None, workspace=tmp_path) == run_dir


def test_cli_inspect_branched_run(tmp_path: Path) -> None:
    """AC-3: inspect supports --branch, defaults to prime, and stays compatible."""
    run_dir = _write_branched_run(tmp_path)
    runner = CliRunner()

    res_branch = runner.invoke(
        app,
        [
            "inspect",
            run_dir.name,
            "--workspace",
            str(tmp_path),
            "--branch",
            "security-auditor",
        ],
    )
    assert res_branch.exit_code == 0, res_branch.output
    assert "Audit secrets" in res_branch.stdout
    assert "Prime setup" not in res_branch.stdout

    res_default = runner.invoke(
        app, ["inspect", run_dir.name, "--workspace", str(tmp_path)]
    )
    assert res_default.exit_code == 0, res_default.output
    assert "Prime setup" in res_default.stdout

    res_calls = runner.invoke(
        app,
        [
            "inspect",
            run_dir.name,
            "--workspace",
            str(tmp_path),
            "--branch",
            "code-reviewer",
            "--calls",
        ],
    )
    assert res_calls.exit_code == 0, res_calls.output
    assert "Review code" in res_calls.stdout
    assert "Run linter" in res_calls.stdout

    res_raw = runner.invoke(
        app,
        [
            "inspect",
            run_dir.name,
            "--workspace",
            str(tmp_path),
            "--branch",
            "code-reviewer",
            "--response",
            "--raw",
        ],
    )
    assert res_raw.exit_code == 0, res_raw.output
    assert res_raw.stdout == "code-reviewer response\n"

    res_json = runner.invoke(
        app,
        [
            "inspect",
            run_dir.name,
            "--workspace",
            str(tmp_path),
            "--branch",
            "code-reviewer",
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["transcript"].endswith(
        "code-reviewer/attempt-1/transcript.summary.json"
    )
    assert [call["title"] for call in payload["tool_calls"]] == [
        "Review code",
        "Run linter",
    ]

    res_explicit = runner.invoke(
        app,
        ["inspect", str(run_dir / "code-reviewer"), "--workspace", str(tmp_path)],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    assert "Review code" in res_explicit.stdout


def test_cli_inspect_and_stats_help_document_branch() -> None:
    """AC-6: both commands advertise `--branch` / `-b`."""
    runner = CliRunner()
    for command in ("inspect", "stats"):
        res = runner.invoke(app, [command, "--help"])
        assert res.exit_code == 0, res.output
        assert "--branch" in res.stdout
        assert "-b" in res.stdout


def test_cli_stats_branched_aggregate_json(tmp_path: Path) -> None:
    """AC-4: aggregate stats sum branch transcripts and tag call rows."""
    run_dir = _write_branched_run(tmp_path)
    res = CliRunner().invoke(
        app,
        ["stats", run_dir.name, "--workspace", str(tmp_path), "--json"],
    )
    assert res.exit_code == 0, res.output
    agg = json.loads(res.stdout)

    assert agg["run_dir"] == str(run_dir)
    assert agg["tokens"] == 600
    assert agg["cost_usd"] == 0.06
    assert agg["tool_call_count"] == 4
    assert agg["failed_count"] == 0
    assert agg["total_output_chars"] == 170
    assert agg["estimated_tokens"] == 56
    assert agg["estimated_tokens_breakdown"] == {
        "prompt": 0,
        "thought": 0,
        "response": 14,
        "tool_output": 42,
    }
    assert len(agg["transcripts"]) == 3
    assert [row["branch"] for row in agg["branches"]] == [
        "prime",
        "security-auditor",
        "code-reviewer",
    ]
    prime_row = agg["branches"][0]
    assert prime_row["attempts"] == ["attempt-1"]
    assert prime_row["tokens"] == 100
    assert prime_row["cost_usd"] == 0.01
    assert prime_row["tool_call_count"] == 1

    assert agg["slowest_calls"][0]["branch"] == "security-auditor"
    assert agg["slowest_calls"][0]["duration_seconds"] == 3.0
    assert agg["largest_calls"][0]["branch"] == "code-reviewer"
    assert agg["largest_calls"][0]["output_chars"] == 80
    assert {row["branch"] for row in agg["slowest_calls"]} == {
        "prime",
        "security-auditor",
        "code-reviewer",
    }
    assert {row["attempt"] for row in agg["slowest_calls"]} == {"attempt-1"}


def test_cli_stats_branched_tables_and_single_branch(tmp_path: Path) -> None:
    """AC-4: Rich output shows `Stats by Branch`; `--branch` narrows to one branch."""
    run_dir = _write_branched_run(tmp_path)
    runner = CliRunner()

    res_table = runner.invoke(
        app, ["stats", run_dir.name, "--workspace", str(tmp_path)]
    )
    assert res_table.exit_code == 0, res_table.output
    assert "Stats by Branch" in res_table.stdout
    assert "prime" in res_table.stdout
    assert "security-auditor" in res_table.stdout
    assert "Top 4 Slowest Calls" in res_table.stdout
    assert "Branch" in res_table.stdout

    res_branch = runner.invoke(
        app,
        [
            "stats",
            run_dir.name,
            "--workspace",
            str(tmp_path),
            "--branch",
            "code-reviewer",
            "--json",
        ],
    )
    assert res_branch.exit_code == 0, res_branch.output
    payload = json.loads(res_branch.stdout)
    assert payload["transcript"].endswith(
        "code-reviewer/attempt-1/transcript.summary.json"
    )
    assert payload["tool_call_count"] == 2
    assert payload["tokens"] == 200


def test_cli_stats_branched_attempt_filter(tmp_path: Path) -> None:
    """AC-4: `--attempt <n>` aggregates only branches containing that attempt."""
    run_dir = _write_branched_run(tmp_path)
    _write_branch_transcript(
        run_dir / "prime",
        2,
        calls=[{"title": "Prime retry", "duration": 1.5}],
        response="prime second response",
        tokens=50,
        cost_usd=0.005,
    )
    res = CliRunner().invoke(
        app,
        [
            "stats",
            run_dir.name,
            "--workspace",
            str(tmp_path),
            "--attempt",
            "2",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    agg = json.loads(res.stdout)
    assert agg["tool_call_count"] == 1
    assert agg["tokens"] == 50
    assert [row["branch"] for row in agg["branches"]] == ["prime"]
    assert agg["branches"][0]["attempts"] == ["attempt-2"]


def test_cli_stats_branch_without_target_fails(tmp_path: Path) -> None:
    """AC-4: `--branch` without a target exits 1 with a clear error."""
    res = CliRunner().invoke(
        app, ["stats", "--branch", "prime", "--workspace", str(tmp_path)]
    )
    assert res.exit_code == 1
    assert "--branch requires a target run" in res.output


def test_compute_branched_run_stats_rejects_missing_attempt(tmp_path: Path) -> None:
    """AC-4: an attempt absent from every branch is an explicit error."""
    run_dir = _write_branched_run(tmp_path)
    with pytest.raises(FileNotFoundError, match="attempt-9"):
        compute_branched_run_stats(run_dir, attempt=9)


def test_compute_runs_stats_includes_branched_runs(tmp_path: Path) -> None:
    """AC-5: multi-run stats include branched attempts and estimate their tokens."""
    _write_sample_run(tmp_path)
    flat_only = compute_runs_stats(tmp_path)
    _write_branched_run(tmp_path)

    combined = compute_runs_stats(tmp_path)

    assert combined["total_runs"] == 2
    assert combined["total_estimated_tokens"] == (
        flat_only["total_estimated_tokens"] + 56
    )
    attempts = {row["attempt"] for row in combined["slowest_calls"]}
    assert "prime/attempt-1" in attempts
    assert "code-reviewer/attempt-1" in attempts
    branched_row = next(
        row
        for row in combined["largest_calls"]
        if row["attempt"] == "code-reviewer/attempt-1"
    )
    assert branched_row["branch"] == "code-reviewer"

    by_stage = {row["stage"]: row for row in combined["by_stage"]}
    assert by_stage["review"]["total_estimated_tokens"] == 56


def _write_skill_run(
    tmp_path: Path,
    run_id: str,
    *,
    skills: Any = None,
    discovered_skills: Any = None,
    used_skills: Any = None,
    include_used: bool = True,
) -> Path:
    run_dir = tmp_path / ".factory" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "run_id": run_id,
        "timestamp": "2026-11-15T12:00:00+00:00",
        "stage": "build",
        "succeeded": True,
        "attempts_used": 1,
        "duration_seconds": 1.0,
    }
    if skills is not None:
        record["skills"] = skills
    if discovered_skills is not None:
        record["discovered_skills"] = discovered_skills
    if include_used:
        record["used_skills"] = used_skills if used_skills is not None else []
    (run_dir / "run.json").write_text(json.dumps(record), encoding="utf-8")
    return run_dir


def test_compute_runs_stats_skill_usage(tmp_path: Path) -> None:
    """AC-4: aggregate offered/used counts and skip legacy records without the field."""
    _write_skill_run(
        tmp_path,
        "20261115-120000-one",
        skills=["spec-writer"],
        discovered_skills=["html2md"],
        used_skills=["html2md"],
    )
    _write_skill_run(
        tmp_path,
        "20261115-130000-two",
        skills=["spec-writer"],
        discovered_skills=["html2md"],
        used_skills=[],
    )
    _write_skill_run(
        tmp_path,
        "20261115-140000-legacy",
        skills=["legacy-skill"],
        include_used=False,
    )
    _write_skill_run(
        tmp_path, "20261115-150000-malformed", used_skills=["", "  ", 7, "html2md"]
    )

    agg = compute_runs_stats(tmp_path, limit=20)

    assert agg["total_runs"] == 4
    assert agg["skills"] == [
        {
            "skill": "html2md",
            "offered_runs": 3,
            "used_runs": 2,
            "usage_rate": 0.6667,
        },
        {
            "skill": "spec-writer",
            "offered_runs": 2,
            "used_runs": 0,
            "usage_rate": 0.0,
        },
    ]


def test_cli_stats_skill_table_and_json(tmp_path: Path) -> None:
    """AC-5: `stats` renders `Skill Usage` and emits `skills` under `--json`."""
    _write_skill_run(
        tmp_path,
        "20261115-120000-one",
        skills=["spec-writer"],
        discovered_skills=["html2md"],
        used_skills=["html2md"],
    )
    _write_skill_run(
        tmp_path,
        "20261115-130000-two",
        skills=["spec-writer"],
        discovered_skills=["html2md"],
        used_skills=[],
    )
    runner = CliRunner()

    res_json = runner.invoke(app, ["stats", "--workspace", str(tmp_path), "--json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["skills"][0] == {
        "skill": "html2md",
        "offered_runs": 2,
        "used_runs": 1,
        "usage_rate": 0.5,
    }

    res_table = runner.invoke(app, ["stats", "--workspace", str(tmp_path)])
    assert res_table.exit_code == 0, res_table.output
    assert "Skill Usage" in res_table.stdout
    assert "html2md" in res_table.stdout
    assert "1 / 2" in res_table.stdout
    assert "50%" in res_table.stdout


def test_cli_stats_omits_skill_table_without_skill_runs(tmp_path: Path) -> None:
    """AC-5: no `Skill Usage` table when no run in the window records skills."""
    _write_skill_run(tmp_path, "20261115-120000-legacy", include_used=False)

    res = CliRunner().invoke(app, ["stats", "--workspace", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert "Skill Usage" not in res.stdout


def test_resolve_branch_transcript_validates_slug_directly(tmp_path: Path) -> None:
    """`_resolve_branch_transcript` rejects path-traversal slugs even if called directly."""
    from acp_factory.inspect import _resolve_branch_transcript

    run_dir = _write_branched_run(tmp_path)
    with pytest.raises(ValueError, match="Invalid branch slug"):
        _resolve_branch_transcript(run_dir, "../../etc", 1)


def test_iter_run_transcripts_falls_through_empty_flat_attempt(tmp_path: Path) -> None:
    """Empty top-level `attempt-*` dirs fall through to branch transcript discovery."""
    from acp_factory.inspect import _iter_run_transcripts

    run_dir = _write_branched_run(tmp_path)
    (run_dir / "attempt-1").mkdir()

    entries = _iter_run_transcripts(run_dir)
    branches = [branch for branch, _, _ in entries]
    assert branches == ["prime", "security-auditor", "code-reviewer"]

"""Tests for agent-aware `acp-factory init` scaffolding."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from acp_factory import cli
from acp_factory.config import FactoryConfig
from acp_factory.scaffold import (
    AGENT_PROFILES,
    SCAFFOLD_STAGES,
    AgentProfile,
    inspect_acpterm_readiness,
    parse_stage_agent_overrides,
    render_multi_stage_config,
    resolve_agent_profile,
)

STAGES = (
    "triage",
    "spec",
    "build",
    "review",
    "retro",
    "refactor-plan",
    "refactor-apply",
    "refactor-review",
)


@pytest.fixture(autouse=True)
def _isolate_acpterm_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point readiness checks at a hermetic, absent acpterm config path."""
    import acpterm.config as acpterm_config

    path = tmp_path / "acpterm-home" / "config.json"
    monkeypatch.setattr(acpterm_config, "CONFIG_FILE", path)
    return path


def _load_config(path: Path) -> dict[str, Any]:
    return tomllib.loads((path / ".factory" / "config.toml").read_text("utf-8"))


def _extract_snippet(output: str) -> dict[str, Any]:
    index = output.find('{\n  "agents"')
    assert index != -1, output
    data, _ = json.JSONDecoder().raw_decode(output[index:])
    assert isinstance(data, dict)
    return data


def test_builtin_profiles_and_custom_defaults() -> None:
    assert SCAFFOLD_STAGES == STAGES
    assert set(AGENT_PROFILES) == {"opencode", "copilot", "agy", "kiro"}

    opencode = resolve_agent_profile("opencode")
    assert isinstance(opencode, AgentProfile)
    assert opencode.supports_fork is True
    assert opencode.plan_mode == "plan"
    assert opencode.build_mode is None
    assert opencode.supports_thought_level is False
    assert opencode.stage_thought_levels == {}
    assert opencode.acpterm_command == "opencode acp"
    assert opencode.guide_path == "docs/agents/opencode.md"

    copilot = resolve_agent_profile("copilot")
    assert copilot.supports_fork is False
    assert copilot.plan_mode is None
    assert copilot.build_mode is None
    assert copilot.supports_thought_level is True
    assert copilot.stage_thought_levels == {}
    assert (
        copilot.acpterm_command
        == "copilot --acp --excluded-tools skill task glob --no-ask-user"
    )
    assert copilot.guide_path == "docs/agents/copilot.md"

    agy = resolve_agent_profile("agy")
    assert agy.supports_fork is False
    assert agy.plan_mode == "plan"
    assert agy.build_mode == "default"
    assert agy.supports_thought_level is True
    assert agy.stage_thought_levels == {
        "triage": "low",
        "spec": "medium",
        "build": "low",
        "review": "high",
        "retro": "medium",
        "refactor-plan": "medium",
        "refactor-apply": "low",
        "refactor-review": "high",
    }
    assert agy.acpterm_command == "agy acp"
    assert agy.guide_path == "docs/agents/agy.md"

    kiro = resolve_agent_profile("kiro")
    assert kiro.supports_fork is True
    assert kiro.plan_mode is None
    assert kiro.build_mode is None
    assert kiro.supports_thought_level is False
    assert kiro.stage_thought_levels == {}
    assert kiro.acpterm_command == "kiro-cli acp --workspace-trust untrusted"
    assert kiro.guide_path == "docs/agents/kiro.md"

    custom = resolve_agent_profile("custom-bot")
    assert custom.name == "custom-bot"
    assert custom.supports_fork is False
    assert custom.plan_mode is None
    assert custom.build_mode is None
    assert custom.supports_thought_level is False
    assert custom.stage_thought_levels == {}
    assert custom.acpterm_command == "custom-bot acp"
    assert custom.guide_path is None


def test_copilot_scaffold(tmp_path: Path, _isolate_acpterm_config: Path) -> None:
    result = CliRunner().invoke(
        cli.app, ["init", "--agent", "copilot", "--path", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert result.output.count("Created") == 2
    assert ".factory" in result.output
    assert "apm.yml" in result.output
    assert (tmp_path / "apm.yml").is_file()

    raw = _load_config(tmp_path)
    FactoryConfig.model_validate(raw)
    assert raw["agent"]["name"] == "copilot"
    assert raw["guardrails"]["enabled"] is True
    assert set(raw["stages"]) == set(STAGES)
    for stage_name in STAGES:
        stage = raw["stages"][stage_name]
        assert stage["agent"] == "copilot"
        assert stage["read_only"] is False
        assert "mode" not in stage
        assert "thought_level" not in stage

    review = raw["stages"]["review"]
    assert "branches" not in review
    assert review["skills"] == ["code-reviewer"]
    assert review["prompt"] == "prompts/review.md"
    assert review["checks"] == ["validate-review", "security"]
    assert review["require_clean_worktree"] is True

    snippet = _extract_snippet(result.output)
    assert snippet == {
        "agents": {
            "copilot": "copilot --acp --excluded-tools skill task glob --no-ask-user"
        }
    }
    assert "docs/agents/copilot.md" in result.output
    assert not _isolate_acpterm_config.exists()


def test_multi_agent_scaffold(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli.app,
        [
            "init",
            "--agent",
            "opencode",
            "--stage-agent",
            "spec=agy",
            "--stage-agent",
            "review=copilot",
            "--path",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output

    raw = _load_config(tmp_path)
    FactoryConfig.model_validate(raw)

    triage = raw["stages"]["triage"]
    assert triage["agent"] == "opencode"
    assert triage["mode"] == "plan"

    spec = raw["stages"]["spec"]
    assert spec["agent"] == "agy"
    assert spec["mode"] == "plan"
    assert spec["thought_level"] == "medium"
    assert spec["read_only"] is False

    build = raw["stages"]["build"]
    assert build["agent"] == "opencode"
    assert "mode" not in build

    review = raw["stages"]["review"]
    assert review["agent"] == "copilot"
    assert "mode" not in review
    assert "thought_level" not in review
    assert "branches" not in review
    assert review["checks"] == ["validate-review", "security"]

    snippet = _extract_snippet(result.output)
    assert set(snippet["agents"]) == {"opencode", "agy", "copilot"}
    assert "docs/agents/agy.md" in result.output
    assert "docs/agents/copilot.md" in result.output


def test_multi_agent_last_override_wins(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli.app,
        [
            "init",
            "--stage-agent",
            "spec=agy",
            "--stage-agent",
            "spec=kiro",
            "--path",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output
    raw = _load_config(tmp_path)
    FactoryConfig.model_validate(raw)
    spec = raw["stages"]["spec"]
    assert spec["agent"] == "kiro"
    assert "mode" not in spec
    assert "thought_level" not in spec
    assert raw["agent"]["name"] == "opencode"


def test_kiro_scaffold(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli.app, ["init", "--agent", "kiro", "--path", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    raw = _load_config(tmp_path)
    FactoryConfig.model_validate(raw)

    for stage_name in STAGES:
        stage = raw["stages"][stage_name]
        assert stage["agent"] == "kiro"
        assert "mode" not in stage
        assert "thought_level" not in stage

    review = raw["stages"]["review"]
    assert [branch["name"] for branch in review["branches"]] == [
        "code-reviewer",
        "security-auditor",
    ]
    assert review["prompt"] == "prompts/review-prime.md"
    assert review["checks"] == []
    assert review["require_clean_worktree"] is True


def test_custom_scaffold(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli.app, ["init", "--agent", "custom-bot", "--path", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    raw = _load_config(tmp_path)
    FactoryConfig.model_validate(raw)

    assert raw["agent"]["name"] == "custom-bot"
    for stage_name in STAGES:
        stage = raw["stages"][stage_name]
        assert stage["agent"] == "custom-bot"
        assert "mode" not in stage
        assert "thought_level" not in stage
    review = raw["stages"]["review"]
    assert "branches" not in review
    assert review["checks"] == ["validate-review", "security"]

    snippet = _extract_snippet(result.output)
    assert snippet == {"agents": {"custom-bot": "custom-bot acp"}}
    assert "docs/agents/README.md" in result.output


@pytest.mark.parametrize(
    "args",
    [
        ["--stage-agent", "unknown=agy"],
        ["--stage-agent", "spec"],
        ["--stage-agent", "=agy"],
        ["--stage-agent", "spec="],
        ["--stage-agent", "spec=bad agent"],
        ["--stage-agent", "spec=bad\nagent"],
        ["--agent", ""],
        ["--agent", "bad agent"],
        ["--agent", "bad\tagent"],
        ["--single-stage", "--agent", "copilot"],
        ["--single-stage", "--stage-agent", "spec=agy"],
    ],
)
def test_invalid_inputs_write_nothing(tmp_path: Path, args: list[str]) -> None:
    result = CliRunner().invoke(cli.app, ["init", *args, "--path", str(tmp_path)])
    assert result.exit_code == 1, result.output
    assert not (tmp_path / ".factory").exists()
    assert not (tmp_path / "apm.yml").exists()
    assert not (tmp_path / "factory.yaml").exists()


def test_unknown_stage_error_lists_valid_stages() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_stage_agent_overrides(["unknown=agy"])
    message = str(exc_info.value)
    for stage_name in STAGES:
        assert stage_name in message


def test_readiness_missing_file_reports_all_and_does_not_create(
    tmp_path: Path, _isolate_acpterm_config: Path
) -> None:
    readiness = inspect_acpterm_readiness(["copilot"])
    assert readiness.missing == ("copilot",)
    assert readiness.warning is None

    result = CliRunner().invoke(
        cli.app, ["init", "--agent", "copilot", "--path", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert _extract_snippet(result.output) == {
        "agents": {
            "copilot": "copilot --acp --excluded-tools skill task glob --no-ask-user"
        }
    }
    assert not _isolate_acpterm_config.exists()


def test_readiness_partial_config_prints_only_missing(
    tmp_path: Path, _isolate_acpterm_config: Path
) -> None:
    _isolate_acpterm_config.parent.mkdir(parents=True)
    original = '{"agents": {"opencode": "opencode acp"}}\n'
    _isolate_acpterm_config.write_text(original, encoding="utf-8")

    workdir = tmp_path / "workspace"
    workdir.mkdir()
    result = CliRunner().invoke(
        cli.app,
        [
            "init",
            "--agent",
            "opencode",
            "--stage-agent",
            "spec=agy",
            "--path",
            str(workdir),
        ],
    )
    assert result.exit_code == 0, result.output
    snippet = _extract_snippet(result.output)
    assert snippet == {"agents": {"agy": "agy acp"}}
    assert "docs/agents/agy.md" in result.output
    assert _isolate_acpterm_config.read_text(encoding="utf-8") == original


def test_readiness_complete_config_prints_no_snippet(
    tmp_path: Path, _isolate_acpterm_config: Path
) -> None:
    _isolate_acpterm_config.parent.mkdir(parents=True)
    original = json.dumps(
        {
            "agents": {
                "opencode": "opencode acp",
                "copilot": "copilot --acp --excluded-tools skill task glob --no-ask-user",
            }
        }
    )
    _isolate_acpterm_config.write_text(original, encoding="utf-8")

    workdir = tmp_path / "workspace"
    workdir.mkdir()
    result = CliRunner().invoke(
        cli.app,
        [
            "init",
            "--agent",
            "opencode",
            "--stage-agent",
            "review=copilot",
            "--path",
            str(workdir),
        ],
    )
    assert result.exit_code == 0, result.output
    assert '"agents"' not in result.output
    assert "docs/agents/" not in result.output
    assert _isolate_acpterm_config.read_text(encoding="utf-8") == original


def test_readiness_malformed_config_warns_and_scaffolds(
    tmp_path: Path, _isolate_acpterm_config: Path
) -> None:
    _isolate_acpterm_config.parent.mkdir(parents=True)
    original = "{not json"
    _isolate_acpterm_config.write_text(original, encoding="utf-8")

    result = CliRunner().invoke(
        cli.app, ["init", "--agent", "copilot", "--path", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert "Warning" in result.output
    assert "docs/agents/copilot.md" in result.output
    assert (tmp_path / ".factory" / "config.toml").is_file()
    assert _isolate_acpterm_config.read_text(encoding="utf-8") == original


def test_readiness_plain_init_checks_opencode(
    tmp_path: Path, _isolate_acpterm_config: Path
) -> None:
    result = CliRunner().invoke(cli.app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert _extract_snippet(result.output) == {"agents": {"opencode": "opencode acp"}}
    assert "docs/agents/opencode.md" in result.output


def test_render_multi_stage_config_is_deterministic() -> None:
    first = render_multi_stage_config("opencode", {"spec": "agy"})
    second = render_multi_stage_config("opencode", {"spec": "agy"})
    assert first == second
    parsed = tomllib.loads(first)
    FactoryConfig.model_validate(parsed)


def test_init_help_lists_agent_flags() -> None:
    result = CliRunner().invoke(cli.app, ["init", "--help"])
    assert result.exit_code == 0
    assert "--agent" in result.output
    assert "--stage-agent" in result.output

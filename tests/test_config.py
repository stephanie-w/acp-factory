"""Unit tests for acp_factory.config and per-stage persona/skill resolution."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from acp_factory.acp.client import (
    FactoryACPClient,
    resolve_persona_text,
    resolve_skill_paths,
)
from acp_factory.config import (
    AgentConfig,
    AgentProfileConfig,
    BudgetConfig,
    CheckConfig,
    FactoryConfig,
    GuardrailsConfig,
    GuardrailsProfileConfig,
    ProfileConfig,
    SandboxConfig,
    StageBranchConfig,
    StageConfig,
    StageProfileConfig,
    WorkerConfig,
    WorkerProfileConfig,
    _merge_agent_config,
    find_profile_file,
    resolve_profile_name,
    validate_profile_name,
)
from acp_factory.runner.orchestrator import _branch_agent_config


def test_parse_yaml_config_from_goal_spec(tmp_path: Path) -> None:
    yaml_content = """\
version: "1"
agent:
  command: ["kiro-cli", "acp"]
  timeout: 600

setup:
  - "uv sync"

task: "Implement pagination for GET /items in api/routes.py and add integration tests"

checks:
  - name: "Lint & Format"
    cmd: "ruff check ."
  - name: "Unit & Integration Tests"
    cmd: "pytest tests/"
  - name: "Spec Review"
    prompt: "Verify that GET /items supports limit and offset query parameters."

retry:
  max_attempts: 3
  keep_worktree_on_failure: true
"""
    cfg_file = tmp_path / "factory.yaml"
    cfg_file.write_text(yaml_content, encoding="utf-8")

    cfg = FactoryConfig.discover(tmp_path)
    assert cfg.version == "1"
    assert cfg.agent.command == ["kiro-cli", "acp"]
    assert cfg.agent.name == "kiro-cli"
    assert cfg.agent.timeout == 600
    assert cfg.setup == ["uv sync"]
    assert "Implement pagination" in cfg.task
    assert len(cfg.checks) == 3
    assert cfg.checks[0].name == "Lint & Format"
    assert cfg.checks[0].cmd == "ruff check ."
    assert cfg.checks[2].prompt is not None
    assert cfg.retry.max_attempts == 3
    assert cfg.retry.keep_worktree_on_failure is True


def test_parse_toml_config_and_shorthands(tmp_path: Path) -> None:
    toml_content = """\
version = "1"
agent = "opencode"
task = "Fix bug in parser"
checks = ["ruff check .", "pytest"]
"""
    cfg_file = tmp_path / "factory.toml"
    cfg_file.write_text(toml_content, encoding="utf-8")

    cfg = FactoryConfig.from_file(cfg_file)
    assert cfg.agent.name == "opencode"
    assert cfg.agent.command is None
    assert len(cfg.checks) == 2
    assert cfg.checks[0].cmd == "ruff check ."
    assert cfg.checks[1].cmd == "pytest"


def test_check_config_validation_errors() -> None:
    with pytest.raises(ValueError, match="must specify either 'cmd'"):
        CheckConfig(name="Invalid Empty")

    with pytest.raises(ValueError, match="cannot specify both 'cmd' and 'prompt'"):
        CheckConfig(name="Invalid Both", cmd="pytest", prompt="Review code")


def test_cli_overrides() -> None:
    base = FactoryConfig(task="Initial task")
    updated = base.with_overrides(
        task="Overridden task",
        agent_command="copilot acp",
        model="claude-3-5-sonnet",
        read_only=True,
        persona="You are a careful engineer.",
        skills=["python-tdd"],
        checks=["pytest -q"],
        review_prompts=["Ensure docstrings exist"],
        setup_cmds=["uv sync"],
        max_attempts=5,
        worktree=True,
    )
    assert updated.task == "Overridden task"
    assert updated.agent.command == ["copilot", "acp"]
    assert updated.agent.name == "copilot"
    assert updated.agent.model == "claude-3-5-sonnet"
    assert updated.agent.read_only is True
    assert updated.agent.persona == "You are a careful engineer."
    assert updated.agent.skills == ["python-tdd"]
    assert updated.setup == ["uv sync"]
    assert len(updated.checks) == 2
    assert updated.checks[0].cmd == "pytest -q"
    assert updated.checks[1].prompt == "Ensure docstrings exist"
    assert updated.retry.max_attempts == 5
    assert updated.worktree is True


def test_multi_stage_config_and_persona_skill_resolution(tmp_path: Path) -> None:
    factory_dir = tmp_path / ".factory"
    (factory_dir / "personas").mkdir(parents=True)
    (factory_dir / "prompts").mkdir(parents=True)
    (tmp_path / "apm_modules" / "python-tdd").mkdir(parents=True)

    (factory_dir / "personas" / "implementer.md").write_text(
        "You are a TDD Python specialist.", encoding="utf-8"
    )
    (factory_dir / "prompts" / "BUILD.md").write_text(
        "Implement the requested feature with unit tests.", encoding="utf-8"
    )
    (factory_dir / "prompts" / "REVIEW.md").write_text(
        "Review diff carefully against spec.", encoding="utf-8"
    )
    skill_path = tmp_path / "apm_modules" / "python-tdd" / "SKILL.md"
    skill_path.write_text(
        "# Python TDD Skill\nAlways write tests first.", encoding="utf-8"
    )

    config_toml = factory_dir / "config.toml"
    config_toml.write_text(
        """\
version = "1"

[agent]
name = "opencode"
timeout = 600

[stages.build]
agent = "opencode"
model = "deepseek/deepseek-v4-pro"
mode = "code"
read_only = false
pre = ["apm install --frozen", "uv sync"]
persona = "personas/implementer.md"
skills = ["python-tdd"]
prompt = "prompts/BUILD.md"
checks = ["lint", "test", "review"]

[checks.lint]
command = "uv run ruff check ."

[checks.test]
command = "uv run pytest"

[checks.review]
agent = "kiro"
prompt = "prompts/REVIEW.md"
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.discover(tmp_path)
    resolved = cfg.with_overrides(
        stage="build",
        workspace=tmp_path,
        task="Issue #42: Add rate limiter",
    )

    assert resolved.active_stage == "build"
    assert resolved.agent.name == "opencode"
    assert resolved.agent.model == "deepseek/deepseek-v4-pro"
    assert resolved.agent.mode == "code"
    assert resolved.agent.read_only is False
    assert resolved.setup == ["apm install --frozen", "uv sync"]
    assert "Implement the requested feature" in resolved.task
    assert "Issue #42: Add rate limiter" in resolved.task
    assert len(resolved.checks) == 3
    assert resolved.checks[0].cmd == "uv run ruff check ."
    assert resolved.checks[2].agent == "kiro"
    assert "Review diff carefully" in (resolved.checks[2].prompt or "")

    # Verify FactoryACPClient resolves persona text and APM skill paths
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=resolved.agent,
        config_dir=resolved.config_dir,
    )
    assert client.persona_text == "You are a TDD Python specialist."
    assert client.skill_paths == [skill_path.resolve()]

    decorated = client._decorate_first_turn_prompt("Do the task", client.skill_paths)
    assert "# Agent Persona & Role" in decorated
    assert "You are a TDD Python specialist." in decorated
    assert "# Active Skills" in decorated
    assert str(skill_path.resolve()) in decorated


def test_resolve_persona_and_missing_skill_errors(tmp_path: Path) -> None:
    assert (
        resolve_persona_text("Inline persona instructions", workspace=tmp_path)
        == "Inline persona instructions"
    )

    with pytest.raises(
        FileNotFoundError, match="Prompt/persona Markdown file not found"
    ):
        resolve_persona_text("nonexistent_persona.md", workspace=tmp_path)

    with pytest.raises(FileNotFoundError, match="Skill 'missing-skill' not found"):
        resolve_skill_paths(["missing-skill"], workspace=tmp_path)


def test_builtin_skills_and_nested_apm_resolution(tmp_path: Path) -> None:
    builtin_names = [
        "issue-triage",
        "spec-writer",
        "tdd-builder",
        "code-reviewer",
        "security-auditor",
    ]
    resolved_builtins = resolve_skill_paths(builtin_names, workspace=tmp_path)
    assert len(resolved_builtins) == 5
    for path in resolved_builtins:
        assert path.name == "SKILL.md"
        assert path.is_file()

    # Verify .agents/skills and nested apm_modules/<org>/<repo>/skills/<skill>/SKILL.md resolution
    agents_skill = tmp_path / ".agents" / "skills" / "mlops-iac" / "SKILL.md"
    agents_skill.parent.mkdir(parents=True)
    agents_skill.write_text("# MLOps IaC Skill", encoding="utf-8")

    nested_apm_skill = (
        tmp_path
        / "apm_modules"
        / "org"
        / "coding-ai-resources"
        / "skills"
        / "ml-endpoints"
        / "SKILL.md"
    )
    nested_apm_skill.parent.mkdir(parents=True)
    nested_apm_skill.write_text("# ML Endpoints Skill", encoding="utf-8")

    custom_resolved = resolve_skill_paths(
        ["mlops-iac", "ml-endpoints"], workspace=tmp_path
    )
    assert custom_resolved == [agents_skill.resolve(), nested_apm_skill.resolve()]


def test_scaffolded_default_writes_only_config_and_apm_manifest(
    tmp_path: Path,
) -> None:
    """Plain init defaults to the multi-stage layout using bundled resources."""
    from typer.testing import CliRunner

    from acp_factory import cli

    runner = CliRunner()
    result = runner.invoke(cli.app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 0

    factory_dir = tmp_path / ".factory"
    assert (factory_dir / "config.toml").is_file()
    assert (tmp_path / "apm.yml").is_file()
    assert not (tmp_path / "factory.yaml").exists()
    assert not (factory_dir / "personas").exists()
    assert not (factory_dir / "prompts").exists()
    assert not (factory_dir / "skills").exists()

    assert not hasattr(cli, "_SCAFFOLD_PERSONAS")
    assert not hasattr(cli, "_SCAFFOLD_STAGE_PROMPTS")


def test_scaffolded_multi_stage_flag_matches_plain_init(tmp_path: Path) -> None:
    """The --multi-stage flag stays a compatible no-op for existing callers."""
    from typer.testing import CliRunner

    from acp_factory import cli

    runner = CliRunner()
    default_dir = tmp_path / "default"
    default_dir.mkdir()
    result = runner.invoke(cli.app, ["init", "--path", str(default_dir)])
    assert result.exit_code == 0

    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    result = runner.invoke(
        cli.app, ["init", "--multi-stage", "--path", str(legacy_dir)]
    )
    assert result.exit_code == 0

    assert (default_dir / ".factory" / "config.toml").read_bytes() == (
        legacy_dir / ".factory" / "config.toml"
    ).read_bytes()
    assert (default_dir / "apm.yml").read_bytes() == (
        legacy_dir / "apm.yml"
    ).read_bytes()
    assert not (legacy_dir / "factory.yaml").exists()


def test_scaffolded_config_files_come_from_bundled_templates(tmp_path: Path) -> None:
    """Starter configs are bundled template files, not copies embedded in cli.py."""
    from typer.testing import CliRunner

    from acp_factory import cli
    from acp_factory.resources import load_bundled_text

    runner = CliRunner()

    single_file = tmp_path / "factory.yaml"
    result = runner.invoke(
        cli.app, ["init", "--single-stage", "--path", str(single_file)]
    )
    assert result.exit_code == 0
    assert single_file.read_text(encoding="utf-8") == load_bundled_text(
        "templates/factory.yaml"
    )

    result = runner.invoke(cli.app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 0
    assert (tmp_path / ".factory" / "config.toml").read_text(
        encoding="utf-8"
    ) == load_bundled_text("templates/config.toml")
    assert (tmp_path / "apm.yml").read_text(encoding="utf-8") == load_bundled_text(
        "templates/apm.yml"
    )

    # Pin the exact bytes emitted by `init`. The equality checks above compare
    # against the same bundled file, so only a golden hash catches unintentional
    # template content drift that would silently change `init` output.
    expected_sha256 = {
        "factory.yaml": "a78a8c059033fec87c4c7a884fe5ceba1c4d548e3719ffbe1ffbe652e68f4a3d",
        ".factory/config.toml": "95b310c7afdbcca3f28fb52100a9960dd0063bfccfbd9617918bfff97529f628",
        "apm.yml": "95140312db2d7109299f321c36662e74b322085d784d549b60d251b673b6f1ce",
    }
    for relative_path, expected_digest in expected_sha256.items():
        scaffolded = (tmp_path / relative_path).read_bytes()
        assert hashlib.sha256(scaffolded).hexdigest() == expected_digest

    assert not hasattr(cli, "STARTER_CONFIG_YAML")
    assert not hasattr(cli, "MULTI_STAGE_CONFIG_TOML")
    assert not hasattr(cli, "STARTER_APM_YML")


@pytest.mark.parametrize(
    ("template_name", "extra_args", "scaffolded_file"),
    [
        ("config.toml", [], ".factory/config.toml"),
        ("apm.yml", [], "apm.yml"),
        ("factory.yaml", ["--single-stage"], "factory.yaml"),
    ],
)
def test_scaffolded_init_writes_nothing_when_template_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    template_name: str,
    extra_args: list[str],
    scaffolded_file: str,
) -> None:
    """A missing bundled template aborts before any scaffolded file is written."""
    from typer.testing import CliRunner

    from acp_factory import cli

    templates = dict(cli._SCAFFOLD_TEMPLATE_FILES)
    templates[template_name] = "templates/does-not-exist"
    monkeypatch.setattr(cli, "_SCAFFOLD_TEMPLATE_FILES", templates)

    result = CliRunner().invoke(cli.app, ["init", *extra_args, "--path", str(tmp_path)])

    assert result.exit_code == 1
    assert "Failed to load bundled scaffold resources" in result.output
    assert not (tmp_path / scaffolded_file).exists()
    assert not (tmp_path / "apm.yml").exists()


def test_scaffolded_init_rejects_conflicting_stage_flags(tmp_path: Path) -> None:
    """--multi-stage and --single-stage cannot be combined."""
    from typer.testing import CliRunner

    from acp_factory import cli

    result = CliRunner().invoke(
        cli.app,
        ["init", "--multi-stage", "--single-stage", "--path", str(tmp_path)],
    )

    assert result.exit_code == 1
    assert "mutually exclusive" in result.output
    assert not (tmp_path / ".factory").exists()
    assert not (tmp_path / "factory.yaml").exists()
    assert not (tmp_path / "apm.yml").exists()


def test_scaffolded_init_respects_existing_config_unless_forced(tmp_path: Path) -> None:
    """Existing .factory/config.toml blocks plain init until --force is passed."""
    from typer.testing import CliRunner

    from acp_factory import cli

    runner = CliRunner()
    first = runner.invoke(cli.app, ["init", "--path", str(tmp_path)])
    assert first.exit_code == 0
    config_toml = tmp_path / ".factory" / "config.toml"
    original = config_toml.read_bytes()

    second = runner.invoke(cli.app, ["init", "--path", str(tmp_path)])
    assert second.exit_code == 1
    assert "File already exists" in second.output
    assert config_toml.read_bytes() == original

    forced = runner.invoke(cli.app, ["init", "--force", "--path", str(tmp_path)])
    assert forced.exit_code == 0
    assert config_toml.read_bytes() == original


def test_copied_template_resolves_bundled_resources_without_local_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verbatim template config resolves every stage and named check from the bundle."""
    from acp_factory.resources import load_bundled_text, load_markdown_or_inline

    monkeypatch.delenv("FACTORY_RESOURCES_DIR", raising=False)
    monkeypatch.delenv("FACTORY_RESOURCES_DIRS", raising=False)

    factory_dir = tmp_path / ".factory"
    factory_dir.mkdir(parents=True)
    (factory_dir / "config.toml").write_text(
        load_bundled_text("templates/config.toml"), encoding="utf-8"
    )

    cfg = FactoryConfig.discover(tmp_path)
    stage_names = (
        "triage",
        "spec",
        "build",
        "review",
        "retro",
        "refactor-plan",
        "refactor-apply",
        "refactor-review",
    )
    for stage_name in stage_names:
        stage_cfg = cfg.with_overrides(
            stage=stage_name, workspace=tmp_path, task="smoke"
        )
        client = FactoryACPClient(
            workspace=tmp_path,
            agent_config=stage_cfg.agent,
            config_dir=stage_cfg.config_dir,
        )
        assert client.persona_text, stage_name
        if stage_name != "review":
            assert client.skill_paths, stage_name
        assert "## Task Context" in stage_cfg.task, stage_name

    review_cfg = cfg.with_overrides(stage="review", workspace=tmp_path, task="smoke")
    assert [branch.name for branch in review_cfg.branches] == [
        "code-reviewer",
        "security-auditor",
    ]

    for check_name in ("review", "security"):
        check = cfg.named_checks[check_name]
        assert check.persona is not None, check_name
        assert check.prompt is not None, check_name
        assert resolve_persona_text(
            check.persona, workspace=tmp_path, config_dir=cfg.config_dir
        ), check_name
        assert load_markdown_or_inline(
            check.prompt, workspace=tmp_path, config_dir=cfg.config_dir
        ), check_name

    for local_dir in ("personas", "agents", "prompts"):
        assert not (factory_dir / local_dir).exists(), local_dir


@pytest.mark.parametrize("config_source", ["bundled", "workspace"])
def test_review_stage_declares_prime_branches_and_branch_concurrency(
    config_source: str, tmp_path: Path
) -> None:
    """AC-3: bundled and workspace review configs share the prime + branch layout."""
    from acp_factory.resources import get_bundled_resources_dir, load_bundled_text

    config_path = (
        get_bundled_resources_dir() / "templates" / "config.toml"
        if config_source == "bundled"
        else Path(__file__).resolve().parents[1] / ".factory" / "config.yaml"
    )
    cfg = FactoryConfig.from_file(config_path)

    resolved = cfg.with_overrides(stage="review", workspace=tmp_path, task="Review")

    assert resolved.agent.skills == []
    assert resolved.task.startswith(
        load_bundled_text("prompts/review-prime.md").strip()
    )
    assert resolved.checks == []
    assert [branch.name for branch in resolved.branches] == [
        "code-reviewer",
        "security-auditor",
    ]
    # The workspace opts review into concurrency; the bundled template documents
    # the knob but stays sequential by default.
    assert resolved.branch_concurrency == (2 if config_source == "workspace" else 1)

    code_reviewer, security_auditor = resolved.branches
    assert code_reviewer.persona == "agents/reviewer.agent.md"
    assert code_reviewer.skills == ["code-reviewer"]
    assert code_reviewer.prompt is not None
    assert code_reviewer.prompt.startswith(
        load_bundled_text("prompts/review.md").strip()
    )
    assert [check.name for check in _resolved_branch_checks(code_reviewer)] == [
        "validate-review"
    ]

    assert security_auditor.persona == "agents/security.agent.md"
    assert security_auditor.skills == ["security-auditor"]
    assert security_auditor.prompt is not None
    assert security_auditor.prompt.startswith(
        load_bundled_text("prompts/security.md").strip()
    )
    assert [check.name for check in _resolved_branch_checks(security_auditor)] == [
        "validate-security"
    ]

    if config_source == "workspace":
        assert cfg.budget.max_turns is not None
        assert cfg.budget.max_turns >= 7


def test_scaffolded_default_config_resolves_all_stages_and_skills(
    tmp_path: Path,
) -> None:
    from typer.testing import CliRunner

    from acp_factory.cli import app

    runner = CliRunner()
    result = runner.invoke(app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 0

    cfg = FactoryConfig.discover(tmp_path)
    for stage_name, expected_skills in (
        ("triage", ["issue-triage"]),
        ("spec", ["spec-writer"]),
        ("build", ["tdd-builder"]),
        ("review", []),
        ("retro", ["retro"]),
    ):
        stage_cfg = cfg.with_overrides(
            stage=stage_name, workspace=tmp_path, task="Test issue #1"
        )
        assert stage_cfg.agent.skills == expected_skills
        client = FactoryACPClient(
            workspace=tmp_path,
            agent_config=stage_cfg.agent,
            config_dir=stage_cfg.config_dir,
        )
        assert len(client.skill_paths) == len(expected_skills)
        assert client.persona_text is not None
        decorated = client._decorate_first_turn_prompt("Run task", client.skill_paths)
        if expected_skills:
            assert "# Active Skills" in decorated
        # Non-retro skills inject their templates and validation scripts by path.
        for sp in client.skill_paths:
            templates_dir = sp.parent / "templates"
            scripts_dir = sp.parent / "scripts"
            for tmpl in (
                sorted(templates_dir.glob("*.md")) if templates_dir.is_dir() else ()
            ):
                assert str(tmpl) in decorated
            for script in (
                sorted(scripts_dir.glob("*.py")) if scripts_dir.is_dir() else ()
            ):
                assert str(script) in decorated

    assert "security" in cfg.named_checks
    assert cfg.named_checks["security"].skills == ["security-auditor"]


@pytest.mark.parametrize(
    (
        "has_repo_cfg",
        "home_cfg",
        "xdg_cfg",
        "use_explicit",
        "expected_task",
        "expected_dir_kind",
    ),
    [
        (
            False,
            'version = "1"\ntask = "personal-default-task"\n\n[agent]\nname = "opencode"\n',
            None,
            False,
            "personal-default-task",
            "home",
        ),
        (
            False,
            None,
            'version = "1"\ntask = "xdg-task"\n',
            False,
            "xdg-task",
            "xdg",
        ),
        (
            True,
            'version = "1"\ntask = "user-task"\n',
            None,
            False,
            "repo-task",
            "repo",
        ),
        (
            True,
            'version = "1"\ntask = "user-task"\n',
            None,
            True,
            "explicit-task",
            "explicit",
        ),
        (False, None, None, False, "", "workspace"),
    ],
    ids=[
        "home_fallback",
        "xdg_fallback",
        "repo_beats_user",
        "explicit_beats_all",
        "no_config_defaults",
    ],
)
def test_config_discover_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_repo_cfg: bool,
    home_cfg: str | None,
    xdg_cfg: str | None,
    use_explicit: bool,
    expected_task: str,
    expected_dir_kind: str,
) -> None:
    """FactoryConfig.discover resolves explicit > repo-local > ~/.acp-factory > XDG > defaults."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    if has_repo_cfg:
        (workspace / ".factory").mkdir()
        (workspace / ".factory" / "config.toml").write_text(
            'version = "1"\ntask = "repo-task"\n', encoding="utf-8"
        )

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    if home_cfg is not None:
        acp_dir = home / ".acp-factory"
        acp_dir.mkdir(parents=True)
        (acp_dir / "config.toml").write_text(home_cfg, encoding="utf-8")
    if xdg_cfg is not None:
        xdg_dir = home / ".config" / "acp-factory"
        xdg_dir.mkdir(parents=True)
        (xdg_dir / "config.toml").write_text(xdg_cfg, encoding="utf-8")

    explicit = None
    if use_explicit:
        explicit = tmp_path / "explicit.toml"
        explicit.write_text('version = "1"\ntask = "explicit-task"\n', encoding="utf-8")

    cfg = FactoryConfig.discover(workspace, config_path=explicit)
    assert cfg.task == expected_task
    assert cfg.agent.name == "opencode"
    expected_dir = {
        "home": home / ".acp-factory",
        "xdg": home / ".config" / "acp-factory",
        "repo": workspace / ".factory",
        "explicit": tmp_path,
        "workspace": workspace,
    }[expected_dir_kind]
    assert cfg.config_dir == expected_dir.resolve()


def test_user_level_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-6: persona, prompt, and skill paths resolve relative to the config file."""
    workspace = tmp_path / "bare"
    workspace.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))

    acp_dir = home / ".acp-factory"
    (acp_dir / "personas").mkdir(parents=True)
    (acp_dir / "skills" / "personal-skill").mkdir(parents=True)
    (acp_dir / "personas" / "architect.md").write_text(
        "Personal architect persona.", encoding="utf-8"
    )
    skill_file = acp_dir / "skills" / "personal-skill" / "SKILL.md"
    skill_file.write_text("# Personal Skill\n", encoding="utf-8")

    (acp_dir / "config.toml").write_text(
        'version = "1"\n'
        "[agent]\n"
        'name = "opencode"\n'
        'persona = "personas/architect.md"\n'
        'skills = ["personal-skill"]\n',
        encoding="utf-8",
    )

    cfg = FactoryConfig.discover(workspace)
    client = FactoryACPClient(
        workspace=workspace,
        agent_config=cfg.agent,
        config_dir=cfg.config_dir,
    )
    assert client.persona_text == "Personal architect persona."
    assert client.skill_paths == [skill_file.resolve()]


def test_malformed_user_config_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-8: an existing but malformed user-level config raises instead of falling through."""
    workspace = tmp_path / "bare"
    workspace.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))

    acp_dir = home / ".acp-factory"
    acp_dir.mkdir(parents=True)
    (acp_dir / "config.toml").write_text("[unclosed\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid TOML"):
        FactoryConfig.discover(workspace)


def test_external_resources_dir_resolves_agents_prompts_and_skills(
    tmp_path: Path,
) -> None:
    ext_res = tmp_path / "external-resources"
    (ext_res / "agents").mkdir(parents=True)
    (ext_res / "prompts").mkdir(parents=True)
    (ext_res / "skills" / "html2md").mkdir(parents=True)

    (ext_res / "agents" / "triage.agent.md").write_text(
        "External triage agent persona.", encoding="utf-8"
    )
    (ext_res / "prompts" / "triage.md").write_text(
        "External triage stage prompt.", encoding="utf-8"
    )
    html2md_skill = ext_res / "skills" / "html2md" / "SKILL.md"
    html2md_skill.write_text("# html2md skill", encoding="utf-8")

    ws = tmp_path / "workspace"
    ws.mkdir()
    cfg_file = ws / "factory.toml"
    cfg_file.write_text(
        f"""\
version = "1"
resources_dir = "{ext_res}"

[stages.triage]
persona = "agents/triage.agent.md"
skills = ["html2md"]
prompt = "prompts/triage.md"
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(cfg_file)
    assert cfg.resolved_resources_dir == ext_res.resolve()
    stage_cfg = cfg.resolve_stage("triage", workspace=ws)
    assert "External triage stage prompt." in stage_cfg.task

    client = FactoryACPClient(
        workspace=ws,
        agent_config=stage_cfg.agent,
        config_dir=stage_cfg.config_dir,
        resources_dir=stage_cfg.resolved_resources_dir,
    )
    assert client.persona_text == "External triage agent persona."
    assert client.skill_paths == [html2md_skill.resolve()]


def test_budget_config_validation(tmp_path: Path) -> None:
    """AC-1: [budget] parses limits and rejects negative/zero (or non-finite) values."""
    # Defaults leave all caps disabled.
    default = BudgetConfig()
    assert default.max_tokens_per_run is None
    assert default.max_cost_usd is None
    assert default.max_turns is None

    # A zero cost cap is accepted (cost caps may be disabled via zero), while
    # zero/negative tokens or turns are rejected.
    assert BudgetConfig(max_cost_usd=0.0).max_cost_usd == 0.0

    for bad_tokens in (0, -1):
        with pytest.raises(ValidationError):
            BudgetConfig(max_tokens_per_run=bad_tokens)
    for bad_turns in (0, -1):
        with pytest.raises(ValidationError):
            BudgetConfig(max_turns=bad_turns)

    # Negative or non-finite cost is rejected.
    with pytest.raises(ValidationError):
        BudgetConfig(max_cost_usd=-0.01)
    with pytest.raises(ValidationError):
        BudgetConfig(max_cost_usd=float("inf"))
    with pytest.raises(ValidationError):
        BudgetConfig(max_cost_usd=float("nan"))

    # FactoryConfig exposes a `budget` section, parsed from TOML and YAML.
    toml_file = tmp_path / "factory.toml"
    toml_file.write_text(
        'version = "1"\n[budget]\nmax_tokens_per_run = 100000\nmax_cost_usd = 2.0\nmax_turns = 3\n',
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_file(toml_file)
    assert cfg.budget.max_tokens_per_run == 100_000
    assert cfg.budget.max_cost_usd == 2.0
    assert cfg.budget.max_turns == 3

    yaml_file = tmp_path / "factory.yaml"
    yaml_file.write_text(
        "version: '1'\nbudget:\n  max_tokens_per_run: 50000\n  max_cost_usd: 1.25\n  max_turns: 2\n",
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_file(yaml_file)
    assert cfg.budget.max_tokens_per_run == 50_000
    assert cfg.budget.max_cost_usd == 1.25
    assert cfg.budget.max_turns == 2

    # An invalid config file fails validation instead of silently disabling a cap.
    invalid = tmp_path / "invalid.toml"
    invalid.write_text('version = "1"\n[budget]\nmax_turns = 0\n', encoding="utf-8")
    with pytest.raises(ValidationError):
        FactoryConfig.from_file(invalid)


def test_budget_cli_overrides() -> None:
    """AC-2: CLI budget flags override `[budget]` values in `with_overrides`."""
    base = FactoryConfig(
        budget=BudgetConfig(max_tokens_per_run=1000, max_cost_usd=1.0, max_turns=3)
    )
    updated = base.with_overrides(max_tokens=2000, max_cost=2.5, max_turns=5)
    assert updated.budget.max_tokens_per_run == 2000
    assert updated.budget.max_cost_usd == 2.5
    assert updated.budget.max_turns == 5

    # Partial overrides leave the other caps untouched.
    partial = base.with_overrides(max_tokens=3000)
    assert partial.budget.max_tokens_per_run == 3000
    assert partial.budget.max_cost_usd == 1.0
    assert partial.budget.max_turns == 3

    # Overrides re-run validation rather than silently disabling a cap.
    with pytest.raises(ValidationError):
        base.with_overrides(max_turns=0)
    with pytest.raises(ValidationError):
        base.with_overrides(max_cost=-1.0)


def test_config_env_and_strip_env_parsing_and_stage_resolution(tmp_path: Path) -> None:
    cfg_file = tmp_path / "factory.toml"
    cfg_file.write_text(
        """\
version = "1"
strip_env = ["GLOBAL_LEAK_VAR"]

[env]
GLOBAL_FLAG = "1"
COMMON_KEY = "global_val"

[stages.build]
strip_env = ["STAGE_LEAK_VAR"]

[stages.build.env]
STAGE_FLAG = "true"
COMMON_KEY = "stage_override"
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(cfg_file)
    assert cfg.strip_env == ["GLOBAL_LEAK_VAR"]
    assert cfg.env == {"GLOBAL_FLAG": "1", "COMMON_KEY": "global_val"}

    resolved_build = cfg.resolve_stage("build", workspace=tmp_path)
    assert resolved_build.strip_env == ["GLOBAL_LEAK_VAR", "STAGE_LEAK_VAR"]
    assert resolved_build.env == {
        "GLOBAL_FLAG": "1",
        "STAGE_FLAG": "true",
        "COMMON_KEY": "stage_override",
    }


def test_config_keep_env_parsing_and_resolution(tmp_path: Path) -> None:
    cfg_file = tmp_path / "factory.toml"
    cfg_file.write_text(
        """\
version = "1"
keep_env = ["GLOBAL_API_KEY"]

[stages.build]
keep_env = ["STAGE_TOKEN", "GLOBAL_API_KEY"]
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(cfg_file)
    assert cfg.keep_env == ["GLOBAL_API_KEY"]
    assert FactoryConfig().keep_env == []

    resolved_build = cfg.resolve_stage("build", workspace=tmp_path)
    assert resolved_build.keep_env == ["GLOBAL_API_KEY", "STAGE_TOKEN"]

    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.build]
keep_env = ["REPO_API_KEY", "GLOBAL_API_KEY"]
""",
        encoding="utf-8",
    )
    resolved_repo = cfg.resolve_repo_stage("build", repo, workspace=tmp_path)
    assert resolved_repo.keep_env == [
        "GLOBAL_API_KEY",
        "STAGE_TOKEN",
        "REPO_API_KEY",
    ]


def test_thought_max_chars(tmp_path: Path) -> None:
    """AC-1: stage overrides win, otherwise the top-level default is inherited."""
    cfg_file = tmp_path / "factory.toml"
    cfg_file.write_text(
        """\
version = "1"
thought_max_chars = 250

[stages.build]
thought_max_chars = 0

[stages.review]
thought_max_chars = 100

[stages.spec]
model = "anthropic/claude"
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(cfg_file)
    assert cfg.thought_max_chars == 250
    assert cfg.resolve_stage("build").thought_max_chars == 0
    assert cfg.resolve_stage("review").thought_max_chars == 100
    assert cfg.resolve_stage("spec").thought_max_chars == 250

    assert FactoryConfig().thought_max_chars is None
    assert StageConfig().thought_max_chars is None

    build_cfg = cfg.resolve_stage("build")
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=build_cfg.agent,
        config_dir=build_cfg.config_dir,
        thought_max_chars=build_cfg.thought_max_chars,
    )
    assert client.tracker.thought_max_chars == 0


def test_thought_max_chars_negative_rejected() -> None:
    """AC-2: negative values and non-integer inputs are rejected explicitly."""
    with pytest.raises(ValidationError):
        StageConfig(thought_max_chars=-1)
    with pytest.raises(ValidationError):
        FactoryConfig(thought_max_chars=-1)
    with pytest.raises(ValidationError):
        FactoryConfig(stages={"build": {"thought_max_chars": -5}})
    with pytest.raises(ValidationError):
        StageConfig.model_validate({"thought_max_chars": 1.5})
    with pytest.raises(ValidationError):
        StageConfig.model_validate({"thought_max_chars": "100"})


def test_thought_level_defaults_to_none() -> None:
    """AC-1: thought_level is optional and unset by default everywhere."""
    from acp_factory.config import AgentConfig

    assert AgentConfig().thought_level is None
    assert StageConfig().thought_level is None
    assert CheckConfig(name="review", prompt="Check it").thought_level is None
    assert FactoryConfig().agent.thought_level is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("medium", "medium"),
        ("  low  ", "low"),
        ("\tHigh\n", "High"),
        ("budget_10k", "budget_10k"),
    ],
)
def test_thought_level_strips_whitespace_and_preserves_case(
    raw: str, expected: str
) -> None:
    """AC-1: surrounding whitespace is stripped, internal casing is preserved."""
    from acp_factory.config import AgentConfig

    assert AgentConfig(thought_level=raw).thought_level == expected
    assert StageConfig(thought_level=raw).thought_level == expected
    assert (
        CheckConfig(name="review", prompt="Check it", thought_level=raw).thought_level
        == expected
    )


@pytest.mark.parametrize(
    "bad_value",
    ["", "   ", 1, 0, 1.5, True, False, ["low"], {"level": "low"}],
)
def test_thought_level_rejects_invalid_values(bad_value: Any) -> None:
    """AC-1: blank and non-string thought levels are rejected explicitly."""
    from acp_factory.config import AgentConfig

    with pytest.raises(ValidationError, match="thought_level"):
        AgentConfig(thought_level=bad_value)
    with pytest.raises(ValidationError, match="thought_level"):
        StageConfig(thought_level=bad_value)
    with pytest.raises(ValidationError, match="thought_level"):
        CheckConfig(name="review", prompt="Check it", thought_level=bad_value)
    with pytest.raises(ValidationError, match="thought_level"):
        FactoryConfig(stages={"build": {"thought_level": bad_value}})


def test_thought_level_stage_precedence_and_overrides(tmp_path: Path) -> None:
    """AC-2: stage overrides win, unset stages inherit, CLI overrides take precedence."""
    cfg_file = tmp_path / "factory.toml"
    cfg_file.write_text(
        """\
version = "1"

[agent]
name = "opencode"
thought_level = "medium"

[stages.build]
thought_level = "  low  "

[stages.review]
model = "anthropic/claude"
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(cfg_file)
    assert cfg.agent.thought_level == "medium"
    assert cfg.resolve_stage("build").agent.thought_level == "low"
    assert cfg.resolve_stage("review").agent.thought_level == "medium"

    assert cfg.with_overrides(thought_level="high").agent.thought_level == "high"
    assert cfg.with_overrides(stage="build").agent.thought_level == "low"
    assert (
        cfg.with_overrides(stage="build", thought_level="High").agent.thought_level
        == "High"
    )
    with pytest.raises(ValueError, match="thought_level"):
        cfg.with_overrides(thought_level="   ")
    with pytest.raises(ValueError, match="thought_level"):
        cfg.with_overrides(thought_level="")


def test_cli_run_exposes_and_forwards_thought_level() -> None:
    """AC-2: `run --thought-level` is documented and threaded into the config."""
    from unittest.mock import AsyncMock, patch

    from typer.testing import CliRunner

    from acp_factory.cli import app
    from acp_factory.runner.orchestrator import FactoryRunOutcome

    help_res = CliRunner().invoke(app, ["run", "--help"])
    assert help_res.exit_code == 0
    # Rich splits the double dash across style spans; strip ANSI before asserting.
    plain_help = re.sub(r"\x1b\[[0-9;]*m", "", help_res.output)
    assert "--thought-level" in plain_help

    cfg = FactoryConfig(task="task")
    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=cfg),
        patch(
            "acp_factory.cli.run_factory", new_callable=AsyncMock
        ) as mock_run_factory,
    ):
        mock_run_factory.return_value = FactoryRunOutcome(
            succeeded=True, exit_code=0, attempts_used=1, total_duration_seconds=0.0
        )
        res = CliRunner().invoke(
            app, ["run", "--offline", "--thought-level", " high ", "some task"]
        )

    assert res.exit_code == 0
    called_cfg = mock_run_factory.call_args.args[0]
    assert called_cfg.agent.thought_level == "high"


def test_prompt_resolution_prefers_local_factory_and_case_insensitive(
    tmp_path: Path,
) -> None:
    from acp_factory.config import _load_markdown_or_inline

    factory_dir = tmp_path / ".factory"
    prompts_dir = factory_dir / "prompts"
    prompts_dir.mkdir(parents=True)
    (prompts_dir / "retro.md").write_text("Local Retro Prompt", encoding="utf-8")

    # 1. Exact match via config_dir
    res = _load_markdown_or_inline(
        "prompts/retro.md", config_dir=factory_dir, workspace=tmp_path
    )
    assert res == "Local Retro Prompt"

    # 2. Case-insensitive match (prompts/RETRO.md -> prompts/retro.md)
    res_upper = _load_markdown_or_inline(
        "prompts/RETRO.md", config_dir=factory_dir, workspace=tmp_path
    )
    assert res_upper == "Local Retro Prompt"

    # 3. Direct short name (retro.md -> prompts/retro.md)
    res_short = _load_markdown_or_inline(
        "retro.md", config_dir=factory_dir, workspace=tmp_path
    )
    assert res_short == "Local Retro Prompt"


# ---------------------------------------------------------------------------
# External, repo-scoped runs_dir resolution (issue #74)
# ---------------------------------------------------------------------------


def _isolate_runs_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Clear runs-related env vars and pin HOME to a temporary directory."""
    monkeypatch.delenv("FACTORY_RUNS_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "tracked.txt").write_text("content\n", encoding="utf-8")
    _git(path, "add", "tracked.txt")
    _git(path, "commit", "-qm", "init")
    return path.resolve()


def _make_worktree(repo: Path, worktree: Path) -> Path:
    _git(repo, "worktree", "add", "-q", "-b", "test-branch", str(worktree))
    return worktree.resolve()


@pytest.mark.parametrize("suffix", [".toml", ".yaml"])
def test_runs_dir_config_parsing(tmp_path: Path, suffix: str) -> None:
    """AC-1: runs_dir parses from TOML/YAML and defaults to None."""
    config_file = tmp_path / f"config{suffix}"
    body = 'version: "1"\nruns_dir: ".factory/runs"\n'
    if suffix == ".toml":
        body = 'version = "1"\nruns_dir = ".factory/runs"\n'
    config_file.write_text(body, encoding="utf-8")

    assert FactoryConfig.from_file(config_file).runs_dir == ".factory/runs"
    assert FactoryConfig().runs_dir is None


@pytest.mark.parametrize("bad_value", [1, 1.5, True, ["a"], {"a": 1}])
def test_runs_dir_rejects_non_string_values(bad_value: Any) -> None:
    """AC-1: non-string, non-None runs_dir values are rejected explicitly."""
    with pytest.raises(ValidationError):
        FactoryConfig(runs_dir=bad_value)


def test_runs_dir_precedence_env_over_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: FACTORY_RUNS_DIR wins over FactoryConfig.runs_dir."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env_dir = tmp_path / "env-runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(env_dir))
    config = FactoryConfig(runs_dir=str(tmp_path / "config-runs"))

    assert resolve_runs_dir(workspace, runs_dir=config.runs_dir) == env_dir.resolve()
    assert config.resolve_runs_dir(workspace) == env_dir.resolve()


@pytest.mark.parametrize("blank_env", [None, "", "   "])
def test_runs_dir_blank_env_falls_back_to_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blank_env: str | None,
) -> None:
    """AC-1: an unset/blank FACTORY_RUNS_DIR falls through to the config value."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    if blank_env is not None:
        monkeypatch.setenv("FACTORY_RUNS_DIR", blank_env)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_dir = tmp_path / "config-runs"

    result = resolve_runs_dir(workspace, runs_dir=str(config_dir))

    assert result == config_dir.resolve()


@pytest.mark.parametrize("blank_config", [None, "", "   "])
def test_runs_dir_blank_config_falls_back_to_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blank_config: str | None,
) -> None:
    """AC-1: a None/blank config value falls through to the XDG default."""
    from acp_factory.config import resolve_runs_dir

    home = _isolate_runs_env(monkeypatch, tmp_path)

    result = resolve_runs_dir(tmp_path, runs_dir=blank_config)

    assert result.parent == (home / ".local" / "share" / "acp-factory" / "runs")
    assert not result.exists()


def test_runs_dir_xdg_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-2: absolute XDG_DATA_HOME anchors the external default path."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    xdg_home = tmp_path / "xdg-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = resolve_runs_dir(workspace)

    assert result.parent == (xdg_home / "acp-factory" / "runs")
    assert re.fullmatch(r"workspace-[0-9a-f]{12}", result.name)
    assert not result.exists()
    assert not result.is_relative_to(workspace.resolve())


@pytest.mark.parametrize("xdg_value", [None, "", "   ", "relative/data"])
def test_runs_dir_xdg_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xdg_value: str | None,
) -> None:
    """AC-2: unset/blank/relative XDG_DATA_HOME falls back to ~/.local/share."""
    from acp_factory.config import resolve_runs_dir

    home = _isolate_runs_env(monkeypatch, tmp_path)
    if xdg_value is not None:
        monkeypatch.setenv("XDG_DATA_HOME", xdg_value)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = resolve_runs_dir(workspace)

    assert result.parent == (home / ".local" / "share" / "acp-factory" / "runs")
    assert re.fullmatch(r"workspace-[0-9a-f]{12}", result.name)
    assert not result.exists()


def test_runs_dir_xdg_isolates_same_basename_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: two distinct repos sharing a basename resolve to different buckets."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    first = tmp_path / "one" / "project"
    second = tmp_path / "two" / "project"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    first_runs = resolve_runs_dir(first)
    second_runs = resolve_runs_dir(second)

    assert first_runs != second_runs
    assert first_runs.name.startswith("project-")
    assert second_runs.name.startswith("project-")


@pytest.mark.parametrize(
    ("basename", "expected_slug"),
    [("My Repo!!", "my-repo"), ("!!!", "repo"), ("UPPER_case.name", "upper_case.name")],
)
def test_runs_dir_xdg_slug_sanitization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    basename: str,
    expected_slug: str,
) -> None:
    """AC-2: repo slugs are sanitized, with an explicit `repo` fallback."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    workspace = tmp_path / basename
    workspace.mkdir()

    result = resolve_runs_dir(workspace)

    assert result.name.startswith(f"{expected_slug}-")
    assert re.fullmatch(rf"{re.escape(expected_slug)}-[0-9a-f]{{12}}", result.name)


def test_runs_dir_xdg_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: repeated resolution of the same repo is deterministic."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    workspace = tmp_path / "project"
    workspace.mkdir()

    assert resolve_runs_dir(workspace) == resolve_runs_dir(workspace)


@pytest.mark.parametrize("relative", ["../shared-runs", "../../external-runs"])
def test_runs_dir_relative_worktree_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    """AC-3: relative runs_dir anchors at the main repo from every location."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    worktree = _make_worktree(repo, tmp_path / "repo" / ".worktrees" / "issue-74")
    subdir = repo / "src"
    subdir.mkdir()

    expected = (repo / relative).resolve()
    assert resolve_runs_dir(repo, runs_dir=relative) == expected
    assert resolve_runs_dir(subdir, runs_dir=relative) == expected
    assert resolve_runs_dir(worktree, runs_dir=relative) == expected


@pytest.mark.parametrize("env_value", ["{abs}", "../external-runs"])
def test_runs_dir_env_worktree_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_value: str
) -> None:
    """AC-3: FACTORY_RUNS_DIR resolves identically from main repo and worktree."""
    from acp_factory.config import FactoryConfig, resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    worktree = _make_worktree(repo, tmp_path / "repo" / ".worktrees" / "issue-74")
    raw = str(tmp_path / "absolute-runs") if env_value == "{abs}" else env_value
    monkeypatch.setenv("FACTORY_RUNS_DIR", raw)
    expected = (
        (tmp_path / "absolute-runs").resolve()
        if env_value == "{abs}"
        else (repo / raw).resolve()
    )

    assert resolve_runs_dir(repo) == expected
    assert resolve_runs_dir(worktree) == expected
    assert FactoryConfig().resolve_runs_dir(worktree) == expected


def test_runs_dir_worktree_xdg_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: the default XDG bucket is shared by main repo, subdir, and worktree."""
    from acp_factory.config import resolve_runs_dir

    home = _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    worktree = _make_worktree(repo, tmp_path / "repo" / ".worktrees" / "issue-74")
    subdir = repo / "src"
    subdir.mkdir()

    expected = resolve_runs_dir(repo)
    assert expected.parent == (home / ".local" / "share" / "acp-factory" / "runs")
    assert re.fullmatch(r"repo-[0-9a-f]{12}", expected.name)
    assert resolve_runs_dir(subdir) == expected
    assert resolve_runs_dir(worktree) == expected


def test_runs_dir_config_relative_path_from_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: a repo-local config's relative runs_dir anchors at the main repo."""
    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    worktree = _make_worktree(repo, tmp_path / "repo" / ".worktrees" / "issue-74")
    (repo / ".factory").mkdir()
    (repo / ".factory" / "config.toml").write_text(
        'version = "1"\nruns_dir = "../external-runs"\n', encoding="utf-8"
    )

    main_config = FactoryConfig.from_file(repo / ".factory" / "config.toml")
    (worktree / ".factory").mkdir()
    (worktree / ".factory" / "config.toml").write_text(
        'version = "1"\nruns_dir = "../external-runs"\n', encoding="utf-8"
    )
    worktree_config = FactoryConfig.from_file(worktree / ".factory" / "config.toml")

    expected = (repo / "../external-runs").resolve()
    assert main_config.resolve_runs_dir(repo) == expected
    assert worktree_config.resolve_runs_dir(worktree) == expected


@pytest.mark.parametrize(
    "raw", [".factory/runs", "./factory-runs", ".", "src/nested-runs"]
)
def test_runs_dir_rejects_workspace_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """AC-1: relative runs_dir resolving inside the workspace is rejected."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")

    with pytest.raises(ValueError, match="outside the repository workspace"):
        resolve_runs_dir(repo, runs_dir=raw)


@pytest.mark.parametrize("raw", [".factory/runs", "./factory-runs", "."])
def test_runs_dir_rejects_env_inside_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """AC-1: FACTORY_RUNS_DIR resolving inside the workspace is rejected."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    monkeypatch.setenv("FACTORY_RUNS_DIR", raw)

    with pytest.raises(ValueError, match="FACTORY_RUNS_DIR"):
        resolve_runs_dir(repo)


def test_runs_dir_rejects_absolute_path_inside_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: an absolute path inside the workspace is rejected."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    inside = repo / "artifacts" / "runs"

    with pytest.raises(ValueError, match="outside the repository workspace"):
        resolve_runs_dir(repo, runs_dir=str(inside))


def test_runs_dir_rejects_main_repo_path_from_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: a path in the main repo is rejected even when called from a worktree."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    worktree = _make_worktree(repo, tmp_path / "repo" / ".worktrees" / "issue-287")
    inside_main = repo / ".factory" / "runs"

    with pytest.raises(ValueError, match="main repository root"):
        resolve_runs_dir(worktree, runs_dir=str(inside_main))

    monkeypatch.setenv("FACTORY_RUNS_DIR", ".factory/runs")
    with pytest.raises(ValueError, match="main repository root"):
        resolve_runs_dir(worktree)


def test_runs_dir_rejects_symlink_pointing_into_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: a symlink resolving into the workspace is rejected."""
    from acp_factory.config import resolve_runs_dir

    _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    inside = repo / ".factory" / "runs"
    inside.mkdir(parents=True)
    link = tmp_path / "link-to-inside"
    link.symlink_to(inside, target_is_directory=True)

    with pytest.raises(ValueError, match="outside the repository workspace"):
        resolve_runs_dir(repo, runs_dir=str(link))


@pytest.mark.parametrize(
    "raw",
    ["{abs}", "../external-runs", "~/external-runs"],
)
def test_runs_dir_accepts_external_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """AC-2: external absolute, parent-relative, and tilde paths remain valid."""
    from acp_factory.config import resolve_runs_dir

    home = _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")
    absolute = tmp_path / "runs"
    value = str(absolute) if raw == "{abs}" else raw
    expected = {
        "{abs}": absolute.resolve(),
        "../external-runs": (repo / "../external-runs").resolve(),
        "~/external-runs": (home / "external-runs").resolve(),
    }[raw]

    assert resolve_runs_dir(repo, runs_dir=value) == expected


def test_runs_dir_default_xdg_remains_external(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: the default unset XDG bucket continues to resolve outside the repo."""
    from acp_factory.config import resolve_runs_dir

    home = _isolate_runs_env(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path / "repo")

    result = resolve_runs_dir(repo)

    assert result.parent == (home / ".local" / "share" / "acp-factory" / "runs")
    assert not result.is_relative_to(repo)


def test_config_import_does_not_trigger_runner_cycle() -> None:
    """AC-4: importing acp_factory.config works in a fresh interpreter."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; "
            "from acp_factory.config import FactoryConfig, resolve_runs_dir; "
            "print(resolve_runs_dir(Path('.')))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "module_name",
    [
        "acp_factory.config.flows",
        "acp_factory.config.models",
        "acp_factory.config.profiles",
        "acp_factory.config.factory",
    ],
)
def test_config_submodules_import_in_fresh_interpreter(module_name: str) -> None:
    """Each config submodule imports cleanly without circular imports or runner."""
    code = (
        f"import importlib, sys; importlib.import_module({module_name!r}); "
        "assert 'acp_factory.runner' not in sys.modules, "
        "sorted(m for m in sys.modules if m.startswith('acp_factory.runner'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_patched_default_config_files_affect_discover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monkeypatching acp_factory.config.DEFAULT_CONFIG_FILES affects discover()."""
    import acp_factory.config as config_module

    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "custom.toml").write_text(
        'task = "from-patched-default-files"\n', encoding="utf-8"
    )
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_FILES", ("custom.toml",))

    cfg = FactoryConfig.discover(workspace, allow_user_defaults=False)

    assert cfg.task == "from-patched-default-files"


def test_patched_user_config_files_affect_discover_and_default_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monkeypatching acp_factory.config.USER_CONFIG_FILES affects discovery."""
    import acp_factory.config as config_module
    from acp_factory.config import _read_user_default_profile

    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    user_config = tmp_path / "user.toml"
    user_config.write_text('task = "from-patched-user-files"\n', encoding="utf-8")
    monkeypatch.setattr(config_module, "USER_CONFIG_FILES", (user_config,))

    cfg = FactoryConfig.discover(workspace, allow_user_defaults=True)
    assert cfg.task == "from-patched-user-files"

    profile_config = tmp_path / "profile.toml"
    profile_config.write_text('default_profile = "team"\n', encoding="utf-8")
    monkeypatch.setattr(config_module, "USER_CONFIG_FILES", (profile_config,))
    assert _read_user_default_profile() == "team"


def test_patched_user_fleet_files_affect_discover_fleet_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monkeypatching acp_factory.config.USER_FLEET_FILES affects fleet discovery."""
    import acp_factory.config as config_module
    from acp_factory.config import discover_fleet_config

    fleet_file = tmp_path / "fleet.toml"
    fleet_file.write_text(
        '[fleet]\nrepositories = { "owner/repo" = "/tmp/checkout" }\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "USER_FLEET_FILES", (fleet_file,))

    fleet = discover_fleet_config()

    assert fleet is not None
    assert fleet.repositories == {"owner/repo": "/tmp/checkout"}


def test_patched_user_profile_dirs_affect_find_profile_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monkeypatching acp_factory.config.USER_PROFILE_DIRS affects profile lookup."""
    import acp_factory.config as config_module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    profile_file = profile_dir / "team.toml"
    profile_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(config_module, "USER_PROFILE_DIRS", (profile_dir,))

    assert find_profile_file("team", workspace) == profile_file


def _resolved_branch_checks(branch: Any) -> list[CheckConfig]:
    """Narrow resolved branch checks to CheckConfig, asserting none remain raw strings."""
    checks = [check for check in branch.checks if isinstance(check, CheckConfig)]
    assert len(checks) == len(branch.checks), (
        "resolved branch checks must be CheckConfig"
    )
    return checks


def test_stage_branch_config_toml_and_yaml_parsing(tmp_path: Path) -> None:
    """AC-1: branch declarations parse from TOML and YAML with every supported key."""
    toml_file = tmp_path / "factory.toml"
    toml_file.write_text(
        """\
version = "1"

[stages.review]
model = "sonnet"

[[stages.review.branches]]
name = "code-reviewer"
persona = "agents/code-reviewer.agent.md"
skills = ["code-reviewer"]
instructions = ["quality.md"]
prompt = "Review code quality."
checks = ["validate-review"]
agent = "opencode"
model = "opus"
thought_level = "high"
timeout = 120
""",
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_file(toml_file)
    branches = cfg.stages["review"].branches
    assert len(branches) == 1
    branch = branches[0]
    assert branch.name == "code-reviewer"
    assert branch.persona == "agents/code-reviewer.agent.md"
    assert branch.skills == ["code-reviewer"]
    assert branch.instructions == ["quality.md"]
    assert branch.prompt == "Review code quality."
    assert branch.checks == ["validate-review"]
    assert branch.agent == "opencode"
    assert branch.model == "opus"
    assert branch.thought_level == "high"
    assert branch.timeout == 120

    yaml_file = tmp_path / "factory.yaml"
    yaml_file.write_text(
        """\
version: "1"
stages:
  review:
    model: sonnet
    branches:
      - name: security-auditor
        persona: agents/security-auditor.agent.md
        skills: [security-auditor]
        instructions: [security.md]
        prompt: Audit security boundaries.
        checks:
          - name: audit
            prompt: Confirm authz checks.
        agent: opencode
        model: opus
        thought_level: medium
        timeout: 240
""",
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_file(yaml_file)
    branches = cfg.stages["review"].branches
    assert len(branches) == 1
    branch = branches[0]
    assert branch.name == "security-auditor"
    assert branch.skills == ["security-auditor"]
    assert branch.instructions == ["security.md"]
    assert branch.prompt == "Audit security boundaries."
    assert isinstance(branch.checks[0], CheckConfig)
    assert branch.checks[0].name == "audit"
    assert branch.checks[0].prompt == "Confirm authz checks."
    assert branch.agent == "opencode"
    assert branch.model == "opus"
    assert branch.thought_level == "medium"
    assert branch.timeout == 240

    # A stage without branch declarations remains valid and defaults to none.
    assert StageConfig().branches == []
    assert FactoryConfig().branches == []


@pytest.mark.parametrize(
    "stage_payload",
    [
        {"branches": [{"name": ""}]},
        {"branches": [{"name": "   "}]},
        {"branches": [{"name": "dup"}, {"name": " dup "}]},
        {"branches": [{"name": "ok", "thought_level": "   "}]},
        {"branches": [{"name": "ok", "thought_level": 3}]},
        {"branches": [{"name": "ok", "timeout": 0}]},
        {"branches": [{"name": "ok", "timeout": -5}]},
    ],
)
def test_stage_branch_config_validation(stage_payload: dict[str, Any]) -> None:
    """AC-2: blank names, duplicates, bad thought levels, and bad timeouts are rejected."""
    with pytest.raises(ValidationError):
        StageConfig.model_validate(stage_payload)


def test_stage_branch_config_name_normalization() -> None:
    """AC-2: branch names are stripped, and distinct stripped names are allowed."""
    stage = StageConfig.model_validate(
        {"branches": [{"name": "  code-reviewer  "}, {"name": "security-auditor"}]}
    )
    assert [branch.name for branch in stage.branches] == [
        "code-reviewer",
        "security-auditor",
    ]


def test_resolve_stage_branch_inheritance_and_resolution(tmp_path: Path) -> None:
    """AC-3: resolve_stage inherits stage defaults and resolves prompts/checks per branch."""
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "security.md").write_text(
        "Audit security boundaries.", encoding="utf-8"
    )
    (tmp_path / "prompts" / "check.md").write_text(
        "Confirm authz checks.", encoding="utf-8"
    )
    cfg_file = tmp_path / "factory.toml"
    cfg_file.write_text(
        """\
version = "1"

[checks.validate-review]
cmd = "echo ok"

[stages.review]
model = "sonnet"
thought_level = "medium"
timeout = 300
skills = ["base-skill"]
instructions = ["base.md"]
prompt = "Review the change."

[[stages.review.branches]]
name = "code-reviewer"
prompt = "Review code quality."
checks = ["validate-review", "echo inline"]

[[stages.review.branches]]
name = "security-auditor"
skills = ["security-skill"]
instructions = ["security.md"]
prompt = "prompts/security.md"
thought_level = "high"
timeout = 450
checks = [{ name = "audit", prompt = "prompts/check.md" }]

[[stages.review.branches]]
name = "policy-auditor"
""",
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_file(cfg_file)
    resolved = cfg.resolve_stage("review", workspace=tmp_path)

    assert [branch.name for branch in resolved.branches] == [
        "code-reviewer",
        "security-auditor",
        "policy-auditor",
    ]

    reviewer = resolved.branches[0]
    assert reviewer.agent == "opencode"
    assert reviewer.model == "sonnet"
    assert reviewer.thought_level == "medium"
    assert reviewer.timeout == 300
    assert reviewer.persona is None
    assert reviewer.skills == ["base-skill"]
    assert reviewer.instructions == ["base.md"]
    assert reviewer.prompt == "Review code quality."
    reviewer_checks = _resolved_branch_checks(reviewer)
    assert [check.name for check in reviewer_checks] == [
        "validate-review",
        "echo inline",
    ]
    assert reviewer_checks[0].cmd == "echo ok"
    assert reviewer_checks[1].cmd == "echo inline"

    auditor = resolved.branches[1]
    assert auditor.model == "sonnet"
    assert auditor.thought_level == "high"
    assert auditor.timeout == 450
    assert auditor.skills == ["security-skill"]
    assert auditor.instructions == ["base.md", "security.md"]
    assert auditor.prompt == "Audit security boundaries."
    auditor_checks = _resolved_branch_checks(auditor)
    assert len(auditor_checks) == 1
    assert auditor_checks[0].name == "audit"
    assert auditor_checks[0].prompt == "Confirm authz checks."

    policy = resolved.branches[2]
    assert policy.skills == ["base-skill"]
    assert policy.instructions == ["base.md"]
    # An omitted branch prompt inherits the resolved stage prompt, not the task context.
    assert policy.prompt == "Review the change."
    assert policy.checks == []

    # The raw declaration stays untouched for later re-resolution.
    raw = cfg.stages["review"].branches[2]
    assert raw.prompt is None
    assert raw.skills == []
    assert raw.instructions == []


def test_resolve_repo_stage_branch_merge(tmp_path: Path) -> None:
    """AC-4: repo stage branches overlay central branches by name and add new ones."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text(
        """\
version = "1"

[checks.central-check]
cmd = "echo central"

[stages.review]
model = "sonnet"
thought_level = "medium"
timeout = 300
prompt = "Central review prompt."

[[stages.review.branches]]
name = "code-reviewer"
prompt = "Central code review."
skills = ["central-skill"]
instructions = ["central.md"]
checks = ["central-check"]
model = "opus"

[[stages.review.branches]]
name = "security-auditor"
prompt = "Central security review."
""",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / "prompts").mkdir()
    (repo / "prompts" / "repo-check.md").write_text(
        "Repo policy check.", encoding="utf-8"
    )
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"
instructions = ["org.md"]

[checks.repo-prompt]
prompt = "prompts/repo-check.md"

[stages.review]
instructions = ["repo-stage.md"]

[[stages.review.branches]]
name = "code-reviewer"
skills = ["repo-skill"]
instructions = ["repo-branch.md"]
checks = ["central-check"]

[[stages.review.branches]]
name = "accessibility-reviewer"
persona = "agents/a11y.agent.md"
instructions = ["a11y.md"]
checks = ["central-check", "repo-prompt"]
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(central_file)
    resolved = cfg.resolve_repo_stage("review", repo, workspace=tmp_path)

    assert [branch.name for branch in resolved.branches] == [
        "code-reviewer",
        "security-auditor",
        "accessibility-reviewer",
    ]

    reviewer = resolved.branches[0]
    # Central governance survives the repo overlay.
    assert reviewer.agent == "opencode"
    assert reviewer.model == "opus"
    assert reviewer.thought_level == "medium"
    assert reviewer.timeout == 300
    assert reviewer.persona is None
    assert reviewer.prompt == "Central code review."
    assert reviewer.skills == ["central-skill", "repo-skill"]
    assert reviewer.instructions == [
        "central.md",
        "org.md",
        "repo-stage.md",
        "repo-branch.md",
    ]
    # Repo checks replace the central check list and resolve against central names.
    reviewer_checks = _resolved_branch_checks(reviewer)
    assert [check.name for check in reviewer_checks] == ["central-check"]
    assert reviewer_checks[0].cmd == "echo central"

    auditor = resolved.branches[1]
    # Central branches without a repo overlay are preserved untouched.
    assert auditor.prompt == "Central security review."
    assert auditor.instructions == []

    a11y = resolved.branches[2]
    assert a11y.persona == "agents/a11y.agent.md"
    assert a11y.model == "sonnet"
    assert a11y.thought_level == "medium"
    assert a11y.timeout == 300
    assert a11y.prompt == "Central review prompt."
    assert a11y.instructions == ["org.md", "repo-stage.md", "a11y.md"]
    a11y_checks = _resolved_branch_checks(a11y)
    assert [check.name for check in a11y_checks] == ["central-check", "repo-prompt"]
    assert a11y_checks[1].prompt == "Repo policy check."


def test_resolve_repo_stage_without_branch_declarations(tmp_path: Path) -> None:
    """AC-4: central branches are preserved and repo instructions appended when no branches."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text(
        """\
version = "1"

[stages.review]
prompt = "Central review prompt."

[[stages.review.branches]]
name = "code-reviewer"
prompt = "Central code review."
instructions = ["central.md"]
""",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"
instructions = ["org.md"]

[stages.review]
instructions = ["repo-stage.md"]
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(central_file)
    resolved = cfg.resolve_repo_stage("review", repo, workspace=tmp_path)
    assert [branch.name for branch in resolved.branches] == ["code-reviewer"]
    branch = resolved.branches[0]
    assert branch.prompt == "Central code review."
    assert branch.instructions == ["central.md", "org.md", "repo-stage.md"]

    # A repo with only top-level instructions (no stage section) still layers them in.
    repo_without_stage = tmp_path / "repo-no-stage"
    (repo_without_stage / ".factory").mkdir(parents=True)
    (repo_without_stage / ".factory" / "config.toml").write_text(
        'version = "1"\ninstructions = ["org.md"]\n', encoding="utf-8"
    )
    resolved = cfg.resolve_repo_stage("review", repo_without_stage, workspace=tmp_path)
    assert resolved.branches[0].instructions == ["central.md", "org.md"]


def test_branch_concurrency_defaults_and_file_parsing(tmp_path: Path) -> None:
    """AC-1: branch_concurrency defaults to 1 and parses from TOML/YAML stages."""
    assert StageConfig().branch_concurrency == 1
    assert FactoryConfig().branch_concurrency == 1

    toml_file = tmp_path / "factory.toml"
    toml_file.write_text(
        """\
version = "1"

[stages.review]
read_only = true
branch_concurrency = 3
""",
        encoding="utf-8",
    )
    yaml_file = tmp_path / "factory.yaml"
    yaml_file.write_text(
        """\
version: "1"
stages:
  review:
    read_only: true
    branch_concurrency: 4
""",
        encoding="utf-8",
    )

    assert FactoryConfig.from_file(toml_file).stages["review"].branch_concurrency == 3
    assert FactoryConfig.from_file(yaml_file).stages["review"].branch_concurrency == 4


@pytest.mark.parametrize("value", [0, -1, True, False, 1.5, "2"])
def test_branch_concurrency_rejects_invalid_values(value: Any) -> None:
    """AC-2: values below 1 and non-integer/boolean values are rejected."""
    with pytest.raises(ValidationError):
        StageConfig(branch_concurrency=value)
    with pytest.raises(ValidationError):
        FactoryConfig(branch_concurrency=value)
    with pytest.raises(ValueError):
        FactoryConfig().with_overrides(branch_concurrency=value)


def test_resolve_stage_propagates_read_only_branch_concurrency() -> None:
    """AC-3: resolve_stage propagates branch concurrency for read-only stages."""
    inherited = FactoryConfig(
        agent=AgentConfig(read_only=True),
        stages={"review": StageConfig(branch_concurrency=2)},
    ).resolve_stage("review")
    assert inherited.branch_concurrency == 2
    assert inherited.agent.read_only is True

    explicit = FactoryConfig(
        stages={
            "review": StageConfig(
                read_only=True,
                branch_concurrency=3,
                branches=[{"name": "a"}, {"name": "b"}],
            )
        }
    ).resolve_stage("review")
    assert explicit.branch_concurrency == 3

    # Sequential execution remains the default for writable stages.
    default = FactoryConfig(stages={"build": StageConfig()}).resolve_stage("build")
    assert default.branch_concurrency == 1
    assert default.agent.read_only is False


@pytest.mark.parametrize("branches", [[], [{"name": "code-reviewer"}]])
def test_resolve_stage_rejects_concurrent_writable_branches(
    branches: list[dict[str, Any]],
) -> None:
    """AC-3: branch_concurrency > 1 is rejected when the resolved agent is writable."""
    cfg = FactoryConfig(
        stages={
            "build": StageConfig(
                read_only=False, branch_concurrency=2, branches=branches
            )
        }
    )
    with pytest.raises(ValueError, match=r"branch_concurrency.*read_only"):
        cfg.resolve_stage("build")


def test_resolve_repo_stage_branch_concurrency_governance(tmp_path: Path) -> None:
    """AC-4: central governance wins for centrally defined stages."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text(
        """\
version = "1"

[stages.review]
read_only = true
branch_concurrency = 2

[[stages.review.branches]]
name = "code-reviewer"
""",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.review]
branch_concurrency = 5

[[stages.review.branches]]
name = "code-reviewer"
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(central_file)
    resolved = cfg.resolve_repo_stage("review", repo, workspace=tmp_path)
    assert resolved.branch_concurrency == 2
    assert resolved.agent.read_only is True


def test_resolve_repo_stage_adopts_repo_only_branch_concurrency(
    tmp_path: Path,
) -> None:
    """AC-4: a repo-only stage propagates its own branch concurrency."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text('version = "1"\n', encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.review]
read_only = true
branch_concurrency = 3
""",
        encoding="utf-8",
    )

    resolved = FactoryConfig.from_file(central_file).resolve_repo_stage(
        "review", repo, workspace=tmp_path
    )
    assert resolved.branch_concurrency == 3
    assert resolved.agent.read_only is True


def test_resolve_repo_stage_rejects_writable_repo_only_concurrency(
    tmp_path: Path,
) -> None:
    """AC-4: concurrent repo-only stages are rejected when the fallback is writable."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text('version = "1"\n', encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.build]
branch_concurrency = 2
""",
        encoding="utf-8",
    )

    cfg = FactoryConfig.from_file(central_file)
    with pytest.raises(ValueError, match=r"branch_concurrency.*read_only"):
        cfg.resolve_repo_stage("build", repo, workspace=tmp_path)


def test_with_overrides_preserves_and_applies_branch_concurrency() -> None:
    """AC-5: overrides preserve, apply, and guard branch concurrency."""
    cfg = FactoryConfig(
        stages={"review": StageConfig(read_only=True, branch_concurrency=2)}
    )
    assert cfg.with_overrides(stage="review").branch_concurrency == 2
    assert (
        cfg.with_overrides(stage="review", branch_concurrency=3).branch_concurrency == 3
    )

    writable = FactoryConfig()
    assert (
        writable.with_overrides(read_only=True, branch_concurrency=2).branch_concurrency
        == 2
    )
    with pytest.raises(ValueError, match=r"branch_concurrency.*read_only"):
        writable.with_overrides(branch_concurrency=2)
    # Built-in review stage enforces require_clean_worktree=True, so
    # read_only=False with branch_concurrency=2 is permitted.
    assert cfg.with_overrides(stage="review", read_only=False).branch_concurrency == 2
    # A stage without require_clean_worktree still rejects read_only=False + concurrency > 1.
    custom = FactoryConfig(
        stages={
            "custom": StageConfig(
                read_only=True, require_clean_worktree=False, branch_concurrency=2
            )
        }
    )
    with pytest.raises(ValueError, match=r"branch_concurrency.*read_only"):
        custom.with_overrides(stage="custom", read_only=False)
    clean_custom = FactoryConfig(
        stages={
            "clean-custom": StageConfig(
                read_only=False, require_clean_worktree=True, branch_concurrency=2
            )
        }
    )
    assert clean_custom.resolve_stage("clean-custom").branch_concurrency == 2


def test_merge_agent_config_does_not_mutate_base() -> None:
    """The seam returns a deep copy and leaves the input agent untouched."""
    base = AgentConfig(
        name="base",
        command=["base-bin", "acp"],
        model="base-model",
        skills=["base-skill"],
        instructions=["base.md"],
    )

    merged = _merge_agent_config(
        base,
        name="override",
        command=["/opt/bin/new-bin", "--acp"],
        model="new-model",
        skills=["new-skill"],
        instructions=["extra.md"],
    )

    assert merged is not base
    assert merged.name == "override"
    assert merged.command == ["/opt/bin/new-bin", "--acp"]
    assert merged.model == "new-model"
    assert merged.skills == ["new-skill"]
    assert merged.instructions == ["base.md", "extra.md"]

    assert base.name == "base"
    assert base.command == ["base-bin", "acp"]
    assert base.model == "base-model"
    assert base.skills == ["base-skill"]
    assert base.instructions == ["base.md"]

    merged.skills.append("mutated")
    merged.instructions.append("mutated.md")
    assert base.skills == ["base-skill"]
    assert base.instructions == ["base.md"]


@pytest.mark.parametrize(
    ("name", "command", "expected_name", "expected_command"),
    [
        (None, None, "base", ["base-bin", "acp"]),
        ("explicit", None, "explicit", None),
        ("", None, "", None),
        (
            None,
            ["/usr/local/bin/kiro-cli", "acp"],
            "kiro-cli",
            ["/usr/local/bin/kiro-cli", "acp"],
        ),
        (
            "explicit",
            ["/usr/local/bin/kiro-cli"],
            "explicit",
            ["/usr/local/bin/kiro-cli"],
        ),
        ("explicit", "copilot acp", "explicit", ["copilot", "acp"]),
        (None, "  copilot   --acp  ", "copilot", ["copilot", "--acp"]),
        (None, [], "base", []),
        ("explicit", [], "explicit", []),
        (None, "", "base", []),
        (None, "   ", "base", []),
    ],
)
def test_merge_agent_config_name_command_precedence(
    name: str | None,
    command: list[str] | str | None,
    expected_name: str,
    expected_command: list[str] | None,
) -> None:
    """name clears inherited command; command derives the name only when unset."""
    base = AgentConfig(name="base", command=["base-bin", "acp"])

    merged = _merge_agent_config(base, name=name, command=command)

    assert merged.name == expected_name
    assert merged.command == expected_command


def test_merge_agent_config_scalar_precedence() -> None:
    """Non-None scalars override, None values inherit, and levels normalize."""
    base = AgentConfig(
        model="base-model",
        mode="base-mode",
        thought_level="low",
        read_only=False,
        persona="base.md",
        timeout=10,
    )

    inherited = _merge_agent_config(base)
    assert inherited.model == "base-model"
    assert inherited.mode == "base-mode"
    assert inherited.thought_level == "low"
    assert inherited.read_only is False
    assert inherited.persona == "base.md"
    assert inherited.timeout == 10

    overridden = _merge_agent_config(
        base,
        model="new-model",
        mode="new-mode",
        thought_level="  High  ",
        read_only=True,
        persona="new.md",
        timeout=20,
    )
    assert overridden.model == "new-model"
    assert overridden.mode == "new-mode"
    assert overridden.thought_level == "High"
    assert overridden.read_only is True
    assert overridden.persona == "new.md"
    assert overridden.timeout == 20


@pytest.mark.parametrize(
    "bad_value",
    ["", "   ", 1, 0, 1.5, True, False, ["low"], {"level": "low"}],
)
def test_merge_agent_config_rejects_invalid_thought_level(bad_value: Any) -> None:
    """Invalid thought levels are rejected explicitly rather than coerced."""
    with pytest.raises(ValueError, match="thought_level"):
        _merge_agent_config(AgentConfig(), thought_level=bad_value)


def test_merge_agent_config_skills_replace_and_append() -> None:
    """Empty skills inherit; non-empty replace or append-deduplicate per flag."""
    base = AgentConfig(skills=["a", "b"])

    assert _merge_agent_config(base).skills == ["a", "b"]
    assert _merge_agent_config(base, skills=[]).skills == ["a", "b"]
    assert _merge_agent_config(base, skills=["c", "d"]).skills == ["c", "d"]
    assert _merge_agent_config(
        base, skills=["b", "c", "a", "d"], append_skills=True
    ).skills == ["a", "b", "c", "d"]


def test_merge_agent_config_merges_instructions_in_order() -> None:
    """Instruction sources merge as leading, inherited, trailing, deduplicated."""
    base = AgentConfig(instructions=["base.md", "shared.md"])

    merged = _merge_agent_config(
        base,
        leading_instructions=["global.md", "shared.md"],
        instructions=["stage.md", "global.md"],
    )

    assert merged.instructions == ["global.md", "shared.md", "base.md", "stage.md"]
    assert _merge_agent_config(base).instructions == ["base.md", "shared.md"]


def test_merge_agent_config_discover_apm_resources_override_and_fallback() -> None:
    """A non-None override wins; the fallback fills only an unset inherited value."""
    base = AgentConfig(discover_apm_resources=None)

    assert (
        _merge_agent_config(base, discover_apm_resources=True).discover_apm_resources
        is True
    )
    assert (
        _merge_agent_config(
            base,
            inherit_discover_apm_resources=True,
            fallback_discover_apm_resources=False,
        ).discover_apm_resources
        is False
    )
    assert (
        _merge_agent_config(
            AgentConfig(discover_apm_resources=True),
            inherit_discover_apm_resources=True,
            fallback_discover_apm_resources=False,
        ).discover_apm_resources
        is True
    )
    assert (
        _merge_agent_config(
            base, fallback_discover_apm_resources=True
        ).discover_apm_resources
        is None
    )
    assert (
        _merge_agent_config(
            base,
            discover_apm_resources=False,
            inherit_discover_apm_resources=True,
            fallback_discover_apm_resources=True,
        ).discover_apm_resources
        is False
    )


def test_merge_agent_config_parity_across_resolvers(tmp_path: Path) -> None:
    """resolve_stage, resolve_repo_stage, and with_overrides delegate to the seam."""
    cfg = FactoryConfig(
        agent=AgentConfig(
            name="central",
            command=["central-bin", "acp"],
            model="central-model",
            mode="central-mode",
            thought_level="low",
            read_only=False,
            persona="central.md",
            skills=["central-a", "central-b"],
            instructions=["agent.md"],
            timeout=10,
        ),
        instructions=["global.md"],
        stages={
            "build": StageConfig(
                agent="stage-agent",
                model="stage-model",
                thought_level="  High  ",
                read_only=True,
                persona="stage.md",
                skills=["stage-a"],
                instructions=["stage.md"],
                discover_apm_resources=True,
                timeout=20,
            )
        },
    )
    stage = cfg.stages["build"]

    resolved = cfg.resolve_stage("build")
    expected_stage = _merge_agent_config(
        cfg.agent,
        name=stage.agent,
        command=stage.command,
        model=stage.model,
        mode=stage.mode,
        thought_level=stage.thought_level,
        read_only=stage.read_only,
        persona=stage.persona,
        skills=stage.skills,
        leading_instructions=cfg.instructions,
        instructions=stage.instructions,
        discover_apm_resources=stage.discover_apm_resources,
        inherit_discover_apm_resources=True,
        fallback_discover_apm_resources=cfg.discover_apm_resources,
        timeout=stage.timeout,
    )
    assert resolved.agent == expected_stage

    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"
instructions = ["org.md"]

[stages.build]
model = "repo-model"
read_only = true
skills = ["stage-a", "repo-skill"]
instructions = ["repo-stage.md"]
discover_apm_resources = false
""",
        encoding="utf-8",
    )
    repo_cfg = FactoryConfig.discover(repo, allow_user_defaults=False)
    repo_stage = repo_cfg.stages["build"]
    repo_resolved = cfg.resolve_repo_stage("build", repo)
    expected_repo = _merge_agent_config(
        resolved.agent,
        skills=repo_stage.skills,
        append_skills=True,
        instructions=[*repo_cfg.instructions, *repo_stage.instructions],
        discover_apm_resources=repo_stage.discover_apm_resources,
    )
    assert repo_resolved.agent == expected_repo
    # Central governance is preserved: repo overlays cannot change these fields.
    assert repo_resolved.agent.model == "stage-model"
    assert repo_resolved.agent.read_only is True
    assert repo_resolved.discover_apm_resources is False

    overridden = cfg.with_overrides(
        stage="build",
        agent_name="cli-agent",
        agent_command="cli-bin --acp",
        model="cli-model",
        mode="cli-mode",
        thought_level="  medium  ",
        read_only=False,
        persona="cli.md",
        skills=["cli-skill"],
        timeout=30,
    )
    expected_override = _merge_agent_config(
        resolved.agent,
        name="cli-agent",
        command="cli-bin --acp",
        model="cli-model",
        mode="cli-mode",
        thought_level="  medium  ",
        read_only=False,
        persona="cli.md",
        skills=["cli-skill"],
        timeout=30,
    )
    assert overridden.agent == expected_override


def test_base_branch_normalizes_and_survives_stage_resolution() -> None:
    """AC-1: base_branch is normalized and preserved across stage resolution."""
    cfg = FactoryConfig.model_validate(
        {"base_branch": "  develop  ", "stages": {"build": {}}}
    )

    assert cfg.base_branch == "develop"
    assert cfg.resolve_stage("build").base_branch == "develop"
    assert cfg.with_overrides().base_branch == "develop"
    assert cfg.with_overrides(stage="build").base_branch == "develop"
    assert FactoryConfig().base_branch is None
    assert FactoryConfig(base_branch="   ").base_branch is None


@pytest.mark.parametrize(
    "value",
    [
        "-develop",
        "dev elop",
        "develop\tx",
        " --help ",
        "x`y",
        "a;b",
        "$(id)",
        "main|cat",
        "main#comment",
    ],
)
def test_base_branch_rejects_unsafe_refs(value: str) -> None:
    """AC-1: option-like, whitespace, or shell/markdown metacharacter refs are rejected."""
    with pytest.raises(ValidationError, match="base_branch"):
        FactoryConfig(base_branch=value)


def test_resolve_repo_stage_overlays_base_branch_without_leaking(
    tmp_path: Path,
) -> None:
    """AC-1: a repo-local base_branch applies even without a stage section."""
    central = FactoryConfig.model_validate({"stages": {"build": {}}})
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        'version = "1"\nbase_branch = "develop"\n', encoding="utf-8"
    )

    resolved = central.resolve_repo_stage("build", repo, workspace=tmp_path)

    assert resolved.base_branch == "develop"
    assert central.base_branch is None

    sibling = tmp_path / "sibling"
    (sibling / ".factory").mkdir(parents=True)
    (sibling / ".factory" / "config.toml").write_text(
        'version = "1"\nbase_branch = "trunk"\n', encoding="utf-8"
    )
    assert (
        central.resolve_repo_stage("build", sibling, workspace=tmp_path).base_branch
        == "trunk"
    )


# ---------------------------------------------------------------------------
# Named config profiles (issue #231)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["work-copilot", "ci.fast_1", "Home_2"])
def test_profile_name_accepts_valid_identifiers(name: str) -> None:
    """AC-1: valid profile identifiers are accepted (and stripped)."""
    assert validate_profile_name(f"  {name}  ") == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "a/b",
        "a\\b",
        "..",
        "a..b",
        ".hidden",
        "-flag",
        "has space",
        "nul\x00byte",
    ],
)
def test_profile_name_rejects_unsafe_values(name: str) -> None:
    """AC-1: blank, traversal, separator, leading punctuation, and whitespace are rejected."""
    with pytest.raises(ValueError, match="profile name"):
        validate_profile_name(name)


def _write_repo_profile(workspace: Path, name: str, content: str) -> None:
    profiles = workspace / ".factory" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / f"{name}.toml").write_text(content, encoding="utf-8")


def test_profile_precedence_cli_env_user_repo_and_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: explicit --profile > FACTORY_PROFILE > user default_profile > repo default_profile."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\ndefault_profile = "repo"\n'
        '[agent]\nname = "base-agent"\nmodel = "base-model"\n',
        encoding="utf-8",
    )
    for name in ("cli", "env", "user", "repo"):
        _write_repo_profile(workspace, name, f'[agent]\nmodel = "{name}-model"\n')
    user_dir = home / ".acp-factory"
    user_dir.mkdir(parents=True)
    (user_dir / "config.toml").write_text(
        'version = "1"\ndefault_profile = "user"\n', encoding="utf-8"
    )

    monkeypatch.setenv("FACTORY_PROFILE", "env")
    assert FactoryConfig.discover(workspace, profile="cli").active_profile == "cli"
    assert FactoryConfig.discover(workspace, profile="cli").agent.model == "cli-model"
    assert FactoryConfig.discover(workspace).active_profile == "env"
    assert FactoryConfig.discover(workspace).agent.model == "env-model"

    monkeypatch.delenv("FACTORY_PROFILE")
    assert FactoryConfig.discover(workspace).active_profile == "user"
    assert FactoryConfig.discover(workspace).agent.model == "user-model"

    (user_dir / "config.toml").write_text('version = "1"\n', encoding="utf-8")
    assert FactoryConfig.discover(workspace).active_profile == "repo"
    assert FactoryConfig.discover(workspace).agent.model == "repo-model"

    monkeypatch.setenv("FACTORY_PROFILE", "")
    assert FactoryConfig.discover(workspace).active_profile == "repo"

    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n[agent]\nname = "base-agent"\n', encoding="utf-8"
    )
    monkeypatch.delenv("FACTORY_PROFILE")
    base = FactoryConfig.discover(workspace)
    assert base.active_profile is None
    assert base.agent.name == "base-agent"


def test_profile_precedence_rejects_invalid_selections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: invalid explicit/env values fail fast."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n', encoding="utf-8"
    )

    with pytest.raises(ValueError, match="profile name"):
        FactoryConfig.discover(workspace, profile="")
    monkeypatch.setenv("FACTORY_PROFILE", "   ")
    with pytest.raises(ValueError, match="profile name"):
        FactoryConfig.discover(workspace)

    assert resolve_profile_name("cli", "env", "user", "repo") == "cli"
    assert resolve_profile_name(None, "env", "user", "repo") == "env"
    assert resolve_profile_name(None, "", "user", "repo") == "user"
    assert resolve_profile_name(None, None, None, "repo") == "repo"
    assert resolve_profile_name(None, None, None, None) is None


def test_profile_precedence_allow_user_defaults_false_skips_user_global(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: fleet target discovery ignores user-global default_profile and profile dirs."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    user_dir = home / ".acp-factory"
    user_dir.mkdir(parents=True)
    (user_dir / "config.toml").write_text(
        'version = "1"\ndefault_profile = "machine"\n', encoding="utf-8"
    )
    profiles = home / ".config" / "acp-factory" / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "machine.toml").write_text(
        '[agent]\nname = "personal"\n', encoding="utf-8"
    )

    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\ndefault_profile = "repo"\n', encoding="utf-8"
    )
    _write_repo_profile(workspace, "repo", '[agent]\nname = "team-agent"\n')

    cfg = FactoryConfig.discover(workspace, allow_user_defaults=False)
    assert cfg.active_profile == "repo"
    assert cfg.agent.name == "team-agent"

    with pytest.raises(FileNotFoundError) as excinfo:
        FactoryConfig.discover(workspace, profile="machine", allow_user_defaults=False)
    assert ".config/acp-factory/profiles" not in str(excinfo.value)


def test_profile_precedence_allow_user_defaults_false_ignores_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: fleet target discovery ignores FACTORY_PROFILE (machine-local selector)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n[agent]\nname = "base-agent"\n', encoding="utf-8"
    )
    monkeypatch.setenv("FACTORY_PROFILE", "work-copilot")

    cfg = FactoryConfig.discover(workspace, allow_user_defaults=False)
    assert cfg.active_profile is None
    assert cfg.agent.name == "base-agent"


def test_profile_precedence_explicit_selection_skips_user_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: an explicit env/CLI profile does not parse unrelated user configs."""
    home = tmp_path / "home"
    user_dir = home / ".acp-factory"
    user_dir.mkdir(parents=True)
    (user_dir / "config.toml").write_text("not = [valid toml", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n', encoding="utf-8"
    )
    _write_repo_profile(workspace, "cli", '[agent]\nname = "cli-agent"\n')
    _write_repo_profile(workspace, "env", '[agent]\nname = "env-agent"\n')

    assert FactoryConfig.discover(workspace, profile="cli").active_profile == "cli"
    monkeypatch.setenv("FACTORY_PROFILE", "env")
    assert FactoryConfig.discover(workspace).active_profile == "env"


def test_profile_lookup_order_errors_and_invalid_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: repo-local beats user-global; unknown/malformed profiles fail fast with paths."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo_profile = workspace / ".factory" / "profiles" / "team.toml"
    _write_repo_profile(workspace, "team", '[agent]\nmodel = "repo-model"\n')
    xdg_profile = home / ".config" / "acp-factory" / "profiles" / "team.toml"
    xdg_profile.parent.mkdir(parents=True)
    xdg_profile.write_text('[agent]\nmodel = "xdg-model"\n', encoding="utf-8")
    legacy_profile = home / ".acp-factory" / "profiles" / "legacy.toml"
    legacy_profile.parent.mkdir(parents=True)
    legacy_profile.write_text('[agent]\nmodel = "legacy-model"\n', encoding="utf-8")

    assert find_profile_file("team", workspace) == repo_profile
    assert find_profile_file("legacy", workspace) == legacy_profile

    (home / ".config" / "acp-factory" / "profiles" / "both.toml").write_text(
        '[agent]\nmodel = "xdg"\n', encoding="utf-8"
    )
    (home / ".acp-factory" / "profiles" / "both.toml").write_text(
        '[agent]\nmodel = "legacy"\n', encoding="utf-8"
    )
    assert FactoryConfig.discover(workspace, profile="both").agent.model == "xdg"

    with pytest.raises(FileNotFoundError) as unknown:
        FactoryConfig.discover(workspace, profile="ghost")
    message = str(unknown.value)
    assert "ghost" in message
    assert str(workspace / ".factory" / "profiles" / "ghost.toml") in message
    assert ".config/acp-factory/profiles/ghost.toml" in message
    assert ".acp-factory/profiles/ghost.toml" in message
    assert message.index(workspace.as_posix()) < message.index(".config/acp-factory")

    bad_extra = workspace / ".factory" / "profiles" / "typo.toml"
    bad_extra.write_text("[agent]\nnot_a_field = true\n", encoding="utf-8")
    with pytest.raises(ValidationError) as extra_error:
        FactoryConfig.discover(workspace, profile="typo")
    assert str(bad_extra) in str(extra_error.value)

    bad_toml = workspace / ".factory" / "profiles" / "broken.toml"
    bad_toml.write_text("[agent\n", encoding="utf-8")
    with pytest.raises(ValueError) as toml_error:
        FactoryConfig.discover(workspace, profile="broken")
    assert str(bad_toml) in str(toml_error.value)


def test_profile_lookup_includes_linked_worktree_main_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: linked worktrees fall back to the main repository's .factory/profiles."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main_repo = _make_repo(tmp_path / "main-repo")
    _write_repo_profile(main_repo, "shared", '[agent]\nmodel = "shared-model"\n')
    worktree = tmp_path / "wt"
    _git(main_repo, "worktree", "add", "-q", "-b", "wt-branch", str(worktree))

    cfg = FactoryConfig.discover(worktree, profile="shared")
    assert cfg.active_profile == "shared"
    assert cfg.agent.model == "shared-model"


def test_profile_merge_sections_and_explicit_clearing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: overlay sections merge in order, omitted fields inherit, ""/[] clear."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "repo"
    (workspace / ".factory" / "profiles").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        """\
version = "1"
[agent]
name = "opencode"
model = "base-model"
mode = "build"
thought_level = "high"
persona = "personas/base.md"
skills = ["base-skill"]
timeout = 300

[stages.spec]
agent = "agy"
mode = "plan"
thought_level = "medium"
prompt = "prompts/spec.md"
skills = ["spec-skill"]
pre = ["echo prep"]
checks = ["old-check"]
env = { A = "1" }
branches = [{ name = "security", prompt = "review security" }]
branch_concurrency = 1

[stages.build]
agent = "opencode"
command = ["opencode", "acp"]
mode = "build"
checks = ["build-check"]
branch_concurrency = 1

[budget]
max_tokens_per_run = 1000
max_cost_usd = 5.0
max_turns = 3

[retry]
max_attempts = 4
keep_worktree_on_failure = true
max_output_lines = 80

[guardrails]
enabled = true
denied_commands = ["rm -rf"]
""",
        encoding="utf-8",
    )
    _write_repo_profile(
        workspace,
        "work-copilot",
        """\
[agent]
name = "copilot"
model = ""
mode = ""
thought_level = ""
persona = ""
skills = []
timeout = 120

[stage_defaults]
agent = "copilot"
mode = ""
thought_level = ""
read_only = false

[stages.spec]
mode = "plan"
skills = ["profile-spec-skill"]

[stages.review]
agent = "copilot"
branches = []
branch_concurrency = 1
checks = ["review-check"]
prompt = "prompts/review.md"

[stages.build]
agent = ""
command = "custom-agent --acp"

[budget]
max_tokens_per_run = 250000
max_turns = 8

[retry]
max_attempts = 2

[guardrails]
enabled = true
denied_commands = []
blocked_paths = ["secrets/"]
""",
    )

    cfg = FactoryConfig.discover(workspace, profile="work-copilot")
    assert cfg.active_profile == "work-copilot"
    assert cfg.config_dir == (workspace / ".factory").resolve()
    assert cfg.agent.name == "copilot"
    assert cfg.agent.command is None
    assert cfg.agent.model is None
    assert cfg.agent.mode is None
    assert cfg.agent.thought_level is None
    assert cfg.agent.persona is None
    assert cfg.agent.skills == []
    assert cfg.agent.timeout == 120

    spec = cfg.stages["spec"]
    assert spec.agent == "copilot"
    assert spec.mode == "plan"
    assert spec.thought_level is None
    assert spec.read_only is False
    assert spec.skills == ["profile-spec-skill"]
    assert spec.pre == ["echo prep"]
    assert spec.env == {"A": "1"}
    assert [b.name for b in spec.branches] == ["security"]

    build = cfg.stages["build"]
    assert build.agent is None
    assert build.command == ["custom-agent", "--acp"]
    assert build.mode is None
    assert build.read_only is False
    assert build.checks == ["build-check"]

    review = cfg.stages["review"]
    assert review.agent == "copilot"
    assert review.branches == []
    assert review.checks == ["review-check"]
    assert review.branch_concurrency == 1
    assert review.prompt == "prompts/review.md"

    assert cfg.budget.max_tokens_per_run == 250000
    assert cfg.budget.max_cost_usd == 5.0
    assert cfg.budget.max_turns == 8
    assert cfg.retry.max_attempts == 2
    assert cfg.retry.keep_worktree_on_failure is True
    assert cfg.retry.max_output_lines == 80
    assert cfg.guardrails.enabled is True
    assert cfg.guardrails.denied_commands == []
    assert cfg.guardrails.blocked_paths == ["secrets/"]

    resolved = cfg.resolve_stage("spec", workspace=workspace)
    assert resolved.active_profile == "work-copilot"
    assert resolved.agent.name == "copilot"
    overridden = cfg.with_overrides(
        stage="spec", agent_name="cli-agent", model="cli-model"
    )
    assert overridden.active_profile == "work-copilot"
    assert overridden.agent.name == "cli-agent"
    assert overridden.agent.model == "cli-model"


def test_guardrails_profile_config_rejects_allowed_paths() -> None:
    """Removed deprecated no-op field is rejected by GuardrailsProfileConfig."""
    with pytest.raises(ValidationError):
        GuardrailsProfileConfig.model_validate({"allowed_paths": ["/tmp/allowed"]})


def test_profile_merge_agent_command_derives_name_and_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: command overrides derive agent name or clear command; bad empties fail."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n[agent]\nname = "opencode"\ncommand = ["opencode", "acp"]\n',
        encoding="utf-8",
    )
    _write_repo_profile(workspace, "cmd", '[agent]\ncommand = "kiro-cli acp"\n')
    _write_repo_profile(workspace, "clear", '[agent]\ncommand = ""\n')
    _write_repo_profile(workspace, "bad-name", '[agent]\nname = ""\n')
    _write_repo_profile(workspace, "bad-level", '[agent]\nthought_level = "   "\n')

    cmd_cfg = FactoryConfig.discover(workspace, profile="cmd")
    assert cmd_cfg.agent.command == ["kiro-cli", "acp"]
    assert cmd_cfg.agent.name == "kiro-cli"

    clear_cfg = FactoryConfig.discover(workspace, profile="clear")
    assert clear_cfg.agent.command is None
    assert clear_cfg.agent.name == "opencode"

    with pytest.raises(ValueError, match=r"\[agent\]\.name"):
        FactoryConfig.discover(workspace, profile="bad-name")
    with pytest.raises(ValueError, match="thought_level"):
        FactoryConfig.discover(workspace, profile="bad-level")


def test_profile_merge_revalidates_stage_branches_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: merged stages re-run validation and env dicts merge/clear explicitly."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "repo"
    (workspace / ".factory" / "profiles").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        """\
version = "1"
[stages.review]
env = { KEEP = "1", OVERRIDE = "base" }
branches = [{ name = "a", prompt = "p" }]
""",
        encoding="utf-8",
    )
    _write_repo_profile(
        workspace,
        "merge-env",
        '[stages.review]\nenv = { OVERRIDE = "new", ADDED = "2" }\n',
    )
    _write_repo_profile(workspace, "clear-env", "[stages.review]\nenv = {}\n")
    _write_repo_profile(
        workspace,
        "dup-branches",
        '[stages.review]\nbranches = [{ name = "a", prompt = "p" }, { name = "a", prompt = "q" }]\n',
    )
    _write_repo_profile(workspace, "unknown", "[stages.review]\nnot_a_field = 1\n")

    merged = FactoryConfig.discover(workspace, profile="merge-env")
    assert merged.stages["review"].env == {
        "KEEP": "1",
        "OVERRIDE": "new",
        "ADDED": "2",
    }
    cleared = FactoryConfig.discover(workspace, profile="clear-env")
    assert cleared.stages["review"].env == {}
    with pytest.raises(ValidationError, match="Duplicate stage branch"):
        FactoryConfig.discover(workspace, profile="dup-branches")
    with pytest.raises(ValidationError):
        FactoryConfig.discover(workspace, profile="unknown")


def test_profile_cli_wiring_for_all_commands(tmp_path: Path) -> None:
    """AC-5: --profile is exposed on all six commands and forwarded by callers."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    runner = CliRunner()
    for command in ("run", "issue", "review", "next", "status", "audit"):
        result = runner.invoke(app, [command, "--help"])
        assert result.exit_code == 0
        assert "--profile" in result.output


def test_enable_fs_defaults_merge_and_resolution() -> None:
    """AC-1: enable_fs defaults, merges without mutation, and flows through overrides."""
    assert AgentConfig().enable_fs is True
    assert StageConfig().enable_fs is None

    base = AgentConfig(enable_fs=False)
    inherited = _merge_agent_config(base)
    assert inherited.enable_fs is False
    assert base.enable_fs is False

    enabled = _merge_agent_config(base, enable_fs=True)
    assert enabled.enable_fs is True
    assert base.enable_fs is False

    disabled = _merge_agent_config(AgentConfig(enable_fs=True), enable_fs=False)
    assert disabled.enable_fs is False

    inherited_stage = FactoryConfig(
        agent=AgentConfig(enable_fs=True),
        stages={"review": StageConfig()},
    ).resolve_stage("review")
    assert inherited_stage.agent.enable_fs is True

    disabled_stage = FactoryConfig(
        agent=AgentConfig(enable_fs=True),
        stages={"review": StageConfig(enable_fs=False)},
    ).resolve_stage("review")
    assert disabled_stage.agent.enable_fs is False

    reenabled_stage = FactoryConfig(
        agent=AgentConfig(enable_fs=False),
        stages={"review": StageConfig(enable_fs=True)},
    ).resolve_stage("review")
    assert reenabled_stage.agent.enable_fs is True

    base_cfg = FactoryConfig(agent=AgentConfig(enable_fs=False))
    assert base_cfg.with_overrides().agent.enable_fs is False
    assert base_cfg.with_overrides(enable_fs=True).agent.enable_fs is True
    assert base_cfg.agent.enable_fs is False
    assert (
        FactoryConfig(agent=AgentConfig(enable_fs=True))
        .with_overrides(enable_fs=False)
        .agent.enable_fs
        is False
    )


@pytest.mark.parametrize("bad_value", ["maybe", ["true"], {"enabled": True}])
def test_enable_fs_rejects_uncoercible_values(bad_value: Any) -> None:
    """AC-1: values Pydantic cannot coerce to bool fail validation."""
    with pytest.raises(ValidationError):
        AgentConfig(enable_fs=bad_value)
    with pytest.raises(ValidationError):
        StageConfig(enable_fs=bad_value)


def test_resolve_repo_stage_preserves_central_enable_fs(tmp_path: Path) -> None:
    """AC-1: repo-local stage overlays cannot override central enable_fs."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text(
        """\
version = "1"

[stages.review]
enable_fs = false
""",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.review]
enable_fs = true
""",
        encoding="utf-8",
    )

    resolved = FactoryConfig.from_file(central_file).resolve_repo_stage(
        "review", repo, workspace=tmp_path
    )
    assert resolved.agent.enable_fs is False


def test_profile_overlays_enable_fs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: named profiles overlay enable_fs in agent, defaults, and stages."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        """\
version = "1"

[agent]
name = "opencode"
enable_fs = false

[stages.spec]
enable_fs = true

[stages.build]
enable_fs = false

[stages.review]
enable_fs = false
""",
        encoding="utf-8",
    )
    _write_repo_profile(
        workspace,
        "fs",
        """\
[agent]
enable_fs = true

[stage_defaults]
enable_fs = false

[stages.build]
enable_fs = true
""",
    )
    _write_repo_profile(workspace, "inherit-fs", '[agent]\nmodel = "profile-model"\n')
    _write_repo_profile(workspace, "bad-fs", '[agent]\nenable_fs = "maybe"\n')

    cfg = FactoryConfig.discover(workspace, profile="fs")
    assert cfg.agent.enable_fs is True
    assert cfg.stages["spec"].enable_fs is False
    assert cfg.stages["build"].enable_fs is True
    assert cfg.stages["review"].enable_fs is False

    inherited = FactoryConfig.discover(workspace, profile="inherit-fs")
    assert inherited.agent.enable_fs is False
    assert inherited.stages["spec"].enable_fs is True
    assert inherited.stages["build"].enable_fs is False
    assert inherited.stages["review"].enable_fs is False

    with pytest.raises(ValidationError):
        FactoryConfig.discover(workspace, profile="bad-fs")


def test_suppress_reads_defaults_merge_and_resolution() -> None:
    """AC-1: suppress_reads defaults, merges without mutation, and resolves precedence."""
    assert AgentConfig().suppress_reads is False
    assert StageConfig().suppress_reads is None
    assert StageBranchConfig(name="r").suppress_reads is None

    base = AgentConfig(suppress_reads=True)
    inherited = _merge_agent_config(base)
    assert inherited.suppress_reads is True
    assert base.suppress_reads is True

    overridden = _merge_agent_config(base, suppress_reads=False)
    assert overridden.suppress_reads is False
    assert base.suppress_reads is True

    enabled = _merge_agent_config(
        AgentConfig(suppress_reads=False), suppress_reads=True
    )
    assert enabled.suppress_reads is True

    inherited_stage = FactoryConfig(
        agent=AgentConfig(suppress_reads=True),
        stages={"review": StageConfig()},
    ).resolve_stage("review")
    assert inherited_stage.agent.suppress_reads is True

    disabled_stage = FactoryConfig(
        agent=AgentConfig(suppress_reads=True),
        stages={"review": StageConfig(suppress_reads=False)},
    ).resolve_stage("review")
    assert disabled_stage.agent.suppress_reads is False

    reenabled_stage = FactoryConfig(
        agent=AgentConfig(suppress_reads=False),
        stages={"review": StageConfig(suppress_reads=True)},
    ).resolve_stage("review")
    assert reenabled_stage.agent.suppress_reads is True

    branch_cfg = FactoryConfig(
        agent=AgentConfig(suppress_reads=True),
        stages={
            "review": StageConfig(
                suppress_reads=False,
                branches=[
                    StageBranchConfig(name="inherit"),
                    StageBranchConfig(name="enabled", suppress_reads=True),
                    StageBranchConfig(name="disabled", suppress_reads=False),
                ],
            )
        },
    )
    resolved = branch_cfg.resolve_stage("review")
    assert resolved.agent.suppress_reads is False
    branches = {branch.name: branch for branch in resolved.branches}
    assert branches["inherit"].suppress_reads is False
    assert branches["enabled"].suppress_reads is True
    assert branches["disabled"].suppress_reads is False
    assert branch_cfg.stages["review"].branches[0].suppress_reads is None

    assert _branch_agent_config(resolved, branches["inherit"]).suppress_reads is False
    assert _branch_agent_config(resolved, branches["enabled"]).suppress_reads is True
    assert _branch_agent_config(resolved, branches["disabled"]).suppress_reads is False


def test_suppress_reads_with_overrides_propagates_to_branches() -> None:
    """AC-1: with_overrides applies CLI overrides to agent and resolved branch copies."""
    base_cfg = FactoryConfig(agent=AgentConfig(suppress_reads=False))
    assert base_cfg.with_overrides().agent.suppress_reads is False
    assert base_cfg.with_overrides(suppress_reads=True).agent.suppress_reads is True
    assert base_cfg.agent.suppress_reads is False
    assert (
        FactoryConfig(agent=AgentConfig(suppress_reads=True))
        .with_overrides(suppress_reads=False)
        .agent.suppress_reads
        is False
    )

    branched = FactoryConfig(
        agent=AgentConfig(suppress_reads=False),
        stages={
            "review": StageConfig(
                suppress_reads=False,
                branches=[
                    StageBranchConfig(name="inherit"),
                    StageBranchConfig(name="enabled", suppress_reads=True),
                ],
            )
        },
    )
    inherited = branched.with_overrides(stage="review")
    assert inherited.agent.suppress_reads is False
    assert [branch.suppress_reads for branch in inherited.branches] == [False, True]

    forced = branched.with_overrides(stage="review", suppress_reads=True)
    assert forced.agent.suppress_reads is True
    assert [branch.suppress_reads for branch in forced.branches] == [True, True]

    disabled = FactoryConfig(
        agent=AgentConfig(suppress_reads=True),
        stages={
            "review": StageConfig(
                suppress_reads=True,
                branches=[StageBranchConfig(name="b", suppress_reads=True)],
            )
        },
    ).with_overrides(stage="review", suppress_reads=False)
    assert disabled.agent.suppress_reads is False
    assert disabled.branches[0].suppress_reads is False
    assert branched.stages["review"].branches[0].suppress_reads is None


@pytest.mark.parametrize("bad_value", ["maybe", ["true"], {"enabled": True}])
def test_suppress_reads_rejects_uncoercible_values(bad_value: Any) -> None:
    """AC-1: values Pydantic cannot coerce to bool fail validation."""
    with pytest.raises(ValidationError):
        AgentConfig(suppress_reads=bad_value)
    with pytest.raises(ValidationError):
        StageConfig(suppress_reads=bad_value)
    with pytest.raises(ValidationError):
        StageBranchConfig(name="r", suppress_reads=bad_value)
    with pytest.raises(ValidationError):
        AgentProfileConfig(suppress_reads=bad_value)
    with pytest.raises(ValidationError):
        StageProfileConfig(suppress_reads=bad_value)


def test_resolve_repo_stage_preserves_central_suppress_reads(tmp_path: Path) -> None:
    """AC-2: repo-local stage overlays cannot override central suppress_reads."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text(
        """\
version = "1"

[stages.review]
suppress_reads = false
""",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.review]
suppress_reads = true
""",
        encoding="utf-8",
    )

    resolved = FactoryConfig.from_file(central_file).resolve_repo_stage(
        "review", repo, workspace=tmp_path
    )
    assert resolved.agent.suppress_reads is False


def test_resolve_repo_stage_repo_only_branches_inherit_suppress_reads(
    tmp_path: Path,
) -> None:
    """AC-2: repo-only branches inherit resolved central suppress_reads unless explicit."""
    central_file = tmp_path / "factory.toml"
    central_file.write_text(
        """\
version = "1"

[agent]
suppress_reads = true

[stages.review]
suppress_reads = true
""",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.review]
suppress_reads = false

[[stages.review.branches]]
name = "inherit"

[[stages.review.branches]]
name = "explicit"
suppress_reads = false
""",
        encoding="utf-8",
    )

    resolved = FactoryConfig.from_file(central_file).resolve_repo_stage(
        "review", repo, workspace=tmp_path
    )
    branches = {branch.name: branch for branch in resolved.branches}
    assert resolved.agent.suppress_reads is True
    assert branches["inherit"].suppress_reads is True
    assert branches["explicit"].suppress_reads is False


def test_profile_overlays_suppress_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: named profiles overlay suppress_reads in agent, defaults, and stages."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        """\
version = "1"

[agent]
name = "opencode"
suppress_reads = false

[stages.spec]
suppress_reads = true

[stages.build]
suppress_reads = false

[stages.review]
suppress_reads = false
""",
        encoding="utf-8",
    )
    _write_repo_profile(
        workspace,
        "reads",
        """\
[agent]
suppress_reads = true

[stage_defaults]
suppress_reads = false

[stages.build]
suppress_reads = true
""",
    )
    _write_repo_profile(
        workspace, "inherit-reads", '[agent]\nmodel = "profile-model"\n'
    )
    _write_repo_profile(workspace, "bad-reads", '[agent]\nsuppress_reads = "maybe"\n')

    cfg = FactoryConfig.discover(workspace, profile="reads")
    assert cfg.agent.suppress_reads is True
    assert cfg.stages["spec"].suppress_reads is False
    assert cfg.stages["build"].suppress_reads is True
    assert cfg.stages["review"].suppress_reads is False

    inherited = FactoryConfig.discover(workspace, profile="inherit-reads")
    assert inherited.agent.suppress_reads is False
    assert inherited.stages["spec"].suppress_reads is True
    assert inherited.stages["build"].suppress_reads is False
    assert inherited.stages["review"].suppress_reads is False

    with pytest.raises(ValidationError):
        FactoryConfig.discover(workspace, profile="bad-reads")


def test_guardrails_nudges_defaults_toml_and_profile_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: nudges defaults true, loads from TOML, and honors profile overlays."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert GuardrailsConfig().nudges is True

    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n\n[guardrails]\nnudges = false\n', encoding="utf-8"
    )
    assert FactoryConfig.discover(workspace).guardrails.nudges is False
    _write_repo_profile(workspace, "inherit", '[agent]\nname = "opencode"\n')
    _write_repo_profile(workspace, "enable", "[guardrails]\nnudges = true\n")
    assert (
        FactoryConfig.discover(workspace, profile="inherit").guardrails.nudges is False
    )
    assert FactoryConfig.discover(workspace, profile="enable").guardrails.nudges is True

    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n\n[guardrails]\nenabled = true\n', encoding="utf-8"
    )
    _write_repo_profile(workspace, "disable", "[guardrails]\nnudges = false\n")
    assert FactoryConfig.discover(workspace).guardrails.nudges is True
    assert (
        FactoryConfig.discover(workspace, profile="disable").guardrails.nudges is False
    )


def test_blast_radius_config_defaults_and_stage_resolution() -> None:
    """AC-1: blast-radius fields default off and resolve from the active stage."""
    assert StageConfig().max_changed_files is None
    assert StageConfig().max_diff_lines is None
    assert StageConfig().diff_ignore_patterns == []
    assert FactoryConfig().max_changed_files is None
    assert FactoryConfig().max_diff_lines is None
    assert FactoryConfig().diff_ignore_patterns == []

    cfg = FactoryConfig(
        stages={
            "build": StageConfig(
                max_changed_files=15,
                max_diff_lines=500,
                diff_ignore_patterns=["*.snap", "docs/generated/*"],
            ),
            "review": StageConfig(require_clean_worktree=True),
        }
    )
    resolved = cfg.resolve_stage("build")
    assert resolved.max_changed_files == 15
    assert resolved.max_diff_lines == 500
    assert resolved.diff_ignore_patterns == ["*.snap", "docs/generated/*"]

    review = cfg.resolve_stage("review")
    assert review.max_changed_files is None
    assert review.max_diff_lines is None
    assert review.diff_ignore_patterns == []


@pytest.mark.parametrize("field", ["max_changed_files", "max_diff_lines"])
@pytest.mark.parametrize("bad", [0, -1, -100, True, False, "10", 1.5])
def test_blast_radius_thresholds_reject_invalid_values(field: str, bad: Any) -> None:
    """AC-1: zero, negative, boolean, and non-integer thresholds are rejected."""
    with pytest.raises(ValidationError):
        StageConfig.model_validate({field: bad})
    with pytest.raises(ValidationError):
        StageProfileConfig.model_validate({field: bad})
    with pytest.raises(ValidationError):
        FactoryConfig.model_validate({field: bad})
    with pytest.raises(ValidationError):
        FactoryConfig.model_validate({"stages": {"build": {field: bad}}})


def test_blast_radius_profile_overlay_and_repo_stage(tmp_path: Path) -> None:
    """AC-1: profile overlays and repo stages propagate blast-radius settings."""
    cfg = FactoryConfig(
        stages={
            "build": StageConfig(
                max_changed_files=10,
                max_diff_lines=100,
                diff_ignore_patterns=["*.snap"],
            )
        }
    )
    profile = ProfileConfig.model_validate(
        {
            "stage_defaults": {
                "max_changed_files": 20,
                "max_diff_lines": 200,
                "diff_ignore_patterns": ["*.log"],
            },
            "stages": {
                "build": {
                    "max_diff_lines": 300,
                    "diff_ignore_patterns": ["docs/*", "*.log"],
                }
            },
        }
    )
    profiled = cfg.with_profile(profile, name="tight")
    stage = profiled.stages["build"]
    assert stage.max_changed_files == 20
    assert stage.max_diff_lines == 300
    assert stage.diff_ignore_patterns == ["docs/*", "*.log"]

    resolved = profiled.resolve_stage("build")
    assert resolved.max_changed_files == 20
    assert resolved.max_diff_lines == 300
    assert resolved.diff_ignore_patterns == ["docs/*", "*.log"]

    repo = tmp_path / "repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """\
version = "1"

[stages.build]
max_changed_files = 7
diff_ignore_patterns = ["*.snap", "docs/*"]
""",
        encoding="utf-8",
    )
    resolved_repo = profiled.resolve_repo_stage("build", repo)
    assert resolved_repo.max_changed_files == 7
    assert resolved_repo.max_diff_lines == 300
    assert resolved_repo.diff_ignore_patterns == ["docs/*", "*.log", "*.snap"]


def test_context_command_config_defaults_and_valid_bounds() -> None:
    """ContextCommandConfig defaults max_chars/timeout to None and accepts positive ints."""
    from acp_factory.config import ContextCommandConfig

    minimal = ContextCommandConfig(cmd="echo hi")
    assert minimal.max_chars is None
    assert minimal.timeout is None

    configured = ContextCommandConfig(cmd="echo hi", max_chars=120, timeout=15)
    assert configured.max_chars == 120
    assert configured.timeout == 15


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_chars", 0),
        ("max_chars", -1),
        ("timeout", 0),
        ("timeout", -5),
    ],
)
def test_context_command_config_rejects_non_positive_fields(
    field: str, value: int
) -> None:
    """ContextCommandConfig rejects max_chars/timeout <= 0."""
    from acp_factory.config import ContextCommandConfig

    with pytest.raises(ValidationError):
        ContextCommandConfig.model_validate({"cmd": "echo hi", field: value})


@pytest.mark.parametrize("value", [3600, 1])
def test_context_command_config_accepts_timeout_within_bounds(value: int) -> None:
    """ContextCommandConfig accepts timeout in [1, 3600]."""
    from acp_factory.config import ContextCommandConfig

    cfg = ContextCommandConfig.model_validate({"cmd": "echo hi", "timeout": value})
    assert cfg.timeout == value


def test_context_command_config_rejects_timeout_above_upper_bound() -> None:
    """ContextCommandConfig rejects timeout > 3600."""
    from acp_factory.config import ContextCommandConfig

    with pytest.raises(ValidationError):
        ContextCommandConfig.model_validate({"cmd": "echo hi", "timeout": 3601})


def test_context_command_config_parses_from_toml_stage() -> None:
    """TOML stage parsing keeps string entries and parses structured max_chars/timeout."""
    from acp_factory.config import ContextCommandConfig

    raw = tomllib.loads(
        """\
version = "1"
task = "Inspect"

[[stages.review.context_commands]]
name = "Outlines"
cmd = "printf 'A'"
max_chars = 120
timeout = 15

[[stages.review.context_commands]]
cmd = "echo plain"
"""
    )
    cfg = FactoryConfig.model_validate(raw)
    commands = cfg.stages["review"].context_commands
    assert len(commands) == 2
    first, second = commands
    assert isinstance(first, ContextCommandConfig)
    assert first.max_chars == 120
    assert first.timeout == 15
    assert isinstance(second, ContextCommandConfig)
    assert second.max_chars is None
    assert second.timeout is None


# ---------------------------------------------------------------------------
# Sandbox CLI overrides
# ---------------------------------------------------------------------------


def test_sandbox_override_applies_and_appends_paths() -> None:
    """AC-1: sandbox overrides replace backend/image and append/merge mount paths."""
    from acp_factory.config import SandboxConfig

    base = FactoryConfig(
        sandbox=SandboxConfig(
            backend="none",
            image="base:img",
            extra_ro_paths=["/base/ro", "~/.shared"],
            extra_rw_paths=["/base/rw"],
        )
    )

    updated = base.with_overrides(
        sandbox_backend="podman",
        sandbox_image="  localhost/rust-sandbox:arch  ",
        sandbox_ro_paths=[
            "~/.rustup",
            "$HOME/.cargo/bin",
            "/base/ro",
            "~/.rustup",
            "  /opt/go  ",
        ],
        sandbox_rw_paths=["/var/tmp/work", "/base/rw"],
    )

    assert updated.sandbox.backend == "podman"
    assert updated.sandbox.image == "localhost/rust-sandbox:arch"
    assert updated.sandbox.extra_ro_paths == [
        "/base/ro",
        "~/.shared",
        "~/.rustup",
        "$HOME/.cargo/bin",
        "/opt/go",
    ]
    assert updated.sandbox.extra_rw_paths == ["/base/rw", "/var/tmp/work"]
    # Base config is never mutated by overrides.
    assert base.sandbox.backend == "none"
    assert base.sandbox.image == "base:img"
    assert base.sandbox.extra_ro_paths == ["/base/ro", "~/.shared"]


def test_sandbox_override_preserves_image_when_only_backend_changes() -> None:
    """AC-1: image overrides alone do not switch backend; backend switch keeps image."""
    from acp_factory.config import SandboxConfig

    base = FactoryConfig(sandbox=SandboxConfig(backend="none", extra_ro_paths=["/a"]))

    image_only = base.with_overrides(sandbox_image="localhost/dev:ubi10")
    assert image_only.sandbox.backend == "none"
    assert image_only.sandbox.image == "localhost/dev:ubi10"

    podman = base.with_overrides(
        sandbox_backend="podman", sandbox_image="localhost/dev:ubi10"
    )
    switched = podman.with_overrides(sandbox_backend="bwrap")
    assert switched.sandbox.backend == "bwrap"
    assert switched.sandbox.image == "localhost/dev:ubi10"

    disabled = podman.with_overrides(sandbox_backend="none")
    assert disabled.sandbox.backend == "none"

    # No overrides preserves the sandbox untouched.
    assert base.with_overrides().sandbox == base.sandbox


def test_sandbox_override_applies_after_profile_resolution(
    tmp_path: Path,
) -> None:
    """AC-1: CLI overrides win over --profile and append onto profile-resolved paths."""
    workspace = tmp_path / "repo"
    factory_dir = workspace / ".factory"
    profiles_dir = factory_dir / "profiles"
    profiles_dir.mkdir(parents=True)
    (factory_dir / "config.toml").write_text(
        """\
version = "1"

[sandbox]
backend = "bwrap"
extra_ro_paths = ["/base/ro"]
extra_rw_paths = ["/base/rw"]
""",
        encoding="utf-8",
    )
    (profiles_dir / "podman.toml").write_text(
        """\
[sandbox]
backend = "podman"
image = "localhost/base:ubi10"
extra_ro_paths = ["/profile/ro"]
""",
        encoding="utf-8",
    )

    resolved = FactoryConfig.discover(workspace, profile="podman")
    assert resolved.sandbox.backend == "podman"
    assert resolved.sandbox.extra_ro_paths == ["/profile/ro"]

    updated = resolved.with_overrides(
        sandbox_backend="none",
        sandbox_ro_paths=["~/.rustup"],
        sandbox_rw_paths=["/cli/rw"],
    )
    assert updated.sandbox.backend == "none"
    assert updated.sandbox.image == "localhost/base:ubi10"
    assert updated.sandbox.extra_ro_paths == ["/profile/ro", "~/.rustup"]
    assert updated.sandbox.extra_rw_paths == ["/base/rw", "/cli/rw"]


def test_sandbox_override_validation_rejects_invalid_values() -> None:
    """AC-2: missing podman image, invalid backend, and blank values fail explicitly."""
    from typing import cast

    from acp_factory.config import SandboxBackend, SandboxConfig

    base = FactoryConfig(sandbox=SandboxConfig(backend="none"))
    with pytest.raises(ValueError, match=r"sandbox\.image"):
        base.with_overrides(sandbox_backend="podman")

    with pytest.raises(ValueError):
        base.with_overrides(sandbox_backend=cast(SandboxBackend, "docker"))

    blank_overrides: list[dict[str, Any]] = [
        {"sandbox_image": ""},
        {"sandbox_image": "   "},
        {"sandbox_ro_paths": [""]},
        {"sandbox_ro_paths": ["  "]},
        {"sandbox_ro_paths": ["/ok", "   "]},
        {"sandbox_rw_paths": [""]},
        {"sandbox_rw_paths": ["\t\n"]},
    ]
    for kwargs in blank_overrides:
        with pytest.raises(ValueError, match="empty"):
            base.with_overrides(**kwargs)

    # Switching off podman succeeds even without a fresh image flag.
    podman = FactoryConfig(
        sandbox=SandboxConfig(backend="podman", image="localhost/base:ubi10")
    )
    assert podman.with_overrides(sandbox_backend="none").sandbox.backend == "none"
    assert podman.with_overrides(sandbox_backend="bwrap").sandbox.backend == "bwrap"


def test_cli_sandbox_flags_help_and_forwarding(tmp_path: Path) -> None:
    """AC-3: all agent-spawning commands expose and forward sandbox flags."""
    from unittest.mock import AsyncMock, patch

    from typer.testing import CliRunner

    from acp_factory.cli import app
    from acp_factory.runner.orchestrator import FactoryRunOutcome
    from acp_factory.task import TaskContext

    runner = CliRunner()

    for command in ("run", "issue", "next", "review", "audit"):
        help_res = runner.invoke(app, [command, "--help"])
        assert help_res.exit_code == 0, help_res.output
        plain_help = re.sub(r"\x1b\[[0-9;]*m", "", help_res.output)
        for flag in ("--sandbox ", "--sandbox-image", "--sandbox-ro", "--sandbox-rw"):
            assert flag in plain_help, (command, flag)

    bad_res = runner.invoke(app, ["audit", "--sandbox", "docker"])
    assert bad_res.exit_code != 0

    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.0,
    )
    sandbox_kwargs = {
        "sandbox_backend": "bwrap",
        "sandbox_image": "localhost/dev:ubi10",
        "sandbox_ro_paths": ["~/.rustup", "~/.cargo/bin"],
        "sandbox_rw_paths": ["/var/tmp/work"],
    }
    sandbox_args = [
        "--sandbox",
        "bwrap",
        "--sandbox-image",
        "localhost/dev:ubi10",
        "--sandbox-ro",
        "~/.rustup",
        "--sandbox-ro",
        "~/.cargo/bin",
        "--sandbox-rw",
        "/var/tmp/work",
    ]

    # run
    base_cfg = FactoryConfig(
        task="task",
        sandbox=__import__(
            "acp_factory.config", fromlist=["SandboxConfig"]
        ).SandboxConfig(backend="none", extra_ro_paths=["/base/ro"]),
    )
    with (
        patch("acp_factory.config.FactoryConfig.discover", return_value=base_cfg),
        patch("acp_factory.cli.run_factory", new_callable=AsyncMock) as mock_run,
    ):
        mock_run.return_value = outcome
        res = runner.invoke(
            app, ["run", "--offline", "--workspace", str(tmp_path), *sandbox_args]
        )
    assert res.exit_code == 0, res.output
    called_cfg = mock_run.call_args.args[0]
    assert called_cfg.sandbox.backend == "bwrap"
    assert called_cfg.sandbox.image == "localhost/dev:ubi10"
    assert called_cfg.sandbox.extra_ro_paths == [
        "/base/ro",
        "~/.rustup",
        "~/.cargo/bin",
    ]
    assert called_cfg.sandbox.extra_rw_paths == ["/var/tmp/work"]

    # issue
    mock_issue = AsyncMock(return_value=outcome)
    with patch("acp_factory.cli.run_issue_stage", new=mock_issue):
        res = runner.invoke(
            app, ["issue", "5", "--workspace", str(tmp_path), *sandbox_args]
        )
    assert res.exit_code == 0, res.output
    issue_call = mock_issue.await_args
    assert issue_call is not None
    for key, value in sandbox_kwargs.items():
        assert issue_call.kwargs[key] == value

    # next (single-repo)
    task = TaskContext(issue_number=11, title="Task", labels=["factory:spec"])
    mock_next_issue = AsyncMock(return_value=outcome)
    with (
        patch(
            "acp_factory.cli.list_actionable_issues",
            new=AsyncMock(return_value=[task]),
        ),
        patch("acp_factory.cli.run_issue_stage", new=mock_next_issue),
    ):
        res = runner.invoke(app, ["next", "--workspace", str(tmp_path), *sandbox_args])
    assert res.exit_code == 0, res.output
    next_issue_call = mock_next_issue.await_args
    assert next_issue_call is not None
    for key, value in sandbox_kwargs.items():
        assert next_issue_call.kwargs[key] == value

    # next (fleet)
    fleet_cfg = FactoryConfig.model_validate(
        {"fleet": {"repositories": {"acme/repo": str(tmp_path)}}}
    )
    with (
        patch("acp_factory.cli.FactoryConfig.discover", return_value=fleet_cfg),
        patch(
            "acp_factory.runner.loop.run_fleet_next", new_callable=AsyncMock
        ) as mock_fleet,
    ):
        mock_fleet.return_value = []
        res = runner.invoke(app, ["next", "--fleet", *sandbox_args])
    assert res.exit_code == 0, res.output
    fleet_base_cfg = mock_fleet.call_args.args[0]
    assert fleet_base_cfg.sandbox.backend == "bwrap"
    assert fleet_base_cfg.sandbox.image == "localhost/dev:ubi10"
    assert fleet_base_cfg.sandbox.extra_ro_paths == ["~/.rustup", "~/.cargo/bin"]
    assert fleet_base_cfg.sandbox.extra_rw_paths == ["/var/tmp/work"]

    # review
    mock_review = AsyncMock(return_value=outcome)
    with patch("acp_factory.cli.run_branch_review", new=mock_review):
        res = runner.invoke(
            app, ["review", "--workspace", str(tmp_path), *sandbox_args]
        )
    assert res.exit_code == 0, res.output
    review_call = mock_review.await_args
    assert review_call is not None
    for key, value in sandbox_kwargs.items():
        assert review_call.kwargs[key] == value

    # audit
    from acp_factory.audit import AuditReport

    ok_report = AuditReport(workspace=str(tmp_path))
    with patch("acp_factory.cli.run_audit", return_value=ok_report) as mock_audit:
        res = runner.invoke(
            app,
            ["audit", "--workspace", str(tmp_path), "--json", *sandbox_args],
        )
    assert res.exit_code == 0, res.output
    for key, value in sandbox_kwargs.items():
        assert mock_audit.call_args.kwargs[key] == value


@pytest.mark.asyncio
async def test_sandbox_override_issue_stage_applies_before_fetch(
    tmp_path: Path,
) -> None:
    """AC-3: run_issue_stage applies sandbox overrides onto the discovered base cfg."""
    from unittest.mock import AsyncMock, patch

    from acp_factory.runner.loop import run_issue_stage
    from acp_factory.runner.orchestrator import FactoryRunOutcome
    from acp_factory.task import TaskContext

    task = TaskContext(issue_number=7, title="Task", labels=["factory:spec"])
    outcome = FactoryRunOutcome(
        succeeded=True,
        exit_code=0,
        attempts_used=1,
        total_duration_seconds=0.0,
        last_response_text="## Behavior\nReturn 200 OK.\nSTATUS: SPEC_READY",
    )
    with (
        patch("acp_factory.runner.loop.fetch_issue", new=AsyncMock(return_value=task)),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=outcome),
        ) as mock_run_factory,
        patch("acp_factory.runner.loop.update_issue_factory_block", new=AsyncMock()),
        patch("acp_factory.runner.loop.transition_issue_label", new=AsyncMock()),
    ):
        await run_issue_stage(
            tmp_path,
            7,
            offline=True,
            sandbox_backend="bwrap",
            sandbox_image="localhost/dev:ubi10",
            sandbox_ro_paths=["~/.rustup"],
            sandbox_rw_paths=["/var/tmp/work"],
        )

    called_cfg = mock_run_factory.call_args.args[0]
    assert called_cfg.sandbox.backend == "bwrap"
    assert called_cfg.sandbox.image == "localhost/dev:ubi10"
    assert called_cfg.sandbox.extra_ro_paths == ["~/.rustup"]
    assert called_cfg.sandbox.extra_rw_paths == ["/var/tmp/work"]


@pytest.mark.asyncio
async def test_sandbox_override_branch_review_applies_before_factory(
    tmp_path: Path,
) -> None:
    """AC-3: run_branch_review applies sandbox overrides onto the discovered base cfg."""
    from unittest.mock import AsyncMock, patch

    from acp_factory.config import SandboxConfig
    from acp_factory.runner.loop import run_branch_review
    from acp_factory.runner.orchestrator import FactoryRunOutcome

    base_cfg = FactoryConfig(
        task="base",
        sandbox=SandboxConfig(backend="none", extra_ro_paths=["/base/ro"]),
    )
    outcome = FactoryRunOutcome(
        succeeded=False,
        exit_code=1,
        attempts_used=0,
        total_duration_seconds=0.0,
    )
    with (
        patch(
            "acp_factory.runner.loop.FactoryConfig.discover",
            return_value=base_cfg,
        ),
        patch(
            "acp_factory.runner.loop.run_factory",
            new=AsyncMock(return_value=outcome),
        ) as mock_run_factory,
        patch(
            "acp_factory.runner.integrity.get_head_sha",
            new=AsyncMock(return_value="abc1234"),
        ),
        patch(
            "acp_factory.runner.integrity.is_worktree_clean",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "acp_factory.runner.worktree._run_git",
            new=AsyncMock(return_value=(0, "subject", "")),
        ),
    ):
        await run_branch_review(
            tmp_path,
            branch="feature",
            description="fix",
            offline=True,
            sandbox_backend="bwrap",
            sandbox_image="localhost/dev:ubi10",
            sandbox_ro_paths=["~/.rustup"],
            sandbox_rw_paths=["/var/tmp/work"],
        )

    called_cfg = mock_run_factory.call_args.args[0]
    assert called_cfg.sandbox.backend == "bwrap"
    assert called_cfg.sandbox.image == "localhost/dev:ubi10"
    assert called_cfg.sandbox.extra_ro_paths == ["/base/ro", "~/.rustup"]
    assert called_cfg.sandbox.extra_rw_paths == ["/var/tmp/work"]
    # Discovered base config is never mutated in place.
    assert base_cfg.sandbox.backend == "none"
    assert base_cfg.sandbox.extra_ro_paths == ["/base/ro"]


def test_load_workers_and_named_sandboxes_yaml_and_toml(tmp_path: Path) -> None:
    """AC-1: workers and named sandboxes load identically from YAML and TOML."""
    toml_text = """\
version = "1"

[agent]
name = "base"

[sandboxes.python-ubi10]
backend = "podman"
image = "ubi10-python:latest"
network = "none"
extra_ro_paths = ["/etc/pki"]

[workers.architect]
agent = "agy"
command = "agy acp --flag"
mode = "plan"
model = "gemini-4-neon"
thought_level = "medium"
read_only = true
enable_fs = false
suppress_reads = true
discover_apm_resources = false
persona = "agents/architect.agent.md"
skills = ["spec-writer"]
instructions = ["docs/arch.md"]
timeout = 120
thought_max_chars = 500
env = { A = "1" }
strip_env = ["SECRET"]
keep_env = ["HTTPS_PROXY"]
sandbox = "python-ubi10"

[stages.spec]
worker = "architect"
"""
    yaml_text = """\
version: "1"
agent:
  name: base
sandboxes:
  python-ubi10:
    backend: podman
    image: ubi10-python:latest
    network: none
    extra_ro_paths:
      - /etc/pki
workers:
  architect:
    agent: agy
    command: agy acp --flag
    mode: plan
    model: gemini-4-neon
    thought_level: medium
    read_only: true
    enable_fs: false
    suppress_reads: true
    discover_apm_resources: false
    persona: agents/architect.agent.md
    skills:
      - spec-writer
    instructions:
      - docs/arch.md
    timeout: 120
    thought_max_chars: 500
    env:
      A: "1"
    strip_env:
      - SECRET
    keep_env:
      - HTTPS_PROXY
    sandbox: python-ubi10
stages:
  spec:
    worker: architect
"""
    toml_path = tmp_path / "config.toml"
    yaml_path = tmp_path / "config.yaml"
    toml_path.write_text(toml_text, encoding="utf-8")
    yaml_path.write_text(yaml_text, encoding="utf-8")

    toml_cfg = FactoryConfig.from_file(toml_path)
    yaml_cfg = FactoryConfig.from_file(yaml_path)

    assert toml_cfg.workers == yaml_cfg.workers
    assert toml_cfg.sandboxes == yaml_cfg.sandboxes
    worker = toml_cfg.workers["architect"]
    assert worker.agent == "agy"
    assert worker.command == ["agy", "acp", "--flag"]
    assert worker.model == "gemini-4-neon"
    assert worker.mode == "plan"
    assert worker.thought_level == "medium"
    assert worker.read_only is True
    assert worker.enable_fs is False
    assert worker.suppress_reads is True
    assert worker.discover_apm_resources is False
    assert worker.persona == "agents/architect.agent.md"
    assert worker.skills == ["spec-writer"]
    assert worker.instructions == ["docs/arch.md"]
    assert worker.timeout == 120
    assert worker.thought_max_chars == 500
    assert worker.env == {"A": "1"}
    assert worker.strip_env == ["SECRET"]
    assert worker.keep_env == ["HTTPS_PROXY"]
    assert worker.sandbox == "python-ubi10"
    assert toml_cfg.sandboxes["python-ubi10"].backend == "podman"
    assert toml_cfg.sandboxes["python-ubi10"].image == "ubi10-python:latest"
    assert toml_cfg.sandboxes["python-ubi10"].network == "none"
    assert toml_cfg.sandboxes["python-ubi10"].extra_ro_paths == ["/etc/pki"]
    assert toml_cfg.stages["spec"].worker == "architect"

    # Backwards compatibility: configs without the new maps default to empty.
    default_cfg = FactoryConfig()
    assert default_cfg.workers == {}
    assert default_cfg.sandboxes == {}


def test_named_sandbox_validates_backend_requirements(tmp_path: Path) -> None:
    """AC-1: named sandboxes retain full SandboxConfig validation."""
    path = tmp_path / "config.toml"
    path.write_text(
        'version = "1"\n[sandboxes.broken]\nbackend = "podman"\n', encoding="utf-8"
    )
    with pytest.raises(ValidationError, match=r"sandbox\.image"):
        FactoryConfig.from_file(path)


def test_unknown_worker_and_unknown_sandbox_references_fail_fast() -> None:
    """AC-2: unknown references fail with source, invalid name, and available names."""
    with pytest.raises(
        ValueError,
        match=(
            r"Stage 'spec' references unknown worker 'missing'\. "
            r"Available workers: architect"
        ),
    ):
        FactoryConfig(
            workers={"architect": WorkerConfig(agent="agy")},
            stages={"spec": StageConfig(worker="missing")},
        )

    with pytest.raises(
        ValueError,
        match=(
            r"Worker 'architect' references unknown sandbox 'missing'\. "
            r"Available sandboxes: none"
        ),
    ):
        FactoryConfig(workers={"architect": WorkerConfig(sandbox="missing")})

    with pytest.raises(
        ValueError,
        match=(
            r"Stage 'build' references unknown sandbox 'nope'\. "
            r"Available sandboxes: base"
        ),
    ):
        FactoryConfig(
            sandboxes={"base": SandboxConfig(backend="bwrap")},
            stages={"build": StageConfig(sandbox="nope")},
        )

    with pytest.raises(
        ValueError,
        match=(
            r"Stage 'review' branch 'security' references unknown worker 'ghost'\. "
            r"Available workers: none"
        ),
    ):
        FactoryConfig(
            stages={
                "review": StageConfig(
                    branches=[
                        StageBranchConfig(name="security", worker="ghost"),
                    ]
                )
            }
        )


def test_unknown_worker_and_unknown_sandbox_via_profile_fail_fast() -> None:
    """AC-2: profile overlays cannot introduce dangling references."""
    base = FactoryConfig(
        workers={"architect": WorkerConfig(agent="agy")},
        stages={"spec": StageConfig(worker="architect")},
    )
    bad_worker_profile = ProfileConfig.model_validate(
        {"stages": {"spec": {"worker": "missing"}}}
    )
    with pytest.raises(ValueError, match="Available workers: architect"):
        base.with_profile(bad_worker_profile, name="bad-worker")

    bad_sandbox_profile = ProfileConfig.model_validate(
        {"workers": {"architect": {"sandbox": "missing"}}}
    )
    with pytest.raises(ValueError, match="Available sandboxes: none"):
        base.with_profile(bad_sandbox_profile, name="bad-sandbox")


def test_blank_worker_and_sandbox_references_rejected_and_trimmed() -> None:
    """AC-2: blank references are rejected; valid references are trimmed."""
    with pytest.raises(ValidationError):
        WorkerConfig(sandbox="   ")
    with pytest.raises(ValidationError):
        StageConfig(worker="")
    with pytest.raises(ValidationError):
        StageConfig(sandbox="\t")
    with pytest.raises(ValidationError):
        StageBranchConfig(name="sec", worker=" ")

    assert WorkerConfig(sandbox=" python-ubi10 ").sandbox == "python-ubi10"
    assert StageConfig(worker=" architect ").worker == "architect"
    assert StageConfig(sandbox=" base ").sandbox == "base"
    assert StageBranchConfig(name="sec", worker=" reviewer ").worker == "reviewer"


def test_worker_precedence_resolution_and_cli_overrides() -> None:
    """AC-3: defaults -> worker (and sandbox) -> stage -> CLI overrides."""
    base = FactoryConfig(
        instructions=["top-inst.md"],
        discover_apm_resources=True,
        thought_max_chars=100,
        env={"TOP": "1", "SHARED": "top"},
        strip_env=["TOP_STRIP", "DUP"],
        keep_env=["TOP_KEEP"],
        agent=AgentConfig(
            name="base-agent",
            model="base-model",
            mode="base-mode",
            thought_level="low",
            read_only=True,
            enable_fs=True,
            suppress_reads=False,
            persona="base-persona.md",
            skills=["base-skill"],
            instructions=["base-inst.md"],
            timeout=300,
        ),
        sandboxes={
            "python-ubi10": SandboxConfig(backend="bwrap", extra_ro_paths=["/ro-base"]),
            "other-sb": SandboxConfig(backend="podman", image="other:latest"),
        },
        workers={
            "architect": WorkerConfig(
                agent="worker-agent",
                model="worker-model",
                mode="plan",
                thought_level="high",
                read_only=True,
                enable_fs=False,
                suppress_reads=True,
                discover_apm_resources=False,
                persona="worker-persona.md",
                skills=["worker-skill"],
                instructions=["worker-inst.md"],
                timeout=120,
                thought_max_chars=50,
                env={"WORKER": "1", "SHARED": "worker"},
                strip_env=["WORKER_STRIP", "DUP"],
                keep_env=["WORKER_KEEP"],
                sandbox="python-ubi10",
            )
        },
        stages={
            "spec": StageConfig(
                worker="architect",
                model="stage-model",
                persona="stage-persona.md",
                skills=["stage-skill"],
                instructions=["stage-inst.md"],
                env={"STAGE": "1", "SHARED": "stage"},
                strip_env=["STAGE_STRIP", "DUP"],
                keep_env=["STAGE_KEEP"],
                thought_max_chars=25,
            ),
            "build": StageConfig(
                worker="architect",
                mode="build",
                sandbox="other-sb",
                discover_apm_resources=True,
            ),
        },
    )

    spec = base.resolve_stage("spec")
    assert spec.agent.name == "worker-agent"
    assert spec.agent.model == "stage-model"
    assert spec.agent.mode == "plan"
    assert spec.agent.thought_level == "high"
    assert spec.agent.read_only is True
    assert spec.agent.enable_fs is False
    assert spec.agent.suppress_reads is True
    assert spec.agent.persona == "stage-persona.md"
    assert spec.agent.skills == ["stage-skill"]
    assert spec.agent.instructions == [
        "top-inst.md",
        "base-inst.md",
        "worker-inst.md",
        "stage-inst.md",
    ]
    assert spec.agent.timeout == 120
    assert spec.discover_apm_resources is False
    assert spec.agent.discover_apm_resources is False
    assert spec.thought_max_chars == 25
    assert spec.env == {
        "TOP": "1",
        "SHARED": "stage",
        "WORKER": "1",
        "STAGE": "1",
    }
    assert spec.strip_env == [
        "TOP_STRIP",
        "DUP",
        "WORKER_STRIP",
        "STAGE_STRIP",
    ]
    assert spec.keep_env == ["TOP_KEEP", "WORKER_KEEP", "STAGE_KEEP"]
    assert spec.sandbox.backend == "bwrap"
    assert spec.sandbox.extra_ro_paths == ["/ro-base"]

    build = base.resolve_stage("build")
    assert build.agent.mode == "build"
    assert build.agent.model == "worker-model"
    assert build.discover_apm_resources is True
    assert build.agent.discover_apm_resources is True
    assert build.sandbox.backend == "podman"
    assert build.sandbox.image == "other:latest"

    # Resolution never mutates the base config.
    assert base.workers["architect"].model == "worker-model"
    assert base.stages["spec"].model == "stage-model"

    cli = base.with_overrides(
        stage="spec",
        agent_name="cli-agent",
        model="cli-model",
        read_only=False,
        sandbox_backend="podman",
        sandbox_image="cli:latest",
    )
    assert cli.agent.name == "cli-agent"
    assert cli.agent.model == "cli-model"
    assert cli.agent.read_only is False
    assert cli.sandbox.backend == "podman"
    assert cli.sandbox.image == "cli:latest"


def test_worker_precedence_inherits_sandbox_and_empty_skills() -> None:
    """AC-3: workers inherit top-level sandbox/skills when unset or empty."""
    cfg = FactoryConfig(
        sandbox=SandboxConfig(backend="bwrap"),
        agent=AgentConfig(skills=["agent-skill"]),
        workers={
            "empty": WorkerConfig(skills=[], sandbox=None),
        },
        stages={"spec": StageConfig(worker="empty")},
    )
    resolved = cfg.resolve_stage("spec")
    assert resolved.agent.skills == ["agent-skill"]
    assert resolved.sandbox.backend == "bwrap"

    # No worker configured behaves like the legacy resolve_stage path.
    legacy = FactoryConfig(
        agent=AgentConfig(name="legacy"),
        stages={"spec": StageConfig(model="stage-model")},
    ).resolve_stage("spec")
    assert legacy.agent.name == "legacy"
    assert legacy.agent.model == "stage-model"


def test_worker_profile_overlays_and_clears_inherited_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: profile workers/sandboxes overlay and stage clears suppress workers."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "repo"
    (workspace / ".factory" / "profiles").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        """\
version = "1"

[sandbox]
backend = "bwrap"

[sandboxes.python-ubi10]
backend = "bwrap"
extra_ro_paths = ["/base-ro"]

[workers.architect]
agent = "worker-agent"
command = ["base-agent", "acp"]
model = "worker-model"
mode = "plan"
thought_level = "high"
persona = "worker-persona.md"
skills = ["worker-skill"]
instructions = ["worker-inst.md"]
env = { W = "1" }
strip_env = ["W_STRIP"]
keep_env = ["W_KEEP"]
sandbox = "python-ubi10"

[workers.reviewer]
agent = "review-agent"
model = "review-model"

[stages.spec]
worker = "architect"
model = "stage-model"
""",
        encoding="utf-8",
    )
    _write_repo_profile(
        workspace,
        "work-copilot",
        """\
[workers.architect]
model = "profile-worker-model"
mode = ""

[sandbox]
backend = "podman"
image = "shared-image:1"

[sandboxes.python-ubi10]
network = "none"

[stage_defaults]
model = ""
mode = ""
thought_level = ""
persona = ""
skills = []
instructions = []
env = {}
strip_env = []
keep_env = []
sandbox = ""
""",
    )
    _write_repo_profile(
        workspace,
        "switch-worker",
        """\
[stages.spec]
worker = "reviewer"
""",
    )
    _write_repo_profile(
        workspace,
        "clear-worker",
        """\
[stages.spec]
worker = ""
""",
    )
    _write_repo_profile(
        workspace,
        "command-worker",
        """\
[workers.architect]
command = "custom-acp --stdio"
""",
    )

    cfg = FactoryConfig.discover(workspace, profile="work-copilot")
    assert cfg.sandboxes["python-ubi10"].backend == "podman"
    assert cfg.sandboxes["python-ubi10"].image == "shared-image:1"
    assert cfg.sandboxes["python-ubi10"].network == "none"
    assert cfg.sandboxes["python-ubi10"].extra_ro_paths == ["/base-ro"]
    assert cfg.workers["architect"].model == "profile-worker-model"
    assert cfg.workers["architect"].mode is None
    assert cfg.workers["architect"].command == ["base-agent", "acp"]

    resolved = cfg.resolve_stage("spec")
    assert resolved.agent.name == "worker-agent"
    assert resolved.agent.model is None
    assert resolved.agent.mode is None
    assert resolved.agent.thought_level is None
    assert resolved.agent.persona is None
    assert resolved.agent.skills == []
    assert resolved.agent.instructions == []
    assert resolved.env == {}
    assert resolved.strip_env == []
    assert resolved.keep_env == []
    assert resolved.sandbox.backend == "podman"
    assert resolved.sandbox.image == "shared-image:1"
    assert resolved.sandbox.extra_ro_paths == []

    switched = FactoryConfig.discover(workspace, profile="switch-worker")
    switched_resolved = switched.resolve_stage("spec")
    assert switched_resolved.agent.name == "review-agent"
    assert switched_resolved.agent.model == "stage-model"

    cleared = FactoryConfig.discover(workspace, profile="clear-worker")
    cleared_resolved = cleared.resolve_stage("spec")
    assert cleared_resolved.agent.name == "opencode"
    assert cleared_resolved.agent.model == "stage-model"

    commanded = FactoryConfig.discover(workspace, profile="command-worker")
    assert commanded.workers["architect"].command == ["custom-acp", "--stdio"]
    assert commanded.workers["architect"].agent is None
    commanded_resolved = commanded.resolve_stage("spec")
    assert commanded_resolved.agent.name == "custom-acp"
    assert commanded_resolved.agent.command == ["custom-acp", "--stdio"]


def test_worker_profile_can_create_and_clear_worker_and_sandbox_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: profiles can introduce workers/sandboxes and clear sandbox refs."""
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "repo"
    (workspace / ".factory" / "profiles").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        """\
version = "1"
[agent]
name = "base-default"
[sandbox]
backend = "bwrap"
[sandboxes.base-sb]
backend = "bwrap"
[workers.w]
agent = "worker-agent"
sandbox = "base-sb"
[stages.spec]
worker = "w"
""",
        encoding="utf-8",
    )
    _write_repo_profile(
        workspace,
        "new-worker",
        """\
[sandboxes.new-sb]
backend = "bwrap"

[workers.new-worker]
agent = "new-agent"
sandbox = "new-sb"

[stages.spec]
worker = "new-worker"
""",
    )
    _write_repo_profile(
        workspace,
        "clear-sandbox",
        """\
[workers.w]
sandbox = ""
""",
    )

    profile = ProfileConfig.from_file(
        workspace / ".factory" / "profiles" / "new-worker.toml"
    )
    assert "new-sb" in profile.sandboxes
    assert isinstance(profile.workers["new-worker"], WorkerProfileConfig)
    assert profile.workers["new-worker"].sandbox == "new-sb"

    created = FactoryConfig.discover(workspace, profile="new-worker")
    created_resolved = created.resolve_stage("spec")
    assert created_resolved.agent.name == "new-agent"
    assert created_resolved.sandbox.backend == "bwrap"

    cleared = FactoryConfig.discover(workspace, profile="clear-sandbox")
    cleared_resolved = cleared.resolve_stage("spec")
    assert cleared.workers["w"].sandbox is None
    assert cleared_resolved.agent.name == "worker-agent"
    assert cleared_resolved.sandbox.backend == "bwrap"


def test_branch_worker_resolution_and_concurrency() -> None:
    """AC-4: branch workers resolve agent fields, overrides win, concurrency checked."""
    cfg = FactoryConfig(
        workers={
            "reviewer": WorkerConfig(
                agent="worker-agent",
                command=["custom-agent", "acp"],
                mode="plan",
                model="worker-model",
                thought_level="high",
                read_only=True,
                enable_fs=False,
                suppress_reads=True,
                discover_apm_resources=False,
                persona="worker-persona.md",
                skills=["worker-skill"],
                instructions=["worker-inst.md"],
                timeout=111,
            )
        },
        stages={
            "review": StageConfig(
                agent="stage-agent",
                model="stage-model",
                thought_level="low",
                suppress_reads=False,
                persona="stage-persona.md",
                skills=["stage-skill"],
                instructions=["stage-inst.md"],
                timeout=300,
                branches=[
                    StageBranchConfig(name="inherit", worker="reviewer"),
                    StageBranchConfig(
                        name="override",
                        worker="reviewer",
                        agent="explicit-agent",
                        model="explicit-model",
                        thought_level="low",
                        timeout=45,
                        suppress_reads=False,
                        persona="explicit-persona.md",
                        skills=["explicit-skill"],
                        instructions=["explicit-inst.md"],
                    ),
                ],
            )
        },
    )
    resolved = cfg.resolve_stage("review")
    branches = {branch.name: branch for branch in resolved.branches}

    inherit = branches["inherit"]
    assert inherit.agent == "worker-agent"
    assert inherit.model == "worker-model"
    assert inherit.thought_level == "high"
    assert inherit.timeout == 111
    assert inherit.suppress_reads is True
    assert inherit.persona == "worker-persona.md"
    assert inherit.skills == ["worker-skill"]
    assert inherit.instructions == [
        "stage-inst.md",
        "worker-inst.md",
    ]

    override = branches["override"]
    assert override.agent == "explicit-agent"
    assert override.model == "explicit-model"
    assert override.thought_level == "low"
    assert override.timeout == 45
    assert override.suppress_reads is False
    assert override.persona == "explicit-persona.md"
    assert override.skills == ["explicit-skill"]
    assert override.instructions[-1] == "explicit-inst.md"

    inherit_agent = _branch_agent_config(resolved, inherit)
    assert inherit_agent.name == "worker-agent"
    assert inherit_agent.command == ["custom-agent", "acp"]
    assert inherit_agent.mode == "plan"
    assert inherit_agent.read_only is True
    assert inherit_agent.enable_fs is False
    assert inherit_agent.discover_apm_resources is False
    assert inherit_agent.model == "worker-model"
    assert inherit_agent.persona == "worker-persona.md"
    assert inherit_agent.skills == ["worker-skill"]

    override_agent = _branch_agent_config(resolved, override)
    assert override_agent.name == "explicit-agent"
    assert override_agent.command is None
    assert override_agent.mode == "plan"
    assert override_agent.read_only is True
    assert override_agent.model == "explicit-model"

    writable_worker = FactoryConfig(
        workers={"writable": WorkerConfig(read_only=False)},
        stages={
            "review": StageConfig(
                read_only=True,
                require_clean_worktree=False,
                branch_concurrency=2,
                branches=[StageBranchConfig(name="w", worker="writable")],
            )
        },
    )
    with pytest.raises(ValueError, match="branch_concurrency > 1"):
        writable_worker.resolve_stage("review")

    clean_worktree_ok = FactoryConfig(
        workers={"writable": WorkerConfig(read_only=False)},
        stages={
            "review": StageConfig(
                read_only=True,
                require_clean_worktree=True,
                branch_concurrency=2,
                branches=[StageBranchConfig(name="w", worker="writable")],
            )
        },
    )
    assert clean_worktree_ok.resolve_stage("review").branch_concurrency == 2

    read_only_ok = FactoryConfig(
        workers={"reader": WorkerConfig(read_only=True)},
        stages={
            "review": StageConfig(
                read_only=True,
                require_clean_worktree=False,
                branch_concurrency=2,
                branches=[StageBranchConfig(name="r", worker="reader")],
            )
        },
    )
    assert read_only_ok.resolve_stage("review").branch_concurrency == 2


# ---------------------------------------------------------------------------
# Named factory manifests and YAML/TOML parity (issue #294)
# ---------------------------------------------------------------------------


def test_factory_name_validation_accepts_and_rejects() -> None:
    """AC-1: factory names follow safe-filename rules like profile names."""
    from acp_factory.config import validate_factory_name

    assert validate_factory_name("  python-apps  ") == "python-apps"
    for name in ("", "   ", "..", "a..b", "a/b", "a\\b", "has space", "nul\x00"):
        with pytest.raises(ValueError, match="factory name"):
            validate_factory_name(name)
    with pytest.raises(ValueError, match="factory name"):
        validate_factory_name(123)  # type: ignore[arg-type]


def test_find_factory_file_precedence_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: workspace -> main root -> user dirs, respecting allow_user_defaults."""
    import acp_factory.config as config_module
    from acp_factory.config import find_factory_file

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    xdg_dir = tmp_path / "xdg-factories"
    legacy_dir = tmp_path / "legacy-factories"
    xdg_dir.mkdir()
    legacy_dir.mkdir()
    monkeypatch.setattr(config_module, "USER_FACTORY_DIRS", (xdg_dir, legacy_dir))

    legacy_file = legacy_dir / "demo.yaml"
    legacy_file.write_text("task: legacy\n", encoding="utf-8")
    assert find_factory_file("demo", workspace) == legacy_file
    with pytest.raises(FileNotFoundError):
        find_factory_file("demo", workspace, allow_user_defaults=False)

    xdg_file = xdg_dir / "demo.yml"
    xdg_file.write_text("task: xdg\n", encoding="utf-8")
    assert find_factory_file("demo", workspace) == xdg_file

    repo_file = workspace / ".factory" / "factories" / "demo.toml"
    repo_file.parent.mkdir(parents=True)
    repo_file.write_text('task = "repo"\n', encoding="utf-8")
    assert find_factory_file("demo", workspace) == repo_file
    assert find_factory_file("demo", workspace, allow_user_defaults=False) == repo_file

    with pytest.raises(ValueError, match="factory name"):
        find_factory_file("../escape", workspace)


def test_factory_and_profile_same_directory_ambiguity_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: duplicate extensions for one stem in the same directory fail fast."""
    import acp_factory.config as config_module
    from acp_factory.config import find_factory_file

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    factories = workspace / ".factory" / "factories"
    factories.mkdir(parents=True)
    (factories / "demo.yaml").write_text("task: yaml\n", encoding="utf-8")
    (factories / "demo.toml").write_text('task = "toml"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Ambiguous") as excinfo:
        find_factory_file("demo", workspace)
    assert "demo.yaml" in str(excinfo.value)
    assert "demo.toml" in str(excinfo.value)

    profiles = workspace / ".factory" / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "fast.yaml").write_text("agent:\n  model: a\n", encoding="utf-8")
    (profiles / "fast.toml").write_text('[agent]\nmodel = "b"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Ambiguous"):
        find_profile_file("fast", workspace)

    user_dir = tmp_path / "home" / ".acp-factory"
    user_dir.mkdir(parents=True)
    (user_dir / "config.yaml").write_text("version: '1'\n", encoding="utf-8")
    (user_dir / "config.toml").write_text('version = "1"\n', encoding="utf-8")
    monkeypatch.setattr(
        config_module,
        "USER_CONFIG_FILES",
        (user_dir / "config.yaml", user_dir / "config.toml"),
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        FactoryConfig.discover(workspace)


def test_factory_different_directory_same_stem_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: same stem in different directories resolves by precedence."""
    import acp_factory.config as config_module
    from acp_factory.config import find_factory_file

    workspace = tmp_path / "workspace"
    factories = workspace / ".factory" / "factories"
    factories.mkdir(parents=True)
    repo_file = factories / "shared.toml"
    repo_file.write_text('task = "repo"\n', encoding="utf-8")
    user_dir = tmp_path / "user-factories"
    user_dir.mkdir()
    (user_dir / "shared.yaml").write_text("task: user\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "USER_FACTORY_DIRS", (user_dir,))

    assert find_factory_file("shared", workspace) == repo_file


def test_discover_named_factory_extends_fleet_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: named factories preserve extends/fleet and overlay profiles orthogonally."""
    monkeypatch.delenv("FACTORY_NAME", raising=False)
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    (workspace / ".factory" / "factories").mkdir(parents=True)
    (workspace / ".factory" / "profiles").mkdir(parents=True)
    manifest = workspace / ".factory" / "factories" / "python-apps.yaml"
    manifest.write_text(
        "extends:\n  - base.yaml\nfleet:\n  repositories:\n    owner/repo: .\n",
        encoding="utf-8",
    )
    (manifest.parent / "base.yaml").write_text(
        "agent:\n  name: base-agent\n  model: base-model\n"
        "fleet:\n  max_active_branches_per_repo: 1\n",
        encoding="utf-8",
    )
    (workspace / ".factory" / "profiles" / "work.yaml").write_text(
        "agent:\n  model: profile-model\n", encoding="utf-8"
    )

    cfg = FactoryConfig.discover(workspace, factory="python-apps", profile="work")
    assert cfg.active_factory == "python-apps"
    assert cfg.active_profile == "work"
    assert cfg.agent.name == "base-agent"
    assert cfg.agent.model == "profile-model"
    assert cfg.fleet is not None
    assert cfg.fleet.repositories == {"owner/repo": "."}
    assert cfg.fleet.max_active_branches_per_repo == 1

    monkeypatch.setenv("FACTORY_NAME", "python-apps")
    cfg_env = FactoryConfig.discover(workspace)
    assert cfg_env.active_factory == "python-apps"
    assert cfg_env.agent.model == "base-model"

    with pytest.raises(ValueError, match="Cannot specify both --config and --factory"):
        FactoryConfig.discover(workspace, manifest, factory="python-apps")


def test_discover_factory_explicit_config_and_allow_user_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: --config beats ambient FACTORY_NAME; allow_user_defaults=False ignores env."""
    import acp_factory.config as config_module

    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    explicit = tmp_path / "explicit.toml"
    explicit.write_text('task = "explicit"\n', encoding="utf-8")
    user_dir = tmp_path / "user-factories"
    user_dir.mkdir()
    (user_dir / "env-factory.yaml").write_text("task: env\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "USER_FACTORY_DIRS", (user_dir,))
    monkeypatch.setenv("FACTORY_NAME", "env-factory")

    cfg = FactoryConfig.discover(workspace, explicit)
    assert cfg.task == "explicit"
    assert cfg.active_factory is None

    cfg_env = FactoryConfig.discover(workspace)
    assert cfg_env.task == "env"
    assert cfg_env.active_factory == "env-factory"

    cfg_isolated = FactoryConfig.discover(workspace, allow_user_defaults=False)
    assert cfg_isolated.active_factory is None
    assert cfg_isolated.task == ""


def test_yaml_profile_and_user_config_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: YAML and TOML work interchangeably for profiles and user config."""
    import acp_factory.config as config_module

    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    monkeypatch.delenv("FACTORY_NAME", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    user_dir = home / ".acp-factory"
    user_dir.mkdir(parents=True)
    user_config = user_dir / "config.yaml"
    user_config.write_text(
        'default_profile: fast\ntask: "from-yaml"\n', encoding="utf-8"
    )
    monkeypatch.setattr(config_module, "USER_CONFIG_FILES", (user_config,))

    workspace = tmp_path / "workspace"
    profiles = workspace / ".factory" / "profiles"
    profiles.mkdir(parents=True)
    profile_file = profiles / "fast.yaml"
    profile_file.write_text("agent:\n  model: yaml-model\n", encoding="utf-8")

    assert find_profile_file("fast", workspace) == profile_file
    profile = ProfileConfig.from_file(profile_file)
    assert profile.agent is not None and profile.agent.model == "yaml-model"
    assert FactoryConfig.discover(workspace).agent.model == "yaml-model"

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("agent: [unclosed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid YAML"):
        ProfileConfig.from_file(bad_yaml)

    wrong_ext = tmp_path / "profile.json"
    wrong_ext.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported profile file extension"):
        ProfileConfig.from_file(wrong_ext)


def test_cli_factory_flags_accepted_and_audit_mutual_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: --factory is exposed on all scoped commands and mutual exclusion exits non-zero."""
    from unittest.mock import patch

    from typer.testing import CliRunner

    from acp_factory.audit import AuditReport
    from acp_factory.cli import app

    runner = CliRunner()
    for command in ("run", "issue", "next", "status", "review", "audit"):
        help_result = runner.invoke(app, [command, "--help"])
        assert help_result.exit_code == 0, help_result.output
        assert "--factory" in help_result.output

    ok_report = AuditReport(
        workspace=str(tmp_path), factory="demo", factory_path="/x/demo.yaml"
    )
    with patch("acp_factory.cli.run_audit", return_value=ok_report) as mock_audit:
        res = runner.invoke(
            app, ["audit", "--workspace", str(tmp_path), "--factory", "demo", "--json"]
        )
    assert res.exit_code == 0, res.output
    assert mock_audit.call_args.kwargs["factory"] == "demo"
    payload = json.loads(res.output)
    assert payload["factory"] == "demo"
    assert payload["factory_path"] == "/x/demo.yaml"

    res_bad = runner.invoke(
        app,
        [
            "audit",
            "--workspace",
            str(tmp_path),
            "--factory",
            "demo",
            "--config",
            str(tmp_path / "config.toml"),
        ],
    )
    assert res_bad.exit_code != 0
    assert "Cannot specify both --config and --factory" in res_bad.output


def test_user_default_profile_scans_past_config_lacking_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User default_profile resolution continues past configs without the key."""
    import acp_factory.config as config_module
    from acp_factory.config import _read_user_default_profile

    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    high_dir = tmp_path / "high"
    low_dir = tmp_path / "low"
    high_dir.mkdir()
    low_dir.mkdir()
    high = high_dir / "config.yaml"
    low = low_dir / "config.toml"
    high.write_text('task: "high"\n', encoding="utf-8")
    low.write_text('default_profile = "fallback"\n', encoding="utf-8")
    monkeypatch.setattr(config_module, "USER_CONFIG_FILES", (high, low))

    assert _read_user_default_profile() == "fallback"

    workspace = tmp_path / "workspace"
    profiles = workspace / ".factory" / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "fallback.yaml").write_text(
        "agent:\n  model: fallback-model\n", encoding="utf-8"
    )
    cfg = FactoryConfig.discover(workspace)
    assert cfg.active_profile == "fallback"
    assert cfg.agent.model == "fallback-model"

    high.write_text('default_profile: "primary"\ntask: "high"\n', encoding="utf-8")
    assert _read_user_default_profile() == "primary"

    high.write_text('task: "high"\n', encoding="utf-8")
    (low_dir / "config.yaml").write_text('default_profile: "ambig"\n', encoding="utf-8")
    monkeypatch.setattr(
        config_module, "USER_CONFIG_FILES", (high, low, low_dir / "config.yaml")
    )
    with pytest.raises(ValueError, match="Ambiguous") as excinfo:
        _read_user_default_profile()
    assert "config.yaml" in str(excinfo.value)
    assert "config.toml" in str(excinfo.value)


def test_parse_mapping_file_rejects_oversized_and_alias_bomb(tmp_path: Path) -> None:
    """Config parsing bounds file size and YAML alias expansion."""
    from acp_factory.config.registry import parse_mapping_file

    big = tmp_path / "big.yaml"
    big.write_text("key: value\n", encoding="utf-8")
    with pytest.raises(ValueError, match="too large"):
        parse_mapping_file(big, max_size=4)
    with pytest.raises(ValueError, match="positive"):
        parse_mapping_file(big, max_size=0)
    # A file exactly at ``max_size`` is accepted (size cap is inclusive).
    assert parse_mapping_file(big, max_size=len(big.read_bytes())) == {"key": "value"}

    # ``max_size=1`` is a valid positive limit for a one-byte YAML file.
    one = tmp_path / "tiny.yaml"
    one.write_text("\n", encoding="utf-8")
    assert parse_mapping_file(one, max_size=1) == {}

    bomb = tmp_path / "bomb.yaml"
    aliases = ",".join(["*a"] * 25)
    bomb.write_text(f"base: &a [1]\nrefs: [{aliases}]\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"Invalid YAML.*alias limit"):
        parse_mapping_file(bomb)

    deep = tmp_path / "deep.yaml"
    depth = 70
    deep.write_text("[" * depth + "1" + "]" * depth + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"Invalid YAML.*nesting depth"):
        parse_mapping_file(deep)

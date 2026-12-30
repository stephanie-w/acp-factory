"""Tests for bundled resources, layered resource_dirs, APM auto-discovery, and unified injection."""

from __future__ import annotations

import contextlib
import logging
import os
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _fakes import FakeACPSpawner
from acp.schema import (
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
)

from acp_factory.acp.client import (
    MAX_INLINE_INSTRUCTION_CHARS,
    MAX_INLINE_SKILL_CHARS,
    FactoryACPClient,
)
from acp_factory.acp.events import TurnSummary
from acp_factory.acp.spawn import ForkUnsupportedError, SpawnHandshake, SpawnSpec
from acp_factory.config import (
    AgentConfig,
    CheckConfig,
    FactoryConfig,
    StageBranchConfig,
)
from acp_factory.env import build_workspace_env
from acp_factory.resources import (
    get_bundled_resources_dir,
    load_bundled_text,
    parse_frontmatter_summary,
    resolve_resource_dirs,
    resolve_resources,
)
from acp_factory.runner.checks import run_single_check
from acp_factory.runner.guardrails import is_path_contained
from acp_factory.runner.orchestrator import run_factory


class _FakeSpawner:
    """Local process-spawn adapter fake: no acpterm globals are patched."""

    def __init__(self, agent: Any, handshake: SpawnHandshake | None = None) -> None:
        self._agent = agent
        self.handshake = handshake or SpawnHandshake()
        self.specs: list[SpawnSpec] = []
        self.create_agent_kwargs: list[dict[str, Any]] = []

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        _ = agent_cfg
        return ["python3", "-c", "pass"]

    def create_agent(self, **kwargs: Any) -> Any:
        self.create_agent_kwargs.append(kwargs)
        return self._agent

    def build_env(self, spec: SpawnSpec) -> dict[str, str]:
        _ = spec
        return {}

    async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
        self.specs.append(spec)
        await agent.start(
            load_existing=spec.load_existing,
            fork_from=spec.fork_from,
            model_override=spec.model_override,
            mode_override=spec.mode_override,
        )
        return self.handshake


def test_bundled_orchestration_resources_exist_and_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core orchestration personas, prompts, and skills resolve from package bundle without external catalog."""
    monkeypatch.delenv("FACTORY_RESOURCES_DIR", raising=False)
    monkeypatch.delenv("FACTORY_RESOURCES_DIRS", raising=False)

    bundled = get_bundled_resources_dir()
    assert bundled.is_dir()

    for agent_name in (
        "triage.agent.md",
        "architect.agent.md",
        "implementer.agent.md",
        "reviewer.agent.md",
        "security.agent.md",
    ):
        assert (bundled / "agents" / agent_name).is_file()

    for prompt_name in (
        "triage.md",
        "spec.md",
        "build.md",
        "review-prime.md",
        "review.md",
        "security.md",
        "retro.md",
    ):
        assert (bundled / "prompts" / prompt_name).is_file()

    for template_name in ("factory.yaml", "config.toml", "apm.yml"):
        assert (bundled / "templates" / template_name).is_file()

    core_skills = [
        "issue-triage",
        "spec-writer",
        "tdd-builder",
        "code-reviewer",
        "security-auditor",
        "retro",
    ]
    resolved = resolve_resources(
        persona="agents/triage.agent.md",
        skills=core_skills,
        workspace=tmp_path,
        resource_dirs=[],
        discover_apm=False,
    )
    assert resolved.persona_text is not None
    assert len(resolved.skills) == len(core_skills)
    assert all(sp.is_relative_to(bundled) for sp in resolved.skills)


@pytest.mark.parametrize(
    "relative_path",
    [
        "agents/triage.agent.md",
        "agents/reviewer.agent.md",
        "prompts/triage.md",
        "prompts/review-prime.md",
        "prompts/review.md",
        "templates/factory.yaml",
        "templates/config.toml",
        "templates/apm.yml",
    ],
)
def test_load_bundled_text_matches_bundled_file(relative_path: str) -> None:
    """Bundled text loading returns the exact bytes of the packaged resource."""
    bundled = get_bundled_resources_dir()
    assert load_bundled_text(relative_path) == (bundled / relative_path).read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("bad_path", "expected_error"),
    [
        ("", ValueError),
        ("   ", ValueError),
        ("../pyproject.toml", ValueError),
        ("../../pyproject.toml", ValueError),
        ("/etc/passwd", ValueError),
        ("agents/does-not-exist.md", FileNotFoundError),
        ("agents", FileNotFoundError),
    ],
)
def test_load_bundled_text_rejects_bad_paths(
    bad_path: str, expected_error: type[Exception]
) -> None:
    """Empty, absolute, escaping, and missing paths are rejected explicitly."""
    with pytest.raises(expected_error):
        load_bundled_text(bad_path)


def test_review_prime_prompt_is_read_only_diff_primer() -> None:
    """AC-1: the prime prompt primes on the diff without emitting a verdict."""
    text = load_bundled_text("prompts/review-prime.md")

    assert "git diff" in text
    assert "read-only" in text.lower()
    assert "STATUS:" not in text
    assert ".factory/runs/" in text
    assert "prior stage transcripts" in text


def test_review_prompt_owns_code_reviewer_only() -> None:
    """AC-4: review.md invokes code-reviewer without duplicating templates or security content."""
    text = load_bundled_text("prompts/review.md")

    assert "code-reviewer" in text
    assert "templates/" not in text
    assert "STATUS:" not in text
    assert "Security Audit Summary" not in text
    assert "Security Findings" not in text
    assert "security-auditor" not in text
    assert "Do not modify any files" in text
    assert 'git diff "$FACTORY_BASE_REF"...HEAD' in text
    assert "Base Ref" in text


def test_layered_resource_dirs_precedence(tmp_path: Path) -> None:
    """config_dir > workspace > resource_dirs[0] > resource_dirs[1] > bundled."""
    ws = tmp_path / "ws"
    cfg_dir = ws / ".factory"
    layer_a = tmp_path / "layer_a"
    layer_b = tmp_path / "layer_b"
    for d in (
        ws,
        cfg_dir,
        layer_a / "agents",
        layer_b / "agents",
        layer_a / "skills" / "policy-auditor",
        layer_b / "skills" / "policy-auditor",
    ):
        d.mkdir(parents=True)

    (layer_a / "agents" / "auditor.agent.md").write_text("Layer A", encoding="utf-8")
    (layer_b / "agents" / "auditor.agent.md").write_text("Layer B", encoding="utf-8")
    (layer_a / "skills" / "policy-auditor" / "SKILL.md").write_text(
        "---\nname: policy-auditor\ndescription: Org policy A\n---\n# Policy A",
        encoding="utf-8",
    )
    (layer_b / "skills" / "policy-auditor" / "SKILL.md").write_text(
        "---\nname: policy-auditor\ndescription: Org policy B\n---\n# Policy B",
        encoding="utf-8",
    )

    toml_file = cfg_dir / "config.toml"
    toml_file.write_text(
        f'resource_dirs = ["{layer_a}", "{layer_b}"]\n',
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_file(toml_file)
    assert cfg.resolved_resource_dirs == [layer_a.resolve(), layer_b.resolve()]

    resolved = resolve_resources(
        persona="agents/auditor.agent.md",
        skills=["policy-auditor"],
        workspace=ws,
        config_dir=cfg_dir,
        resource_dirs=cfg.resolved_resource_dirs,
        discover_apm=False,
    )
    assert resolved.persona_text == "Layer A"
    assert resolved.skills == [
        (layer_a / "skills" / "policy-auditor" / "SKILL.md").resolve()
    ]


def test_apm_workspace_auto_discovery_and_opt_out(tmp_path: Path) -> None:
    """APM-installed skills and instructions are auto-discovered unless discover_apm=False."""
    ws = tmp_path / "repo"
    (ws / ".agents" / "skills" / "domain-ml").mkdir(parents=True)
    (ws / ".agents" / "skills" / "domain-ml" / "SKILL.md").write_text(
        "---\nname: domain-ml\ndescription: ML serving standards\n---\n# Body",
        encoding="utf-8",
    )
    (ws / "apm_modules" / "org" / "repo" / "skills" / "html2md").mkdir(parents=True)
    (
        ws / "apm_modules" / "org" / "repo" / "skills" / "html2md" / "SKILL.md"
    ).write_text(
        "---\nname: html2md\ndescription: Convert HTML to Markdown\n---\n# Body",
        encoding="utf-8",
    )
    (ws / ".github" / "instructions").mkdir(parents=True)
    (ws / ".github" / "instructions" / "python.instructions.md").write_text(
        "---\napplyTo: '**/*.py'\ndescription: Python style rules\n---\n# Rules",
        encoding="utf-8",
    )

    discovered = resolve_resources(
        skills=["tdd-builder"],
        workspace=ws,
        resource_dirs=[],
        discover_apm=True,
    )
    skill_names = [p.parent.name for p in discovered.skills]
    assert skill_names == ["tdd-builder", "domain-ml", "html2md"]
    assert [p.name for p in discovered.instructions] == ["python.instructions.md"]

    isolated = resolve_resources(
        skills=["tdd-builder"],
        workspace=ws,
        resource_dirs=[],
        discover_apm=False,
    )
    assert [p.parent.name for p in isolated.skills] == ["tdd-builder"]
    assert isolated.instructions == []


def test_client_lazy_loads_frontmatter_summaries_and_resources(tmp_path: Path) -> None:
    """AC-1: explicit active skill bodies are inlined; discovered skills and instructions stay lazy."""
    ws = tmp_path / "repo"
    (ws / ".agents" / "skills" / "domain-sec").mkdir(parents=True)
    skill_file = ws / ".agents" / "skills" / "domain-sec" / "SKILL.md"
    skill_file.write_text(
        "---\nname: domain-sec\ndescription: Org security rules\n---\nSECRET_BODY_DO_NOT_INLINE",
        encoding="utf-8",
    )
    (ws / ".github" / "instructions").mkdir(parents=True)
    instr_file = ws / ".github" / "instructions" / "api.instructions.md"
    instr_file.write_text(
        "---\napplyTo: 'src/api/**'\ndescription: API conventions\n---\nINSTR_BODY_DO_NOT_INLINE",
        encoding="utf-8",
    )

    meta = parse_frontmatter_summary(skill_file)
    assert meta == {"name": "domain-sec", "description": "Org security rules"}

    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(skills=["tdd-builder"]),
        resource_dirs=[],
        discover_apm_resources=True,
    )
    decorated = client._decorate_first_turn_prompt(
        "Implement feature",
        client.explicit_skill_paths,
        client.instruction_paths,
        client.discovered_skill_paths,
    )
    assert "# Domain & Policy Instructions" in decorated
    assert "# Active Skills" in decorated
    assert "do NOT invoke a built-in skill-loader tool" in decorated
    assert "# Available Workspace Skills" in decorated
    # Explicit active skill body is inlined without its YAML frontmatter block.
    assert "# TDD Builder & Implementation Quality Skill" in decorated
    assert "description: Implement approved specifications" not in decorated
    assert client.inlined_skill_paths == client.explicit_skill_paths
    # Frontmatter-derived values are injected (without coupling to entry format).
    assert "src/api/**" in decorated
    assert "API conventions" in decorated
    assert "domain-sec" in decorated
    assert "Org security rules" in decorated
    assert "SECRET_BODY_DO_NOT_INLINE" not in decorated
    assert "INSTR_BODY_DO_NOT_INLINE" not in decorated


def test_active_skills_warns_when_skill_lives_outside_workspace(tmp_path: Path) -> None:
    """External skill paths (e.g. bundled/parent repo) emit a worktree path-prefix warning."""
    ws = tmp_path / "repo" / ".worktrees" / "issue-237"
    ws.mkdir(parents=True)

    # Bundled skill lives outside the worktree -> warning must appear.
    ext_client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(skills=["security-auditor"]),
        resource_dirs=[],
    )
    ext_decorated = ext_client._decorate_first_turn_prompt(
        "Audit diff", ext_client.explicit_skill_paths
    )
    assert "live outside your active workspace" in ext_decorated
    assert str(ws.resolve()) in ext_decorated
    assert "Never copy their directory prefix" in ext_decorated

    # Local skill inside the workspace -> warning must NOT appear.
    local_skill = ws / ".factory" / "skills" / "local-only" / "SKILL.md"
    local_skill.parent.mkdir(parents=True)
    local_skill.write_text(
        "---\nname: local-only\n---\n# Local Skill", encoding="utf-8"
    )
    local_client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(skills=["local-only"]),
        resource_dirs=[],
    )
    local_decorated = local_client._decorate_first_turn_prompt(
        "Run task", local_client.explicit_skill_paths
    )
    assert "live outside your active workspace" not in local_decorated


async def test_send_prompt_turn_resources_omits_discovered_skills_and_templates(
    tmp_path: Path,
) -> None:
    """Turn 1 attaches instructions + explicit skills only; discovered skills and templates stay on-demand."""
    ws = tmp_path / "repo"
    discovered_skill = ws / ".agents" / "skills" / "domain-extra" / "SKILL.md"
    discovered_skill.parent.mkdir(parents=True)
    discovered_skill.write_text(
        "---\nname: domain-extra\ndescription: Extra domain rules\n---\n# Body",
        encoding="utf-8",
    )
    discovered_template = discovered_skill.parent / "templates" / "discovered.md"
    discovered_template.parent.mkdir(parents=True)
    discovered_template.write_text("# Discovered template", encoding="utf-8")

    instruction = ws / ".github" / "instructions" / "api.instructions.md"
    instruction.parent.mkdir(parents=True)
    instruction.write_text(
        "---\napplyTo: 'src/api/**'\ndescription: API conventions\n---\n# Rules",
        encoding="utf-8",
    )

    caller_resource = ws / "notes.md"
    caller_resource.write_text("# Caller notes", encoding="utf-8")

    calls: list[tuple[str, list[Path]]] = []

    async def _fake_send(prompt: str, **kwargs: object) -> str:
        passed = kwargs.get("resources")
        calls.append((prompt, list(passed) if isinstance(passed, list) else []))
        return "end_turn"

    mock_agent = MagicMock()
    mock_agent.session_id = "sess-resources"
    mock_agent.start = AsyncMock()
    mock_agent.stop = AsyncMock()
    mock_agent.send_prompt = AsyncMock(side_effect=_fake_send)

    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(skills=["tdd-builder"]),
        resource_dirs=[],
        discover_apm_resources=True,
        spawner=_FakeSpawner(mock_agent),
    )
    explicit_skill = client.explicit_skill_paths[0]
    explicit_template = next(
        (explicit_skill.parent / "templates").glob("*.md")
    ).resolve()
    explicit_script = next((explicit_skill.parent / "scripts").glob("*.py")).resolve()
    assert discovered_skill in client.discovered_skill_paths

    await client.start()
    await client.send_prompt("first turn", resources=[caller_resource])
    await client.send_prompt("second turn")

    first_prompt, first_resources = calls[0]
    _, second_resources = calls[1]

    assert caller_resource in first_resources
    assert explicit_skill not in first_resources
    assert explicit_skill in client.inlined_skill_paths
    assert set(client.instruction_paths) <= set(first_resources)
    assert discovered_skill not in first_resources
    assert not [
        p for p in first_resources if p.parent.name == "templates" and p.suffix == ".md"
    ]

    assert "# Active Skills" in first_prompt
    assert "# Available Workspace Skills" in first_prompt
    assert "# TDD Builder & Implementation Quality Skill" in first_prompt
    assert str(explicit_skill) in first_prompt
    assert str(explicit_template) in first_prompt
    assert str(explicit_script) in first_prompt
    assert str(discovered_template.resolve()) in first_prompt
    assert "SECRET_BODY_DO_NOT_INLINE" not in first_prompt

    assert second_resources == []


def _recording_agent(calls: list[tuple[str, list[Path]]], session_id: str) -> MagicMock:
    """Build a fake ACP agent that records the prompt and resources per send."""

    async def _fake_send(prompt: str, **kwargs: object) -> str:
        passed = kwargs.get("resources")
        calls.append((prompt, list(passed) if isinstance(passed, list) else []))
        return "end_turn"

    mock_agent = MagicMock()
    mock_agent.session_id = session_id
    mock_agent.start = AsyncMock()
    mock_agent.stop = AsyncMock()
    mock_agent.send_prompt = AsyncMock(side_effect=_fake_send)
    return mock_agent


async def test_send_prompt_inlines_skill_at_size_cap_and_falls_back_above_it(
    tmp_path: Path,
) -> None:
    """AC-2: skills at the inline cap are inlined; oversized skills stay attached as resources."""
    ws = tmp_path / "repo"
    skill_file = ws / "skills" / "bounded-skill" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    body = "B" * MAX_INLINE_SKILL_CHARS
    skill_file.write_text(
        f"---\nname: bounded-skill\ndescription: At cap\n---\n{body}",
        encoding="utf-8",
    )

    calls: list[tuple[str, list[Path]]] = []
    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(skills=["bounded-skill"]),
        resource_dirs=[],
        discover_apm_resources=False,
        spawner=_FakeSpawner(_recording_agent(calls, "sess-cap")),
    )
    resolved_skill = skill_file.resolve()
    await client.start()
    await client.send_prompt("first turn")

    first_prompt, first_resources = calls[0]
    assert body in first_prompt
    assert resolved_skill not in first_resources
    assert client.inlined_skill_paths == [resolved_skill]

    oversized_ws = tmp_path / "oversized-repo"
    oversized_skill = oversized_ws / "skills" / "huge-skill" / "SKILL.md"
    oversized_skill.parent.mkdir(parents=True)
    oversized_body = "C" * (MAX_INLINE_SKILL_CHARS + 1)
    oversized_skill.write_text(
        f"---\nname: huge-skill\ndescription: Over cap\n---\n{oversized_body}",
        encoding="utf-8",
    )
    oversized_calls: list[tuple[str, list[Path]]] = []
    oversized_client = FactoryACPClient(
        workspace=oversized_ws,
        agent_config=AgentConfig(skills=["huge-skill"]),
        resource_dirs=[],
        discover_apm_resources=False,
        spawner=_FakeSpawner(_recording_agent(oversized_calls, "sess-oversized")),
    )
    resolved_oversized = oversized_skill.resolve()
    await oversized_client.start()
    await oversized_client.send_prompt("first turn")

    prompt, resources = oversized_calls[0]
    assert oversized_body not in prompt
    assert str(resolved_oversized) in prompt
    assert f"read `{resolved_oversized}` directly before proceeding" in prompt
    assert resolved_oversized in resources
    assert oversized_client.inlined_skill_paths == []


@pytest.mark.parametrize("mode", ["empty", "missing", "invalid_utf8"])
async def test_send_prompt_non_inlineable_skill_falls_back_without_note(
    tmp_path: Path, mode: str
) -> None:
    """AC-2: empty or unreadable skills are not inlined and remain attached resources."""
    ws = tmp_path / "repo"
    skill_file = ws / "skills" / "fallback-skill" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    if mode == "invalid_utf8":
        skill_file.write_bytes(
            b"---\nname: fallback-skill\ndescription: Broken\n---\n\xff\xfe"
        )
    elif mode == "empty":
        skill_file.write_text(
            "---\nname: fallback-skill\ndescription: Empty\n---\n   \n",
            encoding="utf-8",
        )
    else:
        skill_file.write_text(
            "---\nname: fallback-skill\ndescription: Missing\n---\nUNUSED",
            encoding="utf-8",
        )

    calls: list[tuple[str, list[Path]]] = []
    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(skills=["fallback-skill"]),
        resource_dirs=[],
        discover_apm_resources=False,
        spawner=_FakeSpawner(_recording_agent(calls, f"sess-{mode}")),
    )
    resolved_skill = skill_file.resolve()
    if mode == "missing":
        skill_file.unlink()
    await client.start()
    await client.send_prompt("first turn")

    prompt, resources = calls[0]
    assert client.inlined_skill_paths == []
    assert str(resolved_skill) in prompt
    assert resolved_skill in resources
    assert "directly before proceeding" not in prompt


async def test_send_prompt_inlines_explicit_instructions_and_keeps_discovered_as_resources(
    tmp_path: Path,
) -> None:
    """Explicit instructions (including external paths) are inlined; discovered ones stay path-listed."""
    ws = tmp_path / "repo"
    ws.mkdir()

    external_dir = tmp_path / "global-instructions"
    external_dir.mkdir()
    explicit_instr = external_dir / "python-testing.md"
    explicit_instr.write_text(
        "---\ndescription: Global Python PBT rules\n---\n"
        "# Python Testing Rules\nAlways assert invariants with Hypothesis.",
        encoding="utf-8",
    )

    discovered_instr = ws / ".github" / "instructions" / "api.instructions.md"
    discovered_instr.parent.mkdir(parents=True)
    discovered_instr.write_text(
        "---\napplyTo: 'src/api/**'\ndescription: API conventions\n---\n"
        "DISCOVERED_INSTR_BODY_DO_NOT_INLINE",
        encoding="utf-8",
    )

    calls: list[tuple[str, list[Path]]] = []
    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(instructions=["python-testing.md"]),
        resource_dirs=[external_dir],
        discover_apm_resources=True,
        spawner=_FakeSpawner(_recording_agent(calls, "sess-instr-inline")),
    )
    resolved_explicit = explicit_instr.resolve()
    resolved_discovered = discovered_instr.resolve()
    assert client.explicit_instruction_paths == [resolved_explicit]
    assert client.discovered_instruction_paths == [resolved_discovered]
    assert client.instruction_paths == [resolved_explicit, resolved_discovered]

    await client.start()
    await client.send_prompt("implement feature")

    first_prompt, first_resources = calls[0]
    assert "# Domain & Policy Instructions" in first_prompt
    assert "do NOT re-read that file" in first_prompt
    assert "# Python Testing Rules" in first_prompt
    assert "Always assert invariants with Hypothesis." in first_prompt
    assert "description: Global Python PBT rules" not in first_prompt
    assert client.inlined_instruction_paths == [resolved_explicit]
    assert resolved_explicit not in first_resources

    # Auto-discovered instruction stays path-listed and attached, never inlined.
    assert "DISCOVERED_INSTR_BODY_DO_NOT_INLINE" not in first_prompt
    assert str(resolved_discovered) in first_prompt
    assert "src/api/**" in first_prompt
    assert resolved_discovered in first_resources


async def test_send_prompt_inlines_instruction_at_size_cap_and_falls_back_above_it(
    tmp_path: Path,
) -> None:
    """Explicit instructions at the cap are inlined; oversized ones fall back to attached resources."""
    ws = tmp_path / "repo"
    instr_file = ws / ".factory" / "instructions" / "bounded.md"
    instr_file.parent.mkdir(parents=True)
    body = "I" * MAX_INLINE_INSTRUCTION_CHARS
    instr_file.write_text(
        f"---\ndescription: At cap\n---\n{body}",
        encoding="utf-8",
    )

    calls: list[tuple[str, list[Path]]] = []
    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(instructions=["bounded.md"]),
        resource_dirs=[],
        discover_apm_resources=False,
        spawner=_FakeSpawner(_recording_agent(calls, "sess-instr-cap")),
    )
    resolved_instr = instr_file.resolve()
    await client.start()
    await client.send_prompt("first turn")

    first_prompt, first_resources = calls[0]
    assert body in first_prompt
    assert resolved_instr not in first_resources
    assert client.inlined_instruction_paths == [resolved_instr]

    oversized_ws = tmp_path / "oversized-repo"
    oversized_instr = oversized_ws / ".factory" / "instructions" / "huge.md"
    oversized_instr.parent.mkdir(parents=True)
    oversized_body = "J" * (MAX_INLINE_INSTRUCTION_CHARS + 1)
    oversized_instr.write_text(
        f"---\ndescription: Over cap\n---\n{oversized_body}",
        encoding="utf-8",
    )
    oversized_calls: list[tuple[str, list[Path]]] = []
    oversized_client = FactoryACPClient(
        workspace=oversized_ws,
        agent_config=AgentConfig(instructions=["huge.md"]),
        resource_dirs=[],
        discover_apm_resources=False,
        spawner=_FakeSpawner(_recording_agent(oversized_calls, "sess-instr-big")),
    )
    resolved_oversized = oversized_instr.resolve()
    await oversized_client.start()
    await oversized_client.send_prompt("first turn")

    prompt, resources = oversized_calls[0]
    assert oversized_body not in prompt
    assert str(resolved_oversized) in prompt
    assert f"read `{resolved_oversized}` directly before proceeding" in prompt
    assert resolved_oversized in resources
    assert oversized_client.inlined_instruction_paths == []


@pytest.mark.parametrize("mode", ["empty", "missing", "invalid_utf8"])
async def test_send_prompt_non_inlineable_instruction_falls_back_without_note(
    tmp_path: Path, mode: str
) -> None:
    """Empty or unreadable explicit instructions fall back to attached resources cleanly."""
    ws = tmp_path / "repo"
    instr_file = ws / ".factory" / "instructions" / "fallback.md"
    instr_file.parent.mkdir(parents=True)
    if mode == "invalid_utf8":
        instr_file.write_bytes(b"---\ndescription: Broken\n---\n\xff\xfe")
    elif mode == "empty":
        instr_file.write_text("---\ndescription: Empty\n---\n   \n", encoding="utf-8")
    else:
        instr_file.write_text(
            "---\ndescription: Missing\n---\nUNUSED", encoding="utf-8"
        )

    calls: list[tuple[str, list[Path]]] = []
    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(instructions=["fallback.md"]),
        resource_dirs=[],
        discover_apm_resources=False,
        spawner=_FakeSpawner(_recording_agent(calls, f"sess-instr-{mode}")),
    )
    resolved_instr = instr_file.resolve()
    if mode == "missing":
        instr_file.unlink()
    await client.start()
    await client.send_prompt("first turn")

    prompt, resources = calls[0]
    assert client.inlined_instruction_paths == []
    assert str(resolved_instr) in prompt
    assert resolved_instr in resources
    assert "directly before proceeding" not in prompt


@pytest.mark.parametrize(
    ("prompt_name", "skill_name"),
    [
        ("triage.md", "issue-triage"),
        ("spec.md", "spec-writer"),
        ("build.md", "tdd-builder"),
        ("review.md", "code-reviewer"),
        ("security.md", "security-auditor"),
        ("refactor-plan.md", "refactor-planner"),
        ("refactor-apply.md", "refactor-builder"),
        ("refactor-review.md", "refactor-reviewer"),
        ("retro.md", "retro"),
    ],
)
def test_skill_backed_prompts_slim_and_preserve_stage_boundaries(
    prompt_name: str, skill_name: str
) -> None:
    """AC-4: bundled prompts invoke their skill without duplicating templates, STATUS, or procedures."""
    text = load_bundled_text(f"prompts/{prompt_name}")

    assert skill_name in text
    assert "templates/" not in text
    assert "STATUS:" not in text
    assert "# Active Skills" in text
    assert not text.lstrip().startswith("Execute the ")
    assert f"Execute the `{skill_name}` skill" not in text

    if prompt_name != "retro.md":
        assert "Do NOT read `.factory/runs/`" in text
        assert "prior stage transcripts" in text
    if prompt_name in {
        "review.md",
        "security.md",
        "refactor-review.md",
        "retro.md",
    }:
        assert "Do not modify any files" in text
    if prompt_name in {"review.md", "security.md", "refactor-review.md"}:
        assert 'git diff "$FACTORY_BASE_REF"...HEAD' in text
        assert "Base Ref" in text


async def test_prompt_check_policy_auditor_receives_apm_domain_resources(
    tmp_path: Path,
) -> None:
    """Dedicated prompt checks (e.g. policy-auditor) inject both check skills and APM domain resources."""
    ws = tmp_path / "repo"
    (ws / ".agents" / "skills" / "domain-iac").mkdir(parents=True)
    domain_skill = (ws / ".agents" / "skills" / "domain-iac" / "SKILL.md").resolve()
    domain_skill.write_text(
        "---\nname: domain-iac\ndescription: Terraform policy\n---\n# IaC",
        encoding="utf-8",
    )
    (ws / ".github" / "instructions").mkdir(parents=True)
    domain_instr = (ws / ".github" / "instructions" / "iac.instructions.md").resolve()
    domain_instr.write_text(
        "---\napplyTo: '**/*.tf'\ndescription: IaC rules\n---\n# Rules",
        encoding="utf-8",
    )

    check = CheckConfig(
        name="policy-auditor",
        prompt="Verify domain standards.",
        agent="opencode",
        persona="agents/reviewer.agent.md",
        skills=["code-reviewer"],
    )

    mock_agent = MagicMock()
    mock_agent.session_id = "sess-audit"
    mock_agent.start = AsyncMock()
    mock_agent.stop = AsyncMock()
    mock_agent.send_prompt = AsyncMock(return_value="end_turn")

    captured_prompts: list[str] = []

    async def _fake_send(prompt: str, **_kwargs: object) -> str:
        captured_prompts.append(prompt)
        return "end_turn"

    mock_agent.send_prompt.side_effect = _fake_send

    class FakeSpawnerClient(FactoryACPClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs, spawner=_FakeSpawner(mock_agent))

    with (
        patch("acp_factory.acp.client.FactoryACPClient", FakeSpawnerClient),
        patch(
            "acp_factory.acp.client.TurnEventTracker.end_turn",
            return_value=TurnSummary(
                prompt="",
                response_text="All good.\nVERDICT: PASS",
                thought_text="",
                stop_reason="end_turn",
                duration_seconds=0.1,
                tool_call_count=0,
            ),
        ),
    ):
        res = await run_single_check(check, ws)

    assert res.passed is True
    assert len(captured_prompts) == 1
    sent = captured_prompts[0]
    assert "domain-iac" in sent
    assert "iac.instructions.md" in sent
    assert "code-reviewer" in sent


def test_fleet_resolve_repo_stage_appends_repo_skills_and_instructions(
    tmp_path: Path,
) -> None:
    """Fleet resolve_repo_stage preserves central orchestration skills while appending repo skills/instructions."""
    central = FactoryConfig.model_validate(
        {
            "stages": {
                "build": {
                    "skills": ["tdd-builder"],
                    "prompt": "prompts/build.md",
                }
            }
        }
    )
    repo = tmp_path / "target-repo"
    (repo / ".factory").mkdir(parents=True)
    (repo / ".factory" / "config.toml").write_text(
        """
instructions = ["docs/arch.md"]

[stages.build]
skills = ["domain-ml"]
instructions = [".github/instructions/ml.instructions.md"]
""",
        encoding="utf-8",
    )
    resolved = central.resolve_repo_stage("build", repo)
    assert resolved.agent.skills == ["tdd-builder", "domain-ml"]
    assert resolved.agent.instructions == [
        "docs/arch.md",
        ".github/instructions/ml.instructions.md",
    ]


def test_guardrails_allows_multiple_resource_dirs_and_bundled_readonly(
    tmp_path: Path,
) -> None:
    """Guardrails allow read-only access to all resource_dirs and bundled resources, blocking writes."""
    ws = tmp_path / "ws"
    ws.mkdir()
    res_a = tmp_path / "res_a"
    res_b = tmp_path / "res_b"
    (res_a / "skills").mkdir(parents=True)
    (res_b / "instructions").mkdir(parents=True)
    file_a = res_a / "skills" / "a.md"
    file_b = res_b / "instructions" / "b.md"
    file_a.write_text("A", encoding="utf-8")
    file_b.write_text("B", encoding="utf-8")

    bundled_skill = get_bundled_resources_dir() / "skills" / "issue-triage" / "SKILL.md"

    for target in (file_a, file_b, bundled_skill):
        ok_read, _ = is_path_contained(
            target, ws, is_read=True, resource_dirs=[res_a, res_b]
        )
        assert ok_read is True
        ok_write, _ = is_path_contained(
            target, ws, is_read=False, resource_dirs=[res_a, res_b]
        )
        assert ok_write is False


def test_build_workspace_env_uses_bundled_skills_dir_when_no_external_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """build_workspace_env falls back to bundled resources/skills when no external dir is configured."""
    monkeypatch.delenv("FACTORY_RESOURCES_DIR", raising=False)
    monkeypatch.delenv("FACTORY_RESOURCES_DIRS", raising=False)
    monkeypatch.setenv("FACTORY_SKILLS_DIR", "/stale/parent/skills")
    monkeypatch.setenv("FACTORY_BUNDLED_SKILLS_DIR", "/stale/parent/bundled-skills")
    env = build_workspace_env(tmp_path)
    expected_skills = str((get_bundled_resources_dir() / "skills").resolve())
    assert env["FACTORY_SKILLS_DIR"] == expected_skills
    assert env["FACTORY_BUNDLED_SKILLS_DIR"] == expected_skills
    assert len(resolve_resource_dirs(include_bundled=True)) >= 1


def test_apm_lock_deployed_files_target_agnostic_and_deduplicated(
    tmp_path: Path,
) -> None:
    """apm.lock.yaml deployed_files are discovered regardless of target dir and deduplicated vs apm_modules."""
    ws = tmp_path / "repo"
    (ws / ".claude" / "skills" / "domain-skill").mkdir(parents=True)
    deployed_skill = (ws / ".claude" / "skills" / "domain-skill" / "SKILL.md").resolve()
    deployed_skill.write_text("# Deployed Claude Skill", encoding="utf-8")

    (ws / ".cursor" / "instructions").mkdir(parents=True)
    deployed_instr = (
        ws / ".cursor" / "instructions" / "style.instructions.md"
    ).resolve()
    deployed_instr.write_text("# Deployed Cursor Instruction", encoding="utf-8")

    # Duplicate raw copies in apm_modules/ should be ignored in favor of deployed_files
    (ws / "apm_modules" / "org" / "pkg" / "skills" / "domain-skill").mkdir(parents=True)
    (
        ws / "apm_modules" / "org" / "pkg" / "skills" / "domain-skill" / "SKILL.md"
    ).write_text("# Raw Skill", encoding="utf-8")
    (ws / "apm_modules" / "org" / "pkg" / "instructions").mkdir(parents=True)
    (
        ws / "apm_modules" / "org" / "pkg" / "instructions" / "style.instructions.md"
    ).write_text("# Raw Instruction", encoding="utf-8")

    # Arbitrary workspace paths outside known APM directories must be ignored
    (ws / "src" / "evil").mkdir(parents=True)
    (ws / "src" / "evil" / "SKILL.md").write_text("# Evil", encoding="utf-8")

    (ws / "apm.lock.yaml").write_text(
        """lockfile_version: '1'
dependencies:
  - repo_url: org/pkg
    deployed_files:
      - .claude/skills/domain-skill/SKILL.md
      - .cursor/instructions/style.instructions.md
      - src/evil/SKILL.md
""",
        encoding="utf-8",
    )

    resolved = resolve_resources(
        workspace=ws,
        resource_dirs=[],
        discover_apm=True,
    )
    assert resolved.skills == [deployed_skill]
    assert resolved.instructions == [deployed_instr]


def test_guardrails_main_parses_pathsep_factory_resources_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guardrails hook parses os.pathsep-delimited FACTORY_RESOURCES_DIRS identically to resolver."""
    from acp_factory.runner.guardrails import main as guardrails_main

    ws = tmp_path / "ws"
    ws.mkdir()
    res_a = tmp_path / "res_a"
    res_b = tmp_path / "res_b"
    res_a.mkdir()
    res_b.mkdir()
    target_b = res_b / "policy.md"
    target_b.write_text("Policy", encoding="utf-8")

    monkeypatch.setenv("ACPTERM_PERMISSION_KIND", "read")
    monkeypatch.setenv("ACPTERM_PERMISSION_PATH", str(target_b))
    monkeypatch.setenv("ACPTERM_CWD", str(ws))
    monkeypatch.setenv("FACTORY_RESOURCES_DIRS", f"{res_a}{os.pathsep}{res_b}")

    with pytest.raises(SystemExit) as exc_info:
        guardrails_main([])
    assert exc_info.value.code == 0


def _thought_level_option(
    *,
    option_id: str = "thought_level",
    category: str | None = "thought_level",
    values: tuple[str, ...] = ("low", "medium", "high"),
    grouped: bool = False,
) -> SessionConfigOptionSelect:
    """Build a real ACP SessionConfigOptionSelect (flat or grouped)."""
    if grouped:
        items: list[SessionConfigSelectOption] | list[SessionConfigSelectGroup] = [
            SessionConfigSelectGroup(
                group="effort",
                name="Effort",
                options=[
                    SessionConfigSelectOption(value=value, name=value)
                    for value in values
                ],
            )
        ]
    else:
        items = [SessionConfigSelectOption(value=value, name=value) for value in values]
    return SessionConfigOptionSelect(
        id=option_id,
        name="Thought level",
        type="select",
        category=category,
        current_value=values[0] if values else "",
        options=items,
    )


_UNSET: Any = object()


async def _start_client_with_handshake(
    tmp_path: Path,
    thought_level: str | None,
    *,
    options: list[Any] | None,
    cached_options: list[object] | None = None,
    agent_setter: object = _UNSET,
    console_buf: StringIO | None = None,
    observe_handshake: bool = True,
) -> tuple[FactoryACPClient, MagicMock, MagicMock]:
    """Start a client whose fake spawner reports ``options`` in its handshake."""
    agent = MagicMock()
    agent.session_id = "sess-1"
    agent.stop = AsyncMock()
    agent.start = AsyncMock()
    agent.set_config_option = AsyncMock() if agent_setter is _UNSET else agent_setter

    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=AgentConfig(name="opencode", thought_level=thought_level),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=console_buf is None,
        spawner=_FakeSpawner(
            agent,
            SpawnHandshake(
                observed=observe_handshake,
                config_options=options if observe_handshake else None,
            ),
        ),
    )

    cached_mock = MagicMock(return_value=cached_options)
    patches = [
        patch(
            "acp_factory.acp.client.acpterm_agent_cache.get_config_options",
            cached_mock,
        ),
    ]
    if console_buf is not None:
        from rich.console import Console

        patches.append(
            patch(
                "acp_factory.acp.client.console",
                Console(file=console_buf, width=200, highlight=False),
            )
        )
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await client.start()

    return client, agent, cached_mock


def _console_text(buf: StringIO) -> str:
    """Normalize Rich's terminal-width-dependent line wrapping before assertions."""
    return " ".join(buf.getvalue().split())


async def test_thought_level_applied_from_live_handshake(tmp_path: Path) -> None:
    """AC-3: the live handshake's category="thought_level" option is preferred by id."""
    buf = StringIO()
    category_option = _thought_level_option(option_id="reasoning")
    id_only_option = _thought_level_option(option_id="thought_level", category=None)

    client, agent, _ = await _start_client_with_handshake(
        tmp_path, "high", options=[category_option, id_only_option], console_buf=buf
    )

    agent.set_config_option.assert_awaited_once_with(
        config_id="reasoning", value="high"
    )
    assert client.applied_thought_level == "high"
    assert "[thought_level]" in _console_text(buf)
    assert "high" in _console_text(buf)


@pytest.mark.parametrize("grouped", [False, True], ids=["flat", "grouped"])
async def test_thought_level_matches_option_id_and_grouped_values(
    tmp_path: Path, grouped: bool
) -> None:
    """AC-3: id matches work for flat and grouped select option lists."""
    option = _thought_level_option(
        option_id="thought_level",
        category=None,
        values=("low", "medium"),
        grouped=grouped,
    )

    client, agent, _ = await _start_client_with_handshake(
        tmp_path, "medium", options=[option]
    )

    agent.set_config_option.assert_awaited_once_with(
        config_id="thought_level", value="medium"
    )
    assert client.applied_thought_level == "medium"


async def test_thought_level_boolean_option_coercion(tmp_path: Path) -> None:
    """AC-3: boolean thought_level options receive a real boolean value."""
    option = SessionConfigOptionBoolean(
        id="thinking",
        name="Thinking",
        type="boolean",
        category="thought_level",
        current_value=False,
    )

    client, agent, _ = await _start_client_with_handshake(
        tmp_path, "ON", options=[option]
    )

    agent.set_config_option.assert_awaited_once_with(config_id="thinking", value=True)
    assert client.applied_thought_level == "True"


async def test_thought_level_unset_is_a_noop(tmp_path: Path) -> None:
    """AC-3: no thought_level means no cache lookups and no RPC calls."""
    option = _thought_level_option()

    client, agent, cached_mock = await _start_client_with_handshake(
        tmp_path, None, options=[option], cached_options=[option]
    )

    agent.set_config_option.assert_not_called()
    cached_mock.assert_not_called()
    assert client.applied_thought_level is None


async def test_thought_level_unsupported_agent_warns_and_continues(
    tmp_path: Path,
) -> None:
    """AC-4: an agent without the option produces a warning instead of a crash."""
    buf = StringIO()
    model_option = SessionConfigOptionSelect(
        id="model",
        name="Model",
        type="select",
        category="model",
        current_value="",
        options=[],
    )

    client, agent, _ = await _start_client_with_handshake(
        tmp_path, "high", options=[model_option], console_buf=buf
    )

    agent.set_config_option.assert_not_called()
    assert "does not advertise a thought_level config option" in _console_text(buf)
    assert client.applied_thought_level is None


async def test_thought_level_ignores_stale_cache_when_live_options_empty(
    tmp_path: Path,
) -> None:
    """AC-4: an empty live handshake never falls back to a stale on-disk cache."""
    buf = StringIO()
    cached_option = _thought_level_option()

    client, agent, cached_mock = await _start_client_with_handshake(
        tmp_path,
        "high",
        options=None,
        cached_options=[cached_option],
        console_buf=buf,
    )

    cached_mock.assert_not_called()
    agent.set_config_option.assert_not_called()
    assert "does not advertise a thought_level config option" in _console_text(buf)
    assert client.applied_thought_level is None


@pytest.mark.parametrize(
    ("level", "expected_detail"),
    [
        ("hight", "Did you mean 'high'?"),
        ("maximum", "Available values: low, high."),
    ],
)
async def test_thought_level_invalid_value_warns_without_rpc(
    tmp_path: Path, level: str, expected_detail: str
) -> None:
    """AC-4: values outside the advertised options warn and skip the RPC call."""
    buf = StringIO()
    option = _thought_level_option(values=("low", "high"))

    client, agent, _ = await _start_client_with_handshake(
        tmp_path, level, options=[option], console_buf=buf
    )

    agent.set_config_option.assert_not_called()
    output = _console_text(buf)
    assert expected_detail in output
    assert client.applied_thought_level is None


async def test_thought_level_invalid_boolean_warns_without_rpc(tmp_path: Path) -> None:
    """AC-4: unrecognized boolean strings warn instead of coercing silently."""
    buf = StringIO()
    option = SessionConfigOptionBoolean(
        id="thinking",
        name="Thinking",
        type="boolean",
        category="thought_level",
        current_value=False,
    )

    await _start_client_with_handshake(
        tmp_path, "sometimes", options=[option], console_buf=buf
    )

    assert "not a valid boolean" in _console_text(buf)


@pytest.mark.parametrize("error", [RuntimeError("boom"), TimeoutError("slow")])
async def test_thought_level_rpc_errors_are_non_fatal(
    tmp_path: Path, error: Exception
) -> None:
    """AC-4: RPC errors (including timeouts) are warned about and swallowed."""
    buf = StringIO()
    option = _thought_level_option()

    client, _, _ = await _start_client_with_handshake(
        tmp_path,
        "high",
        options=[option],
        agent_setter=AsyncMock(side_effect=error),
        console_buf=buf,
    )

    assert "Failed to set thought_level" in _console_text(buf)
    assert client.applied_thought_level is None
    assert client.session_id == "sess-1"


async def test_thought_level_unsupported_connection_warns(tmp_path: Path) -> None:
    """AC-4: agents without a config-option RPC surface degrade gracefully."""
    buf = StringIO()
    option = _thought_level_option()

    await _start_client_with_handshake(
        tmp_path,
        "high",
        options=[option],
        agent_setter=None,
        console_buf=buf,
    )

    assert "does not support set_config_option" in _console_text(buf)


async def test_thought_level_falls_back_to_cached_options(tmp_path: Path) -> None:
    """AC-3: without a live observation, acpterm's cached options are used."""
    option = _thought_level_option(values=("low", "high"))

    client, agent, cached_mock = await _start_client_with_handshake(
        tmp_path,
        "low",
        options=None,
        cached_options=[option],
        observe_handshake=False,
    )

    cached_mock.assert_called_once_with("opencode")
    agent.set_config_option.assert_awaited_once_with(
        config_id="thought_level", value="low"
    )
    assert client.applied_thought_level == "low"


async def test_client_forwards_resource_and_bundled_dirs_as_additional_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FactoryACPClient forwards resource_dirs, bundled resources, and explicit dirs (deduped, existing only)."""
    monkeypatch.delenv("FACTORY_RESOURCES_DIR", raising=False)
    monkeypatch.delenv("FACTORY_RESOURCES_DIRS", raising=False)

    ws = tmp_path / "ws"
    cfg_dir = ws / ".factory"
    res_a = tmp_path / "res_a"
    res_b = tmp_path / "res_b"
    extra_abs = tmp_path / "extra_abs"
    extra_rel = cfg_dir / "extra_rel"
    missing_dir = tmp_path / "does_not_exist"
    not_a_dir = tmp_path / "file.txt"
    for d in (ws, cfg_dir, res_a, res_b, extra_abs, extra_rel):
        d.mkdir(parents=True)
    not_a_dir.write_text("hello", encoding="utf-8")

    bundled = get_bundled_resources_dir().resolve()

    mock_agent = MagicMock()
    mock_agent.session_id = "sess-dirs"
    mock_agent.start = AsyncMock()
    mock_agent.stop = AsyncMock()
    spawner = _FakeSpawner(mock_agent)

    client = FactoryACPClient(
        workspace=ws,
        config_dir=cfg_dir,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[res_a, res_b, res_a, missing_dir],
        additional_directories=[
            bundled,
            extra_abs,
            "extra_rel",
            str(res_b),
            missing_dir,
            not_a_dir,
            "   ",
        ],
        discover_apm_resources=False,
        silent=True,
        spawner=spawner,
    )
    await client.start()

    expected = [
        res_a.resolve(),
        res_b.resolve(),
        bundled,
        extra_abs.resolve(),
        extra_rel.resolve(),
    ]
    assert client.additional_directories == expected
    assert len(spawner.create_agent_kwargs) == 1
    assert spawner.create_agent_kwargs[0]["additional_directories"] == expected


async def test_client_forwards_bundled_dir_without_external_resource_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundled resources dir is forwarded even when no external resource_dirs are configured."""
    monkeypatch.delenv("FACTORY_RESOURCES_DIR", raising=False)
    monkeypatch.delenv("FACTORY_RESOURCES_DIRS", raising=False)

    ws = tmp_path / "ws"
    ws.mkdir()

    mock_agent = MagicMock()
    mock_agent.session_id = "sess-bundled"
    mock_agent.start = AsyncMock()
    mock_agent.stop = AsyncMock()
    spawner = _FakeSpawner(mock_agent)

    client = FactoryACPClient(
        workspace=ws,
        agent_config=AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        spawner=spawner,
    )
    await client.start()

    expected = [get_bundled_resources_dir().resolve()]
    assert client.additional_directories == expected
    assert spawner.create_agent_kwargs[0]["additional_directories"] == expected


def _fork_test_client(
    tmp_path: Path,
    *,
    fork_from: str | None = None,
    agent_config: AgentConfig | None = None,
    handshake: SpawnHandshake | None = None,
    spawner_cls: type[_FakeSpawner] = _FakeSpawner,
) -> tuple[FactoryACPClient, MagicMock, _FakeSpawner]:
    """Build a client wired to a fake spawner for fork plumbing tests."""
    agent = MagicMock()
    agent.session_id = "sess-child"
    agent.start = AsyncMock()
    agent.stop = AsyncMock()
    agent.close_session = AsyncMock()
    agent.delete_session = AsyncMock(return_value=True)
    agent.set_config_option = AsyncMock()
    spawner = spawner_cls(agent, handshake)
    client = FactoryACPClient(
        workspace=tmp_path,
        agent_config=agent_config or AgentConfig(name="opencode"),
        resource_dirs=[],
        discover_apm_resources=False,
        silent=True,
        fork_from=fork_from,
        spawner=spawner,
    )
    return client, agent, spawner


_TEARDOWN_METHODS = ("close_session", "delete_session", "stop")


async def test_client_stop_deletes_session_before_stopping(tmp_path: Path) -> None:
    """AC-1: teardown closes, deletes, then stops the agent exactly once."""
    client, agent, _ = _fork_test_client(tmp_path)
    await client.start()
    agent.reset_mock()

    await client.stop()

    assert [name for name, *_ in agent.mock_calls] == list(_TEARDOWN_METHODS)
    assert client._agent is None

    await client.stop()

    assert [name for name, *_ in agent.mock_calls] == list(_TEARDOWN_METHODS)


async def test_client_stop_before_start_is_noop(tmp_path: Path) -> None:
    """AC-1: stop() before start() touches no agent."""
    client, agent, _ = _fork_test_client(tmp_path)

    await client.stop()

    assert agent.mock_calls == []
    assert client._agent is None


@pytest.mark.parametrize("failing", _TEARDOWN_METHODS)
async def test_client_stop_suppresses_teardown_errors(
    tmp_path: Path, failing: str
) -> None:
    """AC-2: a failing teardown step never blocks the remaining steps."""
    client, agent, _ = _fork_test_client(tmp_path)
    await client.start()
    agent.reset_mock()
    getattr(agent, failing).side_effect = RuntimeError(f"{failing} boom")

    await client.stop()

    for method in _TEARDOWN_METHODS:
        getattr(agent, method).assert_awaited_once()
    assert client._agent is None


async def test_client_stop_handles_unsupported_delete(tmp_path: Path) -> None:
    """AC-3: agents whose delete_session returns False still tear down cleanly."""
    client, agent, _ = _fork_test_client(tmp_path)
    await client.start()
    agent.delete_session = AsyncMock(return_value=False)

    await client.stop()

    agent.delete_session.assert_awaited_once_with("sess-child")
    agent.stop.assert_awaited_once()
    assert client._agent is None


async def test_client_stop_passes_session_id_after_close_clears_it(
    tmp_path: Path,
) -> None:
    """delete_session receives the original session_id even when close_session clears it."""
    client, agent, _ = _fork_test_client(tmp_path)
    await client.start()

    async def _close_and_clear() -> bool:
        agent.session_id = None
        return True

    agent.close_session = AsyncMock(side_effect=_close_and_clear)

    await client.stop()

    agent.close_session.assert_awaited_once()
    agent.delete_session.assert_awaited_once_with("sess-child")
    agent.stop.assert_awaited_once()
    assert client._agent is None


async def test_send_prompt_preserves_coincident_budget_breach(tmp_path: Path) -> None:
    """A budget breach fired on the same tick as natural turn completion is not dropped."""
    client, agent, _ = _fork_test_client(tmp_path)
    await client.start()

    async def _send_prompt_and_breach(*_args: object, **_kwargs: object) -> str:
        # Emit breaching usage synchronously before returning on the same tick.
        client.tracker.recorder.set_usage({"input_tokens": 500, "output_tokens": 500})
        return "end_turn"

    agent.send_prompt = AsyncMock(side_effect=_send_prompt_and_breach)
    result = await client.send_prompt(
        "hello",
        budget_check=lambda tokens, _cost: (
            "token cap exceeded" if tokens >= 500 else None
        ),
    )

    assert result.stop_reason == "end_turn"
    assert result.budget_breach == "token cap exceeded"


@pytest.mark.parametrize(
    ("init_fork", "start_fork", "expected"),
    [
        (None, None, None),
        ("sess-1", None, "sess-1"),
        (None, "sess-2", "sess-2"),
        ("sess-1", "sess-2", "sess-2"),
    ],
    ids=["fresh", "constructor", "start-arg", "start-overrides"],
)
async def test_client_forwards_fork_from_and_tracks_forked(
    tmp_path: Path,
    init_fork: str | None,
    start_fork: str | None,
    expected: str | None,
) -> None:
    """AC-5: ``fork_from`` reaches the spawn spec, with the ``start()`` argument winning."""
    client, agent, spawner = _fork_test_client(tmp_path, fork_from=init_fork)

    await client.start(fork_from=start_fork)

    assert spawner.specs[0].fork_from == expected
    assert agent.start.await_args.kwargs["fork_from"] == expected
    assert client.forked is (expected is not None)


class _UnsupportedForkSpawner(_FakeSpawner):
    """Spawner whose agent rejects ``session/fork`` like ``kiro`` does."""

    async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
        if spec.fork_from is not None:
            self.specs.append(spec)
            raise ForkUnsupportedError(
                f"Agent 'kiro' does not support session/fork (fork_from="
                f"{spec.fork_from!r})."
            )
        return await super().start(agent, spec)


async def test_client_fork_fallback_retries_fresh_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-6: unsupported fork falls back to a fresh session and still applies thought_level."""
    option = _thought_level_option()
    client, agent, spawner = _fork_test_client(
        tmp_path,
        fork_from="sess-1",
        agent_config=AgentConfig(name="kiro", thought_level="high"),
        handshake=SpawnHandshake(observed=True, config_options=[option]),
        spawner_cls=_UnsupportedForkSpawner,
    )

    with caplog.at_level(logging.WARNING, logger="acp_factory.acp.client"):
        await client.start()

    assert [spec.fork_from for spec in spawner.specs] == ["sess-1", None]
    assert client.forked is False
    assert "kiro" in caplog.text
    assert "sess-1" in caplog.text
    agent.set_config_option.assert_awaited_once_with(
        config_id="thought_level", value="high"
    )
    assert client.applied_thought_level == "high"


async def test_client_fork_fallback_failure_cleans_up_and_reraises(
    tmp_path: Path,
) -> None:
    """AC-6: a failed fresh-session retry re-raises after stopping the agent."""

    class _FailedRetrySpawner(_FakeSpawner):
        async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
            self.specs.append(spec)
            if spec.fork_from is not None:
                raise ForkUnsupportedError(
                    "Agent 'kiro' does not support session/fork."
                )
            raise RuntimeError("fresh session failed")

    client, agent, spawner = _fork_test_client(
        tmp_path,
        fork_from="sess-1",
        spawner_cls=_FailedRetrySpawner,
    )

    with pytest.raises(RuntimeError, match="fresh session failed"):
        await client.start()

    assert [spec.fork_from for spec in spawner.specs] == ["sess-1", None]
    assert client.forked is False
    agent.stop.assert_awaited_once()


def _focused_branch_config(**agent_kwargs: Any) -> FactoryConfig:
    return FactoryConfig(
        task="Inspect current HEAD.\n\n## Task Context\nIssue #113 review context.",
        active_stage="review",
        agent=AgentConfig(name="opencode", **agent_kwargs),
        branches=[
            StageBranchConfig(
                name="code-reviewer",
                prompt="Review code quality.",
                checks=[CheckConfig(name="ok", cmd="true")],
            )
        ],
    )


async def test_branch_fork_unsupported_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-5: unsupported session/fork falls back to a fresh session with task context."""
    spawner = FakeACPSpawner(unsupported_fork=True)

    with caplog.at_level(logging.WARNING, logger="acp_factory.acp.client"):
        outcome = await run_factory(_focused_branch_config(), tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert outcome.branch_outcomes[0].forked is False
    assert [spec.fork_from for spec in spawner.specs] == [
        None,
        "prime-session",
        None,
    ]
    assert "## Task Context" in spawner.agents[1].prompts[0]
    assert "session/fork" in caplog.text


async def test_branch_agent_override_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-6: an agent override skips forking, clears the inherited command, and keeps context."""
    cfg = _focused_branch_config(command=["base-binary"])
    cfg.branches[0] = cfg.branches[0].model_copy(update={"agent": "kiro"})
    spawner = FakeACPSpawner()

    with caplog.at_level(logging.WARNING, logger="acp_factory.runner.orchestrator"):
        outcome = await run_factory(cfg, tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    assert outcome.branch_outcomes[0].agent == "kiro"
    assert outcome.branch_outcomes[0].forked is False
    assert [spec.fork_from for spec in spawner.specs] == [None, None]
    assert spawner.specs[0].command == ["base-binary"]
    assert "base-binary" not in spawner.specs[1].command
    assert "## Task Context" in spawner.agents[1].prompts[0]
    assert "fresh session" in caplog.text


async def test_branch_teardown_runs_before_prime_cleanup(tmp_path: Path) -> None:
    """AC-4: branches fork first and tear down before the deferred prime cleanup."""
    spawner = FakeACPSpawner()

    outcome = await run_factory(_focused_branch_config(), tmp_path, spawner=spawner)

    assert outcome.succeeded is True
    branch_teardown = [
        "close:branch-session-2",
        "delete:branch-session-2",
        "stop:branch-session-2",
    ]
    prime_teardown = [
        "close:prime-session",
        "delete:prime-session",
        "stop:prime-session",
    ]
    assert spawner.events[-6:] == [*branch_teardown, *prime_teardown]
    assert spawner.events.index("start:branch-session-2") < spawner.events.index(
        "close:prime-session"
    )


@pytest.mark.parametrize("failing", ["prime", "branch"])
async def test_failed_session_still_tears_down_prime(
    tmp_path: Path, failing: str
) -> None:
    """AC-5: deferred prime cleanup runs even when a session fails mid-loop."""
    spawner = FakeACPSpawner(
        fail_prime=failing == "prime", fail_branch=failing == "branch"
    )

    outcome = await run_factory(_focused_branch_config(), tmp_path, spawner=spawner)

    assert outcome.succeeded is False
    assert spawner.events[-3:] == [
        "close:prime-session",
        "delete:prime-session",
        "stop:prime-session",
    ]

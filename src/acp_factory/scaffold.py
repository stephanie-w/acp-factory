"""Agent-aware scaffolding helpers for ``acp-factory init``."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acpterm import config as acpterm_config


@dataclass(frozen=True, slots=True)
class AgentProfile:
    """Scaffolding capabilities and defaults for a built-in or custom ACP agent."""

    name: str
    supports_fork: bool
    plan_mode: str | None
    build_mode: str | None
    supports_thought_level: bool
    stage_thought_levels: Mapping[str, str]
    acpterm_command: str
    guide_path: str | None


SCAFFOLD_STAGES: tuple[str, ...] = (
    "triage",
    "spec",
    "build",
    "review",
    "retro",
    "refactor-plan",
    "refactor-apply",
    "refactor-review",
)

_PLAN_MODE_STAGES = frozenset(
    {"triage", "spec", "review", "retro", "refactor-plan", "refactor-review"}
)
_BUILD_MODE_STAGES = frozenset({"build", "refactor-apply"})

AGENT_PROFILES: dict[str, AgentProfile] = {
    "opencode": AgentProfile(
        name="opencode",
        supports_fork=True,
        plan_mode="plan",
        build_mode=None,
        supports_thought_level=False,
        stage_thought_levels={},
        acpterm_command="opencode acp",
        guide_path="docs/agents/opencode.md",
    ),
    "copilot": AgentProfile(
        name="copilot",
        supports_fork=False,
        plan_mode=None,
        build_mode=None,
        supports_thought_level=True,
        stage_thought_levels={},
        acpterm_command="copilot --acp --excluded-tools skill task glob --no-ask-user",
        guide_path="docs/agents/copilot.md",
    ),
    "agy": AgentProfile(
        name="agy",
        supports_fork=False,
        plan_mode="plan",
        build_mode="default",
        supports_thought_level=True,
        stage_thought_levels={
            "triage": "low",
            "spec": "medium",
            "build": "low",
            "review": "high",
            "retro": "medium",
            "refactor-plan": "medium",
            "refactor-apply": "low",
            "refactor-review": "high",
        },
        acpterm_command="agy acp",
        guide_path="docs/agents/agy.md",
    ),
    "kiro": AgentProfile(
        name="kiro",
        supports_fork=True,
        plan_mode=None,
        build_mode=None,
        supports_thought_level=False,
        stage_thought_levels={},
        acpterm_command="kiro-cli acp --workspace-trust untrusted",
        guide_path="docs/agents/kiro.md",
    ),
}


def _validate_agent_name(name: object) -> str:
    """Validate an agent alias used in scaffolding flags and TOML output."""
    if not isinstance(name, str) or not name:
        raise ValueError("Agent name must be a non-empty string.")
    if any(
        char.isspace() or unicodedata.category(char).startswith("C") for char in name
    ):
        raise ValueError(
            f"Agent name {name!r} must not contain whitespace or control characters."
        )
    return name


def resolve_agent_profile(name: str) -> AgentProfile:
    """Resolve a built-in profile or return safe minimal defaults for custom agents."""
    validated = _validate_agent_name(name)
    profile = AGENT_PROFILES.get(validated)
    if profile is not None:
        return profile
    return AgentProfile(
        name=validated,
        supports_fork=False,
        plan_mode=None,
        build_mode=None,
        supports_thought_level=False,
        stage_thought_levels={},
        acpterm_command=f"{validated} acp",
        guide_path=None,
    )


def parse_stage_agent_overrides(items: Sequence[str] | None) -> dict[str, str]:
    """Parse repeatable ``<stage>=<agent>`` overrides (last occurrence wins)."""
    overrides: dict[str, str] = {}
    for item in items or ():
        if not isinstance(item, str) or "=" not in item:
            raise ValueError(
                f"Invalid --stage-agent value {item!r}: expected <stage>=<agent>."
            )
        stage, agent_name = item.split("=", 1)
        if not stage or not agent_name:
            raise ValueError(
                f"Invalid --stage-agent value {item!r}: both <stage> and <agent> "
                "must be non-empty."
            )
        if stage not in SCAFFOLD_STAGES:
            valid = ", ".join(SCAFFOLD_STAGES)
            raise ValueError(
                f"Unknown stage {stage!r} in --stage-agent. Valid stages: {valid}."
            )
        _validate_agent_name(agent_name)
        overrides[stage] = agent_name
    return overrides


def _toml_string(value: str) -> str:
    return json.dumps(value)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, Sequence):
        return "[" + ", ".join(_toml_string(str(item)) for item in value) + "]"
    return str(value)


_STAGE_FIELDS: dict[str, tuple[tuple[str, Any], ...]] = {
    "triage": (
        ("persona", "agents/triage.agent.md"),
        ("skills", ["issue-triage"]),
        ("prompt", "prompts/triage.md"),
        ("checks", ["validate-triage"]),
    ),
    "spec": (
        ("persona", "agents/architect.agent.md"),
        ("skills", ["spec-writer"]),
        ("prompt", "prompts/spec.md"),
        ("checks", ["validate-spec"]),
    ),
    "build": (
        ("pre", ["uv sync --frozen"]),
        ("persona", "agents/implementer.agent.md"),
        ("skills", ["tdd-builder"]),
        ("prompt", "prompts/build.md"),
        ("checks", ["lint", "test"]),
    ),
    "retro": (
        ("persona", "agents/architect.agent.md"),
        ("skills", ["retro"]),
        ("prompt", "prompts/retro.md"),
        ("checks", []),
    ),
    "refactor-plan": (
        ("revision_brief", True),
        ("persona", "agents/architect.agent.md"),
        ("skills", ["refactor-planner"]),
        ("prompt", "prompts/refactor-plan.md"),
        ("checks", ["validate-refactor-plan"]),
    ),
    "refactor-apply": (
        ("worktree", True),
        ("pre", ["uv sync --frozen"]),
        ("persona", "agents/implementer.agent.md"),
        ("skills", ["refactor-builder"]),
        ("prompt", "prompts/refactor-apply.md"),
        ("checks", ["lint", "test"]),
    ),
    "refactor-review": (
        ("worktree", True),
        ("require_clean_worktree", True),
        ("delta_review", True),
        ("inject_prior_notes_from", "refactor-apply"),
        ("persona", "agents/reviewer.agent.md"),
        ("skills", ["refactor-reviewer"]),
        ("prompt", "prompts/refactor-review.md"),
        ("checks", ["validate-review"]),
    ),
}

_BUILD_DIFF_GUARDRAIL_COMMENTS: tuple[str, ...] = (
    "# max_changed_files = 25  # Optional post-build diff blast-radius guardrail",
    "# max_diff_lines = 1000",
    '# diff_ignore_patterns = ["*.snap", "docs/generated/*"]',
)

_HEADER_BLOCK = """# .factory/config.toml — Multi-stage acp-factory configuration
version = "1"

[github]
blocked_by = "auto"

[agent]
"""

_AGENT_SETTINGS_BLOCK = """timeout = 600

[guardrails]
enabled = true

[retry]
max_attempts = 3
keep_worktree_on_failure = true

[budget]
max_tokens_per_run = 300000
max_cost_usd = 2.00
"""

_CHECKS_BLOCK = r"""[checks.validate-triage]
command = "uv run \"$FACTORY_SKILLS_DIR/issue-triage/scripts/validate_triage.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-spec]
command = "uv run \"$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-refactor-plan]
command = "uv run \"$FACTORY_SKILLS_DIR/refactor-planner/scripts/validate_refactor_plan.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-review]
command = "uv run \"$FACTORY_SKILLS_DIR/code-reviewer/scripts/validate_review.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-security]
command = "uv run \"$FACTORY_SKILLS_DIR/security-auditor/scripts/validate_security.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.lint]
command = "base=\"${FACTORY_BASE_BRANCH:-main}\"; ref=$(git rev-parse --verify --quiet \"$base\" >/dev/null && printf '%s' \"$base\" || printf 'origin/%s' \"$base\"); git diff --name-only --diff-filter=ACMR \"$ref\" -- '*.py' | xargs -r uv run --frozen ruff check"

[checks.test]
command = "uv run --frozen pytest"

[checks.review]
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"

[checks.security]
persona = "agents/security.agent.md"
skills = ["security-auditor"]
prompt = "prompts/security.md"
"""


def _stage_mode(profile: AgentProfile, stage: str) -> str | None:
    if stage in _PLAN_MODE_STAGES:
        return profile.plan_mode
    if stage in _BUILD_MODE_STAGES:
        return profile.build_mode
    return None


def _render_stage_header(stage: str, profile: AgentProfile) -> list[str]:
    lines = [
        f"[stages.{stage}]",
        f"agent = {_toml_string(profile.name)}",
    ]
    mode = _stage_mode(profile, stage)
    if mode is not None:
        lines.append(f"mode = {_toml_string(mode)}")
    if profile.supports_thought_level:
        thought_level = profile.stage_thought_levels.get(stage)
        if thought_level is not None:
            lines.append(f"thought_level = {_toml_string(thought_level)}")
    lines.append("read_only = false")
    return lines


def _render_review_stage(profile: AgentProfile) -> list[str]:
    lines = _render_stage_header("review", profile)
    lines.append("require_clean_worktree = true")
    if profile.supports_fork:
        lines.append(
            "# branch_concurrency = 2  # Run clean-worktree branches concurrently (default: 1, sequential)"
        )
        lines.extend(
            [
                'persona = "agents/reviewer.agent.md"',
                'prompt = "prompts/review-prime.md"',
                "checks = []",
                "",
                "[[stages.review.branches]]",
                'name = "code-reviewer"',
                'persona = "agents/reviewer.agent.md"',
                'skills = ["code-reviewer"]',
                'prompt = "prompts/review.md"',
                'checks = ["validate-review"]',
                "",
                "[[stages.review.branches]]",
                'name = "security-auditor"',
                'persona = "agents/security.agent.md"',
                'skills = ["security-auditor"]',
                'prompt = "prompts/security.md"',
                'checks = ["validate-security"]',
            ]
        )
    else:
        lines.extend(
            [
                'persona = "agents/reviewer.agent.md"',
                'skills = ["code-reviewer"]',
                'prompt = "prompts/review.md"',
                'checks = ["validate-review", "security"]',
            ]
        )
    return lines


def render_multi_stage_config(
    default_agent: str = "opencode",
    stage_overrides: Mapping[str, str] | None = None,
) -> str:
    """Render a multi-stage ``.factory/config.toml`` for the selected agents."""
    default_agent = _validate_agent_name(default_agent)
    overrides = dict(stage_overrides or {})
    for stage, agent_name in overrides.items():
        if stage not in SCAFFOLD_STAGES:
            valid = ", ".join(SCAFFOLD_STAGES)
            raise ValueError(
                f"Unknown stage {stage!r} in stage overrides. Valid stages: {valid}."
            )
        _validate_agent_name(agent_name)

    blocks: list[str] = [
        f"{_HEADER_BLOCK}name = {_toml_string(default_agent)}\n{_AGENT_SETTINGS_BLOCK}"
    ]
    for stage in SCAFFOLD_STAGES:
        profile = resolve_agent_profile(overrides.get(stage, default_agent))
        if stage == "review":
            lines = _render_review_stage(profile)
        else:
            lines = _render_stage_header(stage, profile)
            lines.extend(
                f"{key} = {_toml_value(value)}" for key, value in _STAGE_FIELDS[stage]
            )
            if stage in _BUILD_MODE_STAGES:
                lines.extend(_BUILD_DIFF_GUARDRAIL_COMMENTS)
        blocks.append("\n".join(lines))

    blocks.append(_CHECKS_BLOCK.rstrip("\n"))
    return "\n\n".join(blocks) + "\n"


@dataclass(frozen=True, slots=True)
class AcptermReadiness:
    """Result of inspecting ``~/.acpterm/config.json`` for missing agent aliases."""

    missing: tuple[str, ...]
    warning: str | None = None


def inspect_acpterm_readiness(
    referenced_agents: Sequence[str],
    *,
    config_file: Path | None = None,
) -> AcptermReadiness:
    """Inspect the host acpterm config read-only for missing referenced agents."""
    ordered = tuple(dict.fromkeys(referenced_agents))
    config_path = (
        Path(config_file)
        if config_file is not None
        else Path(acpterm_config.CONFIG_FILE)
    )
    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return AcptermReadiness(missing=ordered)
    except OSError as exc:
        return AcptermReadiness(
            missing=ordered,
            warning=(
                f"Could not read {config_path}: {exc}. "
                "Treating all referenced agents as unconfigured."
            ),
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return AcptermReadiness(
            missing=ordered,
            warning=(
                f"Could not parse {config_path}: {exc}. "
                "Treating all referenced agents as unconfigured."
            ),
        )
    if not isinstance(data, dict):
        return AcptermReadiness(
            missing=ordered,
            warning=(
                f"Could not parse {config_path}: expected a JSON object. "
                "Treating all referenced agents as unconfigured."
            ),
        )
    agents = data.get("agents", {})
    if not isinstance(agents, dict):
        return AcptermReadiness(
            missing=ordered,
            warning=(
                f"Could not parse {config_path}: 'agents' must be a JSON object. "
                "Treating all referenced agents as unconfigured."
            ),
        )
    missing = tuple(agent for agent in ordered if agent not in agents)
    return AcptermReadiness(missing=missing)


def format_acpterm_readiness_hint(readiness: AcptermReadiness) -> str | None:
    """Format a copy-pasteable readiness hint, or return ``None`` when ready."""
    lines: list[str] = []
    if readiness.warning is not None:
        lines.append(f"Warning: {readiness.warning}")
    if not readiness.missing:
        return "\n".join(lines) if lines else None

    missing_agents: dict[str, str] = {}
    guides: list[str] = []
    for name in readiness.missing:
        profile = resolve_agent_profile(name)
        missing_agents[name] = profile.acpterm_command
        guide = profile.guide_path or "docs/agents/README.md"
        if guide not in guides:
            guides.append(guide)

    snippet = json.dumps({"agents": missing_agents}, indent=2)
    lines.extend(
        [
            "Host ~/.acpterm/config.json is missing entries for: "
            + ", ".join(readiness.missing),
            "Add this snippet to ~/.acpterm/config.json:",
            snippet,
            "Agent guide(s): " + ", ".join(guides),
        ]
    )
    return "\n".join(lines)

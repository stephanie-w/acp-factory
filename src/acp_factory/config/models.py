"""Core configuration models, path constants, and pure resolvers."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from ..repo import resolve_main_repo_root
from ..resources import (
    load_markdown_or_inline as _load_markdown_or_inline,
)

DEFAULT_CONFIG_FILES = (
    ".factory/config.toml",
    ".factory/config.yaml",
    ".factory/config.yml",
    "factory.toml",
    "factory.yaml",
    "factory.yml",
)

USER_CONFIG_FILES = (
    Path("~/.acp-factory/config.yaml"),
    Path("~/.acp-factory/config.yml"),
    Path("~/.acp-factory/config.toml"),
    Path("~/.config/acp-factory/config.yaml"),
    Path("~/.config/acp-factory/config.yml"),
    Path("~/.config/acp-factory/config.toml"),
)

USER_FLEET_FILES = (
    Path("~/.acp-factory/fleet.yaml"),
    Path("~/.acp-factory/fleet.yml"),
    Path("~/.acp-factory/fleet.toml"),
    Path("~/.config/acp-factory/fleet.yaml"),
    Path("~/.config/acp-factory/fleet.yml"),
    Path("~/.config/acp-factory/fleet.toml"),
)

USER_PROFILE_DIRS = (
    Path("~/.config/acp-factory/profiles"),
    Path("~/.acp-factory/profiles"),
)

USER_FACTORY_DIRS = (
    Path("~/.config/acp-factory/factories"),
    Path("~/.acp-factory/factories"),
)


def _config_const[T](name: str, default: T) -> T:
    """Resolve a facade-level path constant so monkeypatches take effect at call time."""
    module = sys.modules.get("acp_factory.config")
    if module is None:
        return default
    return cast(T, getattr(module, name, default))


def _validate_thought_level(value: object) -> str | None:
    """Normalize a configured ACP ``thought_level`` value.

    ACP option values are agent-defined opaque strings (for example ``"low"`` or
    ``"budget_10k"``), so only the shape is validated here. Surrounding
    whitespace is stripped while internal casing is preserved; the value is
    checked against the agent's advertised options at session setup time.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("thought_level must be a non-empty string")
    return value.strip()


ThoughtLevel = Annotated[str | None, BeforeValidator(_validate_thought_level)]


class AgentConfig(BaseModel):
    """ACP worker agent configuration (global or stage-specific)."""

    name: str = Field(
        default="opencode", description="acpterm agent alias or binary name"
    )
    command: list[str] | None = Field(
        default=None,
        description="Explicit command list to spawn the ACP server (e.g. ['kiro-cli', 'acp'])",
    )
    model: str | None = Field(default=None, description="Optional LLM model override")
    mode: str | None = Field(
        default=None, description="Optional agent mode override (e.g. 'plan', 'code')"
    )
    thought_level: ThoughtLevel = Field(
        default=None,
        description=(
            "Optional ACP reasoning/thinking level applied via session config options "
            "(values are agent-defined, e.g. 'low', 'medium', 'high')"
        ),
    )
    read_only: bool = Field(
        default=False,
        description="Run the agent in read-only mode (disables file writes)",
    )
    enable_fs: bool = Field(
        default=True,
        description=(
            "Advertise client fs/read_text_file and fs/write_text_file capabilities "
            "at ACP initialize time"
        ),
    )
    suppress_reads: bool = Field(
        default=False,
        description=(
            "Collapse noisy file-read payloads in live terminal streaming into "
            "compact line/size summaries"
        ),
    )
    persona: str | None = Field(
        default=None,
        description="Path to a persona Markdown file (or inline role persona text)",
    )
    skills: list[str] = Field(
        default_factory=list,
        description="Paths or APM skill names (SKILL.md) attached to the agent session",
    )
    instructions: list[str] = Field(
        default_factory=list,
        description="Explicit instruction Markdown paths attached to the agent session",
    )
    discover_apm_resources: bool | None = Field(
        default=None,
        description="Override workspace/APM auto-discovery of skills and instructions",
    )
    timeout: int = Field(default=600, ge=1, description="Per-turn timeout in seconds")

    @model_validator(mode="before")
    @classmethod
    def _normalize_command(
        cls, data: str | dict[str, Any] | AgentConfig
    ) -> dict[str, Any] | AgentConfig:
        if isinstance(data, str):
            return {"name": data}
        if isinstance(data, dict):
            cmd = data.get("command")
            if isinstance(cmd, str):
                data = dict(data)
                data["command"] = shlex.split(cmd)
            if data.get("command") and "name" not in data:
                data = dict(data)
                data["name"] = Path(data["command"][0]).name
        return data


def _validate_non_empty_reference(value: str | None, field_name: str) -> str | None:
    """Trim a nullable reference name and reject blank strings."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must be a non-empty string")
    return stripped


class WorkerConfig(BaseModel):
    """Reusable execution-identity fields referenced by stages and branches."""

    agent: str | None = Field(
        default=None, description="Optional acpterm agent alias or binary name"
    )
    command: list[str] | None = Field(
        default=None,
        description="Optional explicit command list to spawn the ACP server",
    )
    model: str | None = Field(default=None, description="Optional LLM model override")
    mode: str | None = Field(
        default=None, description="Optional agent mode override (e.g. 'plan', 'build')"
    )
    thought_level: ThoughtLevel = Field(
        default=None, description="Optional ACP reasoning/thinking level"
    )
    read_only: bool | None = Field(
        default=None, description="Whether the worker runs in read-only mode"
    )
    enable_fs: bool | None = Field(
        default=None, description="Client filesystem capability override"
    )
    suppress_reads: bool | None = Field(
        default=None, description="Live terminal read-suppression override"
    )
    discover_apm_resources: bool | None = Field(
        default=None, description="Override workspace/APM auto-discovery"
    )
    persona: str | None = Field(
        default=None,
        description="Path to a persona Markdown file or inline persona text",
    )
    skills: list[str] = Field(
        default_factory=list, description="Skill paths or APM skill names"
    )
    instructions: list[str] = Field(
        default_factory=list, description="Instruction Markdown paths"
    )
    timeout: int | None = Field(
        default=None, ge=1, description="Per-turn timeout in seconds"
    )
    thought_max_chars: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="Maximum agent thought characters in transcripts",
    )
    env: dict[str, str] = Field(
        default_factory=dict, description="Environment variables for the worker"
    )
    strip_env: list[str] = Field(
        default_factory=list, description="Environment variable names to strip"
    )
    keep_env: list[str] = Field(
        default_factory=list,
        description="Environment variable names to preserve even if sensitive",
    )
    sandbox: str | None = Field(
        default=None, description="Optional named sandbox reference"
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_worker(
        cls, data: dict[str, Any] | WorkerConfig
    ) -> dict[str, Any] | WorkerConfig:
        if isinstance(data, dict):
            cmd = data.get("command")
            if isinstance(cmd, str):
                data = dict(data)
                data["command"] = shlex.split(cmd)
        return data

    @field_validator("sandbox")
    @classmethod
    def _normalize_sandbox_ref(cls, value: str | None) -> str | None:
        return _validate_non_empty_reference(value, "worker sandbox")


def _merge_agent_config(
    base: AgentConfig,
    *,
    name: str | None = None,
    command: list[str] | str | None = None,
    model: str | None = None,
    mode: str | None = None,
    thought_level: str | None = None,
    read_only: bool | None = None,
    enable_fs: bool | None = None,
    suppress_reads: bool | None = None,
    persona: str | None = None,
    skills: list[str] | None = None,
    append_skills: bool = False,
    leading_instructions: list[str] | None = None,
    instructions: list[str] | None = None,
    discover_apm_resources: bool | None = None,
    inherit_discover_apm_resources: bool = False,
    fallback_discover_apm_resources: bool | None = None,
    timeout: int | None = None,
) -> AgentConfig:
    """Apply a partial agent override onto a deep copy of ``base``.

    This is the single inherited-field resolver shared by
    :meth:`FactoryConfig.resolve_stage`, :meth:`FactoryConfig.resolve_repo_stage`,
    and :meth:`FactoryConfig.with_overrides`. Field precedence is:

    - ``name``/``command``: a non-``None`` ``name`` wins and clears the inherited
      ``command``. A non-``None`` ``command`` (a list or a shell-like string split
      with :func:`shlex.split`) sets ``command`` and, when ``name`` is ``None``
      and the parsed command is non-empty, derives ``name`` from the command's
      binary basename. ``None`` inherits the base value.
    - Scalars (``model``, ``mode``, ``thought_level``, ``read_only``, ``enable_fs``,
      ``suppress_reads``, ``persona``, ``timeout``): non-``None`` overrides win;
      ``None`` inherits. A non-``None`` ``thought_level`` is normalized via
      :func:`_validate_thought_level`.
    - ``skills``: a non-empty list replaces the inherited skills, or is appended
      to them (deduplicated in order) when ``append_skills`` is true. ``None`` or
      an empty list inherits the base skills.
    - ``instructions``: merged in order as ``leading_instructions``, inherited
      instructions, then ``instructions``, deduplicated with ``dict.fromkeys``.
      When both extra lists are ``None`` the inherited list is left untouched.
    - ``discover_apm_resources``: a non-``None`` override wins. Otherwise, when
      ``inherit_discover_apm_resources`` is true and the inherited value is
      ``None``, it falls back to ``fallback_discover_apm_resources``.

    Args:
        base: Agent configuration to inherit from; never mutated.
        name: Optional agent name or alias.
        command: Optional explicit command list or shell-like command string.
        model: Optional LLM model override.
        mode: Optional agent mode override.
        thought_level: Optional ACP reasoning level override.
        read_only: Optional read-only flag override.
        enable_fs: Optional client filesystem capability override.
        suppress_reads: Optional live terminal read-suppression override.
        persona: Optional persona path or inline text override.
        skills: Optional skills to replace or append.
        append_skills: Append (deduplicated) instead of replacing ``skills``.
        leading_instructions: Instructions placed before inherited instructions.
        instructions: Instructions appended after inherited instructions.
        discover_apm_resources: Optional APM discovery override.
        inherit_discover_apm_resources: Apply the fallback when unset and inherited.
        fallback_discover_apm_resources: Fallback APM discovery value.
        timeout: Optional per-turn timeout override.

    Returns:
        A deep-copied ``AgentConfig`` with the non-``None`` overrides applied.
    """
    merged = base.model_copy(deep=True)

    if name is not None:
        merged.name = name
        merged.command = None
    if command is not None:
        cmd_parts = shlex.split(command) if isinstance(command, str) else list(command)
        merged.command = cmd_parts
        if name is None and cmd_parts:
            merged.name = Path(cmd_parts[0]).name

    if model is not None:
        merged.model = model
    if mode is not None:
        merged.mode = mode
    if thought_level is not None:
        merged.thought_level = _validate_thought_level(thought_level)
    if read_only is not None:
        merged.read_only = read_only
    if enable_fs is not None:
        merged.enable_fs = enable_fs
    if suppress_reads is not None:
        merged.suppress_reads = suppress_reads
    if persona is not None:
        merged.persona = persona

    if skills:
        if append_skills:
            merged.skills = list(dict.fromkeys([*merged.skills, *skills]))
        else:
            merged.skills = list(skills)

    if leading_instructions is not None or instructions is not None:
        merged.instructions = list(
            dict.fromkeys(
                [
                    *(leading_instructions or []),
                    *merged.instructions,
                    *(instructions or []),
                ]
            )
        )

    if discover_apm_resources is not None:
        merged.discover_apm_resources = discover_apm_resources
    elif inherit_discover_apm_resources and merged.discover_apm_resources is None:
        merged.discover_apm_resources = fallback_discover_apm_resources

    if timeout is not None:
        merged.timeout = timeout

    return merged


class ContextCommandConfig(BaseModel):
    """A pre-Turn-1 shell command whose bounded stdout is injected into the prompt."""

    cmd: str = Field(
        min_length=1,
        validation_alias=AliasChoices("cmd", "command"),
        description="Shell command to execute before Turn 1.",
    )
    name: str | None = Field(
        default=None,
        description="Optional section heading for the injected output.",
    )
    description: str | None = Field(
        default=None,
        description="Optional guidance displayed above the command output explaining how to use it.",
    )
    max_chars: int | None = Field(
        default=None,
        ge=1,
        description="Optional cap on this command's injected output body in characters.",
    )
    timeout: int | None = Field(
        default=None,
        ge=1,
        description="Optional per-command execution timeout override in seconds.",
    )


class CheckConfig(BaseModel):
    """A single validation check (either a shell command or an agent review prompt)."""

    name: str = Field(description="Human-readable name for the check")
    cmd: str | None = Field(
        default=None, description="Deterministic shell command to execute"
    )
    prompt: str | None = Field(
        default=None,
        description="Review prompt (inline text or path to a .md file) evaluated by the ACP agent",
    )
    agent: str | None = Field(
        default=None,
        description="Optional agent override for review prompt checks (enables cross-agent review)",
    )
    model: str | None = Field(
        default=None,
        description="Optional model override for review prompt checks",
    )
    thought_level: ThoughtLevel = Field(
        default=None,
        description=(
            "Optional ACP reasoning/thinking level for review prompt checks; "
            "inherits the active stage agent level when unset"
        ),
    )
    persona: str | None = Field(
        default=None,
        description="Optional persona Markdown path for review prompt checks",
    )
    skills: list[str] = Field(
        default_factory=list,
        description="Optional skill paths (SKILL.md) attached during review prompt checks",
    )
    instructions: list[str] = Field(
        default_factory=list,
        description="Optional instruction Markdown paths attached during review prompt checks",
    )
    discover_apm_resources: bool | None = Field(
        default=None,
        description="Override workspace/APM auto-discovery for this prompt check",
    )
    read_only: bool = Field(
        default=True,
        description="Whether this review prompt check runs the ACP session in read-only mode",
    )
    timeout: int = Field(
        default=300, ge=1, description="Timeout in seconds for this check"
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_shorthand(
        cls, data: str | dict[str, Any] | CheckConfig
    ) -> dict[str, Any] | CheckConfig:
        if isinstance(data, str):
            return {"name": data, "cmd": data}
        if isinstance(data, dict) and "command" in data and "cmd" not in data:
            data = dict(data)
            data["cmd"] = data.pop("command")
        return data

    @model_validator(mode="after")
    def _validate_check_type(self) -> CheckConfig:
        if not self.cmd and not self.prompt:
            raise ValueError(
                f"Check '{self.name}' must specify either 'cmd' ('command') or 'prompt'."
            )
        if self.cmd and self.prompt:
            raise ValueError(
                f"Check '{self.name}' cannot specify both 'cmd' and 'prompt'."
            )
        return self


class StageBranchConfig(BaseModel):
    """A forked sub-branch of a stage (e.g. code-reviewer, security-auditor).

    Unset agent-level overrides inherit from the resolved stage agent; unset
    ``skills`` inherit the stage skills while ``instructions`` always append.
    """

    name: str = Field(description="Unique branch name within the declaring stage")
    worker: str | None = Field(
        default=None, description="Optional reusable worker reference"
    )
    title: str | None = Field(
        default=None,
        description="Optional report heading override (defaults to a humanized name)",
    )
    persona: str | None = Field(
        default=None, description="Branch persona Markdown path or inline role text"
    )
    skills: list[str] = Field(
        default_factory=list,
        description="Branch skill paths or APM skill names; replaces inherited stage skills when set",
    )
    instructions: list[str] = Field(
        default_factory=list,
        description="Branch instruction Markdown paths appended to inherited stage instructions",
    )
    prompt: str | None = Field(
        default=None, description="Branch prompt Markdown path or inline text"
    )
    checks: list[str | CheckConfig] = Field(
        default_factory=list,
        description="Check names (referencing [checks.<name>]) or inline CheckConfig definitions",
    )
    agent: str | None = Field(
        default=None, description="Optional branch agent override"
    )
    model: str | None = Field(
        default=None, description="Optional branch model override"
    )
    thought_level: ThoughtLevel = Field(
        default=None, description="Optional branch ACP reasoning/thinking level"
    )
    timeout: int | None = Field(
        default=None, ge=1, description="Optional branch per-turn timeout in seconds"
    )
    suppress_reads: bool | None = Field(
        default=None,
        description=(
            "Branch-specific live terminal read-suppression switch; overrides "
            "the resolved stage agent suppress_reads"
        ),
    )

    @field_validator("worker")
    @classmethod
    def _normalize_worker_ref(cls, value: str | None) -> str | None:
        return _validate_non_empty_reference(value, "branch worker")

    @field_validator("title")
    @classmethod
    def _normalize_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @model_validator(mode="after")
    def _validate_name(self) -> StageBranchConfig:
        stripped = self.name.strip()
        if not stripped:
            raise ValueError("branch name must be a non-empty string")
        self.name = stripped
        return self


def _resolve_checks(
    items: list[str | CheckConfig],
    *,
    named_checks: dict[str, CheckConfig],
    config_dir: Path | None,
    workspace: Path | None,
    resource_dirs: list[Path],
) -> list[CheckConfig]:
    """Resolve named, inline, or shorthand checks and inline their prompt files."""
    resolved_checks: list[CheckConfig] = []
    for item in items:
        if isinstance(item, CheckConfig):
            chk = item.model_copy(deep=True)
        elif item in named_checks:
            chk = named_checks[item].model_copy(deep=True)
        else:
            # Treat unknown strings as shell command shorthands.
            chk = CheckConfig(name=item, cmd=item)

        if chk.prompt:
            chk.prompt = _load_markdown_or_inline(
                chk.prompt,
                config_dir=config_dir,
                workspace=workspace,
                resource_dirs=resource_dirs,
            )
        resolved_checks.append(chk)
    return resolved_checks


def _resolve_branch(
    branch: StageBranchConfig,
    *,
    base_agent: AgentConfig,
    stage_prompt: str | None,
    config_dir: Path | None,
    workspace: Path | None,
    resource_dirs: list[Path],
    named_checks: dict[str, CheckConfig],
    workers: Mapping[str, WorkerConfig] | None = None,
) -> StageBranchConfig:
    """Return a copy of ``branch`` with stage defaults inherited and files loaded."""
    branch_base = base_agent
    worker = (
        workers.get(branch.worker) if workers is not None and branch.worker else None
    )
    if worker is not None:
        branch_base = _merge_agent_config(
            base_agent,
            name=worker.agent,
            command=worker.command,
            model=worker.model,
            mode=worker.mode,
            thought_level=worker.thought_level,
            read_only=worker.read_only,
            enable_fs=worker.enable_fs,
            suppress_reads=worker.suppress_reads,
            persona=worker.persona,
            skills=worker.skills,
            instructions=worker.instructions,
            discover_apm_resources=worker.discover_apm_resources,
            timeout=worker.timeout,
        )
    updates: dict[str, Any] = {
        "agent": branch.agent if branch.agent is not None else branch_base.name,
        "model": branch.model if branch.model is not None else branch_base.model,
        "thought_level": (
            branch.thought_level
            if branch.thought_level is not None
            else branch_base.thought_level
        ),
        "timeout": (
            branch.timeout if branch.timeout is not None else branch_base.timeout
        ),
        "suppress_reads": (
            branch.suppress_reads
            if branch.suppress_reads is not None
            else branch_base.suppress_reads
        ),
        "persona": (
            branch.persona if branch.persona is not None else branch_base.persona
        ),
        "skills": list(branch.skills) or list(branch_base.skills),
        "instructions": list(
            dict.fromkeys([*branch_base.instructions, *branch.instructions])
        ),
        "prompt": (
            _load_markdown_or_inline(
                branch.prompt,
                config_dir=config_dir,
                workspace=workspace,
                resource_dirs=resource_dirs,
            )
            if branch.prompt is not None
            else stage_prompt
        ),
        "checks": _resolve_checks(
            branch.checks,
            named_checks=named_checks,
            config_dir=config_dir,
            workspace=workspace,
            resource_dirs=resource_dirs,
        ),
    }
    return branch.model_copy(update=updates, deep=True)


class StageConfig(BaseModel):
    """Configuration for a named workflow stage (e.g. triage, spec, build, review, done)."""

    worker: str | None = Field(
        default=None, description="Optional reusable worker reference"
    )
    sandbox: str | None = Field(
        default=None, description="Optional named sandbox reference"
    )
    _cleared_fields: set[str] = PrivateAttr(default_factory=set)
    agent: str | None = Field(
        default=None, description="Stage-specific acpterm agent alias"
    )
    command: list[str] | None = Field(
        default=None, description="Stage-specific explicit agent command"
    )
    model: str | None = Field(
        default=None, description="Stage-specific LLM model override"
    )
    mode: str | None = Field(
        default=None, description="Stage-specific operating mode (e.g. 'plan', 'code')"
    )
    thought_level: ThoughtLevel = Field(
        default=None,
        description=(
            "Stage-specific ACP reasoning/thinking level; overrides [agent].thought_level"
        ),
    )
    read_only: bool | None = Field(
        default=None, description="Enforce read-only mode during this stage"
    )
    enable_fs: bool | None = Field(
        default=None,
        description=(
            "Stage-specific client filesystem capability switch; overrides "
            "[agent].enable_fs"
        ),
    )
    suppress_reads: bool | None = Field(
        default=None,
        description=(
            "Stage-specific live terminal read-suppression switch; overrides "
            "[agent].suppress_reads"
        ),
    )
    persona: str | None = Field(
        default=None,
        description="Path to stage persona Markdown file (e.g. 'agents/implementer.agent.md')",
    )
    skills: list[str] = Field(
        default_factory=list,
        description="List of SKILL.md paths or APM skill identifiers for this stage",
    )
    instructions: list[str] = Field(
        default_factory=list,
        description="Explicit instruction Markdown paths for this stage",
    )
    discover_apm_resources: bool | None = Field(
        default=None,
        description="Override workspace/APM auto-discovery for this stage",
    )
    prompt: str | None = Field(
        default=None,
        description="Path to stage Markdown prompt file (e.g. 'BUILD.md') or inline instructions",
    )
    pre: list[str] = Field(
        default_factory=list,
        description="Pre-stage setup commands (e.g. ['apm install --frozen', 'uv sync'])",
    )
    context_commands: list[str | ContextCommandConfig] = Field(
        default_factory=list,
        description=(
            "Optional shell commands (plain strings or ContextCommandConfig tables) "
            "run before Turn 1 whose bounded stdout is pre-injected into the initial prompt."
        ),
    )
    checks: list[str | CheckConfig] = Field(
        default_factory=list,
        description="Check names (referencing [checks.<name>]) or inline CheckConfig definitions",
    )
    timeout: int | None = Field(
        default=None, ge=1, description="Stage-specific per-turn timeout in seconds"
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Stage-specific environment variables merged into checks and agent subprocesses",
    )
    strip_env: list[str] = Field(
        default_factory=list,
        description="Stage-specific additional environment variable names to strip from workspace subprocesses",
    )
    keep_env: list[str] = Field(
        default_factory=list,
        description="Stage-specific environment variable names to preserve even if they match sensitive patterns",
    )
    thought_max_chars: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description=(
            "Maximum agent thought characters in markdown/condensed transcripts. "
            "0 omits thoughts; unset preserves full markdown/history and the default summary preview."
        ),
    )
    max_changed_files: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        description=(
            "Optional post-build diff blast-radius limit on changed files; unset disables."
        ),
    )
    max_diff_lines: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        description=(
            "Optional post-build diff blast-radius limit on added+deleted lines; unset disables."
        ),
    )
    diff_ignore_patterns: list[str] = Field(
        default_factory=list,
        description=(
            "Glob patterns (full path or basename) excluded from blast-radius counting."
        ),
    )
    worktree: bool | None = Field(
        default=None,
        description="Run this stage inside the persistent `.worktrees/issue-<id>` worktree.",
    )
    require_clean_worktree: bool | None = Field(
        default=None,
        description="Abort and bounce back when the issue worktree has uncommitted changes.",
    )
    delta_review: bool | None = Field(
        default=None,
        description="Snapshot HEAD before review and inject Round 2+ delta review briefs.",
    )
    inject_prior_notes_from: str | None = Field(
        default=None,
        description="Attach latest implementation/refactor notes produced by the named prior stage.",
    )
    revision_brief: bool | None = Field(
        default=None,
        description="Inject an incremental revision brief when updating an existing factory block.",
    )
    orchestrator_only: bool | None = Field(
        default=None,
        description="Execute the stage's transition action directly without spawning an ACP agent.",
    )
    branches: list[StageBranchConfig] = Field(
        default_factory=list,
        description="Optional forked sub-branches (e.g. code-reviewer, security-auditor) for this stage",
    )
    branch_concurrency: int = Field(
        default=1,
        ge=1,
        strict=True,
        description=(
            "Maximum number of stage branches to execute concurrently; "
            "values > 1 require read_only=True for every branch agent."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_stage(
        cls, data: dict[str, Any] | StageConfig
    ) -> dict[str, Any] | StageConfig:
        if isinstance(data, dict):
            cmd = data.get("command")
            if isinstance(cmd, str):
                data = dict(data)
                data["command"] = shlex.split(cmd)
        return data

    @field_validator("worker")
    @classmethod
    def _normalize_worker_ref(cls, value: str | None) -> str | None:
        return _validate_non_empty_reference(value, "stage worker")

    @field_validator("sandbox")
    @classmethod
    def _normalize_sandbox_ref(cls, value: str | None) -> str | None:
        return _validate_non_empty_reference(value, "stage sandbox")

    @model_validator(mode="after")
    def _validate_branch_names(self) -> StageConfig:
        seen: set[str] = set()
        duplicates: list[str] = []
        for branch in self.branches:
            if branch.name in seen and branch.name not in duplicates:
                duplicates.append(branch.name)
            seen.add(branch.name)
        if duplicates:
            raise ValueError(
                f"Duplicate stage branch name(s): {', '.join(sorted(duplicates))}"
            )
        return self


@dataclass(frozen=True, slots=True)
class StageCapabilities:
    """Resolved execution capabilities for a workflow stage."""

    worktree: bool = False
    require_clean_worktree: bool = False
    delta_review: bool = False
    inject_prior_notes_from: str | None = None
    revision_brief: bool = False
    orchestrator_only: bool = False


DEFAULT_READ_ONLY_STAGES: frozenset[str] = frozenset(
    {"triage", "spec", "review", "retro", "refactor-plan", "refactor-review"}
)

_BUILTIN_STAGE_CAPABILITIES: dict[str, StageCapabilities] = {
    "spec": StageCapabilities(revision_brief=True),
    "build": StageCapabilities(worktree=True),
    "review": StageCapabilities(
        worktree=True,
        require_clean_worktree=True,
        delta_review=True,
        inject_prior_notes_from="build",
    ),
    "done": StageCapabilities(orchestrator_only=True),
    "refactor-plan": StageCapabilities(revision_brief=True),
    "refactor-apply": StageCapabilities(worktree=True),
    "refactor-review": StageCapabilities(
        worktree=True,
        require_clean_worktree=True,
        delta_review=True,
        inject_prior_notes_from="refactor-apply",
    ),
}


class BudgetConfig(BaseModel):
    """Execution budget guardrails to limit tokens, financial cost, and turns."""

    max_tokens_per_run: int | None = Field(
        default=None,
        ge=1,
        description="Cumulative token limit across all turns in a run",
    )
    max_cost_usd: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description="Cumulative cost limit in USD across all turns in a run",
    )
    max_turns: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of agent turns allowed in a run",
    )


class RetryConfig(BaseModel):
    """Retry and feedback loop configuration."""

    max_attempts: int = Field(default=3, ge=1, description="Maximum agent attempts")
    keep_worktree_on_failure: bool = Field(
        default=True, description="Preserve temporary git worktree when run fails"
    )
    keep_worktree_on_success: bool = Field(
        default=False, description="Preserve temporary git worktree when run succeeds"
    )
    max_output_lines: int = Field(
        default=150,
        ge=10,
        description="Maximum lines of check output to include in retry feedback prompts",
    )
    rate_limit_max_retries: int = Field(
        default=1,
        ge=0,
        description=(
            "Maximum bounded-backoff retries on transient provider rate limits "
            "before deferring the run"
        ),
    )
    rate_limit_backoff_seconds: float = Field(
        default=5.0,
        ge=0.0,
        allow_inf_nan=False,
        description=(
            "Base exponential backoff delay in seconds for transient provider "
            "rate limits (capped at 60s per retry)"
        ),
    )


class GuardrailsConfig(BaseModel):
    """Guardrails policy configuration to contain agent file access and block dangerous commands."""

    enabled: bool = Field(
        default=True,
        description="Whether workspace path containment and command guardrails are enforced",
    )
    nudges: bool = Field(
        default=True,
        description=(
            "Whether token-economy redirect nudges (grep/find/lockfile redirects) are "
            "enforced; disable for abort-on-reject agents"
        ),
    )
    denied_commands: list[str] = Field(
        default_factory=list,
        description="Additional custom command substrings or regex patterns to deny",
    )
    allowed_paths: list[str] = Field(
        default_factory=list,
        description=(
            "Deprecated no-op retained for config compatibility; filesystem "
            "containment is enforced by the OS sandbox"
        ),
    )
    blocked_paths: list[str] = Field(
        default_factory=list,
        description=(
            "Workspace-relative or absolute paths to block from direct access and file-dump commands"
        ),
    )


SandboxBackend = Literal["none", "bwrap", "podman"]
SandboxNetwork = Literal["host", "none"]


class SandboxConfig(BaseModel):
    """OS-level process sandbox configuration (ADR-0004)."""

    backend: SandboxBackend = Field(
        default="none",
        description="OS sandbox backend: 'none' (disabled), 'bwrap', or 'podman'.",
    )
    image: str | None = Field(
        default=None,
        description="Container image required when backend = 'podman'.",
    )
    network: SandboxNetwork = Field(
        default="host",
        description="Network mode: 'host' (default, LLM API & corporate proxy friendly) or 'none'.",
    )
    use_default_agent_paths: bool = Field(
        default=True,
        description="Auto-mount known auth/state dirs for the active agent when present on host.",
    )
    agent_rw_paths: list[str] = Field(
        default_factory=list,
        description="Additional host paths (supports ~ and $ENV_VAR) mounted read-write for agent auth/state.",
    )
    extra_ro_paths: list[str] = Field(
        default_factory=list,
        description="Additional host paths mounted read-only inside the sandbox.",
    )
    extra_rw_paths: list[str] = Field(
        default_factory=list,
        description="Additional host paths mounted read-write inside the sandbox.",
    )
    mask_env_file: bool = Field(
        default=True,
        description="Overlay workspace .env with /dev/null inside the sandbox.",
    )
    offline_uv: bool = Field(
        default=True,
        description="Set UV_OFFLINE=1 and ephemeral /tmp cache dirs inside the sandbox.",
    )
    bwrap_binary: str = Field(
        default="bwrap",
        description="Bubblewrap executable name or path when backend = 'bwrap'.",
    )
    podman_binary: str = Field(
        default="podman",
        description="Podman executable name or path when backend = 'podman'.",
    )

    @model_validator(mode="after")
    def _validate_backend_requirements(self) -> SandboxConfig:
        if self.backend == "podman" and not (self.image and self.image.strip()):
            raise ValueError(
                "sandbox.image is required when sandbox.backend = 'podman'"
            )
        return self


def _normalize_sandbox_cli_paths(
    paths: list[str],
    *,
    field_name: str,
    flag: str,
) -> list[str]:
    """Trim CLI mount paths, reject blank entries, and deduplicate in order."""
    normalized: list[str] = []
    for raw in paths:
        stripped = raw.strip()
        if not stripped:
            raise ValueError(f"{field_name} ({flag}) entries must not be empty")
        normalized.append(stripped)
    return list(dict.fromkeys(normalized))


BlockedByMode = Literal["auto", "required", "off"]


class GitHubConfig(BaseModel):
    """GitHub Issue dependency (`blockedBy`) query policy."""

    blocked_by: BlockedByMode = Field(
        default="auto",
        description=(
            "How to request native `blockedBy` dependency edges: 'auto' probes and "
            "falls back when unsupported, 'required' fails closed, 'off' omits the "
            "field entirely (useful on GHES without Issue Dependencies)."
        ),
    )


class FleetConfig(BaseModel):
    """Fleet orchestration configuration (multi-repo runs)."""

    repositories: dict[str, str] = Field(
        default_factory=dict,
        description="Map of 'owner/repo' to an explicit local checkout path (absolute or ~-relative).",
    )
    max_active_branches_per_repo: int = Field(
        default=1,
        ge=1,
        description=(
            "Reserved for future per-repo concurrency. The fleet runner currently "
            "advances at most one build/review/pr-ready branch per repository regardless "
            "of this value."
        ),
    )
    max_review_rounds: int | None = Field(
        default=None,
        ge=1,
        description="Review round circuit-breaker cap (factory:needs-human). When unset, inherits the top-level max_review_rounds.",
    )

    @classmethod
    def from_file(cls, path: Path) -> FleetConfig:
        """Load a fleet configuration from a YAML or TOML file.

        Supports both an explicit ``[fleet]`` table and flat root-level keys
        (``repositories``, ``max_active_branches_per_repo``, ``max_review_rounds``)
        so operators do not have to remember which nesting style to use.
        """
        from .registry import parse_mapping_file

        resolved_path = path.expanduser().resolve()
        data = parse_mapping_file(resolved_path, kind="fleet config")
        fleet_data = data.get("fleet", data)
        if not isinstance(fleet_data, dict):
            raise ValueError(
                f"Fleet configuration file {resolved_path} must contain a 'fleet' table "
                "or root-level fleet keys."
            )
        return cls.model_validate(fleet_data)


def discover_fleet_config(fleet_config_path: Path | None = None) -> FleetConfig | None:
    """Load an explicit fleet file or discover the operator-level default.

    When ``fleet_config_path`` is supplied it must exist (raising ``FileNotFoundError``).
    Otherwise ``USER_FLEET_FILES`` is checked in order and the first existing file wins;
    ``None`` is returned when no operator-level fleet file is present.
    """
    from .registry import find_unique_candidate

    if fleet_config_path is not None:
        return FleetConfig.from_file(fleet_config_path)
    discovered = find_unique_candidate(
        list(_config_const("USER_FLEET_FILES", USER_FLEET_FILES)),
        kind="fleet config",
    )
    if discovered is None:
        return None
    return FleetConfig.from_file(discovered)


def _normalize_runs_dir(raw: str | Path, workspace: Path) -> Path:
    """Expand and anchor an explicit runs directory outside the repository workspace."""
    main_root = resolve_main_repo_root(workspace).resolve()
    candidate = Path(str(raw).strip()).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (main_root / candidate).resolve()

    workspace_root = workspace.resolve()
    if resolved == workspace_root or resolved.is_relative_to(workspace_root):
        raise ValueError(
            f"runs_dir/FACTORY_RUNS_DIR ({raw!r}) resolves inside the repository "
            f"workspace ({workspace_root}). Run artifacts must live outside the "
            "repository workspace to avoid dirtying git status and leaking transcripts; "
            "leave unset for the default XDG data directory "
            "(~/.local/share/acp-factory/runs/<slug>-<hash12>) or point to an external "
            "directory such as $RUNNER_TEMP/factory-runs."
        )
    if resolved == main_root or resolved.is_relative_to(main_root):
        raise ValueError(
            f"runs_dir/FACTORY_RUNS_DIR ({raw!r}) resolves inside the main repository "
            f"root ({main_root}). Run artifacts must live outside the repository "
            "workspace to avoid dirtying git status and leaking transcripts; leave unset "
            "for the default XDG data directory "
            "(~/.local/share/acp-factory/runs/<slug>-<hash12>) or point to an external "
            "directory such as $RUNNER_TEMP/factory-runs."
        )
    return resolved


def _default_runs_dir(workspace: Path) -> Path:
    """Return the repo-scoped XDG data directory used when no runs_dir is configured."""
    xdg_raw = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_home = Path(xdg_raw).expanduser() if xdg_raw else None
    data_home = (
        xdg_home
        if xdg_home is not None and xdg_home.is_absolute()
        else Path.home() / ".local" / "share"
    )

    main_root = resolve_main_repo_root(workspace)
    slug = re.sub(r"[^a-z0-9._-]+", "-", main_root.name.lower()).strip("-._") or "repo"
    digest = hashlib.sha256(str(main_root).encode("utf-8")).hexdigest()[:12]
    return (data_home / "acp-factory" / "runs" / f"{slug}-{digest}").resolve()


def resolve_runs_dir(
    workspace: Path,
    *,
    runs_dir: str | Path | None = None,
) -> Path:
    """Resolve the directory that stores run artifacts for ``workspace``.

    Precedence (highest first): the ``FACTORY_RUNS_DIR`` environment variable,
    the explicit ``runs_dir`` argument, then a repo-scoped directory under the
    XDG data home. Blank values are treated as unset. Explicit relative paths
    anchor at the main repository root so linked worktrees share one bucket.
    Explicit paths resolving equal to or inside the workspace or main repository
    root are rejected with ``ValueError``. This function performs no filesystem
    writes.
    """
    env_runs_dir = os.environ.get("FACTORY_RUNS_DIR", "").strip()
    if env_runs_dir:
        return _normalize_runs_dir(env_runs_dir, workspace)
    if runs_dir is not None and str(runs_dir).strip():
        return _normalize_runs_dir(runs_dir, workspace)
    return _default_runs_dir(workspace)


_SAFE_BASE_REF_RE = re.compile(r"^[A-Za-z0-9._/@^~+-]+$")


def validate_base_branch(value: object) -> str | None:
    """Normalize a base branch ref and reject unsafe/ambiguous values.

    Blank strings mean "auto-detect", so they normalize to ``None``. Refs
    beginning with ``-`` could be parsed as command options, embedded
    whitespace cannot form a single valid git/gh argument, and shell/markdown
    metacharacters are rejected as defense-in-depth.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("base_branch must be a string or null")
    stripped = value.strip()
    if not stripped:
        return None
    if stripped.startswith("-"):
        raise ValueError("base_branch must not start with '-'")
    if any(char.isspace() for char in stripped):
        raise ValueError("base_branch must not contain whitespace")
    if not _SAFE_BASE_REF_RE.fullmatch(stripped):
        raise ValueError(
            "base_branch contains unsafe characters; only git ref characters "
            "(letters, digits, '.', '_', '/', '@', '^', '~', '+', '-') are allowed"
        )
    return stripped

"""Configuration parser for acp-factory (YAML/TOML, multi-stage .factory/config.toml + CLI overrides)."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from .repo import resolve_main_repo_root
from .resources import (
    load_markdown_or_inline as _load_markdown_or_inline,
)
from .resources import (
    resolve_resource_dirs as resolve_resource_dirs,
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
    Path("~/.acp-factory/config.toml"),
    Path("~/.config/acp-factory/config.toml"),
)

USER_FLEET_FILES = (
    Path("~/.acp-factory/fleet.toml"),
    Path("~/.config/acp-factory/fleet.toml"),
)

USER_PROFILE_DIRS = (
    Path("~/.config/acp-factory/profiles"),
    Path("~/.acp-factory/profiles"),
)

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_profile_name(value: object) -> str:
    """Validate and normalize a named config profile identifier.

    Profile names are used as filenames under ``.factory/profiles`` and the user
    profile directory, so path traversal and option-like values are rejected.
    """
    if not isinstance(value, str):
        raise ValueError("profile name must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError("profile name must be a non-empty string")
    if ".." in stripped:
        raise ValueError("profile name must not contain '..'")
    if (
        "/" in stripped
        or "\\" in stripped
        or "\x00" in stripped
        or any(char.isspace() for char in stripped)
    ):
        raise ValueError(
            "profile name must not contain path separators, NUL, or whitespace"
        )
    if not _PROFILE_NAME_RE.fullmatch(stripped):
        raise ValueError(
            "profile name must match ^[A-Za-z0-9][A-Za-z0-9._-]*$ "
            "(letters, digits, '.', '_', '-')"
        )
    return stripped


def find_profile_file(
    name: str,
    workspace: Path,
    *,
    allow_user_defaults: bool = True,
) -> Path:
    """Locate a named profile TOML file, checking repo-local before user-global paths."""
    profile_name = validate_profile_name(name)
    candidates: list[Path] = [
        workspace / ".factory" / "profiles" / f"{profile_name}.toml",
        resolve_main_repo_root(workspace)
        / ".factory"
        / "profiles"
        / f"{profile_name}.toml",
    ]
    if allow_user_defaults:
        for profile_dir in USER_PROFILE_DIRS:
            candidates.append(profile_dir.expanduser() / f"{profile_name}.toml")

    searched: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            key = candidate.resolve()
        except OSError:
            key = candidate.absolute()
        if key in seen:
            continue
        seen.add(key)
        searched.append(candidate)
        if candidate.is_file():
            return candidate

    searched_text = "\n".join(f"  - {path}" for path in searched)
    raise FileNotFoundError(
        f"Profile '{profile_name}' not found. Searched paths:\n{searched_text}"
    )


def resolve_profile_name(
    profile: str | None = None,
    env_profile: str | None = None,
    user_default_profile: object | None = None,
    base_default_profile: object | None = None,
) -> str | None:
    """Resolve the active profile name in precedence order.

    Precedence (highest first): explicit ``--profile``, non-empty
    ``FACTORY_PROFILE``, user-global ``default_profile``, then the loaded
    base/repo ``default_profile``. Empty ``FACTORY_PROFILE`` is treated as unset.
    """
    if profile is not None:
        return validate_profile_name(profile)
    if env_profile not in (None, ""):
        return validate_profile_name(env_profile)
    if user_default_profile is not None:
        return validate_profile_name(user_default_profile)
    if base_default_profile is not None:
        return validate_profile_name(base_default_profile)
    return None


def _read_user_default_profile() -> object | None:
    """Return ``default_profile`` from the first user config that defines it."""
    for user_path in USER_CONFIG_FILES:
        candidate = user_path.expanduser()
        if not candidate.is_file():
            continue
        try:
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(
                f"Invalid TOML in configuration file {candidate}: {exc}"
            ) from exc
        if isinstance(data, dict) and "default_profile" in data:
            return data["default_profile"]
    return None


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
) -> StageBranchConfig:
    """Return a copy of ``branch`` with stage defaults inherited and files loaded."""
    updates: dict[str, Any] = {
        "agent": branch.agent if branch.agent is not None else base_agent.name,
        "model": branch.model if branch.model is not None else base_agent.model,
        "thought_level": (
            branch.thought_level
            if branch.thought_level is not None
            else base_agent.thought_level
        ),
        "timeout": (
            branch.timeout if branch.timeout is not None else base_agent.timeout
        ),
        "suppress_reads": (
            branch.suppress_reads
            if branch.suppress_reads is not None
            else base_agent.suppress_reads
        ),
        "persona": (
            branch.persona if branch.persona is not None else base_agent.persona
        ),
        "skills": list(branch.skills) or list(base_agent.skills),
        "instructions": list(
            dict.fromkeys([*base_agent.instructions, *branch.instructions])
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


TransitionAction = Literal[
    "none",
    "update_issue_block",
    "publish_pr",
    "cleanup_worktree",
]
BlockMode = Literal[
    "preserve",
    "replace",
    "append_section",
    "findings",
    "clear_findings",
]


class TransitionConfig(BaseModel):
    """Declarative outcome rule mapping a stage status token to the next label and side-effect."""

    label: str = Field(
        description="Target GitHub label to apply when this transition fires."
    )
    action: TransitionAction = Field(
        default="none",
        description="Built-in orchestrator side-effect executed on transition.",
    )
    block_mode: BlockMode = Field(
        default="preserve",
        description="How to update the `<!-- factory:start/end -->` Issue Body block.",
    )
    section_title: str | None = Field(
        default=None,
        description=(
            "Optional heading prefix used with `block_mode = 'append_section'` "
            "(supports `{token}` formatting)."
        ),
    )
    replace_existing: bool = Field(
        default=False,
        description=(
            "When true with `block_mode = 'append_section'`, replace the block with "
            "the headed section instead of appending after the existing block."
        ),
    )
    max_rounds: int | None = Field(
        default=None,
        ge=1,
        description="Optional round circuit-breaker cap (used with `block_mode = 'findings'`).",
    )
    on_max_rounds_label: str = Field(
        default="factory:needs-human",
        description="Fallback label when `max_rounds` is reached.",
    )
    summary: str = Field(
        default="",
        description="Optional human-readable transition summary template (supports `{token}`).",
    )
    status: str | None = Field(
        default=None,
        description="Optional normalized status name for StageVerdict.status (defaults to lowercased token).",
    )
    record_review_report: bool = Field(
        default=False,
        description="When true, populate StageVerdict.review_report with the cleaned stage output.",
    )

    @model_validator(mode="after")
    def _validate_labels(self) -> TransitionConfig:
        if not self.label.strip():
            raise ValueError("TransitionConfig.label must be a non-empty string.")
        self.label = self.label.strip()
        if not self.on_max_rounds_label.strip():
            raise ValueError(
                "TransitionConfig.on_max_rounds_label must be a non-empty string."
            )
        self.on_max_rounds_label = self.on_max_rounds_label.strip()
        return self


class FlowConfig(BaseModel):
    """Declarative multi-stage workflow state machine over reusable stages."""

    entry: str | None = Field(
        default=None,
        description=(
            "Entry stage name for this flow. Required for custom flows; optional "
            "when partially overriding a built-in preset (inherits preset entry)."
        ),
    )
    transitions: dict[str, dict[str, TransitionConfig]] = Field(
        default_factory=dict,
        description="Per-stage mapping of uppercase status tokens (and optional 'DEFAULT') to transitions.",
    )
    open_questions_stages: list[str] = Field(
        default_factory=list,
        description=(
            "Stages where an `## Open Questions` heading escalates to `NEEDS_HUMAN` "
            "unless an explicit ready token (`SPEC_READY` or `READY`) is emitted."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_transition_tokens(
        cls, data: dict[str, Any] | FlowConfig
    ) -> dict[str, Any] | FlowConfig:
        if not isinstance(data, dict):
            return data
        raw_transitions = data.get("transitions")
        if isinstance(raw_transitions, dict):
            normalized: dict[str, Any] = {}
            for stage_name, token_map in raw_transitions.items():
                if isinstance(token_map, dict):
                    normalized[stage_name] = {
                        str(tok).strip().upper(): cfg for tok, cfg in token_map.items()
                    }
                else:
                    normalized[stage_name] = token_map
            data = dict(data)
            data["transitions"] = normalized
        return data

    @model_validator(mode="after")
    def _validate_entry(self) -> FlowConfig:
        if self.entry is not None:
            if not self.entry.strip():
                raise ValueError("FlowConfig.entry must be a non-empty stage name.")
            self.entry = self.entry.strip()
        return self


def _merge_flow_override(base: FlowConfig, override: FlowConfig) -> FlowConfig:
    """Deep-merge a partial `[flows.<builtin>]` override on top of a built-in preset."""
    merged_transitions: dict[str, dict[str, TransitionConfig]] = {
        stage: dict(tokens) for stage, tokens in base.transitions.items()
    }
    for stage, token_map in override.transitions.items():
        if stage in merged_transitions:
            merged_transitions[stage].update(token_map)
        else:
            merged_transitions[stage] = dict(token_map)
    return FlowConfig(
        entry=override.entry if override.entry is not None else base.entry,
        transitions=merged_transitions,
        open_questions_stages=(
            list(override.open_questions_stages)
            if "open_questions_stages" in override.model_fields_set
            else list(base.open_questions_stages)
        ),
    )


def _build_default_pr_flow() -> FlowConfig:
    """Return the built-in 5-stage PR workflow matching the legacy hardcoded state machine 1:1."""
    triage_escalate = TransitionConfig(
        label="factory:needs-human",
        action="update_issue_block",
        block_mode="append_section",
        section_title="## Triage Report (`{token}`)",
        replace_existing=True,
        summary="Triage requires human attention ({token})",
    )
    spec_escalate = TransitionConfig(
        label="factory:needs-human",
        action="update_issue_block",
        block_mode="replace",
        status="needs_human",
        summary="Spec has open questions -> waiting for human answers in comments",
    )
    review_accept = TransitionConfig(
        label="factory:pr-ready",
        action="publish_pr",
        block_mode="clear_findings",
        status="accepted",
        summary="Review accepted -> PR ready for Human Gate 2",
        record_review_report=True,
    )
    review_escalate = TransitionConfig(
        label="factory:needs-human",
        action="update_issue_block",
        block_mode="append_section",
        section_title="## Review Escalation",
        replace_existing=False,
        status="needs_human",
        summary="Review requires human decision",
        record_review_report=True,
    )
    review_revise = TransitionConfig(
        label="factory:build",
        action="update_issue_block",
        block_mode="findings",
        max_rounds=3,
        on_max_rounds_label="factory:needs-human",
        status="revision_needed",
        summary="Review requested revisions -> returning to factory:build",
        record_review_report=True,
    )
    return FlowConfig(
        entry="triage",
        open_questions_stages=["spec"],
        transitions={
            "triage": {
                "DUPLICATE": triage_escalate,
                "TOO_BIG": triage_escalate,
                "NEEDS_HUMAN": triage_escalate,
                "NEEDS_INPUT": triage_escalate,
                "STOP": triage_escalate,
                "TRIVIAL": TransitionConfig(
                    label="factory:spec-ready",
                    action="update_issue_block",
                    block_mode="append_section",
                    section_title="## Triage Report (`TRIVIAL`)",
                    replace_existing=True,
                    status="trivial",
                    summary=(
                        "Triage fast-tracked (TRIVIAL) -> waiting for Human Gate 1 "
                        "approval (factory:spec-ready)"
                    ),
                ),
                "DEFAULT": TransitionConfig(
                    label="factory:spec",
                    action="update_issue_block",
                    block_mode="append_section",
                    section_title="## Triage Report (`OK`)",
                    replace_existing=True,
                    status="ok",
                    summary="Triage passed -> ready for spec",
                ),
            },
            "spec": {
                "NEEDS_HUMAN": spec_escalate,
                "NEEDS_INPUT": spec_escalate,
                "OPEN_QUESTIONS": spec_escalate,
                "DEFAULT": TransitionConfig(
                    label="factory:spec-ready",
                    action="update_issue_block",
                    block_mode="replace",
                    status="spec_ready",
                    summary="Spec complete -> waiting for Human Gate 1 approval (factory:spec-ready)",
                ),
            },
            "build": {
                "DEFAULT": TransitionConfig(
                    label="factory:review",
                    action="none",
                    block_mode="preserve",
                    status="built",
                    summary="",
                ),
            },
            "review": {
                "ACCEPTED": review_accept,
                "PASS": review_accept,
                "HUMAN_DECISION_NEEDED": review_escalate,
                "NEEDS_HUMAN": review_escalate,
                "STOP": review_escalate,
                "DEFAULT": review_revise,
            },
            "done": {
                "DEFAULT": TransitionConfig(
                    label="factory:completed",
                    action="cleanup_worktree",
                    block_mode="preserve",
                    status="completed",
                    summary="",
                ),
            },
        },
    )


def _build_default_refactor_flow() -> FlowConfig:
    """Return the built-in 4-stage refactoring workflow (`flow:refactor`)."""
    plan_ready = TransitionConfig(
        label="factory:plan-ready",
        action="update_issue_block",
        block_mode="replace",
        status="plan_ready",
        summary="Refactor Contract complete -> waiting for Human Gate 1 approval (factory:plan-ready)",
    )
    plan_escalate = TransitionConfig(
        label="factory:needs-human",
        action="update_issue_block",
        block_mode="replace",
        status="needs_human",
        summary="Refactor plan requires human attention ({token})",
    )
    review_accept = TransitionConfig(
        label="factory:pr-ready",
        action="publish_pr",
        block_mode="clear_findings",
        status="accepted",
        summary="Refactor review accepted -> PR ready for Human Gate 2",
        record_review_report=True,
    )
    review_escalate = TransitionConfig(
        label="factory:needs-human",
        action="update_issue_block",
        block_mode="append_section",
        section_title="## Review Escalation",
        replace_existing=False,
        status="needs_human",
        summary="Refactor review requires human decision",
        record_review_report=True,
    )
    review_revise = TransitionConfig(
        label="factory:refactor-apply",
        action="update_issue_block",
        block_mode="findings",
        max_rounds=3,
        on_max_rounds_label="factory:needs-human",
        status="revision_needed",
        summary="Refactor review requested revisions -> returning to factory:refactor-apply",
        record_review_report=True,
    )
    return FlowConfig(
        entry="refactor-plan",
        open_questions_stages=["refactor-plan"],
        transitions={
            "refactor-plan": {
                "READY": plan_ready,
                "SPLIT_NEEDED": plan_escalate,
                "NEEDS_HUMAN": plan_escalate,
                "NEEDS_INPUT": plan_escalate,
                "DEFAULT": plan_ready,
            },
            "refactor-apply": {
                "FAIL": TransitionConfig(
                    label="factory:needs-human",
                    action="none",
                    block_mode="preserve",
                    status="failed",
                    summary="Refactor apply failed -> waiting for human intervention",
                ),
                "DEFAULT": TransitionConfig(
                    label="factory:refactor-review",
                    action="none",
                    block_mode="preserve",
                    status="applied",
                    summary="",
                ),
            },
            "refactor-review": {
                "ACCEPTED": review_accept,
                "PASS": review_accept,
                "HUMAN_DECISION_NEEDED": review_escalate,
                "NEEDS_HUMAN": review_escalate,
                "STOP": review_escalate,
                "DEFAULT": review_revise,
            },
            "done": {
                "DEFAULT": TransitionConfig(
                    label="factory:completed",
                    action="cleanup_worktree",
                    block_mode="preserve",
                    status="completed",
                    summary="",
                ),
            },
        },
    )


DEFAULT_PR_FLOW: FlowConfig = _build_default_pr_flow()
DEFAULT_REFACTOR_FLOW: FlowConfig = _build_default_refactor_flow()
BUILTIN_FLOWS: dict[str, FlowConfig] = {
    "pr": DEFAULT_PR_FLOW,
    "refactor": DEFAULT_REFACTOR_FLOW,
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


class AgentProfileConfig(BaseModel):
    """Partial ``[agent]`` overlay declared in a named profile TOML file."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    command: list[str] | str | None = None
    model: str | None = None
    mode: str | None = None
    thought_level: str | None = None
    read_only: bool | None = None
    enable_fs: bool | None = None
    suppress_reads: bool | None = None
    persona: str | None = None
    skills: list[str] | None = None
    instructions: list[str] | None = None
    discover_apm_resources: bool | None = None
    timeout: int | None = Field(default=None, ge=1)


class StageProfileConfig(BaseModel):
    """Partial ``[stage_defaults]`` / ``[stages.<name>]`` overlay for a profile."""

    model_config = ConfigDict(extra="forbid")

    agent: str | None = None
    command: list[str] | str | None = None
    model: str | None = None
    mode: str | None = None
    thought_level: str | None = None
    read_only: bool | None = None
    enable_fs: bool | None = None
    suppress_reads: bool | None = None
    persona: str | None = None
    skills: list[str] | None = None
    instructions: list[str] | None = None
    discover_apm_resources: bool | None = None
    prompt: str | None = None
    pre: list[str] | None = None
    context_commands: list[str | ContextCommandConfig] | None = None
    checks: list[str | CheckConfig] | None = None
    timeout: int | None = Field(default=None, ge=1)
    env: dict[str, str] | None = None
    strip_env: list[str] | None = None
    keep_env: list[str] | None = None
    thought_max_chars: int | None = Field(default=None, ge=0, strict=True)
    max_changed_files: int | None = Field(default=None, ge=1, strict=True)
    max_diff_lines: int | None = Field(default=None, ge=1, strict=True)
    diff_ignore_patterns: list[str] | None = None
    worktree: bool | None = None
    require_clean_worktree: bool | None = None
    delta_review: bool | None = None
    inject_prior_notes_from: str | None = None
    revision_brief: bool | None = None
    orchestrator_only: bool | None = None
    branches: list[StageBranchConfig] | None = None
    branch_concurrency: int | None = Field(default=None, ge=1, strict=True)


class BudgetProfileConfig(BaseModel):
    """Partial ``[budget]`` overlay declared in a named profile TOML file."""

    model_config = ConfigDict(extra="forbid")

    max_tokens_per_run: int | None = Field(default=None, ge=1)
    max_cost_usd: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    max_turns: int | None = Field(default=None, ge=1)


class RetryProfileConfig(BaseModel):
    """Partial ``[retry]`` overlay declared in a named profile TOML file."""

    model_config = ConfigDict(extra="forbid")

    max_attempts: int | None = Field(default=None, ge=1)
    keep_worktree_on_failure: bool | None = None
    keep_worktree_on_success: bool | None = None
    max_output_lines: int | None = Field(default=None, ge=10)
    rate_limit_max_retries: int | None = Field(default=None, ge=0)
    rate_limit_backoff_seconds: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False
    )


class GuardrailsProfileConfig(BaseModel):
    """Partial ``[guardrails]`` overlay declared in a named profile TOML file."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    nudges: bool | None = None
    denied_commands: list[str] | None = None
    allowed_paths: list[str] | None = (
        None  # Deprecated no-op for backward compatibility.
    )
    blocked_paths: list[str] | None = None


class SandboxProfileConfig(BaseModel):
    """Partial ``[sandbox]`` overlay declared in a named profile TOML file."""

    model_config = ConfigDict(extra="forbid")

    backend: SandboxBackend | None = None
    image: str | None = None
    network: SandboxNetwork | None = None
    use_default_agent_paths: bool | None = None
    agent_rw_paths: list[str] | None = None
    extra_ro_paths: list[str] | None = None
    extra_rw_paths: list[str] | None = None
    mask_env_file: bool | None = None
    offline_uv: bool | None = None
    bwrap_binary: str | None = None
    podman_binary: str | None = None


class ProfileConfig(BaseModel):
    """Named config profile loaded from ``.factory/profiles/<name>.toml``."""

    model_config = ConfigDict(extra="forbid")

    agent: AgentProfileConfig | None = None
    stage_defaults: StageProfileConfig | None = None
    stages: dict[str, StageProfileConfig] = Field(default_factory=dict)
    budget: BudgetProfileConfig | None = None
    retry: RetryProfileConfig | None = None
    guardrails: GuardrailsProfileConfig | None = None
    sandbox: SandboxProfileConfig | None = None

    _source_path: Path | None = PrivateAttr(default=None)

    @property
    def source_path(self) -> Path | None:
        return self._source_path

    @classmethod
    def from_file(cls, path: Path) -> ProfileConfig:
        """Load and validate a profile TOML file, surfacing its path on errors."""
        resolved = path.expanduser().resolve()
        if resolved.suffix.lower() != ".toml":
            raise ValueError(
                f"Unsupported profile file extension '{resolved.suffix}'. Use .toml."
            )
        if not resolved.is_file():
            raise FileNotFoundError(f"Profile file not found: {resolved}")
        try:
            data = tomllib.loads(resolved.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Invalid TOML in profile file {resolved}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Profile file {resolved} must contain a TOML table.")
        try:
            profile = cls.model_validate(data)
        except ValidationError as exc:
            raise _profile_validation_error(exc, resolved) from exc
        profile._source_path = resolved
        return profile

    def apply(
        self, base_cfg: FactoryConfig, *, name: str | None = None
    ) -> FactoryConfig:
        """Return ``base_cfg`` with this profile overlaid."""
        profile_name = name
        if profile_name is None and self._source_path is not None:
            profile_name = self._source_path.stem
        if profile_name is None:
            raise ValueError("profile name is required to apply this profile")
        return base_cfg.with_profile(self, name=profile_name)


def _profile_validation_error(exc: ValidationError, path: Path) -> ValidationError:
    """Re-raise a profile ``ValidationError`` with the source file in its title."""
    lines: list[Any] = []
    for error in exc.errors():
        entry: dict[str, Any] = {
            "type": error["type"],
            "loc": error["loc"],
            "input": error.get("input"),
        }
        if "ctx" in error:
            entry["ctx"] = error["ctx"]
        lines.append(entry)
    return ValidationError.from_exception_data(f"ProfileConfig({path})", lines)


def _profile_command_parts(command: list[str] | str | None) -> list[str] | None:
    """Normalize an overlay command to argv parts; empty means explicit clear."""
    if command is None:
        return None
    if isinstance(command, str):
        parts = shlex.split(command)
    else:
        parts = list(command)
    return parts or None


def _apply_agent_profile(base: AgentConfig, overlay: AgentProfileConfig) -> AgentConfig:
    """Overlay a profile ``[agent]`` section onto ``base`` with clearing support."""
    data = base.model_dump()
    fields = overlay.model_fields_set

    if "command" in fields:
        parts = _profile_command_parts(overlay.command)
        data["command"] = parts
        if parts is not None and "name" not in fields:
            data["name"] = Path(parts[0]).name
    if "name" in fields:
        if overlay.name is None or not overlay.name.strip():
            raise ValueError("profile [agent].name must be a non-empty string")
        data["name"] = overlay.name
        data["command"] = None

    for field_name in ("model", "mode", "thought_level", "persona"):
        if field_name in fields:
            value = getattr(overlay, field_name)
            data[field_name] = None if value in (None, "") else value
    for field_name in ("skills", "instructions"):
        if field_name in fields:
            value = getattr(overlay, field_name)
            data[field_name] = list(value) if value else []
    for field_name in (
        "read_only",
        "enable_fs",
        "suppress_reads",
        "discover_apm_resources",
        "timeout",
    ):
        if field_name in fields:
            value = getattr(overlay, field_name)
            if value is not None:
                data[field_name] = value
    return AgentConfig.model_validate(data)


def _apply_stage_profile(base: StageConfig, overlay: StageProfileConfig) -> StageConfig:
    """Overlay a profile stage section onto ``base`` with clearing support."""
    data = base.model_dump()
    fields = overlay.model_fields_set

    # Apply command before agent so an explicit agent in the same overlay wins
    # and clears the command; a command-only overlay clears an inherited agent.
    if "command" in fields:
        parts = _profile_command_parts(overlay.command)
        data["command"] = parts
        if parts is not None and "agent" not in fields:
            data["agent"] = None
    if "agent" in fields:
        agent = overlay.agent
        if agent is None or agent == "":
            data["agent"] = None
        else:
            if not agent.strip():
                raise ValueError(
                    "profile stage agent must be non-empty or empty to clear"
                )
            data["agent"] = agent
            data["command"] = None

    for field_name in (
        "model",
        "mode",
        "thought_level",
        "persona",
        "prompt",
        "inject_prior_notes_from",
    ):
        if field_name in fields:
            value = getattr(overlay, field_name)
            data[field_name] = None if value in (None, "") else value
    for field_name in (
        "skills",
        "instructions",
        "pre",
        "context_commands",
        "checks",
        "branches",
        "strip_env",
        "keep_env",
        "diff_ignore_patterns",
    ):
        if field_name in fields:
            value = getattr(overlay, field_name)
            data[field_name] = list(value) if value else []
    if "env" in fields:
        env_value = overlay.env
        if env_value:
            merged_env = dict(data.get("env") or {})
            merged_env.update(env_value)
            data["env"] = merged_env
        else:
            data["env"] = {}
    for field_name in (
        "read_only",
        "enable_fs",
        "suppress_reads",
        "discover_apm_resources",
        "timeout",
        "thought_max_chars",
        "max_changed_files",
        "max_diff_lines",
        "worktree",
        "require_clean_worktree",
        "delta_review",
        "revision_brief",
        "orchestrator_only",
        "branch_concurrency",
    ):
        if field_name in fields:
            value = getattr(overlay, field_name)
            if value is not None:
                data[field_name] = value
    return StageConfig.model_validate(data)


def _apply_budget_profile(
    base: BudgetConfig, overlay: BudgetProfileConfig
) -> BudgetConfig:
    data = base.model_dump()
    for field_name in overlay.model_fields_set:
        data[field_name] = getattr(overlay, field_name)
    return BudgetConfig.model_validate(data)


def _apply_retry_profile(base: RetryConfig, overlay: RetryProfileConfig) -> RetryConfig:
    data = base.model_dump()
    for field_name in overlay.model_fields_set:
        data[field_name] = getattr(overlay, field_name)
    return RetryConfig.model_validate(data)


def _apply_guardrails_profile(
    base: GuardrailsConfig, overlay: GuardrailsProfileConfig
) -> GuardrailsConfig:
    data = base.model_dump()
    for field_name in overlay.model_fields_set:
        data[field_name] = getattr(overlay, field_name)
    return GuardrailsConfig.model_validate(data)


def _apply_sandbox_profile(
    base: SandboxConfig, overlay: SandboxProfileConfig
) -> SandboxConfig:
    data = base.model_dump()
    for field_name in overlay.model_fields_set:
        value = getattr(overlay, field_name)
        if field_name == "image" and value in (None, ""):
            data[field_name] = None
        elif value is not None:
            data[field_name] = value
    return SandboxConfig.model_validate(data)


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
        """Load a fleet configuration from a TOML file.

        Supports both an explicit ``[fleet]`` table and flat root-level keys
        (``repositories``, ``max_active_branches_per_repo``, ``max_review_rounds``)
        so operators do not have to remember which nesting style to use.
        """
        resolved_path = path.expanduser().resolve()
        if resolved_path.suffix.lower() != ".toml":
            raise ValueError(
                f"Unsupported fleet config extension '{resolved_path.suffix}'. Use .toml."
            )
        if not resolved_path.is_file():
            raise FileNotFoundError(
                f"Fleet configuration file not found: {resolved_path}"
            )

        data: Any = tomllib.loads(resolved_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(
                f"Fleet configuration file {resolved_path} must contain a mapping/object."
            )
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
    if fleet_config_path is not None:
        return FleetConfig.from_file(fleet_config_path)
    for candidate in USER_FLEET_FILES:
        expanded = candidate.expanduser()
        if expanded.is_file():
            return FleetConfig.from_file(expanded)
    return None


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


def _validate_branch_concurrency(config: FactoryConfig) -> None:
    """Reject invalid branch concurrency or concurrent writes to a shared worktree.

    ``branch_concurrency`` must be a real integer >= 1. Values greater than 1 are
    permitted when every branch agent is read-only or when the active stage
    enforces ``require_clean_worktree = true`` (which passes ``--deny-writes``
    to ``factory-guardrails`` to block ACP file-write kinds while intentionally
    omitting userspace shell-write filtering per ADR-0002, relying on
    ``mode = "plan"`` and the post-run clean-worktree/HEAD integrity check).
    """
    concurrency = config.branch_concurrency
    if isinstance(concurrency, bool) or not isinstance(concurrency, int):
        raise ValueError(
            f"branch_concurrency must be an integer >= 1, got {concurrency!r}."
        )
    if concurrency < 1:
        raise ValueError(
            f"branch_concurrency must be an integer >= 1, got {concurrency!r}."
        )
    clean_worktree = config.stage_capabilities(
        config.active_stage
    ).require_clean_worktree
    if concurrency > 1 and not config.agent.read_only and not clean_worktree:
        stage_hint = (
            f" for stage '{config.active_stage}'" if config.active_stage else ""
        )
        raise ValueError(
            f"branch_concurrency > 1{stage_hint} requires read_only=True or "
            "require_clean_worktree=True; the resolved agent is writable "
            "(read_only=False) without clean-worktree enforcement."
        )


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


class FactoryConfig(BaseModel):
    """Top-level configuration for an acp-factory run."""

    version: str = Field(default="1")
    resources_dir: str | None = Field(
        default=None,
        description=(
            "Optional path to external AI resources catalog (agents/, prompts/, skills/). "
            "Can also be provided via the FACTORY_RESOURCES_DIR environment variable."
        ),
    )
    runs_dir: str | None = Field(
        default=None,
        description=(
            "Optional directory for run artifacts. Relative paths anchor at the main "
            "repository root. FACTORY_RUNS_DIR takes precedence; when unset, a repo-scoped "
            "directory under the XDG data home is used."
        ),
    )
    resource_dirs: list[str] = Field(
        default_factory=list,
        description=(
            "Ordered list of external AI resource catalog directories (orchestration, org policies, domain catalogs). "
            "Layered after resources_dir and before package-bundled defaults."
        ),
    )
    base_branch: str | None = Field(
        default=None,
        description=(
            "Optional integration/base branch for worktrees, reviews, and pull requests. "
            "When unset, the repository's default branch is auto-detected."
        ),
    )
    instructions: list[str] = Field(
        default_factory=list,
        description="Top-level instruction Markdown paths attached to all agent sessions",
    )
    discover_apm_resources: bool = Field(
        default=True,
        description="Auto-discover workspace/APM skills and instructions (.agents/skills/, .apm/, apm_modules/, .github/instructions/)",
    )
    agent: AgentConfig = Field(default_factory=AgentConfig)
    setup: list[str] = Field(default_factory=list)
    context_commands: list[str | ContextCommandConfig] = Field(
        default_factory=list,
        description=(
            "Optional shell commands (plain strings or ContextCommandConfig tables) "
            "run before Turn 1 whose bounded stdout is pre-injected into the initial prompt."
        ),
    )
    task: str = Field(default="")
    checks: list[CheckConfig] = Field(default_factory=list)
    named_checks: dict[str, CheckConfig] = Field(default_factory=dict)
    branches: list[StageBranchConfig] = Field(
        default_factory=list,
        description="Resolved stage branches populated by resolve_stage/resolve_repo_stage",
    )
    branch_concurrency: int = Field(
        default=1,
        ge=1,
        strict=True,
        description=(
            "Resolved maximum number of concurrently executing stage branches; "
            "values > 1 require a read-only resolved agent."
        ),
    )
    stages: dict[str, StageConfig] = Field(default_factory=dict)
    flows: dict[str, FlowConfig] = Field(
        default_factory=dict,
        description="Optional [flows.<name>] declarative workflow definitions overriding or extending built-in flows.",
    )
    active_stage: str | None = Field(default=None)
    default_profile: str | None = Field(
        default=None,
        description="Optional named profile selected when no --profile or FACTORY_PROFILE is set.",
    )
    active_profile: str | None = Field(
        default=None,
        description="Resolved named profile overlaid onto this config, if any.",
    )
    retry: RetryConfig = Field(default_factory=RetryConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)
    fleet: FleetConfig | None = Field(
        default=None,
        description="Optional [fleet] multi-repo/organization orchestration section.",
    )
    max_review_rounds: int = Field(
        default=3,
        ge=1,
        description="Top-level review round circuit-breaker cap (used when [fleet] is absent).",
    )
    worktree: bool = Field(default=False)
    dry_run: bool = Field(
        default=False,
        description="When true, never execute mutating gh/git push commands; output files and human commands instead.",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Custom environment variables injected into checks, setup, and ACP agent subprocesses.",
    )
    strip_env: list[str] = Field(
        default_factory=list,
        description="Additional environment variable names to strip from workspace subprocesses.",
    )
    keep_env: list[str] = Field(
        default_factory=list,
        description=(
            "Environment variable names to preserve even if they match sensitive "
            "credential patterns or DEFAULT_HOST_ENV_STRIP."
        ),
    )
    thought_max_chars: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description=(
            "Default maximum agent thought characters in markdown/condensed transcripts. "
            "Stage-level values override this."
        ),
    )
    max_changed_files: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        description=(
            "Resolved post-build diff blast-radius limit on changed files; unset disables."
        ),
    )
    max_diff_lines: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        description=(
            "Resolved post-build diff blast-radius limit on added+deleted lines; unset disables."
        ),
    )
    diff_ignore_patterns: list[str] = Field(
        default_factory=list,
        description=(
            "Resolved glob patterns (full path or basename) excluded from blast-radius counting."
        ),
    )

    _config_dir: Path | None = PrivateAttr(default=None)

    @field_validator("base_branch", mode="before")
    @classmethod
    def _normalize_base_branch(cls, value: object) -> str | None:
        """Strip a configured base branch and reject unsafe/ambiguous refs."""
        return validate_base_branch(value)

    @field_validator("default_profile", mode="before")
    @classmethod
    def _normalize_default_profile(cls, value: object) -> str | None:
        """Validate a configured default profile name when present."""
        if value is None:
            return None
        return validate_profile_name(value)

    @property
    def config_dir(self) -> Path | None:
        return self._config_dir

    @property
    def resolved_resources_dir(self) -> Path | None:
        """Return the primary resolved external resources catalog directory, if configured or discovered."""
        dirs = self.resolved_resource_dirs
        return dirs[0] if dirs else None

    @property
    def resolved_resource_dirs(self) -> list[Path]:
        """Return all resolved external AI resource catalog directories in precedence order."""
        return resolve_resource_dirs(
            resources_dir=self.resources_dir,
            resource_dirs=self.resource_dirs,
            config_dir=self._config_dir,
        )

    def resolve_runs_dir(self, workspace: Path) -> Path:
        """Return the resolved run-artifact directory for ``workspace``.

        Delegates to the module-level :func:`resolve_runs_dir`, honoring the
        ``FACTORY_RUNS_DIR`` environment variable before ``self.runs_dir``.
        """
        return resolve_runs_dir(workspace, runs_dir=self.runs_dir)

    @property
    def effective_max_review_rounds(self) -> int:
        """Return the review round cap, preferring `[fleet].max_review_rounds` when set."""
        if self.fleet is not None and self.fleet.max_review_rounds is not None:
            return self.fleet.max_review_rounds
        return self.max_review_rounds

    @model_validator(mode="after")
    def _validate_custom_flow_entries(self) -> FactoryConfig:
        """Require explicit `entry` on non-builtin custom flows."""
        for flow_name, flow_cfg in self.flows.items():
            if flow_name not in BUILTIN_FLOWS and flow_cfg.entry is None:
                raise ValueError(
                    f"Custom flow '{flow_name}' must specify a non-empty 'entry' stage."
                )
        return self

    @model_validator(mode="after")
    def _validate_branch_concurrency_setting(self) -> FactoryConfig:
        """Guard concurrent branch execution against a writable resolved agent."""
        _validate_branch_concurrency(self)
        return self

    def effective_flows(self) -> dict[str, FlowConfig]:
        """Return all available flows, merging built-in presets with partial or full overrides."""
        merged = dict(BUILTIN_FLOWS)
        for flow_name, flow_cfg in self.flows.items():
            if flow_name in merged:
                merged[flow_name] = _merge_flow_override(merged[flow_name], flow_cfg)
            else:
                merged[flow_name] = flow_cfg
        return merged

    def get_flow(self, flow_name: str = "pr") -> FlowConfig:
        """Resolve a named flow from configured flows or built-in presets."""
        key = flow_name.strip()
        merged = self.effective_flows()
        if key not in merged:
            available = ", ".join(sorted(merged.keys()))
            raise ValueError(
                f"Unknown flow '{flow_name}'. Available flows: {available}"
            )
        return merged[key]

    def stage_capabilities(self, stage_name: str | None) -> StageCapabilities:
        """Return effective capabilities for `stage_name`, combining StageConfig and legacy defaults."""
        if not stage_name:
            return StageCapabilities()
        defaults = _BUILTIN_STAGE_CAPABILITIES.get(stage_name, StageCapabilities())
        stage_cfg = self.stages.get(stage_name)
        if stage_cfg is None:
            return defaults
        return StageCapabilities(
            worktree=(
                stage_cfg.worktree
                if stage_cfg.worktree is not None
                else defaults.worktree
            ),
            require_clean_worktree=(
                stage_cfg.require_clean_worktree
                if stage_cfg.require_clean_worktree is not None
                else defaults.require_clean_worktree
            ),
            delta_review=(
                stage_cfg.delta_review
                if stage_cfg.delta_review is not None
                else defaults.delta_review
            ),
            inject_prior_notes_from=(
                stage_cfg.inject_prior_notes_from
                if stage_cfg.inject_prior_notes_from is not None
                else defaults.inject_prior_notes_from
            ),
            revision_brief=(
                stage_cfg.revision_brief
                if stage_cfg.revision_brief is not None
                else defaults.revision_brief
            ),
            orchestrator_only=(
                stage_cfg.orchestrator_only
                if stage_cfg.orchestrator_only is not None
                else defaults.orchestrator_only
            ),
        )

    def is_branch_contending_stage(self, stage_name: str | None) -> bool:
        """Return True when `stage_name` runs in a branch worktree and contends for a branch slot."""
        return self.stage_capabilities(stage_name).worktree

    def publish_pr_labels(self) -> set[str]:
        """Return all gate labels produced by `publish_pr` transitions across configured flows."""
        labels = {"factory:pr-ready"}
        for flow_cfg in self.effective_flows().values():
            for token_map in flow_cfg.transitions.values():
                for transition in token_map.values():
                    if transition.action == "publish_pr":
                        labels.add(transition.label)
        return labels

    def actionable_stage_labels(self) -> dict[str, str]:
        """Return `{label: stage}` for every actionable stage across all effective flows."""
        mapping: dict[str, str] = {}
        for flow_cfg in self.effective_flows().values():
            if flow_cfg.entry:
                mapping[f"factory:{flow_cfg.entry}"] = flow_cfg.entry
            for stage_name in flow_cfg.transitions:
                mapping[f"factory:{stage_name}"] = stage_name
        mapping["factory:done"] = "done"
        return mapping

    def resolve_issue_flow(
        self, labels: list[str], *, stage: str | None = None
    ) -> tuple[str, FlowConfig]:
        """Resolve `(flow_name, FlowConfig)` from `flow:<name>` labels or unique stage ownership.

        Rules:
        1. If an explicit `flow:<name>` label is present, use it (failing fast if unknown).
        2. Otherwise, if `stage` uniquely belongs to a single configured flow, infer that flow.
        3. Otherwise default to `pr`.
        4. If `stage` is provided and does not belong to the resolved flow (other than `done`),
           raise `ValueError`.
        """
        explicit_flow: str | None = None
        for lbl in labels:
            if lbl.startswith("flow:") and lbl.removeprefix("flow:").strip():
                explicit_flow = lbl.removeprefix("flow:").strip()
                break

        merged = self.effective_flows()
        if explicit_flow is not None:
            flow_name = explicit_flow
            flow_cfg = self.get_flow(flow_name)
        else:
            flow_name = "pr"
            if stage and stage != "done":
                owners = [
                    name
                    for name, cfg in merged.items()
                    if stage in cfg.transitions or cfg.entry == stage
                ]
                if len(owners) == 1:
                    flow_name = owners[0]
            flow_cfg = merged[flow_name]

        if (
            stage
            and stage != "done"
            and stage not in flow_cfg.transitions
            and stage != flow_cfg.entry
        ):
            valid_stages = ", ".join(sorted(flow_cfg.transitions.keys())) or "none"
            raise ValueError(
                f"Stage '{stage}' does not belong to flow '{flow_name}' "
                f"(valid stages: {valid_stages}). Add a matching 'flow:<name>' label or update config."
            )
        return flow_name, flow_cfg

    def with_profile(self, profile: ProfileConfig, *, name: str) -> FactoryConfig:
        """Return a deep-copied config with a named profile overlaid.

        Merge order: ``[agent]``, ``[stage_defaults]`` over existing stages,
        ``[stages.<name>]`` (creating missing stages), then partial
        ``[budget]`` / ``[retry]`` / ``[guardrails]`` overlays.
        """
        active_name = validate_profile_name(name)
        updated = self.model_copy(deep=True)
        updated._config_dir = self._config_dir

        if profile.agent is not None:
            updated.agent = _apply_agent_profile(updated.agent, profile.agent)
        if profile.stage_defaults is not None:
            for stage_name, stage_cfg in list(updated.stages.items()):
                updated.stages[stage_name] = _apply_stage_profile(
                    stage_cfg, profile.stage_defaults
                )
        for stage_name, stage_overlay in profile.stages.items():
            base_stage = updated.stages.get(stage_name, StageConfig())
            updated.stages[stage_name] = _apply_stage_profile(base_stage, stage_overlay)
        if profile.budget is not None:
            updated.budget = _apply_budget_profile(updated.budget, profile.budget)
        if profile.retry is not None:
            updated.retry = _apply_retry_profile(updated.retry, profile.retry)
        if profile.guardrails is not None:
            updated.guardrails = _apply_guardrails_profile(
                updated.guardrails, profile.guardrails
            )
        if profile.sandbox is not None:
            updated.sandbox = _apply_sandbox_profile(updated.sandbox, profile.sandbox)

        updated.active_profile = active_name
        _validate_branch_concurrency(updated)
        return updated

    def with_fleet_overlay(
        self, fleet_config_path: Path | None = None
    ) -> FactoryConfig:
        """Return a copy with a fleet configuration overlaid.

        An explicit ``fleet_config_path`` always wins. Otherwise an operator-level
        default is discovered only when this config has no ``[fleet]`` section, so
        a repo-local fleet definition is never silently replaced.
        """
        updated = self.model_copy(deep=True)
        updated._config_dir = self._config_dir
        if fleet_config_path is not None:
            updated.fleet = FleetConfig.from_file(fleet_config_path)
        elif self.fleet is None:
            discovered = discover_fleet_config()
            if discovered is not None:
                updated.fleet = discovered
        return updated

    @model_validator(mode="before")
    @classmethod
    def _parse_checks_mapping(
        cls, data: dict[str, Any] | FactoryConfig
    ) -> dict[str, Any] | FactoryConfig:
        """Allow `checks` in TOML/YAML to be either a list of CheckConfigs or a dict of named checks."""
        if not isinstance(data, dict):
            return data
        raw_checks = data.get("checks")
        if isinstance(raw_checks, dict):
            data = dict(data)
            named: dict[str, Any] = {}
            check_list: list[Any] = []
            for chk_name, chk_val in raw_checks.items():
                if isinstance(chk_val, str):
                    entry = {"name": chk_name, "cmd": chk_val}
                elif isinstance(chk_val, dict):
                    entry = {"name": chk_name, **chk_val}
                else:
                    entry = chk_val
                named[chk_name] = entry
                check_list.append(entry)
            data["named_checks"] = named
            # Only populate top-level checks if no stages are defined
            data["checks"] = check_list if not data.get("stages") else []
        return data

    @classmethod
    def from_file(cls, path: Path) -> FactoryConfig:
        """Load configuration from a YAML or TOML file."""
        resolved_path = path.resolve()
        if not resolved_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {resolved_path}")

        raw_text = resolved_path.read_text(encoding="utf-8")
        suffix = resolved_path.suffix.lower()
        if suffix == ".toml":
            data = tomllib.loads(raw_text)
        elif suffix in (".yaml", ".yml"):
            data = yaml.safe_load(raw_text) or {}
        else:
            raise ValueError(
                f"Unsupported config file extension '{suffix}'. Use .yaml, .yml, or .toml."
            )

        if not isinstance(data, dict):
            raise ValueError(
                f"Configuration file {resolved_path} must contain a mapping/object."
            )
        cfg = cls.model_validate(data)
        cfg._config_dir = resolved_path.parent
        return cfg

    @classmethod
    def discover(
        cls,
        workspace: Path,
        config_path: Path | None = None,
        *,
        allow_user_defaults: bool = True,
        profile: str | None = None,
    ) -> FactoryConfig:
        """Load from an explicit config path or auto-discover in the workspace.

        Discovery precedence (highest first): an explicit `config_path`, a
        repo-local config file (``DEFAULT_CONFIG_FILES``), a user-level config
        file (``USER_CONFIG_FILES``), then built-in defaults. `allow_user_defaults`
        opts out of the user-level fallback so fleet repos never inherit the
        operator's personal settings.

        A named profile selected via `profile`, ``FACTORY_PROFILE``, or a
        ``default_profile`` overlays the loaded base config.
        """
        if config_path is not None:
            resolved = (
                config_path if config_path.is_absolute() else (workspace / config_path)
            )
            cfg = cls.from_file(resolved)
        else:
            cfg = None
            for rel_path in DEFAULT_CONFIG_FILES:
                candidate = workspace / rel_path
                if candidate.exists():
                    cfg = cls.from_file(candidate)
                    break
            if cfg is None and allow_user_defaults:
                for user_path in USER_CONFIG_FILES:
                    candidate = user_path.expanduser()
                    if candidate.exists():
                        cfg = cls.from_file(candidate)
                        break
            if cfg is None:
                cfg = cls()
                cfg._config_dir = workspace.resolve()

        env_profile = os.environ.get("FACTORY_PROFILE")
        user_default_profile = None
        if allow_user_defaults and profile is None and env_profile in (None, ""):
            user_default_profile = _read_user_default_profile()
        selected = resolve_profile_name(
            profile,
            env_profile if allow_user_defaults else None,
            user_default_profile,
            cfg.default_profile,
        )
        if selected is None:
            return cfg
        profile_path = find_profile_file(
            selected, workspace, allow_user_defaults=allow_user_defaults
        )
        profile_cfg = ProfileConfig.from_file(profile_path)
        return cfg.with_profile(profile_cfg, name=selected)

    def resolve_stage(
        self, stage_name: str, workspace: Path | None = None
    ) -> FactoryConfig:
        """Apply a named stage's agent, persona, skills, prompt, pre-setup, and checks."""
        if stage_name not in self.stages:
            available = ", ".join(sorted(self.stages.keys())) or "none"
            raise ValueError(
                f"Unknown stage '{stage_name}'. Available stages: {available}"
            )

        stage = self.stages[stage_name]
        resolved = self.model_copy(deep=True)
        resolved._config_dir = self._config_dir
        resolved.active_stage = stage_name

        # 1. Merge Agent customization
        if stage.discover_apm_resources is not None:
            resolved.discover_apm_resources = stage.discover_apm_resources
        resolved.agent = _merge_agent_config(
            resolved.agent,
            name=stage.agent,
            command=stage.command,
            model=stage.model,
            mode=stage.mode,
            thought_level=stage.thought_level,
            read_only=stage.read_only,
            enable_fs=stage.enable_fs,
            suppress_reads=stage.suppress_reads,
            persona=stage.persona,
            skills=stage.skills,
            leading_instructions=resolved.instructions,
            instructions=stage.instructions,
            discover_apm_resources=stage.discover_apm_resources,
            inherit_discover_apm_resources=True,
            fallback_discover_apm_resources=resolved.discover_apm_resources,
            timeout=stage.timeout,
        )
        if stage.thought_max_chars is not None:
            resolved.thought_max_chars = stage.thought_max_chars
        resolved.max_changed_files = stage.max_changed_files
        resolved.max_diff_lines = stage.max_diff_lines
        resolved.diff_ignore_patterns = list(stage.diff_ignore_patterns)
        resolved.branch_concurrency = stage.branch_concurrency

        # 2. Merge pre-setup commands
        if stage.pre:
            resolved.setup = list(stage.pre)
        if stage.context_commands:
            resolved.context_commands = list(stage.context_commands)

        # 3. Resolve stage prompt file (if specified) + combine with task
        res_dirs = self.resolved_resource_dirs
        stage_prompt_text: str | None = None
        if stage.prompt:
            stage_prompt_text = _load_markdown_or_inline(
                stage.prompt,
                config_dir=self._config_dir,
                workspace=workspace,
                resource_dirs=res_dirs,
            )
            if resolved.task.strip():
                resolved.task = f"{stage_prompt_text.strip()}\n\n## Task Context\n{resolved.task.strip()}"
            else:
                resolved.task = stage_prompt_text.strip()

        # 4. Resolve stage checks (referencing named_checks or inline CheckConfig)
        resolved.checks = _resolve_checks(
            stage.checks,
            named_checks=self.named_checks,
            config_dir=self._config_dir,
            workspace=workspace,
            resource_dirs=res_dirs,
        )

        # 5. Resolve declared branches against the resolved stage agent/prompt.
        resolved.branches = [
            _resolve_branch(
                branch,
                base_agent=resolved.agent,
                stage_prompt=stage_prompt_text,
                config_dir=self._config_dir,
                workspace=workspace,
                resource_dirs=res_dirs,
                named_checks=self.named_checks,
            )
            for branch in stage.branches
        ]

        if stage.env:
            merged_env = dict(resolved.env)
            merged_env.update(stage.env)
            resolved.env = merged_env
        if stage.strip_env:
            resolved.strip_env = list(
                dict.fromkeys(resolved.strip_env + stage.strip_env)
            )
        if stage.keep_env:
            resolved.keep_env = list(dict.fromkeys(resolved.keep_env + stage.keep_env))

        _validate_branch_concurrency(resolved)
        return resolved

    def resolve_repo_stage(
        self,
        stage_name: str,
        repo_checkout: Path,
        *,
        workspace: Path | None = None,
        task: str | None = None,
    ) -> FactoryConfig:
        """Resolve a stage for a fleet target repository, overlaying that repo's own
        discovered config file (`.factory/config.toml`, `factory.yaml`, etc.) onto the
        central stage configuration.

        Central governance (personas, prompts, skills, agent) is inherited from this
        fleet config; a target repository's `pre` setup commands and `[checks.*]`
        override the fleet defaults. Target repos require zero `.factory/` scaffolding
        to participate.

        `task` supplies the issue context; when a stage prompt is present it is wrapped
        under it (mirroring `resolve_stage`), rather than overwriting the prompt.
        """
        base = self.model_copy(deep=True)
        base._config_dir = self._config_dir
        if task is not None:
            base.task = task

        if stage_name in self.stages:
            resolved = base.resolve_stage(stage_name, workspace=workspace)
        else:
            # No central stage definition: fall back to built-in defaults (read-only for
            # non-mutating stages), mirroring run_issue_stage's non-fleet fallback.
            resolved = base
            resolved.agent = _merge_agent_config(
                resolved.agent,
                read_only=stage_name in DEFAULT_READ_ONLY_STAGES,
            )
            resolved.active_stage = stage_name

        repo_cfg = FactoryConfig.discover(repo_checkout, allow_user_defaults=False)
        # Apply the repo's base branch before the "no stage definition" early return
        # so repos that only set `base_branch` still route worktrees/PRs correctly.
        if repo_cfg.base_branch is not None:
            resolved.base_branch = repo_cfg.base_branch
        repo_stage = repo_cfg.stages.get(stage_name)
        if repo_stage is None:
            if repo_cfg.instructions:
                for branch in resolved.branches:
                    branch.instructions = list(
                        dict.fromkeys([*branch.instructions, *repo_cfg.instructions])
                    )
            _validate_branch_concurrency(resolved)
            return resolved

        # Repo-only stages own their concurrency; central definitions keep theirs.
        if stage_name not in self.stages:
            resolved.branch_concurrency = repo_stage.branch_concurrency

        # Overlay repo-local pre setup, checks, and optional domain skills/instructions;
        # central stage governance is otherwise inherited.
        if repo_stage.pre:
            resolved.setup = list(repo_stage.pre)
        if repo_stage.context_commands:
            resolved.context_commands = list(repo_stage.context_commands)

        if repo_stage.discover_apm_resources is not None:
            resolved.discover_apm_resources = repo_stage.discover_apm_resources
        resolved.agent = _merge_agent_config(
            resolved.agent,
            skills=repo_stage.skills,
            append_skills=True,
            instructions=(
                [*repo_cfg.instructions, *repo_stage.instructions]
                if repo_stage.instructions or repo_cfg.instructions
                else None
            ),
            discover_apm_resources=repo_stage.discover_apm_resources,
        )

        merged_res_dirs = list(
            dict.fromkeys(
                [*repo_cfg.resolved_resource_dirs, *self.resolved_resource_dirs]
            )
        )
        merged_named_checks = {**self.named_checks, **repo_cfg.named_checks}

        if repo_stage.checks:
            resolved.checks = _resolve_checks(
                repo_stage.checks,
                named_checks=repo_cfg.named_checks,
                config_dir=repo_cfg.config_dir,
                workspace=repo_checkout,
                resource_dirs=merged_res_dirs,
            )

        if repo_stage.env:
            merged_env = dict(resolved.env)
            merged_env.update(repo_stage.env)
            resolved.env = merged_env
        if repo_stage.strip_env:
            resolved.strip_env = list(
                dict.fromkeys(resolved.strip_env + repo_stage.strip_env)
            )
        if repo_stage.keep_env:
            resolved.keep_env = list(
                dict.fromkeys(resolved.keep_env + repo_stage.keep_env)
            )
        if repo_stage.max_changed_files is not None:
            resolved.max_changed_files = repo_stage.max_changed_files
        if repo_stage.max_diff_lines is not None:
            resolved.max_diff_lines = repo_stage.max_diff_lines
        if repo_stage.diff_ignore_patterns:
            resolved.diff_ignore_patterns = list(
                dict.fromkeys(
                    [
                        *resolved.diff_ignore_patterns,
                        *repo_stage.diff_ignore_patterns,
                    ]
                )
            )

        repo_instructions = [*repo_cfg.instructions, *repo_stage.instructions]
        if not repo_stage.branches:
            if repo_instructions:
                for branch in resolved.branches:
                    branch.instructions = list(
                        dict.fromkeys([*branch.instructions, *repo_instructions])
                    )
            _validate_branch_concurrency(resolved)
            return resolved

        # Repo-only branches still inherit the central stage prompt when they omit one.
        central_stage = self.stages.get(stage_name)
        central_stage_prompt = (
            _load_markdown_or_inline(
                central_stage.prompt,
                config_dir=self._config_dir,
                workspace=workspace,
                resource_dirs=self.resolved_resource_dirs,
            )
            if central_stage is not None and central_stage.prompt
            else None
        )

        branches_by_name = {
            branch.name: index for index, branch in enumerate(resolved.branches)
        }
        for repo_branch in repo_stage.branches:
            index = branches_by_name.get(repo_branch.name)
            if index is None:
                new_branch = _resolve_branch(
                    repo_branch,
                    base_agent=resolved.agent,
                    stage_prompt=central_stage_prompt,
                    config_dir=repo_cfg.config_dir,
                    workspace=repo_checkout,
                    resource_dirs=merged_res_dirs,
                    named_checks=merged_named_checks,
                )
                new_branch = new_branch.model_copy(
                    update={
                        "instructions": list(
                            dict.fromkeys(
                                [
                                    *resolved.agent.instructions,
                                    *repo_instructions,
                                    *repo_branch.instructions,
                                ]
                            )
                        )
                    }
                )
                resolved.branches.append(new_branch)
                branches_by_name[new_branch.name] = len(resolved.branches) - 1
                continue

            # Central governance (persona/prompt/agent/model/level/timeout) wins;
            # the repo may append skills/instructions and replace checks.
            central_branch = resolved.branches[index]
            updates: dict[str, Any] = {
                "skills": list(
                    dict.fromkeys([*central_branch.skills, *repo_branch.skills])
                ),
                "instructions": list(
                    dict.fromkeys(
                        [
                            *central_branch.instructions,
                            *repo_instructions,
                            *repo_branch.instructions,
                        ]
                    )
                ),
            }
            if repo_branch.checks:
                updates["checks"] = _resolve_checks(
                    repo_branch.checks,
                    named_checks=merged_named_checks,
                    config_dir=repo_cfg.config_dir,
                    workspace=repo_checkout,
                    resource_dirs=merged_res_dirs,
                )
            resolved.branches[index] = central_branch.model_copy(
                update=updates, deep=True
            )

        _validate_branch_concurrency(resolved)
        return resolved

    def with_overrides(
        self,
        *,
        stage: str | None = None,
        workspace: Path | None = None,
        task: str | None = None,
        agent_name: str | None = None,
        agent_command: str | None = None,
        model: str | None = None,
        mode: str | None = None,
        thought_level: str | None = None,
        read_only: bool | None = None,
        enable_fs: bool | None = None,
        suppress_reads: bool | None = None,
        persona: str | None = None,
        skills: list[str] | None = None,
        timeout: int | None = None,
        checks: list[str] | None = None,
        review_prompts: list[str] | None = None,
        setup_cmds: list[str] | None = None,
        max_attempts: int | None = None,
        max_tokens: int | None = None,
        max_cost: float | None = None,
        max_turns: int | None = None,
        worktree: bool | None = None,
        keep_worktree: bool | None = None,
        dry_run: bool | None = None,
        branch_concurrency: int | None = None,
        sandbox_backend: SandboxBackend | None = None,
        sandbox_image: str | None = None,
        sandbox_ro_paths: list[str] | None = None,
        sandbox_rw_paths: list[str] | None = None,
    ) -> FactoryConfig:
        """Return a copy of the config with stage selection and CLI overrides applied."""
        updated = self.model_copy(deep=True)
        updated._config_dir = self._config_dir

        if task is not None:
            updated.task = task

        if stage is not None:
            updated = updated.resolve_stage(stage, workspace=workspace)

        updated.agent = _merge_agent_config(
            updated.agent,
            name=agent_name,
            command=agent_command,
            model=model,
            mode=mode,
            thought_level=thought_level,
            read_only=read_only,
            enable_fs=enable_fs,
            suppress_reads=suppress_reads,
            persona=persona,
            skills=skills,
            timeout=timeout,
        )
        if suppress_reads is not None and updated.branches:
            for branch in updated.branches:
                branch.suppress_reads = suppress_reads
        if setup_cmds:
            updated.setup = list(setup_cmds)
        if checks or review_prompts:
            res_dirs = updated.resolved_resource_dirs
            merged_checks: list[CheckConfig] = []
            for idx, chk_item in enumerate(checks or [], start=1):
                # Support comma-separated check names (e.g. --check test,review)
                parts = [p.strip() for p in chk_item.split(",") if p.strip()]
                if len(parts) > 1 and all(p in updated.named_checks for p in parts):
                    for p in parts:
                        chk = updated.named_checks[p].model_copy(deep=True)
                        if chk.prompt:
                            chk.prompt = _load_markdown_or_inline(
                                chk.prompt,
                                config_dir=updated._config_dir,
                                workspace=workspace,
                                resource_dirs=res_dirs,
                            )
                        merged_checks.append(chk)
                elif chk_item in updated.named_checks:
                    chk = updated.named_checks[chk_item].model_copy(deep=True)
                    if chk.prompt:
                        chk.prompt = _load_markdown_or_inline(
                            chk.prompt,
                            config_dir=updated._config_dir,
                            workspace=workspace,
                            resource_dirs=res_dirs,
                        )
                    merged_checks.append(chk)
                else:
                    merged_checks.append(
                        CheckConfig(name=f"Check #{idx}: {chk_item}", cmd=chk_item)
                    )
            for idx, prompt in enumerate(review_prompts or [], start=1):
                merged_checks.append(CheckConfig(name=f"Review #{idx}", prompt=prompt))
            updated.checks = merged_checks
        if max_attempts is not None:
            updated.retry.max_attempts = max_attempts
        if max_tokens is not None or max_cost is not None or max_turns is not None:
            # Rebuild the sub-model so CLI overrides re-run validation (e.g. reject
            # a zero/negative cap that would silently disable enforcement).
            updated.budget = BudgetConfig(
                max_tokens_per_run=(
                    max_tokens
                    if max_tokens is not None
                    else updated.budget.max_tokens_per_run
                ),
                max_cost_usd=(
                    max_cost if max_cost is not None else updated.budget.max_cost_usd
                ),
                max_turns=(
                    max_turns if max_turns is not None else updated.budget.max_turns
                ),
            )
        if worktree is not None:
            updated.worktree = worktree
        if keep_worktree is not None:
            updated.retry.keep_worktree_on_failure = keep_worktree
            updated.retry.keep_worktree_on_success = keep_worktree
        if dry_run is not None:
            updated.dry_run = dry_run
        if branch_concurrency is not None:
            updated.branch_concurrency = branch_concurrency

        sandbox_overridden = any(
            value is not None
            for value in (
                sandbox_backend,
                sandbox_image,
                sandbox_ro_paths,
                sandbox_rw_paths,
            )
        )
        if sandbox_overridden:
            sandbox_data = updated.sandbox.model_dump()
            if sandbox_backend is not None:
                sandbox_data["backend"] = sandbox_backend
            if sandbox_image is not None:
                trimmed_image = sandbox_image.strip()
                if not trimmed_image:
                    raise ValueError(
                        "sandbox.image (--sandbox-image) must not be empty"
                    )
                sandbox_data["image"] = trimmed_image
            if sandbox_ro_paths is not None:
                ro_paths = _normalize_sandbox_cli_paths(
                    sandbox_ro_paths,
                    field_name="sandbox.extra_ro_paths",
                    flag="--sandbox-ro",
                )
                sandbox_data["extra_ro_paths"] = list(
                    dict.fromkeys([*sandbox_data["extra_ro_paths"], *ro_paths])
                )
            if sandbox_rw_paths is not None:
                rw_paths = _normalize_sandbox_cli_paths(
                    sandbox_rw_paths,
                    field_name="sandbox.extra_rw_paths",
                    flag="--sandbox-rw",
                )
                sandbox_data["extra_rw_paths"] = list(
                    dict.fromkeys([*sandbox_data["extra_rw_paths"], *rw_paths])
                )
            updated.sandbox = SandboxConfig.model_validate(sandbox_data)

        _validate_branch_concurrency(updated)
        return updated

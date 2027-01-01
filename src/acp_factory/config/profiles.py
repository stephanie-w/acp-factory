"""Named configuration profile discovery, validation, and overlay rules."""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

from ..repo import resolve_main_repo_root
from .models import (
    USER_CONFIG_FILES,
    USER_PROFILE_DIRS,
    AgentConfig,
    BudgetConfig,
    CheckConfig,
    ContextCommandConfig,
    GuardrailsConfig,
    RetryConfig,
    SandboxBackend,
    SandboxConfig,
    SandboxNetwork,
    StageBranchConfig,
    StageConfig,
    WorkerConfig,
    _config_const,
)

if TYPE_CHECKING:
    from .factory import FactoryConfig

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
        for profile_dir in _config_const("USER_PROFILE_DIRS", USER_PROFILE_DIRS):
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
    for user_path in _config_const("USER_CONFIG_FILES", USER_CONFIG_FILES):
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


class WorkerProfileConfig(BaseModel):
    """Partial ``[workers.<name>]`` overlay declared in a named profile TOML file."""

    model_config = ConfigDict(extra="forbid")

    agent: str | None = None
    command: list[str] | str | None = None
    model: str | None = None
    mode: str | None = None
    thought_level: str | None = None
    read_only: bool | None = None
    enable_fs: bool | None = None
    suppress_reads: bool | None = None
    discover_apm_resources: bool | None = None
    persona: str | None = None
    skills: list[str] | None = None
    instructions: list[str] | None = None
    timeout: int | None = Field(default=None, ge=1)
    thought_max_chars: int | None = Field(default=None, ge=0, strict=True)
    env: dict[str, str] | None = None
    strip_env: list[str] | None = None
    keep_env: list[str] | None = None
    sandbox: str | None = None


class StageProfileConfig(BaseModel):
    """Partial ``[stage_defaults]`` / ``[stages.<name>]`` overlay for a profile."""

    model_config = ConfigDict(extra="forbid")

    worker: str | None = None
    sandbox: str | None = None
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
    workers: dict[str, WorkerProfileConfig] = Field(default_factory=dict)
    sandboxes: dict[str, SandboxProfileConfig] = Field(default_factory=dict)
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
    cleared = set(base._cleared_fields)

    def mark_cleared(field_name: str, is_cleared: bool) -> None:
        if is_cleared:
            cleared.add(field_name)
        else:
            cleared.discard(field_name)

    # Apply command before agent so an explicit agent in the same overlay wins
    # and clears the command; a command-only overlay clears an inherited agent.
    if "command" in fields:
        parts = _profile_command_parts(overlay.command)
        data["command"] = parts
        mark_cleared("command", parts is None)
        if parts is not None and "agent" not in fields:
            data["agent"] = None
    if "agent" in fields:
        agent = overlay.agent
        if agent is None or agent == "":
            data["agent"] = None
            mark_cleared("agent", True)
        else:
            if not agent.strip():
                raise ValueError(
                    "profile stage agent must be non-empty or empty to clear"
                )
            data["agent"] = agent
            data["command"] = None
            mark_cleared("agent", False)

    for ref_field, label in (("worker", "worker"), ("sandbox", "sandbox")):
        if ref_field not in fields:
            continue
        value = getattr(overlay, ref_field)
        if value is None or value == "":
            data[ref_field] = None
            mark_cleared(ref_field, True)
        else:
            stripped = value.strip()
            if not stripped:
                raise ValueError(
                    f"profile stage {label} must be non-empty or empty to clear"
                )
            data[ref_field] = stripped
            mark_cleared(ref_field, False)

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
            is_clear = value in (None, "")
            data[field_name] = None if is_clear else value
            mark_cleared(field_name, is_clear)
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
            is_clear = not value
            data[field_name] = list(value) if value else []
            mark_cleared(field_name, is_clear)
    if "env" in fields:
        env_value = overlay.env
        if env_value:
            merged_env = dict(data.get("env") or {})
            merged_env.update(env_value)
            data["env"] = merged_env
            mark_cleared("env", False)
        else:
            data["env"] = {}
            mark_cleared("env", True)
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
    result = StageConfig.model_validate(data)
    result._cleared_fields = cleared
    return result


def _apply_worker_profile(
    base: WorkerConfig, overlay: WorkerProfileConfig
) -> WorkerConfig:
    """Overlay a profile worker section onto ``base`` with clearing support."""
    data = base.model_dump()
    fields = overlay.model_fields_set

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
            stripped = agent.strip()
            if not stripped:
                raise ValueError(
                    "profile worker agent must be non-empty or empty to clear"
                )
            data["agent"] = stripped
            data["command"] = None
    if "sandbox" in fields:
        sandbox = overlay.sandbox
        if sandbox is None or sandbox == "":
            data["sandbox"] = None
        else:
            stripped = sandbox.strip()
            if not stripped:
                raise ValueError(
                    "profile worker sandbox must be non-empty or empty to clear"
                )
            data["sandbox"] = stripped
    for field_name in ("model", "mode", "thought_level", "persona"):
        if field_name in fields:
            value = getattr(overlay, field_name)
            data[field_name] = None if value in (None, "") else value
    for field_name in ("skills", "instructions", "strip_env", "keep_env"):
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
    ):
        if field_name in fields:
            value = getattr(overlay, field_name)
            if value is not None:
                data[field_name] = value
    return WorkerConfig.model_validate(data)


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

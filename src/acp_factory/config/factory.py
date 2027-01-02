"""Top-level FactoryConfig assembly, discovery, and stage resolution."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from ..resources import resolve_resource_dirs
from .flows import BUILTIN_FLOWS, FlowConfig, _merge_flow_override
from .inheritance import (
    load_config_data_with_extends,
    normalize_extends_entries,
)
from .models import (
    _BUILTIN_STAGE_CAPABILITIES,
    DEFAULT_CONFIG_FILES,
    DEFAULT_READ_ONLY_STAGES,
    USER_CONFIG_FILES,
    AgentConfig,
    BudgetConfig,
    CheckConfig,
    ContextCommandConfig,
    FleetConfig,
    GitHubConfig,
    GuardrailsConfig,
    RetryConfig,
    SandboxBackend,
    SandboxConfig,
    StageBranchConfig,
    StageCapabilities,
    StageConfig,
    WorkerConfig,
    _config_const,
    _load_markdown_or_inline,
    _merge_agent_config,
    _normalize_sandbox_cli_paths,
    _resolve_branch,
    _resolve_checks,
    discover_fleet_config,
    resolve_runs_dir,
    validate_base_branch,
)
from .profiles import (
    ProfileConfig,
    _apply_agent_profile,
    _apply_budget_profile,
    _apply_guardrails_profile,
    _apply_retry_profile,
    _apply_sandbox_profile,
    _apply_stage_profile,
    _apply_worker_profile,
    _read_user_default_profile,
    find_profile_file,
    resolve_profile_name,
    validate_profile_name,
)
from .registry import find_factory_file, find_unique_candidate, resolve_factory_name


def _validate_worker_and_sandbox_refs(config: FactoryConfig) -> None:
    """Reject references to unknown or blank worker/sandbox names."""
    available_workers = ", ".join(sorted(config.workers)) or "none"
    available_sandboxes = ", ".join(sorted(config.sandboxes)) or "none"
    for worker_name, worker in config.workers.items():
        if worker.sandbox is not None and worker.sandbox not in config.sandboxes:
            raise ValueError(
                f"Worker '{worker_name}' references unknown sandbox "
                f"'{worker.sandbox}'. Available sandboxes: {available_sandboxes}"
            )
    for stage_name, stage in config.stages.items():
        if stage.worker is not None and stage.worker not in config.workers:
            raise ValueError(
                f"Stage '{stage_name}' references unknown worker "
                f"'{stage.worker}'. Available workers: {available_workers}"
            )
        if stage.sandbox is not None and stage.sandbox not in config.sandboxes:
            raise ValueError(
                f"Stage '{stage_name}' references unknown sandbox "
                f"'{stage.sandbox}'. Available sandboxes: {available_sandboxes}"
            )
        for branch in stage.branches:
            if branch.worker is not None and branch.worker not in config.workers:
                raise ValueError(
                    f"Stage '{stage_name}' branch '{branch.name}' references "
                    f"unknown worker '{branch.worker}'. Available workers: "
                    f"{available_workers}"
                )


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
    if concurrency > 1 and not clean_worktree:
        writable_branch_workers = [
            branch.name
            for branch in config.branches
            if branch.worker is not None
            and (worker := config.workers.get(branch.worker)) is not None
            and worker.read_only is False
        ]
        if not config.agent.read_only or writable_branch_workers:
            stage_hint = (
                f" for stage '{config.active_stage}'" if config.active_stage else ""
            )
            branch_hint = (
                f" Writable branch worker(s): {', '.join(writable_branch_workers)}."
                if writable_branch_workers
                else ""
            )
            raise ValueError(
                f"branch_concurrency > 1{stage_hint} requires read_only=True or "
                "require_clean_worktree=True; the resolved agent is writable "
                "(read_only=False) without clean-worktree enforcement." + branch_hint
            )


class FactoryConfig(BaseModel):
    """Top-level configuration for an acp-factory run."""

    version: str = Field(default="1")
    extends: list[str] = Field(
        default_factory=list,
        description=(
            "Optional local base config file(s) inherited in order before this config. "
            "Supports .yaml, .yml, and .toml offline (absolute/~, config-relative, "
            "or resource_dirs-relative)."
        ),
    )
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
            "directory under the XDG data home is used. Values resolving inside the "
            "repository workspace or main root are rejected (see resolve_runs_dir)."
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
    workers: dict[str, WorkerConfig] = Field(
        default_factory=dict,
        description="Reusable worker execution identities referenced by stages and branches.",
    )
    sandboxes: dict[str, SandboxConfig] = Field(
        default_factory=dict,
        description="Named sandbox definitions referenced by workers and stages.",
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
    active_factory: str | None = Field(
        default=None,
        description="Resolved named factory manifest loaded for this config, if any.",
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
    _config_chain: tuple[Path, ...] = PrivateAttr(default=())

    @field_validator("extends", mode="before")
    @classmethod
    def _normalize_extends(cls, value: object) -> list[str]:
        """Normalize and validate the top-level ``extends`` declaration."""
        return normalize_extends_entries(value)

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
    def config_chain(self) -> tuple[Path, ...]:
        """Return the ordered resolved config inheritance chain, leaf last."""
        return self._config_chain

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
    def _validate_worker_and_sandbox_references(self) -> FactoryConfig:
        """Fail fast when a worker, stage, or branch references an unknown name."""
        _validate_worker_and_sandbox_refs(self)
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
        updated._config_chain = self._config_chain

        if profile.agent is not None:
            updated.agent = _apply_agent_profile(updated.agent, profile.agent)
        for worker_name, worker_overlay in profile.workers.items():
            base_worker = updated.workers.get(worker_name, WorkerConfig())
            updated.workers[worker_name] = _apply_worker_profile(
                base_worker, worker_overlay
            )
        if profile.sandbox is not None:
            updated.sandbox = _apply_sandbox_profile(updated.sandbox, profile.sandbox)
            for sandbox_name, sandbox_cfg in list(updated.sandboxes.items()):
                updated.sandboxes[sandbox_name] = _apply_sandbox_profile(
                    sandbox_cfg, profile.sandbox
                )
        for sandbox_name, sandbox_overlay in profile.sandboxes.items():
            base_sandbox = updated.sandboxes.get(sandbox_name, SandboxConfig())
            updated.sandboxes[sandbox_name] = _apply_sandbox_profile(
                base_sandbox, sandbox_overlay
            )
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

        updated.active_profile = active_name
        _validate_worker_and_sandbox_refs(updated)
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
        updated._config_chain = self._config_chain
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
        """Load configuration from a YAML or TOML file, resolving ``extends`` chains."""
        resolved_path = path.expanduser().resolve()
        data, chain = load_config_data_with_extends(resolved_path)
        cfg = cls.model_validate(data)
        cfg._config_dir = resolved_path.parent
        cfg._config_chain = tuple(chain)
        return cfg

    @classmethod
    def discover(
        cls,
        workspace: Path,
        config_path: Path | None = None,
        *,
        allow_user_defaults: bool = True,
        profile: str | None = None,
        factory: str | None = None,
    ) -> FactoryConfig:
        """Load from an explicit config path, named factory, or auto-discovery.

        Discovery precedence (highest first): an explicit `config_path` or
        named `factory` manifest (``--factory`` / ``FACTORY_NAME``), a repo-local
        config file (``DEFAULT_CONFIG_FILES``), a user-level config file
        (``USER_CONFIG_FILES``), then built-in defaults. `allow_user_defaults`
        opts out of user-level fallbacks so fleet repos never inherit the
        operator's personal settings.

        A named profile selected via `profile`, ``FACTORY_PROFILE``, or a
        ``default_profile`` overlays the loaded base config orthogonally.
        """
        if config_path is not None and factory is not None:
            raise ValueError("Cannot specify both --config and --factory.")
        if config_path is not None:
            resolved = (
                config_path if config_path.is_absolute() else (workspace / config_path)
            )
            cfg = cls.from_file(resolved)
        else:
            env_factory = (
                os.environ.get("FACTORY_NAME") if allow_user_defaults else None
            )
            selected_factory = resolve_factory_name(factory, env_factory)
            if selected_factory is not None:
                factory_path = find_factory_file(
                    selected_factory,
                    workspace,
                    allow_user_defaults=allow_user_defaults,
                )
                cfg = cls.from_file(factory_path)
                cfg.active_factory = selected_factory
            else:
                cfg = None
                for rel_path in _config_const(
                    "DEFAULT_CONFIG_FILES", DEFAULT_CONFIG_FILES
                ):
                    candidate = workspace / rel_path
                    if candidate.exists():
                        cfg = cls.from_file(candidate)
                        break
                if cfg is None and allow_user_defaults:
                    user_candidate = find_unique_candidate(
                        list(_config_const("USER_CONFIG_FILES", USER_CONFIG_FILES)),
                        kind="configuration",
                    )
                    if user_candidate is not None:
                        cfg = cls.from_file(user_candidate)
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
        resolved._config_chain = self._config_chain
        resolved.active_stage = stage_name

        worker = self.workers.get(stage.worker) if stage.worker is not None else None
        cleared = stage._cleared_fields

        def worker_value[T](field_name: str, value: T | None) -> T | None:
            return None if field_name in cleared else value

        # 1. Merge Agent customization: worker identity before stage overrides.
        if worker is not None:
            if worker.discover_apm_resources is not None:
                resolved.discover_apm_resources = worker.discover_apm_resources
            resolved.agent = _merge_agent_config(
                resolved.agent,
                name=worker_value("agent", worker.agent),
                command=worker_value("command", worker.command),
                model=worker_value("model", worker.model),
                mode=worker_value("mode", worker.mode),
                thought_level=worker_value("thought_level", worker.thought_level),
                read_only=worker_value("read_only", worker.read_only),
                enable_fs=worker_value("enable_fs", worker.enable_fs),
                suppress_reads=worker_value("suppress_reads", worker.suppress_reads),
                persona=worker_value("persona", worker.persona),
                skills=(None if "skills" in cleared else (worker.skills or None)),
                instructions=(
                    None if "instructions" in cleared else (worker.instructions or None)
                ),
                discover_apm_resources=worker.discover_apm_resources,
                inherit_discover_apm_resources=True,
                fallback_discover_apm_resources=resolved.discover_apm_resources,
                timeout=worker.timeout,
            )
            if worker.thought_max_chars is not None:
                resolved.thought_max_chars = worker.thought_max_chars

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

        sandbox_name: str | None = None
        if stage.sandbox is not None:
            sandbox_name = stage.sandbox
        elif worker is not None and "sandbox" not in cleared:
            sandbox_name = worker.sandbox
        if sandbox_name is not None:
            resolved.sandbox = self.sandboxes[sandbox_name].model_copy(deep=True)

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
                workers=self.workers,
            )
            for branch in stage.branches
        ]

        if worker is not None:
            if "env" not in cleared and worker.env:
                merged_env = dict(resolved.env)
                merged_env.update(worker.env)
                resolved.env = merged_env
            if "strip_env" not in cleared and worker.strip_env:
                resolved.strip_env = list(
                    dict.fromkeys(resolved.strip_env + worker.strip_env)
                )
            if "keep_env" not in cleared and worker.keep_env:
                resolved.keep_env = list(
                    dict.fromkeys(resolved.keep_env + worker.keep_env)
                )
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
        base._config_chain = self._config_chain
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
                    workers=repo_cfg.workers,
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
        updated._config_chain = self._config_chain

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

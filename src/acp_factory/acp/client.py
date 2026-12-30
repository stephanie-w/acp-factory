"""ACP client wrapper built directly on acpterm.acp_agent.ACPAgent."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import inspect
import logging
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

from acp.connection import StreamEvent
from acp.schema import (
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
)
from acpterm import agent_cache as acpterm_agent_cache
from acpterm.acp_agent import ACPAgent
from acpterm.hooks import HookDefinition
from rich.console import Console
from rich.markup import escape as escape_markup

from ..config import AgentConfig, GuardrailsConfig, SandboxConfig
from ..resources import (
    get_bundled_resources_dir,
    parse_frontmatter_summary,
    resolve_resource_dirs,
    resolve_resources,
)
from ..resources import (
    resolve_persona_text as resolve_persona_text,
)
from ..resources import (
    resolve_skill_paths as resolve_skill_paths,
)
from .events import TurnEventTracker, TurnSummary, extract_usage_metrics
from .permissions import PermissionDenialObserver, PermissionEvent
from .spawn import (
    AcptermProcessSpawner,
    ConfigOption,
    ForkUnsupportedError,
    ProcessSpawner,
    SpawnSpec,
)

type ConfigOptionLike = ConfigOption | Mapping[str, object]

if TYPE_CHECKING:
    from ..runner.guardrails import GuardrailDecision

logger = logging.getLogger(__name__)
console = Console(highlight=False)

_BOOLEAN_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_BOOLEAN_FALSE_VALUES = frozenset({"false", "0", "no", "off"})

CANCEL_GRACE_SECONDS: float = 5.0
STOP_RPC_TIMEOUT_SECONDS: float = 2.0
STOP_TERMINATE_TIMEOUT_SECONDS: float = 5.0
MAX_INLINE_SKILL_CHARS: int = 16_384
MAX_INLINE_INSTRUCTION_CHARS: int = MAX_INLINE_SKILL_CHARS


@dataclass
class TurnResult:
    """Result of sending a prompt turn to the ACP agent."""

    stop_reason: str
    summary: TurnSummary
    budget_breach: str | None = None
    permission_denial: PermissionEvent | None = None


class FactoryACPClient:
    """Thin async ACP client wrapping acpterm.acp_agent.ACPAgent.

    Maintains a persistent ACP session across multiple feedback loop attempts
    and injects configured stage personas and APM/ACP skills (`SKILL.md`).
    """

    def __init__(
        self,
        workspace: Path,
        agent_config: AgentConfig,
        *,
        config_dir: Path | None = None,
        resources_dir: Path | None = None,
        resource_dirs: list[Path] | None = None,
        additional_directories: Sequence[str | Path] | None = None,
        instructions: list[str] | None = None,
        discover_apm_resources: bool | None = None,
        session_name: str | None = None,
        session_title: str | None = None,
        verbose: bool = False,
        silent: bool = False,
        read_only: bool | None = None,
        enable_fs: bool | None = None,
        suppress_reads: bool | None = None,
        extra_env: dict[str, str] | None = None,
        strip_env: list[str] | set[str] | tuple[str, ...] | None = None,
        keep_env: list[str] | set[str] | tuple[str, ...] | None = None,
        guardrails: GuardrailsConfig | None = None,
        sandbox: SandboxConfig | None = None,
        sandbox_read_only: bool | None = None,
        deny_runs: bool = False,
        runs_dir: Path | None = None,
        allow_runs: bool = False,
        spill_dir: Path | None = None,
        deny_writes: bool = False,
        thought_max_chars: int | None = None,
        fork_from: str | None = None,
        spawner: ProcessSpawner | None = None,
        stream_observer: Callable[[StreamEvent], None] | None = None,
        stop_on_denial: bool = False,
        strict_denials: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        self.config_dir = config_dir.resolve() if config_dir else self.workspace
        self.resource_dirs: list[Path] = resolve_resource_dirs(
            resources_dir=resources_dir,
            resource_dirs=resource_dirs,
            config_dir=self.config_dir,
        )
        self.resources_dir: Path | None = (
            self.resource_dirs[0] if self.resource_dirs else None
        )
        self.additional_directories: list[Path] = self._resolve_additional_directories(
            self.resource_dirs,
            additional_directories=additional_directories,
            config_dir=self.config_dir,
        )
        self.agent_config = agent_config
        self.session_name = session_name or f"factory-{uuid.uuid4().hex[:8]}"
        self.session_title: str | None = (
            (session_title.strip() or None)
            if session_title is not None
            else (session_name.strip() or None if session_name is not None else None)
        )
        self.verbose = verbose
        self.silent = silent
        self.read_only = agent_config.read_only if read_only is None else read_only
        self.enable_fs = agent_config.enable_fs if enable_fs is None else enable_fs
        self.suppress_reads = (
            agent_config.suppress_reads if suppress_reads is None else suppress_reads
        )
        self.extra_env = extra_env
        self.strip_env = strip_env
        self.keep_env = keep_env
        self.guardrails = guardrails or GuardrailsConfig()
        self.sandbox = sandbox
        self.deny_runs = deny_runs
        self.runs_dir = runs_dir.resolve() if runs_dir is not None else None
        self.allow_runs = allow_runs
        self.spill_dir = spill_dir.resolve() if spill_dir is not None else None
        self.deny_writes = deny_writes
        self.sandbox_read_only = (
            (self.read_only or self.deny_writes)
            if sandbox_read_only is None
            else sandbox_read_only
        )
        self.thought_max_chars = thought_max_chars
        self.fork_from: str | None = fork_from
        self.forked: bool = False
        self.spawner = spawner or AcptermProcessSpawner()
        self.stream_observer = stream_observer
        self.stop_on_denial = stop_on_denial or strict_denials
        self.strict_denials = strict_denials
        self._denial_observer: PermissionDenialObserver | None = None
        self.applied_thought_level: str | None = None

        effective_discover = (
            discover_apm_resources
            if discover_apm_resources is not None
            else (
                agent_config.discover_apm_resources
                if agent_config.discover_apm_resources is not None
                else True
            )
        )
        merged_instructions = list(
            dict.fromkeys([*(instructions or []), *agent_config.instructions])
        )
        resolved = resolve_resources(
            persona=agent_config.persona,
            instructions=merged_instructions,
            skills=agent_config.skills,
            workspace=self.workspace,
            config_dir=self.config_dir,
            resource_dirs=self.resource_dirs,
            discover_apm=effective_discover,
        )
        self.persona_text: str | None = resolved.persona_text
        self.explicit_instruction_paths: list[Path] = resolved.explicit_instructions
        self.discovered_instruction_paths: list[Path] = resolved.discovered_instructions
        self.instruction_paths: list[Path] = resolved.instructions
        self.inlined_instruction_paths: list[Path] = []
        self.explicit_skill_paths: list[Path] = resolved.explicit_skills
        self.discovered_skill_paths: list[Path] = resolved.discovered_skills
        self.skill_paths: list[Path] = resolved.skills
        self.inlined_skill_paths: list[Path] = []
        self._persona_injected: bool = False

        self.tracker = TurnEventTracker(thought_max_chars=thought_max_chars)
        self._agent: ACPAgent | None = None

    @staticmethod
    def _resolve_additional_directories(
        resource_dirs: Sequence[Path],
        *,
        additional_directories: Sequence[str | Path] | None = None,
        config_dir: Path | None = None,
    ) -> list[Path]:
        """Build the deduplicated list of existing directories forwarded via ACP additionalDirectories."""
        resolved: list[Path] = []

        def _add_if_dir(raw: str | Path) -> None:
            if not str(raw).strip():
                return
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute() and config_dir is not None:
                candidate = config_dir / candidate
            path = candidate.resolve()
            if path.is_dir() and path not in resolved:
                resolved.append(path)

        for directory in resource_dirs:
            _add_if_dir(directory)
        _add_if_dir(get_bundled_resources_dir())
        for extra in additional_directories or ():
            _add_if_dir(extra)
        return resolved

    @property
    def session_id(self) -> str | None:
        return self._agent.session_id if self._agent else None

    async def get_session_title(self) -> str | None:
        """Return the active session's human-readable title, or None when unavailable.

        `NewSessionResponse` carries no title, so the title is looked up through the
        ACP `session/list` method. Agents that do not implement it, transport errors,
        and missing/blank titles all degrade to None so run persistence never fails.
        """
        session_id = self.session_id
        agent = self._agent
        if agent is None or session_id is None:
            return None

        try:
            response = await agent.list_sessions(cwd=str(self.workspace))
        except Exception as exc:  # Transport failure or unsupported request.
            logger.debug("Could not list ACP sessions for title lookup: %s", exc)
            return None

        if response is None:
            return None

        for session in response.sessions:
            if session.session_id != session_id:
                continue
            if isinstance(session.title, str) and session.title.strip():
                return session.title.strip()
            return None
        return None

    async def set_session_title(self, title: str) -> bool:
        """Set the active session's human-readable title when the agent supports it.

        Agents that do not advertise ``sessionCapabilities.title``, RPC/transport
        failures, and unstarted clients degrade to False so startup never fails.
        """
        stripped = title.strip()
        agent = self._agent
        if not stripped or agent is None or self.session_id is None:
            return False

        setter = getattr(agent, "set_session_title", None)
        if not callable(setter):
            return False

        try:
            return bool(await setter(stripped))
        except Exception as exc:  # Unsupported method or transport failure.
            logger.debug("Could not set ACP session title: %s", exc)
            return False

    async def start(
        self, *, load_existing: bool = False, fork_from: str | None = None
    ) -> None:
        """Spawn the ACP agent process in the target workspace and initialize a session."""
        effective_fork_from = fork_from if fork_from is not None else self.fork_from
        self.forked = False
        self._denial_observer = None

        hooks: list[HookDefinition] = []
        if self.guardrails and self.guardrails.enabled:
            hook_cmd = f'"{sys.executable}" -m acp_factory.runner.guardrails'
            if not self.guardrails.nudges:
                hook_cmd += " --no-nudges"
            for res_dir in self.resource_dirs:
                hook_cmd += f' --resources-dir "{res_dir}"'
            for p in self.guardrails.allowed_paths:
                hook_cmd += f' --allow-path "{p}"'
            for p in self.guardrails.blocked_paths:
                hook_cmd += f' --block-path "{p}"'
            for d in self.guardrails.denied_commands:
                hook_cmd += f' --deny-cmd "{d}"'
            if self.deny_runs:
                hook_cmd += " --deny-runs"
                if self.runs_dir is not None:
                    hook_cmd += f' --runs-dir "{self.runs_dir}"'
            elif self.allow_runs and self.runs_dir is not None:
                # Read-only run artifact access (retro); writes stay denied.
                hook_cmd += f' --allow-runs --runs-dir "{self.runs_dir}"'
            if self.deny_writes:
                hook_cmd += " --deny-writes"
            if self.sandbox is not None and self.sandbox.backend != "none":
                hook_cmd += " --sandboxed"

            hooks.append(
                HookDefinition(
                    name="factory-guardrails",
                    on="permission",
                    run=hook_cmd,
                )
            )

        self._agent = self.spawner.create_agent(
            workspace=self.workspace,
            agent_binary=self.agent_config.name,
            session_name=self.session_name,
            auto_approve=True,
            verbose=self.verbose,
            read_only=self.read_only,
            silent=self.silent,
            transcript_recorder=self.tracker.recorder,
            permission_hooks=hooks,
            additional_directories=self.additional_directories or None,
            enable_elicitation=False,
            enable_fs=self.enable_fs,
            suppress_reads=self.suppress_reads,
            stream_observer=self._compose_stream_observer(),
        )

        spec = SpawnSpec(
            command=self.spawner.resolve_command(self.agent_config),
            workspace=self.workspace,
            resources_dir=self.resources_dir,
            extra_env=self.extra_env,
            strip_env=self.strip_env,
            keep_env=self.keep_env,
            load_existing=load_existing,
            fork_from=effective_fork_from,
            model_override=self.agent_config.model,
            mode_override=self.agent_config.mode,
            timeout=self.agent_config.timeout,
            sandbox=self.sandbox,
            sandbox_read_only=self.sandbox_read_only,
            agent_name=self.agent_config.name,
            resource_dirs=tuple(self.resource_dirs),
            runs_dir=self.runs_dir,
            allow_runs=self.allow_runs,
            spill_dir=self.spill_dir,
        )

        try:
            try:
                handshake = await self.spawner.start(self._agent, spec)
            except ForkUnsupportedError:
                self._warn(
                    f"Agent '{self.agent_config.name}' does not support "
                    f"session/fork (requested fork_from='{effective_fork_from}'); "
                    "starting a fresh session instead."
                )
                handshake = await self.spawner.start(
                    self._agent, replace(spec, fork_from=None)
                )
            else:
                self.forked = effective_fork_from is not None

            if self.session_title:
                await self.set_session_title(self.session_title)

            if self.agent_config.thought_level is not None:
                await self._apply_thought_level(
                    self.agent_config.thought_level,
                    observed=handshake.observed,
                    config_options=handshake.config_options,
                )
        except BaseException:
            await self.stop()
            raise

    def _compose_stream_observer(self) -> Callable[[StreamEvent], None] | None:
        """Compose the denial observer with any caller-supplied stream observer.

        The observer is always installed in passive mode so permission denials
        (including source, category, reason, and ``gh`` shim blocks) are
        recorded in transcripts and retry prompts even when ``stop_on_denial``
        is disabled. Guardrail evaluation only runs when a call is actually
        denied, keeping normal-turn overhead negligible.
        """
        observer = PermissionDenialObserver(
            read_only=self.read_only,
            guardrails_enabled=self.guardrails.enabled,
            guardrail_evaluator=(
                self._evaluate_guardrail_denial if self.guardrails.enabled else None
            ),
            strict_denials=self.strict_denials,
        )
        self._denial_observer = observer
        caller_observer = self.stream_observer
        if caller_observer is None:
            return observer

        def composed(event: StreamEvent) -> None:
            observer(event)
            caller_observer(event)

        return composed

    def _evaluate_guardrail_denial(self, event: PermissionEvent) -> GuardrailDecision:
        """Re-evaluate a denied tool call against this client's guardrail policy."""
        from ..runner.guardrails import evaluate_permission_request

        # ``acpterm`` resolves the hook's ``ACPTERM_PERMISSION_PATH`` from the
        # first ACP location (then rawInput keys). Mirror that precedence here
        # so in-process attribution cannot diverge from the hook's decision.
        return evaluate_permission_request(
            kind=event.kind,
            title=event.title,
            path=event.locations[0] if event.locations else "",
            raw_input=dict(event.raw_input),
            cwd=self.workspace,
            resource_dirs=self.resource_dirs,
            allowed_paths=self.guardrails.allowed_paths,
            blocked_paths=self.guardrails.blocked_paths,
            custom_denied=self.guardrails.denied_commands,
            deny_runs=self.deny_runs,
            allow_runs=self.allow_runs,
            runs_dir=self.runs_dir,
            deny_writes=self.deny_writes,
            nudges=self.guardrails.nudges,
            sandboxed=bool(self.sandbox is not None and self.sandbox.backend != "none"),
        )

    @staticmethod
    def _option_category(option: ConfigOptionLike) -> str | None:
        if isinstance(option, Mapping):
            val = option.get("category")
            return val if isinstance(val, str) else None
        return option.category

    @staticmethod
    def _option_id(option: ConfigOptionLike) -> str | None:
        if isinstance(option, Mapping):
            val = option.get("id")
            return val if isinstance(val, str) else None
        return option.id

    @staticmethod
    def _is_boolean_option(option: ConfigOptionLike) -> bool:
        if isinstance(option, Mapping):
            return option.get("type") == "boolean"
        return isinstance(option, SessionConfigOptionBoolean)

    def _resolve_config_options(
        self, *, observed: bool, config_options: Sequence[ConfigOption] | None
    ) -> list[ConfigOptionLike]:
        """Return the session's advertised config options.

        A live handshake wins even when it advertises none, so stale on-disk
        cache entries can never resurrect an option the agent no longer offers.
        """
        if observed:
            return list(config_options) if config_options else []
        agent_options = getattr(self._agent, "config_options", None)
        if isinstance(agent_options, (list, tuple)):
            return list(agent_options)
        cached = acpterm_agent_cache.get_config_options(self.agent_config.name)
        return list(cached) if cached else []

    @classmethod
    def _find_thought_level_option(
        cls, options: Sequence[ConfigOptionLike]
    ) -> ConfigOptionLike | None:
        """Select the thought-level option, preferring the ACP category over its id."""
        for option in options:
            if cls._option_category(option) == "thought_level":
                return option
        for option in options:
            if cls._option_id(option) == "thought_level":
                return option
        return None

    @classmethod
    def _select_values(cls, option: ConfigOptionLike) -> list[str]:
        """Extract valid value ids from flat/groups ACP options and cached dicts."""
        values: list[str] = []
        if isinstance(option, SessionConfigOptionSelect):
            for item in option.options:
                if isinstance(item, SessionConfigSelectOption):
                    values.append(item.value)
                elif isinstance(item, SessionConfigSelectGroup):
                    values.extend(sub.value for sub in item.options)
            return values
        if isinstance(option, Mapping):
            raw_items = option.get("options")
            if not isinstance(raw_items, Sequence) or isinstance(
                raw_items, (str, bytes)
            ):
                return values
            for item in raw_items:
                if not isinstance(item, Mapping):
                    continue
                value = item.get("value")
                if isinstance(value, str):
                    values.append(value)
                    continue
                item_id = item.get("id")
                if isinstance(item_id, str):
                    values.append(item_id)
                sub_items = item.get("options")
                if isinstance(sub_items, Sequence) and not isinstance(
                    sub_items, (str, bytes)
                ):
                    for sub in sub_items:
                        if not isinstance(sub, Mapping):
                            continue
                        sub_value = sub.get("value")
                        if not isinstance(sub_value, str):
                            sub_value = sub.get("id")
                        if isinstance(sub_value, str):
                            values.append(sub_value)
        return values

    def _warn(self, message: str) -> None:
        logger.warning("%s", message)
        if not self.silent:
            console.print(f"[yellow]Warning: {escape_markup(message)}[/yellow]")

    async def _apply_thought_level(
        self,
        level: str,
        *,
        observed: bool,
        config_options: Sequence[ConfigOption] | None,
    ) -> None:
        """Apply ``level`` through the ACP session's ``thought_level`` config option.

        Unsupported agents, unrecognized values, and RPC failures are reported as
        warnings: a requested reasoning level must never abort an otherwise
        healthy run.
        """
        options = self._resolve_config_options(
            observed=observed, config_options=config_options
        )
        option = self._find_thought_level_option(options)
        if option is None:
            self._warn(
                f"Agent '{self.agent_config.name}' does not advertise a "
                f"thought_level config option; ignoring thought_level='{level}'."
            )
            return

        option_id = self._option_id(option)
        if not isinstance(option_id, str) or not option_id:
            self._warn(
                f"Cannot apply thought_level '{level}' for agent "
                f"'{self.agent_config.name}': the advertised option has no id."
            )
            return

        coerced = self._coerce_thought_level(option, option_id, level)
        if coerced is None:
            return

        setter = getattr(self._agent, "set_config_option", None)
        if not inspect.iscoroutinefunction(setter):
            self._warn(
                f"Cannot apply thought_level '{level}' for agent "
                f"'{self.agent_config.name}': the ACP agent does "
                "not support set_config_option."
            )
            return

        try:
            await asyncio.wait_for(
                setter(config_id=option_id, value=coerced),
                timeout=self.agent_config.timeout,
            )
        except Exception as exc:
            # Includes RequestError (-32601 method not found) and timeouts.
            self._warn(
                f"Failed to set thought_level '{level}' for agent "
                f"'{self.agent_config.name}': {exc}"
            )
            return

        self.applied_thought_level = str(coerced)
        if not self.silent:
            console.print(f"[dim]\\[thought_level][/dim] {escape_markup(str(coerced))}")

    def _coerce_thought_level(
        self, option: ConfigOptionLike, option_id: str, level: str
    ) -> str | bool | None:
        """Validate ``level`` against the advertised option, or warn and return None."""
        if self._is_boolean_option(option):
            lowered = level.casefold()
            if lowered in _BOOLEAN_TRUE_VALUES:
                return True
            if lowered in _BOOLEAN_FALSE_VALUES:
                return False
            self._warn(
                f"Thought level '{level}' is not a valid boolean for agent "
                f"'{self.agent_config.name}' (option '{option_id}'); expected "
                "one of: true, false, 1, 0, yes, no, on, off."
            )
            return None

        valid_values = self._select_values(option)
        if valid_values and level not in valid_values:
            matches = difflib.get_close_matches(level, valid_values, n=1, cutoff=0.5)
            if matches:
                detail = f"Did you mean '{matches[0]}'?"
            else:
                detail = f"Available values: {', '.join(valid_values)}."
            self._warn(
                f"Thought level '{level}' is not recognized for agent "
                f"'{self.agent_config.name}'. {detail}"
            )
            return None
        return level

    @staticmethod
    def _format_resource_entry(path: Path, *, kind: str) -> str:
        """Format a skill or instruction path with optional YAML frontmatter summary."""
        try:
            meta = parse_frontmatter_summary(path)
        except UnicodeDecodeError:
            meta = {}
        parts: list[str] = []
        if kind == "skill" and meta.get("name"):
            parts.append(f"**{meta['name']}**")
        if kind == "instruction" and meta.get("applyTo"):
            parts.append(f"applies to `{meta['applyTo']}`")
        if meta.get("description"):
            parts.append(meta["description"])
        if parts:
            return f"- `{path}` — {' | '.join(parts)}"
        return f"- `{path}`"

    @staticmethod
    def _read_skill_body(path: Path) -> str:
        """Return a skill's UTF-8 body without leading YAML frontmatter, or '' if unreadable."""
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""
        if text.startswith("---"):
            lines = text.splitlines()
            if len(lines) >= 3 and lines[0].strip() == "---":
                for idx in range(1, min(len(lines), 40)):
                    if lines[idx].strip() == "---":
                        text = "\n".join(lines[idx + 1 :])
                        break
        return text.strip()

    @classmethod
    def _format_skill_block(
        cls,
        heading: str,
        intro: str,
        skills: list[Path],
        *,
        script_label: str = "Validation Script",
        inlined_paths: list[Path] | None = None,
    ) -> str:
        """Render a Markdown skill section with frontmatter summaries, templates, and scripts."""
        lines = [heading, intro]
        for index, sp in enumerate(skills):
            lines.append(cls._format_resource_entry(sp, kind="skill"))
            templates_dir = sp.parent / "templates"
            if templates_dir.is_dir():
                for tmpl in sorted(templates_dir.glob("*.md")):
                    lines.append(f"  - Template: `{tmpl}`")
            scripts_dir = sp.parent / "scripts"
            if scripts_dir.is_dir():
                for script in sorted(scripts_dir.glob("*.py")):
                    lines.append(f"  - {script_label}: `{script}`")
            if inlined_paths is not None:
                body = cls._read_skill_body(sp)
                if body and len(body) <= MAX_INLINE_SKILL_CHARS:
                    lines.extend(["", body])
                    inlined_paths.append(sp)
                    if index < len(skills) - 1:
                        lines.append("")
                elif len(body) > MAX_INLINE_SKILL_CHARS:
                    lines.append(
                        f"  - Note: body exceeds the inline size cap; read `{sp}` directly before proceeding."
                    )
        return "\n".join(lines)

    @classmethod
    def _format_instruction_block(
        cls,
        explicit_instructions: list[Path],
        discovered_instructions: list[Path],
        *,
        inlined_paths: list[Path],
    ) -> str:
        """Render the Markdown instruction section, inlining explicit instructions within the size cap."""
        intro = (
            "Follow the domain/policy instructions below. When an instruction body is "
            "already included inline, do NOT re-read that file; read path-only entries "
            "only when applicable:"
            if explicit_instructions
            else "Read and follow the applicable domain/policy instructions:"
        )
        lines = ["# Domain & Policy Instructions", intro]
        for index, ip in enumerate(explicit_instructions):
            lines.append(cls._format_resource_entry(ip, kind="instruction"))
            body = cls._read_skill_body(ip)
            if body and len(body) <= MAX_INLINE_INSTRUCTION_CHARS:
                lines.extend(["", body])
                inlined_paths.append(ip)
                if index < len(explicit_instructions) - 1 or discovered_instructions:
                    lines.append("")
            elif len(body) > MAX_INLINE_INSTRUCTION_CHARS:
                lines.append(
                    f"  - Note: body exceeds the inline size cap; read `{ip}` directly before proceeding."
                )
        for ip in discovered_instructions:
            lines.append(cls._format_resource_entry(ip, kind="instruction"))
        return "\n".join(lines)

    def _decorate_first_turn_prompt(
        self,
        prompt: str,
        attached_skills: list[Path],
        attached_instructions: list[Path] | None = None,
        discovered_skills: list[Path] | None = None,
        discovered_instructions: list[Path] | None = None,
    ) -> str:
        """Prepend persona, domain instructions, and active/workspace skill references on turn 1."""
        self.inlined_skill_paths = []
        self.inlined_instruction_paths = []
        sections: list[str] = []
        if self.persona_text:
            sections.append(f"# Agent Persona & Role\n{self.persona_text}")
        if attached_instructions or discovered_instructions:
            if discovered_instructions is None:
                discovered_set = set(self.discovered_instruction_paths) - set(
                    self.explicit_instruction_paths
                )
                explicit_instrs = [
                    ip
                    for ip in (attached_instructions or [])
                    if ip not in discovered_set
                ]
                discovered_instrs = [
                    ip for ip in (attached_instructions or []) if ip in discovered_set
                ]
            else:
                explicit_instrs = list(attached_instructions or [])
                discovered_instrs = list(discovered_instructions)
            sections.append(
                self._format_instruction_block(
                    explicit_instrs,
                    discovered_instrs,
                    inlined_paths=self.inlined_instruction_paths,
                )
            )
        if attached_skills:
            skill_intro = (
                "Follow the skill instructions below. When a skill body is already "
                "included inline, do NOT invoke a built-in skill-loader tool or "
                "re-read its SKILL.md; read referenced templates or scripts only "
                "when needed:"
            )
            if any(
                not sp.resolve().is_relative_to(self.workspace)
                for sp in attached_skills
            ):
                skill_intro = (
                    f"{skill_intro}\n"
                    f"Important: the skill paths below live outside your active "
                    f"workspace (`{self.workspace}`). Never copy their directory "
                    f"prefix when reading or searching repository files—always use "
                    f"workspace-relative paths (e.g. `src/...`, `tests/...`) or "
                    f"`{self.workspace}/...`."
                )
            sections.append(
                self._format_skill_block(
                    "# Active Skills",
                    skill_intro,
                    attached_skills,
                    inlined_paths=self.inlined_skill_paths,
                )
            )
        if discovered_skills:
            sections.append(
                self._format_skill_block(
                    "# Available Workspace Skills",
                    "Read and use any skill below only when relevant to the task (based on its description):",
                    discovered_skills,
                    script_label="Helper Script",
                )
            )
        sections.append(prompt)
        return "\n\n".join(sections)

    async def send_prompt(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        resources: list[Path] | None = None,
        budget_check: Callable[[int, float], str | None] | None = None,
        cancel_grace_seconds: float = CANCEL_GRACE_SECONDS,
    ) -> TurnResult:
        """Send a prompt and cancel the in-flight turn on budget breach or timeout."""
        if self._agent is None:
            raise RuntimeError("FactoryACPClient has not been started.")

        effective_timeout = timeout or self.agent_config.timeout
        turn_resources: list[Path] = list(resources) if resources else []

        effective_prompt = prompt
        if not self._persona_injected:
            if self.persona_text or self.skill_paths or self.instruction_paths:
                effective_prompt = self._decorate_first_turn_prompt(
                    prompt,
                    self.explicit_skill_paths,
                    self.explicit_instruction_paths,
                    self.discovered_skill_paths,
                    self.discovered_instruction_paths,
                )
            for ip in self.instruction_paths:
                if (
                    ip not in self.inlined_instruction_paths
                    and ip not in turn_resources
                ):
                    turn_resources.append(ip)
            for sp in self.explicit_skill_paths:
                if sp not in self.inlined_skill_paths and sp not in turn_resources:
                    turn_resources.append(sp)
            self._persona_injected = True

        self.tracker.begin_turn(effective_prompt)
        if self._denial_observer is not None:
            self._denial_observer.clear_turn_denials()

        breach_reason: str | None = None
        breach_event: asyncio.Event | None = None
        denied_event: PermissionEvent | None = None
        denial_event: asyncio.Event | None = None
        denial_observer = self._denial_observer if self.stop_on_denial else None
        if denial_observer is not None:
            denial_event = asyncio.Event()

            def _on_denial(observed: PermissionEvent) -> None:
                nonlocal denied_event
                if denied_event is None:
                    denied_event = observed
                    denial_event.set()

            denial_observer.set_denial_callback(_on_denial)

        def _turn_denials() -> list[PermissionEvent]:
            return (
                self._denial_observer.denials
                if self._denial_observer is not None
                else []
            )

        def _on_usage(usage: dict[str, Any]) -> None:
            nonlocal breach_reason
            if budget_check is None or breach_reason is not None:
                return
            tokens, cost_usd = extract_usage_metrics(usage)
            reason = budget_check(tokens, cost_usd)
            if reason is not None:
                breach_reason = reason
                if breach_event is not None:
                    breach_event.set()

        if budget_check is not None:
            breach_event = asyncio.Event()
            self.tracker.set_usage_callback(_on_usage)

        prompt_task = asyncio.create_task(
            self._agent.send_prompt(
                effective_prompt,
                resources=turn_resources or None,
            )
        )
        breach_task = (
            asyncio.create_task(breach_event.wait())
            if breach_event is not None
            else None
        )
        waiters = {prompt_task}
        if breach_task is not None:
            waiters.add(breach_task)
        denial_task = (
            asyncio.create_task(denial_event.wait())
            if denial_event is not None
            else None
        )
        if denial_task is not None:
            waiters.add(denial_task)

        try:
            try:
                done, _ = await asyncio.wait(
                    waiters,
                    timeout=effective_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except (asyncio.CancelledError, KeyboardInterrupt):
                try:
                    await self._cancel_waiter(breach_task)
                    await self._cancel_waiter(denial_task)
                    if not prompt_task.done():
                        prompt_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await prompt_task
                finally:
                    self.tracker.end_turn("cancelled", denied_events=_turn_denials())
                raise

            if prompt_task in done:
                await self._cancel_waiter(breach_task)
                await self._cancel_waiter(denial_task)
                stop_reason = prompt_task.result()
                summary = self.tracker.end_turn(
                    stop_reason or "end_turn", denied_events=_turn_denials()
                )
                return TurnResult(
                    stop_reason=stop_reason or "end_turn",
                    summary=summary,
                    budget_breach=breach_reason,
                    permission_denial=denied_event,
                )

            await self._cancel_waiter(breach_task)
            await self._cancel_waiter(denial_task)

            if denied_event is not None:
                stop_reason = await self._cancel_in_flight(
                    prompt_task, grace_seconds=cancel_grace_seconds
                )
                summary = self.tracker.end_turn(
                    stop_reason or "cancelled", denied_events=_turn_denials()
                )
                return TurnResult(
                    stop_reason=stop_reason or "cancelled",
                    summary=summary,
                    budget_breach=breach_reason,
                    permission_denial=denied_event,
                )

            if breach_reason is not None:
                stop_reason = await self._cancel_in_flight(
                    prompt_task, grace_seconds=cancel_grace_seconds
                )
                summary = self.tracker.end_turn(
                    stop_reason or "cancelled", denied_events=_turn_denials()
                )
                return TurnResult(
                    stop_reason=stop_reason or "cancelled",
                    summary=summary,
                    budget_breach=breach_reason,
                )

            await self._cancel_in_flight(
                prompt_task, grace_seconds=cancel_grace_seconds
            )
            self.tracker.end_turn("cancelled", denied_events=_turn_denials())
            raise TimeoutError(f"Timed out after {effective_timeout}s")
        finally:
            self.tracker.set_usage_callback(None)
            if denial_observer is not None:
                denial_observer.set_denial_callback(None)

    @staticmethod
    async def _cancel_waiter(task: asyncio.Task[Any] | None) -> None:
        """Cancel and reap a helper waiter that is no longer needed."""
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def cancel(self) -> bool:
        """Ask the connected agent to cancel the current turn via ACP ``session/cancel``."""
        agent = self._agent
        if agent is None:
            return False
        cancel_method = getattr(agent, "cancel", None)
        if not callable(cancel_method):
            return False
        await cancel_method()
        return True

    async def _cancel_in_flight(
        self, prompt_task: asyncio.Task[str | None], *, grace_seconds: float
    ) -> str:
        """Cancel the in-flight prompt, falling back to task cancellation after a grace window."""
        try:
            await self.cancel()
        except Exception as exc:
            logger.debug("ACP session cancellation failed: %s", exc)

        if prompt_task.done():
            return self._completed_stop_reason(prompt_task)

        done, _ = await asyncio.wait({prompt_task}, timeout=grace_seconds)
        if prompt_task in done:
            return self._completed_stop_reason(prompt_task)

        # Cancelling the pending send_request task emits JSON-RPC $/cancel_request.
        prompt_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await prompt_task
        return "cancelled"

    @staticmethod
    def _completed_stop_reason(prompt_task: asyncio.Task[str | None]) -> str:
        """Return a finished turn's stop reason, defaulting to cancelled on failure."""
        try:
            return prompt_task.result() or "cancelled"
        except (asyncio.CancelledError, Exception):
            return "cancelled"

    async def stop(self, *, fast: bool = False) -> None:
        """Close and delete the ACP session, then terminate the agent subprocess.

        When ``fast`` is True (e.g. unwinding from ``CancelledError`` or
        ``KeyboardInterrupt``), skip graceful session RPCs that would block on
        a busy or dying agent and terminate the subprocess directly.
        """
        if self._agent is not None:
            if not fast:
                # Capture the session id before close_session(), which clears
                # acpterm's active session_id on agents that support session/close.
                session_id = getattr(self._agent, "session_id", None)
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(
                        self._agent.close_session(),
                        timeout=STOP_RPC_TIMEOUT_SECONDS,
                    )
                # Agents without session/delete advertise no capability and no-op here,
                # so unsupported backends keep tearing down cleanly.
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(
                        self._agent.delete_session(session_id),
                        timeout=STOP_RPC_TIMEOUT_SECONDS,
                    )
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(
                    self._agent.stop(),
                    timeout=STOP_TERMINATE_TIMEOUT_SECONDS,
                )
            self._agent = None

    async def __aenter__(self) -> FactoryACPClient:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        fast = exc_type is not None and issubclass(
            exc_type, (asyncio.CancelledError, KeyboardInterrupt)
        )
        await self.stop(fast=fast)

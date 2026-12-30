"""Single process-spawn seam between acp-factory and acpterm.

``acpterm.acp_agent`` resolves the spawn command from its own config, passes the
host environment straight through, and records the session handshake in its
on-disk cache. Factory needs the command, environment, and working directory to
come from factory configuration instead. The pinned acpterm revision exposes no
injection point for any of those, so this adapter keeps the one unavoidable
workaround localized here rather than scattered across client and tests.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import acpterm.acp_agent as acpterm_agent_mod
from acp.connection import StreamEvent
from acp.schema import (
    AvailableCommand,
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionModeState,
)
from acpterm import agent_cache as acpterm_agent_cache
from acpterm.acp_agent import ACPAgent
from acpterm.config import Config as AcptermConfig
from acpterm.hooks import HookDefinition
from acpterm.transcript import TranscriptRecorder

from ..config import AgentConfig, SandboxConfig
from ..env import build_workspace_env
from ..resources.resolver import get_bundled_resources_dir
from .sandbox import SandboxContext, resolve_git_common_dir, wrap_command

type ConfigOption = SessionConfigOptionSelect | SessionConfigOptionBoolean

_FORK_UNSUPPORTED_MESSAGE = "does not support session/fork"


class ForkUnsupportedError(RuntimeError):
    """Raised when an ACP agent does not advertise ``session/fork`` support."""


def _is_fork_unsupported_error(exc: RuntimeError) -> bool:
    """Return True only for acpterm's plain missing-fork-capability error."""
    message = str(exc)
    return message.startswith("Agent ") and _FORK_UNSUPPORTED_MESSAGE in message


@dataclass(frozen=True)
class SpawnSpec:
    """Resolved inputs for one agent process spawn."""

    command: list[str]
    workspace: Path
    resources_dir: Path | None = None
    extra_env: dict[str, str] | None = None
    strip_env: list[str] | set[str] | tuple[str, ...] | None = None
    keep_env: list[str] | set[str] | tuple[str, ...] | None = None
    load_existing: bool = False
    fork_from: str | None = None
    model_override: str | None = None
    mode_override: str | None = None
    timeout: int = 600
    sandbox: SandboxConfig | None = None
    sandbox_read_only: bool = False
    agent_name: str = ""
    resource_dirs: tuple[Path, ...] = ()
    runs_dir: Path | None = None
    allow_runs: bool = False
    spill_dir: Path | None = None


@dataclass(frozen=True)
class SpawnHandshake:
    """Session negotiation data observed while the agent process started."""

    observed: bool = False
    config_options: Sequence[ConfigOption] | None = None


class ProcessSpawner(Protocol):
    """Adapter responsible for resolving, configuring, and spawning ACP agents."""

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        """Resolve the executable command for ``agent_cfg``."""
        ...

    def create_agent(
        self,
        *,
        workspace: Path,
        agent_binary: str,
        session_name: str,
        auto_approve: bool,
        verbose: bool,
        read_only: bool,
        silent: bool,
        transcript_recorder: TranscriptRecorder | None,
        permission_hooks: list[HookDefinition],
        additional_directories: Sequence[Path] | None = None,
        enable_elicitation: bool = False,
        enable_fs: bool = True,
        suppress_reads: bool = False,
        stream_observer: Callable[[StreamEvent], None] | None = None,
    ) -> ACPAgent:
        """Construct the agent object that will own the spawned process."""
        ...

    def build_env(self, spec: SpawnSpec) -> dict[str, str]:
        """Build the workspace-scoped environment for ``spec``."""
        ...

    async def start(self, agent: ACPAgent, spec: SpawnSpec) -> SpawnHandshake:
        """Spawn ``agent`` using ``spec`` and return its handshake data."""
        ...


def resolve_factory_agent_command(agent_cfg: AgentConfig) -> list[str]:
    """Resolve the command list for an agent using either explicit config or acpterm's config."""
    acpterm_cfg = AcptermConfig.load()

    if agent_cfg.command:
        if len(agent_cfg.command) == 1 and agent_cfg.command[0] in acpterm_cfg.agents:
            return acpterm_cfg.get_agent_command(agent_cfg.command[0])
        binary = agent_cfg.command[0]
        if not shutil.which(binary) and binary in acpterm_cfg.agents:
            return acpterm_cfg.get_agent_command(binary)
        return list(agent_cfg.command)

    return acpterm_cfg.get_agent_command(agent_cfg.name)


def _validate_spec(spec: SpawnSpec) -> None:
    """Reject spawn specs that cannot launch a process."""
    if not spec.command:
        raise ValueError("SpawnSpec.command must contain at least one token.")
    if any(not isinstance(part, str) or not part for part in spec.command):
        raise ValueError("SpawnSpec.command must not contain empty tokens.")
    if spec.fork_from is not None and not spec.fork_from.strip():
        raise ValueError("SpawnSpec.fork_from must be a non-empty session ID.")


@contextmanager
def _installed_spawn_globals(
    *,
    resolve_spawn: object,
    spawn: object,
    store: object,
) -> Generator[None]:
    """Temporarily install the factory spawn overrides, then restore acpterm's own.

    Every original is captured before any assignment so a failing start can
    never leave partially rewired module state behind.
    """
    overrides: list[tuple[object, str, object]] = [
        (acpterm_agent_mod, "resolve_agent_spawn", resolve_spawn),
        (acpterm_agent_mod, "spawn_stdio_transport", spawn),
        (acpterm_agent_cache, "store", store),
    ]
    originals = [
        (module, name, getattr(module, name)) for module, name, _value in overrides
    ]
    try:
        for module, name, value in overrides:
            setattr(module, name, value)
        yield
    finally:
        for module, name, value in originals:
            setattr(module, name, value)


class AcptermProcessSpawner:
    """Production adapter over the pinned acpterm ``ACPAgent`` implementation."""

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        """Resolve the command list for ``agent_cfg`` through factory/acpterm config."""
        return resolve_factory_agent_command(agent_cfg)

    def create_agent(
        self,
        *,
        workspace: Path,
        agent_binary: str,
        session_name: str,
        auto_approve: bool,
        verbose: bool,
        read_only: bool,
        silent: bool,
        transcript_recorder: TranscriptRecorder | None,
        permission_hooks: list[HookDefinition],
        additional_directories: Sequence[Path] | None = None,
        enable_elicitation: bool = False,
        enable_fs: bool = True,
        suppress_reads: bool = False,
        stream_observer: Callable[[StreamEvent], None] | None = None,
    ) -> ACPAgent:
        """Construct an ``ACPAgent`` configured from factory settings."""
        return ACPAgent(
            project_root=workspace,
            agent_binary=agent_binary,
            session_name=session_name,
            auto_approve=auto_approve,
            verbose=verbose,
            read_only=read_only,
            silent=silent,
            transcript_recorder=transcript_recorder,
            permission_hooks=permission_hooks,
            additional_directories=additional_directories,
            enable_elicitation=enable_elicitation,
            enable_fs=enable_fs,
            suppress_reads=suppress_reads,
            stream_observer=stream_observer,
        )

    def build_env(self, spec: SpawnSpec) -> dict[str, str]:
        """Build the workspace environment, including the read-only ``gh`` shim."""
        return build_workspace_env(
            spec.workspace,
            restrict_gh_writes=True,
            resources_dir=spec.resources_dir,
            extra_env=spec.extra_env,
            strip_env=spec.strip_env,
            keep_env=spec.keep_env,
        )

    async def start(self, agent: ACPAgent, spec: SpawnSpec) -> SpawnHandshake:
        """Spawn ``agent`` inside the workspace encoded by ``spec``."""
        _validate_spec(spec)

        observed = False
        observed_config_options: Sequence[ConfigOption] | None = None
        original_spawn = acpterm_agent_mod.spawn_stdio_transport
        original_store = acpterm_agent_cache.store

        spawn_env = self.build_env(spec)
        spawn_command = list(spec.command)
        cleanup_paths: tuple[Path, ...] = ()

        if spec.sandbox is not None and spec.sandbox.backend != "none":
            configured_resource_dirs = (
                spec.resource_dirs
                if spec.resource_dirs
                else ((spec.resources_dir,) if spec.resources_dir is not None else ())
            )
            bundled_dir = get_bundled_resources_dir()
            resource_dirs = tuple(
                dict.fromkeys([*configured_resource_dirs, bundled_dir])
            )
            sandbox_ctx = SandboxContext(
                workspace=spec.workspace,
                read_only_workspace=spec.sandbox_read_only,
                git_common_dir=resolve_git_common_dir(spec.workspace),
                resource_dirs=resource_dirs,
                runs_dir=spec.runs_dir,
                allow_runs=spec.allow_runs,
                spill_dir=spec.spill_dir,
                agent_name=spec.agent_name,
                env=spawn_env,
            )
            wrapped = wrap_command(spawn_command, spec.sandbox, sandbox_ctx)
            spawn_command = wrapped.command
            if wrapped.extra_env:
                spawn_env = {**spawn_env, **wrapped.extra_env}
            cleanup_paths = wrapped.cleanup_paths

        def _spawn_in_workspace(
            command: str,
            *args: str,
            env: Mapping[str, str] | None = None,
            cwd: str | Path | None = None,
            stderr: int | None = -1,
            limit: int | None = None,
            shutdown_timeout: float = 2.0,
        ) -> AbstractAsyncContextManager[
            tuple[
                asyncio.StreamReader, asyncio.StreamWriter, asyncio.subprocess.Process
            ]
        ]:
            """Ignore acpterm's host env/cwd and spawn with factory's workspace values."""
            _ = env, cwd
            return original_spawn(
                command,
                *args,
                env=spawn_env,
                cwd=str(spec.workspace),
                stderr=stderr,
                limit=limit,
                shutdown_timeout=shutdown_timeout,
            )

        def _capture_store(
            agent_name: str,
            config_options: list[ConfigOption] | None = None,
            modes: SessionModeState | None = None,
            commands: list[AvailableCommand] | None = None,
        ) -> None:
            """Record the live handshake before acpterm caches and discards it."""
            nonlocal observed, observed_config_options
            observed = True
            observed_config_options = config_options
            original_store(
                agent_name,
                config_options=config_options,
                modes=modes,
                commands=commands,
            )

        try:
            with _installed_spawn_globals(
                resolve_spawn=lambda _name, _base_env=None: (
                    list(spawn_command),
                    {},
                ),
                spawn=_spawn_in_workspace,
                store=_capture_store,
            ):
                await asyncio.wait_for(
                    agent.start(
                        load_existing=spec.load_existing,
                        fork_from=spec.fork_from,
                        model_override=spec.model_override,
                        mode_override=spec.mode_override,
                    ),
                    timeout=spec.timeout,
                )
        except RuntimeError as exc:
            # The acpterm handshake reports an agent without the fork capability
            # as a plain RuntimeError. Translate only that case so callers can
            # fall back to a fresh session, while model/mode override failures
            # (which acpterm prefixes with "Failed to set ...") and genuine
            # fork RPC failures still surface unchanged.
            if spec.fork_from is not None and _is_fork_unsupported_error(exc):
                raise ForkUnsupportedError(str(exc)) from exc
            raise
        finally:
            for path in cleanup_paths:
                path.unlink(missing_ok=True)

        return SpawnHandshake(
            observed=observed,
            config_options=observed_config_options,
        )

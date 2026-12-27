"""Tests for the single acpterm process-spawn seam."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import acpterm.acp_agent as acpterm_agent_mod
import pytest
from _fakes import FakeACPSpawner
from acp.connection import StreamDirection, StreamEvent
from acp.schema import (
    AgentCapabilities,
    ForkSessionResponse,
    InitializeResponse,
    NewSessionResponse,
    SessionAdditionalDirectoriesCapabilities,
    SessionCapabilities,
    SessionConfigOptionSelect,
    SessionForkCapabilities,
)
from acpterm import agent_cache as acpterm_agent_cache

from acp_factory.acp.client import FactoryACPClient
from acp_factory.acp.spawn import (
    AcptermProcessSpawner,
    ForkUnsupportedError,
    SpawnSpec,
)
from acp_factory.config import AgentConfig


class _FakeAcptermConfig:
    """Stand-in for acpterm's on-disk agent config loader."""

    agents = {
        "opencode": ["opencode", "acp"],
        "kiro": ["kiro-cli", "acp"],
    }

    def get_agent_command(self, name: str) -> list[str]:
        return list(self.agents[name])


@pytest.mark.parametrize(
    ("agent_cfg", "expected"),
    [
        (AgentConfig(name="opencode"), ["opencode", "acp"]),
        (AgentConfig(command=["opencode"]), ["opencode", "acp"]),
        (AgentConfig(command=["kiro"]), ["kiro-cli", "acp"]),
        (
            AgentConfig(command=["definitely-not-a-real-agent", "--flag"]),
            ["definitely-not-a-real-agent", "--flag"],
        ),
        (AgentConfig(command=[]), ["opencode", "acp"]),
    ],
    ids=["config-name", "config-alias", "single-alias", "explicit", "empty-list"],
)
def test_resolve_command_prefers_explicit_then_acpterm_config(
    agent_cfg: AgentConfig,
    expected: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "acp_factory.acp.spawn.AcptermConfig.load",
        lambda: _FakeAcptermConfig(),
    )

    assert AcptermProcessSpawner().resolve_command(agent_cfg) == expected


@pytest.mark.parametrize(
    "command",
    [[], [""], ["fake-agent", ""]],
    ids=["empty", "blank-token", "blank-trailing-token"],
)
async def test_start_rejects_unusable_commands(
    tmp_path: Path, command: list[str]
) -> None:
    spawner = AcptermProcessSpawner()
    spec = SpawnSpec(command=command, workspace=tmp_path, timeout=1)

    with pytest.raises(ValueError, match="command"):
        await spawner.start(cast(Any, object()), spec)


def test_build_env_applies_workspace_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FACTORY_PROBE_TOKEN", "host-secret")
    monkeypatch.setenv("FACTORY_PROBE_STRIP", "leak")
    monkeypatch.setenv("PYTHONPATH", "/host/python")

    spec = SpawnSpec(
        command=["fake-agent"],
        workspace=tmp_path,
        extra_env={"FACTORY_PROBE_EXTRA": "1"},
        keep_env=["FACTORY_PROBE_TOKEN", "FACTORY_PROBE_STRIP"],
        strip_env=["FACTORY_PROBE_STRIP"],
    )

    env = AcptermProcessSpawner().build_env(spec)

    # An allowlisted credential name survives, but an explicit strip always wins.
    assert env["FACTORY_PROBE_TOKEN"] == "host-secret"
    assert "FACTORY_PROBE_STRIP" not in env
    assert env["FACTORY_PROBE_EXTRA"] == "1"
    assert env["NO_COLOR"] == "1"
    assert "PYTHONPATH" not in env


async def test_start_installs_seam_and_restores_acpterm_globals(
    tmp_path: Path,
) -> None:
    originals = (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    )
    observed: dict[str, Any] = {}
    option = SessionConfigOptionSelect(
        id="thought_level",
        name="Thought level",
        category="thought_level",
        description=None,
        type="select",
        current_value="high",
        options=[],
    )

    class ProbeAgent:
        async def start(self, **kwargs: Any) -> None:
            observed["kwargs"] = kwargs
            observed["command"] = acpterm_agent_mod.resolve_agent_spawn("ignored")
            observed["spawn"] = acpterm_agent_mod.spawn_stdio_transport
            observed["store"] = acpterm_agent_cache.store
            acpterm_agent_cache.store("ignored", config_options=[option])

    spec = SpawnSpec(
        command=["fake-agent", "--acp"],
        workspace=tmp_path,
        load_existing=True,
        fork_from="sess-parent",
        model_override="review-model",
        mode_override="plan",
        timeout=5,
    )

    handshake = await AcptermProcessSpawner().start(cast(Any, ProbeAgent()), spec)

    assert observed["kwargs"] == {
        "load_existing": True,
        "fork_from": "sess-parent",
        "model_override": "review-model",
        "mode_override": "plan",
    }
    assert observed["command"] == (["fake-agent", "--acp"], {})
    assert observed["spawn"] is not originals[1]
    assert observed["store"] is not originals[2]
    assert handshake.observed is True
    assert handshake.config_options == [option]
    assert (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    ) == originals


async def test_start_restores_acpterm_globals_after_failure(tmp_path: Path) -> None:
    originals = (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    )

    class FailingAgent:
        async def start(self, **_kwargs: Any) -> None:
            raise RuntimeError("spawn failed")

    spec = SpawnSpec(command=["fake-agent"], workspace=tmp_path, timeout=5)

    with pytest.raises(RuntimeError, match="spawn failed"):
        await AcptermProcessSpawner().start(cast(Any, FailingAgent()), spec)

    assert (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    ) == originals


@pytest.mark.parametrize(
    "fork_from",
    ["", "   ", "\t\n"],
    ids=["empty", "spaces", "mixed-whitespace"],
)
async def test_start_rejects_blank_fork_from(tmp_path: Path, fork_from: str) -> None:
    originals = (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    )
    spec = SpawnSpec(
        command=["fake-agent"],
        workspace=tmp_path,
        fork_from=fork_from,
        timeout=5,
    )

    with pytest.raises(ValueError, match="fork_from"):
        await AcptermProcessSpawner().start(cast(Any, object()), spec)

    assert (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    ) == originals


@pytest.mark.parametrize(
    "fork_from", [None, "sess-parent"], ids=["fresh-session", "fork-session"]
)
async def test_start_forwards_fork_from(tmp_path: Path, fork_from: str | None) -> None:
    observed: dict[str, Any] = {}

    class ProbeAgent:
        async def start(self, **kwargs: Any) -> None:
            observed.update(kwargs)

    spec = SpawnSpec(
        command=["fake-agent"],
        workspace=tmp_path,
        fork_from=fork_from,
        timeout=5,
    )

    await AcptermProcessSpawner().start(cast(Any, ProbeAgent()), spec)

    assert observed["fork_from"] == fork_from


async def test_start_translates_unsupported_fork_error(tmp_path: Path) -> None:
    originals = (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    )

    class KiroAgent:
        async def start(self, **_kwargs: Any) -> None:
            raise RuntimeError("Agent 'kiro' does not support session/fork.")

    spec = SpawnSpec(
        command=["kiro-cli", "acp"],
        workspace=tmp_path,
        fork_from="sess-parent",
        timeout=5,
    )

    with pytest.raises(
        ForkUnsupportedError, match="does not support session/fork"
    ) as excinfo:
        await AcptermProcessSpawner().start(cast(Any, KiroAgent()), spec)

    # Callers that only know about RuntimeError keep working.
    assert isinstance(excinfo.value, RuntimeError)
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
    ) == originals


@pytest.mark.parametrize(
    ("fork_from", "message"),
    [
        ("bad-session", "Failed to fork session 'bad-session': not found"),
        (None, "Agent 'kiro' does not support session/fork."),
    ],
    ids=["fork-rpc-failure", "no-fork-requested"],
)
async def test_start_propagates_other_runtime_errors_unchanged(
    tmp_path: Path, fork_from: str | None, message: str
) -> None:
    class FailingAgent:
        async def start(self, **_kwargs: Any) -> None:
            raise RuntimeError(message)

    spec = SpawnSpec(
        command=["fake-agent"],
        workspace=tmp_path,
        fork_from=fork_from,
        timeout=5,
    )

    with pytest.raises(RuntimeError, match=message) as excinfo:
        await AcptermProcessSpawner().start(cast(Any, FailingAgent()), spec)

    assert type(excinfo.value) is RuntimeError


async def test_spawn_override_uses_workspace_env_and_cwd(tmp_path: Path) -> None:
    output: list[str] = []

    class ProbeAgent:
        async def start(self, **_kwargs: Any) -> None:
            context = acpterm_agent_mod.spawn_stdio_transport(
                sys.executable,
                "-c",
                "import os; print(os.getcwd()); print(os.environ.get('FACTORY_PROBE', ''))",
            )
            async with context as (reader, _writer, _process):
                data = await asyncio.wait_for(reader.read(), timeout=10)
                output.append(data.decode())

    spec = SpawnSpec(
        command=["unused"],
        workspace=tmp_path,
        extra_env={"FACTORY_PROBE": "workspace-value"},
        timeout=10,
    )

    await AcptermProcessSpawner().start(cast(Any, ProbeAgent()), spec)

    lines = output[0].splitlines()
    assert lines[0] == str(tmp_path.resolve())
    assert lines[1] == "workspace-value"


def test_create_agent_forwards_additional_directories(tmp_path: Path) -> None:
    """AcptermProcessSpawner.create_agent passes additional_directories through to ACPAgent."""
    dir_a = tmp_path / "res_a"
    dir_b = tmp_path / "res_b"
    dir_a.mkdir()
    dir_b.mkdir()

    agent = AcptermProcessSpawner().create_agent(
        workspace=tmp_path,
        agent_binary="opencode",
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        additional_directories=[dir_a, dir_b],
    )

    assert agent._additional_directories == (dir_a.resolve(), dir_b.resolve())


@pytest.mark.parametrize(
    ("enable_elicitation", "expected"),
    [(None, False), (False, False), (True, True)],
    ids=["default", "explicit-disabled", "explicit-enabled"],
)
def test_create_agent_forwards_enable_elicitation(
    tmp_path: Path,
    enable_elicitation: bool | None,
    expected: bool,
) -> None:
    """AcptermProcessSpawner disables elicitation by default and forwards explicit overrides."""
    overrides: dict[str, Any] = {}
    if enable_elicitation is not None:
        overrides["enable_elicitation"] = enable_elicitation

    agent = AcptermProcessSpawner().create_agent(
        workspace=tmp_path,
        agent_binary="opencode",
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        **overrides,
    )

    assert agent._enable_elicitation is expected


async def test_client_start_disables_elicitation(tmp_path: Path) -> None:
    """Factory runs are non-interactive, so the client always disables elicitation."""
    spawner = FakeACPSpawner()

    client = FactoryACPClient(
        tmp_path,
        AgentConfig(name="opencode"),
        silent=True,
        spawner=spawner,
    )
    await client.start()

    assert spawner.create_agent_kwargs[0]["enable_elicitation"] is False


@pytest.mark.parametrize(
    ("enable_fs", "expected"),
    [(None, True), (True, True), (False, False)],
    ids=["default", "explicit-enabled", "explicit-disabled"],
)
def test_create_agent_forwards_enable_fs(
    tmp_path: Path,
    enable_fs: bool | None,
    expected: bool,
) -> None:
    """AcptermProcessSpawner defaults enable_fs to True and forwards explicit overrides."""
    overrides: dict[str, Any] = {}
    if enable_fs is not None:
        overrides["enable_fs"] = enable_fs

    agent = AcptermProcessSpawner().create_agent(
        workspace=tmp_path,
        agent_binary="opencode",
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        **overrides,
    )

    assert agent._enable_fs is expected


@pytest.mark.parametrize(
    "explicit", [False, True], ids=["default-none", "explicit-callable"]
)
def test_create_agent_forwards_stream_observer(tmp_path: Path, explicit: bool) -> None:
    """AcptermProcessSpawner forwards stream_observer directly to ACPAgent."""
    seen: list[StreamEvent] = []

    def observer(event: StreamEvent) -> None:
        seen.append(event)

    expected = observer if explicit else None
    overrides: dict[str, Any] = {"stream_observer": expected} if explicit else {}

    agent = AcptermProcessSpawner().create_agent(
        workspace=tmp_path,
        agent_binary="opencode",
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        **overrides,
    )

    assert agent._stream_observer is expected


@pytest.mark.parametrize("verbose", [False, True], ids=["non-verbose", "verbose"])
async def test_create_agent_stream_observer_delivers_without_private_state_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verbose: bool,
) -> None:
    """A public stream_observer receives StreamEvents for both verbose modes."""
    from unittest.mock import AsyncMock

    from acpterm import config as acpterm_config
    from acpterm import session_store as acpterm_session_store

    original_observer = acpterm_agent_mod._verbose_stream_observer
    seen: list[StreamEvent] = []
    agent = AcptermProcessSpawner().create_agent(
        workspace=tmp_path,
        agent_binary="kiro",
        session_name="test-session",
        auto_approve=True,
        verbose=verbose,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        stream_observer=seen.append,
    )

    init_resp = InitializeResponse(
        protocol_version=1,
        agent_capabilities=AgentCapabilities(
            session_capabilities=SessionCapabilities(
                additional_directories=None, fork=None, resume=None
            ),
            load_session=False,
        ),
    )
    new_session_resp = NewSessionResponse(
        session_id="sess-observer", config_options=None, modes=None
    )
    registered: list[Any] = []
    fake_conn = SimpleNamespace(
        _conn=SimpleNamespace(add_observer=registered.append),
        initialize=AsyncMock(return_value=init_resp),
        new_session=AsyncMock(return_value=new_session_resp),
    )

    monkeypatch.setattr(
        acpterm_agent_mod,
        "ClientSideConnection",
        lambda _client, _writer, _reader, **_kw: fake_conn,
    )
    monkeypatch.setattr(acpterm_agent_cache, "store", lambda *_a, **_kw: None)
    monkeypatch.setattr(acpterm_session_store, "remove", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        acpterm_config.Config,
        "load",
        classmethod(
            lambda _cls: SimpleNamespace(
                get_default_model=lambda _name: None,
                get_default_mode=lambda _name: None,
            )
        ),
    )

    await agent._initialize_session(
        cast(Any, object()),
        cast(Any, None),
        cast(Any, None),
        cast(Any, object()),
        target=None,
        load_existing=False,
        create_if_missing=True,
        fork_from=None,
        model_override=None,
        mode_override=None,
    )

    event = StreamEvent(
        direction=StreamDirection.OUTGOING,
        message={"id": 1, "method": "initialize"},
    )
    for observer in registered:
        observer(event)

    assert seen == [event]
    assert agent._verbose is verbose
    assert acpterm_agent_mod._verbose_stream_observer is original_observer
    assert len(registered) == (2 if verbose else 1)


@pytest.mark.parametrize(
    ("agent_enable_fs", "override", "expected"),
    [
        (True, None, True),
        (False, None, False),
        (True, False, False),
        (False, True, True),
    ],
    ids=[
        "default-true",
        "configured-false",
        "override-false",
        "override-true",
    ],
)
async def test_client_start_forwards_enable_fs(
    tmp_path: Path,
    agent_enable_fs: bool,
    override: bool | None,
    expected: bool,
) -> None:
    """FactoryACPClient.start forwards resolved enable_fs to spawner.create_agent."""
    spawner = FakeACPSpawner()
    client = FactoryACPClient(
        tmp_path,
        AgentConfig(name="opencode", enable_fs=agent_enable_fs),
        silent=True,
        spawner=spawner,
        enable_fs=override,
    )
    await client.start()

    assert client.enable_fs is expected
    assert spawner.create_agent_kwargs[0]["enable_fs"] is expected


@pytest.mark.parametrize(
    ("suppress_reads", "expected"),
    [(None, False), (True, True), (False, False)],
    ids=["default", "explicit-enabled", "explicit-disabled"],
)
def test_create_agent_forwards_suppress_reads(
    tmp_path: Path,
    suppress_reads: bool | None,
    expected: bool,
) -> None:
    """AcptermProcessSpawner defaults suppress_reads to False and forwards overrides."""
    overrides: dict[str, Any] = {}
    if suppress_reads is not None:
        overrides["suppress_reads"] = suppress_reads

    agent = AcptermProcessSpawner().create_agent(
        workspace=tmp_path,
        agent_binary="opencode",
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        **overrides,
    )

    assert agent._suppress_reads is expected


@pytest.mark.parametrize(
    ("agent_suppress_reads", "override", "expected"),
    [
        (False, None, False),
        (True, None, True),
        (True, False, False),
        (False, True, True),
    ],
    ids=[
        "default-false",
        "configured-true",
        "override-false",
        "override-true",
    ],
)
async def test_client_start_forwards_suppress_reads(
    tmp_path: Path,
    agent_suppress_reads: bool,
    override: bool | None,
    expected: bool,
) -> None:
    """FactoryACPClient.start forwards resolved suppress_reads to spawner.create_agent."""
    spawner = FakeACPSpawner()
    client = FactoryACPClient(
        tmp_path,
        AgentConfig(name="opencode", suppress_reads=agent_suppress_reads),
        silent=True,
        spawner=spawner,
        suppress_reads=override,
    )
    await client.start()

    assert client.suppress_reads is expected
    assert spawner.create_agent_kwargs[0]["suppress_reads"] is expected


@pytest.mark.parametrize(
    ("agent_name", "supports_additional_dirs"),
    [("opencode", True), ("kiro", False)],
    ids=["supported", "unsupported-kiro"],
)
async def test_additional_directories_handshake_handles_supported_and_unsupported_agents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_name: str,
    supports_additional_dirs: bool,
) -> None:
    """Supported agents receive additional_directories on session/new; unsupported agents still start cleanly.

    Note: Integration check against the pinned ``acpterm`` handshake contract
    (exercises ``ACPAgent._initialize_session`` directly so capability gating
    for unsupported agents like ``kiro`` stays covered end-to-end).
    """
    from unittest.mock import AsyncMock

    ws = tmp_path / "ws"
    res_dir = tmp_path / "resources"
    ws.mkdir()
    res_dir.mkdir()

    agent = AcptermProcessSpawner().create_agent(
        workspace=ws,
        agent_binary=agent_name,
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        additional_directories=[res_dir],
    )

    session_caps = SessionCapabilities(
        additional_directories=(
            SessionAdditionalDirectoriesCapabilities()
            if supports_additional_dirs
            else None
        ),
        fork=None,
        resume=None,
    )
    init_resp = InitializeResponse(
        protocol_version=1,
        agent_capabilities=AgentCapabilities(
            session_capabilities=session_caps,
            load_session=False,
        ),
    )
    new_session_resp = NewSessionResponse(
        session_id="sess-1",
        config_options=None,
        modes=None,
    )

    fake_conn = SimpleNamespace(
        initialize=AsyncMock(return_value=init_resp),
        new_session=AsyncMock(return_value=new_session_resp),
    )

    from acpterm import config as acpterm_config
    from acpterm import session_store as acpterm_session_store

    monkeypatch.setattr(
        acpterm_agent_mod,
        "ClientSideConnection",
        lambda _client, _writer, _reader, **_kw: fake_conn,
    )
    monkeypatch.setattr(acpterm_agent_cache, "store", lambda *_a, **_kw: None)
    monkeypatch.setattr(acpterm_session_store, "remove", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        acpterm_config.Config,
        "load",
        classmethod(
            lambda _cls: SimpleNamespace(
                get_default_model=lambda _name: None,
                get_default_mode=lambda _name: None,
            )
        ),
    )

    await agent._initialize_session(
        cast(Any, object()),
        cast(Any, None),
        cast(Any, None),
        cast(Any, object()),
        target=None,
        load_existing=False,
        create_if_missing=True,
        fork_from=None,
        model_override=None,
        mode_override=None,
    )

    assert agent.session_id == "sess-1"
    fake_conn.new_session.assert_awaited_once()
    call_kwargs = fake_conn.new_session.call_args.kwargs
    if supports_additional_dirs:
        assert call_kwargs["additional_directories"] == [str(res_dir.resolve())]
    else:
        assert "additional_directories" not in call_kwargs


@pytest.mark.parametrize(
    "supports_fork", [True, False], ids=["fork-capable", "fork-unsupported"]
)
async def test_fork_handshake_forks_or_reports_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    supports_fork: bool,
) -> None:
    """Pinned acpterm forks the requested session only when ``session_capabilities.fork`` is advertised."""
    from unittest.mock import AsyncMock

    ws = tmp_path / "ws"
    ws.mkdir()

    agent = AcptermProcessSpawner().create_agent(
        workspace=ws,
        agent_binary="kiro",
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
    )

    session_caps = SessionCapabilities(
        additional_directories=None,
        fork=SessionForkCapabilities() if supports_fork else None,
        resume=None,
    )
    init_resp = InitializeResponse(
        protocol_version=1,
        agent_capabilities=AgentCapabilities(
            session_capabilities=session_caps,
            load_session=False,
        ),
    )
    forked_resp = ForkSessionResponse(
        session_id="sess-child",
        config_options=None,
        modes=None,
    )
    fake_conn = SimpleNamespace(
        initialize=AsyncMock(return_value=init_resp),
        fork_session=AsyncMock(return_value=forked_resp),
        new_session=AsyncMock(),
    )

    from acpterm import config as acpterm_config
    from acpterm import session_store as acpterm_session_store

    monkeypatch.setattr(
        acpterm_agent_mod,
        "ClientSideConnection",
        lambda _client, _writer, _reader, **_kw: fake_conn,
    )
    monkeypatch.setattr(acpterm_agent_cache, "store", lambda *_a, **_kw: None)
    monkeypatch.setattr(acpterm_session_store, "remove", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        acpterm_config.Config,
        "load",
        classmethod(
            lambda _cls: SimpleNamespace(
                get_default_model=lambda _name: None,
                get_default_mode=lambda _name: None,
            )
        ),
    )

    init_kwargs: dict[str, Any] = {
        "target": None,
        "load_existing": False,
        "create_if_missing": True,
        "fork_from": "sess-parent",
        "model_override": None,
        "mode_override": None,
    }

    if supports_fork:
        await agent._initialize_session(
            cast(Any, object()),
            cast(Any, None),
            cast(Any, None),
            cast(Any, object()),
            **init_kwargs,
        )

        assert agent.session_id == "sess-child"
        fake_conn.fork_session.assert_awaited_once()
        fork_kwargs = fake_conn.fork_session.call_args.kwargs
        assert fork_kwargs["session_id"] == "sess-parent"
        assert fork_kwargs["cwd"] == str(ws.resolve())
        fake_conn.new_session.assert_not_called()
    else:
        with pytest.raises(RuntimeError, match="does not support session/fork"):
            await agent._initialize_session(
                cast(Any, object()),
                cast(Any, None),
                cast(Any, None),
                cast(Any, object()),
                **init_kwargs,
            )

        fake_conn.fork_session.assert_not_called()
        fake_conn.new_session.assert_not_called()


@pytest.mark.parametrize(
    ("exc_type", "message", "fork_from"),
    [
        (
            ValueError,
            "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
            "Did you mean 'gpt-5'?",
            "sess-parent",
        ),
        (
            ValueError,
            "Mode 'plan-tyop' is not recognized for agent 'kiro'. "
            "Available modes: default, plan",
            None,
        ),
        (
            RuntimeError,
            "Failed to set model 'gpt-5': RPC failed: Agent 'kiro' does not "
            "support session/fork",
            "sess-parent",
        ),
        (
            RuntimeError,
            "Failed to set mode 'plan': RPC failed: does not support session/fork",
            "sess-parent",
        ),
    ],
    ids=[
        "unrecognized-model",
        "unrecognized-mode",
        "rejected-model-fork-substring",
        "rejected-mode-fork-substring",
    ],
)
async def test_start_propagates_override_errors_without_fork_translation(
    tmp_path: Path,
    exc_type: type[Exception],
    message: str,
    fork_from: str | None,
) -> None:
    originals = (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
        acpterm_agent_mod._verbose_stream_observer,
    )
    observed: dict[str, Any] = {}

    class FailingAgent:
        _verbose = False

        async def start(self, **kwargs: Any) -> None:
            observed.update(kwargs)
            assert self._verbose is False
            raise exc_type(message)

    agent = FailingAgent()
    spec = SpawnSpec(
        command=["copilot", "acp"],
        workspace=tmp_path,
        fork_from=fork_from,
        model_override="gpt-5-tyop",
        mode_override="plan-tyop",
        timeout=5,
    )

    with pytest.raises(exc_type) as excinfo:
        await AcptermProcessSpawner().start(cast(Any, agent), spec)

    assert type(excinfo.value) is exc_type
    assert str(excinfo.value) == message
    assert observed["model_override"] == "gpt-5-tyop"
    assert observed["mode_override"] == "plan-tyop"
    assert agent._verbose is False
    assert (
        acpterm_agent_mod.resolve_agent_spawn,
        acpterm_agent_mod.spawn_stdio_transport,
        acpterm_agent_cache.store,
        acpterm_agent_mod._verbose_stream_observer,
    ) == originals


@pytest.mark.parametrize(
    ("exc_type", "message"),
    [
        (
            ValueError,
            "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
            "Available models: gpt-4o, gpt-5",
        ),
        (
            ValueError,
            "Mode 'plan-tyop' is not recognized for agent 'kiro'. Did you mean 'plan'?",
        ),
        (
            RuntimeError,
            "Failed to set model 'gpt-5': rejected: does not support session/fork",
        ),
        (
            RuntimeError,
            "Failed to set mode 'plan': agent rejected mode",
        ),
    ],
    ids=[
        "unrecognized-model",
        "unrecognized-mode",
        "rejected-model",
        "rejected-mode",
    ],
)
async def test_client_start_override_errors_propagate_and_stop(
    tmp_path: Path,
    exc_type: type[Exception],
    message: str,
) -> None:
    class RejectingSpawner(FakeACPSpawner):
        def __init__(self) -> None:
            super().__init__()
            self.start_calls: list[SpawnSpec] = []

        async def start(self, agent: Any, spec: SpawnSpec) -> Any:
            _ = agent
            self.start_calls.append(spec)
            raise exc_type(message)

    spawner = RejectingSpawner()
    client = FactoryACPClient(
        tmp_path,
        AgentConfig(name="copilot", model="gpt-5-tyop", mode="plan-tyop"),
        fork_from="sess-parent",
        silent=True,
        spawner=spawner,
    )

    with pytest.raises(exc_type) as excinfo:
        await client.start()

    assert type(excinfo.value) is exc_type
    assert str(excinfo.value) == message
    # No fresh-session fork fallback and clean teardown of the created agent.
    assert len(spawner.start_calls) == 1
    assert spawner.start_calls[0].fork_from == "sess-parent"
    assert "stop:prime-session" in spawner.events

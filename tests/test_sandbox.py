"""Unit and live-bwrap tests for OS sandbox backends (ADR-0004)."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from acp_factory.acp.sandbox import (
    SandboxContext,
    SandboxProbeResult,
    probe_sandbox,
    resolve_git_common_dir,
    wrap_command,
)
from acp_factory.acp.spawn import AcptermProcessSpawner, SpawnSpec
from acp_factory.audit import check_sandbox_readiness
from acp_factory.config import FactoryConfig, ProfileConfig, SandboxConfig

_BWRAP_AVAILABLE = probe_sandbox(SandboxConfig(backend="bwrap")).ok


# ---------------------------------------------------------------------------
# Config & Profile validation
# ---------------------------------------------------------------------------


def test_sandbox_config_defaults() -> None:
    cfg = FactoryConfig()
    assert cfg.sandbox.backend == "none"
    assert cfg.sandbox.network == "host"
    assert cfg.sandbox.use_default_agent_paths is True
    assert cfg.sandbox.mask_env_file is True
    assert cfg.sandbox.offline_uv is True


def test_sandbox_config_podman_requires_image() -> None:
    with pytest.raises(ValidationError, match=r"sandbox\.image is required"):
        SandboxConfig(backend="podman")

    cfg = SandboxConfig(backend="podman", image="localhost/acp-dev:ubi10")
    assert cfg.backend == "podman"
    assert cfg.image == "localhost/acp-dev:ubi10"


def test_sandbox_profile_overlay(tmp_path: Path) -> None:
    profile_file = tmp_path / "work.toml"
    profile_file.write_text(
        """
[sandbox]
backend = "podman"
image = "localhost/acp-dev:ubi10"
network = "host"
use_default_agent_paths = false
agent_rw_paths = ["~/.copilot-factory"]
extra_ro_paths = ["/etc/pki/tls/certs"]
""".lstrip(),
        encoding="utf-8",
    )
    profile = ProfileConfig.from_file(profile_file)
    base = FactoryConfig()
    merged = profile.apply(base)
    assert merged.sandbox.backend == "podman"
    assert merged.sandbox.image == "localhost/acp-dev:ubi10"
    assert merged.sandbox.use_default_agent_paths is False
    assert merged.sandbox.agent_rw_paths == ["~/.copilot-factory"]
    assert merged.sandbox.extra_ro_paths == ["/etc/pki/tls/certs"]


# ---------------------------------------------------------------------------
# wrap_command: none, bwrap, podman
# ---------------------------------------------------------------------------


def test_wrap_command_none_is_passthrough(tmp_path: Path) -> None:
    ctx = SandboxContext(workspace=tmp_path, read_only_workspace=True)
    wrapped = wrap_command(["kiro-cli", "acp"], SandboxConfig(backend="none"), ctx)
    assert wrapped.command == ["kiro-cli", "acp"]
    assert wrapped.extra_env == {}
    assert wrapped.cleanup_paths == ()


def test_wrap_bwrap_ro_stage_mounts_and_env(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    ws = tmp_path / "repo"
    res = tmp_path / "resources"
    runs = tmp_path / "runs"
    kiro_dir = fake_home / ".kiro"
    gh_shim = tmp_path / "acp-factory-gh-shim"
    rg_dir = tmp_path / "acp-factory-ripgrep"
    ca_file = fake_home / "corp-ca.pem"
    for d in (fake_home, ws, res, runs, kiro_dir, gh_shim, rg_dir):
        d.mkdir(parents=True, exist_ok=True)
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    ca_file.write_text("CERT\n", encoding="utf-8")

    env = {
        "PATH": f"{gh_shim}{os.pathsep}/usr/bin",
        "RIPGREP_CONFIG_PATH": str(rg_dir / "ripgreprc"),
        "SSL_CERT_FILE": str(ca_file),
        "PYTEST_ADDOPTS": "-q",
    }
    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=True,
        resource_dirs=(res,),
        runs_dir=runs,
        allow_runs=False,
        agent_name="kiro",
        env=env,
        home_dir=fake_home,
    )
    wrapped = wrap_command(["kiro-cli", "acp"], SandboxConfig(backend="bwrap"), ctx)
    cmd = wrapped.command

    assert cmd[0] == "bwrap"
    assert "--unshare-pid" in cmd
    assert "--die-with-parent" in cmd
    assert "--unshare-net" not in cmd
    assert ["--tmpfs", str(fake_home.resolve())] == cmd[
        cmd.index("--tmpfs") + 2 : cmd.index("--tmpfs") + 4
    ]
    # Workspace is RO, .env is masked, runs_dir is NOT mounted
    assert str(runs.resolve()) not in cmd
    ws_idx = cmd.index(str(ws.resolve()))
    assert cmd[ws_idx - 1] == "--ro-bind"
    assert "--ro-bind" in cmd and "/dev/null" in cmd
    assert str((ws / ".env").resolve()) in cmd
    # Shims, resources, CA cert, and kiro auth dir are mounted
    assert str(gh_shim.resolve()) in cmd
    assert str(rg_dir.resolve()) in cmd
    assert str(res.resolve()) in cmd
    assert str(ca_file.resolve()) in cmd
    kiro_idx = cmd.index(str(kiro_dir.resolve()))
    assert cmd[kiro_idx - 1] == "--bind"
    # Command suffix
    sep = cmd.index("--")
    assert cmd[sep + 1 :] == ["kiro-cli", "acp"]
    # Offline uv & pytest cache_dir preserved
    assert wrapped.extra_env["UV_OFFLINE"] == "1"
    assert wrapped.extra_env["UV_CACHE_DIR"] == "/tmp/uv-cache"
    assert wrapped.extra_env["PYTEST_ADDOPTS"] == "-q -o cache_dir=/tmp/pytest-cache"


def test_wrap_bwrap_retro_mounts_runs_dir_ro_and_respects_no_defaults(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    ws = tmp_path / "repo"
    runs = tmp_path / "runs"
    kiro_dir = fake_home / ".kiro"
    custom_auth = fake_home / ".custom-agent"
    for d in (fake_home, ws, runs, kiro_dir, custom_auth):
        d.mkdir(parents=True, exist_ok=True)

    cfg = SandboxConfig(
        backend="bwrap",
        network="none",
        use_default_agent_paths=False,
        agent_rw_paths=["$CUSTOM_AUTH_DIR"],
    )
    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=True,
        runs_dir=runs,
        allow_runs=True,
        agent_name="kiro",
        env={"CUSTOM_AUTH_DIR": str(custom_auth)},
        home_dir=fake_home,
    )
    wrapped = wrap_command(["kiro-cli", "acp"], cfg, ctx)
    cmd = wrapped.command

    assert "--unshare-net" in cmd
    assert str(runs.resolve()) in cmd
    assert cmd[cmd.index(str(runs.resolve())) - 1] == "--ro-bind"
    assert str(kiro_dir.resolve()) not in cmd
    assert str(custom_auth.resolve()) in cmd
    assert cmd[cmd.index(str(custom_auth.resolve())) - 1] == "--bind"


def test_wrap_podman_builds_1_to_1_mounts_and_secure_env_file(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    ws = tmp_path / "repo"
    copilot_home = fake_home / ".copilot-factory"
    for d in (fake_home, ws, copilot_home):
        d.mkdir(parents=True, exist_ok=True)

    cfg = SandboxConfig(
        backend="podman",
        image="localhost/acp-dev:ubi10",
        network="host",
    )
    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        agent_name="copilot",
        env={"COPILOT_HOME": str(copilot_home), "HTTP_PROXY": "http://127.0.0.1:8080"},
        home_dir=fake_home,
    )
    wrapped = wrap_command(["copilot", "--acp"], cfg, ctx)
    try:
        cmd = wrapped.command
        assert cmd[:6] == [
            "podman",
            "run",
            "--rm",
            "-i",
            "--userns=keep-id",
            "--network=host",
        ]
        assert f"{ws.resolve()}:{ws.resolve()}:rw" in cmd
        assert f"{copilot_home.resolve()}:{copilot_home.resolve()}:rw" in cmd
        assert cmd[-3:] == ["localhost/acp-dev:ubi10", "copilot", "--acp"]
        assert len(wrapped.cleanup_paths) == 1
        env_file = wrapped.cleanup_paths[0]
        assert env_file.is_file()
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
        content = env_file.read_text(encoding="utf-8")
        assert "HTTP_PROXY=http://127.0.0.1:8080" in content
        assert "UV_OFFLINE=1" in content
    finally:
        for p in wrapped.cleanup_paths:
            p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Linked worktree detection
# ---------------------------------------------------------------------------


def test_resolve_git_common_dir_for_worktree(tmp_path: Path) -> None:
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=main_repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=main_repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=main_repo, check=True)
    (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, check=True)

    # Main repo itself needs no extra git_common_dir mount
    assert resolve_git_common_dir(main_repo) is None

    wt = tmp_path / "wt-1"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feat/wt", str(wt)],
        cwd=main_repo,
        check=True,
    )
    assert resolve_git_common_dir(wt) == (main_repo / ".git").resolve()


# ---------------------------------------------------------------------------
# Spawner integration & cleanup
# ---------------------------------------------------------------------------


def test_spawner_wraps_command_and_cleans_up_podman_env_file(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    @asynccontextmanager
    async def _fake_spawn(command: str, *args: str, **kwargs: Any):
        captured["command"] = [command, *args]
        captured["env"] = kwargs.get("env")
        yield (MagicMock(), MagicMock(), MagicMock())

    agent = MagicMock()

    async def _fake_start(**_kwargs: Any) -> None:
        from acpterm import acp_agent, agent_cache

        cmd, _ = acp_agent.resolve_agent_spawn("copilot")
        captured["resolved_cmd"] = cmd
        async with acp_agent.spawn_stdio_transport(cmd[0], *cmd[1:]):
            pass
        agent_cache.store("copilot")

    agent.start = AsyncMock(side_effect=_fake_start)

    spawner = AcptermProcessSpawner()
    spec = SpawnSpec(
        command=["copilot", "--acp"],
        workspace=tmp_path,
        sandbox=SandboxConfig(backend="podman", image="localhost/test:latest"),
        sandbox_read_only=True,
        agent_name="copilot",
    )

    with (
        patch("acpterm.acp_agent.spawn_stdio_transport", _fake_spawn),
        patch("acpterm.agent_cache.store", MagicMock()),
    ):
        asyncio.run(spawner.start(agent, spec))

    assert captured["resolved_cmd"][0] == "podman"
    env_flag_idx = captured["resolved_cmd"].index("--env-file")
    env_file = Path(captured["resolved_cmd"][env_flag_idx + 1])
    # Cleaned up in finally block
    assert not env_file.exists()


# ---------------------------------------------------------------------------
# Audit preflight integration
# ---------------------------------------------------------------------------


def test_check_sandbox_readiness_disabled_returns_empty() -> None:
    assert check_sandbox_readiness(SandboxConfig(backend="none")) == []


def test_check_sandbox_readiness_pass_and_fail() -> None:
    with patch(
        "acp_factory.audit.probe_sandbox",
        return_value=SandboxProbeResult(ok=True, backend="bwrap", detail="bwrap ok"),
    ):
        findings = check_sandbox_readiness(SandboxConfig(backend="bwrap"))
    assert len(findings) == 1
    assert findings[0].status == "PASS"
    assert findings[0].category == "sandbox"

    with patch(
        "acp_factory.audit.probe_sandbox",
        return_value=SandboxProbeResult(
            ok=False,
            backend="bwrap",
            detail="missing bwrap",
            recommendation="install bwrap",
        ),
    ):
        findings = check_sandbox_readiness(SandboxConfig(backend="bwrap"))
    assert len(findings) == 1
    assert findings[0].status == "FAIL"
    assert findings[0].recommendation == "install bwrap"


# ---------------------------------------------------------------------------
# Live bwrap integration tests (skipped when bwrap/userns unavailable)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _BWRAP_AVAILABLE, reason="bwrap / userns unavailable on host")
def test_live_bwrap_ro_isolation_and_env_masking(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    ws = tmp_path / "ws"
    secret_cache = fake_home / ".cache" / "uv"
    for d in (fake_home, ws, secret_cache):
        d.mkdir(parents=True, exist_ok=True)
    (secret_cache / "leak.txt").write_text("cache-data\n", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=secret\n", encoding="utf-8")

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=True,
        home_dir=fake_home,
        env={},
    )
    cfg = SandboxConfig(backend="bwrap", use_default_agent_paths=False)

    # 1. Writing to RO workspace fails with EROFS
    w_write = wrap_command(["sh", "-c", "touch blocked.txt"], cfg, ctx)
    r_write = subprocess.run(w_write.command, capture_output=True, text=True)
    assert r_write.returncode != 0

    # 2. ~/.cache/uv is invisible even to Python
    w_cache = wrap_command(
        ["python3", "-c", f"import os; assert os.path.exists({str(secret_cache)!r})"],
        cfg,
        ctx,
    )
    r_cache = subprocess.run(w_cache.command, capture_output=True, text=True)
    assert r_cache.returncode != 0

    # 3. Workspace .env is kernel-blocked (PermissionError)
    w_env = wrap_command(["python3", "-c", "open('.env').read()"], cfg, ctx)
    r_env = subprocess.run(w_env.command, capture_output=True, text=True)
    assert r_env.returncode != 0
    assert "PermissionError" in r_env.stderr


# ---------------------------------------------------------------------------
# Sandbox-aware guardrails bypass (--sandboxed)
# ---------------------------------------------------------------------------


def test_sandboxed_guardrails_skips_fs_containment_but_keeps_git_seatbelt(
    tmp_path: Path,
) -> None:
    from acp_factory.runner.guardrails import evaluate_permission_request

    # Path containment, deny_writes, and .env checks are bypassed (kernel enforces them)
    assert evaluate_permission_request(
        kind="execute",
        title="Run external tool",
        path="/tmp/other/file.txt",
        command="echo hello",
        cwd=tmp_path,
        deny_writes=True,
        deny_runs=True,
        sandboxed=True,
    ).allowed

    assert evaluate_permission_request(
        kind="edit",
        title="Edit file",
        path=str(tmp_path / "src/app.py"),
        cwd=tmp_path,
        deny_writes=True,
        sandboxed=True,
    ).allowed

    # Destructive git/remote seatbelts remain enforced
    push_decision = evaluate_permission_request(
        kind="execute",
        title="Push branch",
        command="git push origin main",
        cwd=tmp_path,
        sandboxed=True,
    )
    assert not push_decision.allowed
    assert push_decision.category == "dangerous_command"

    auth_decision = evaluate_permission_request(
        kind="execute",
        title="Auth gh",
        command="gh auth status",
        cwd=tmp_path,
        sandboxed=True,
    )
    assert not auth_decision.allowed
    assert auth_decision.category == "dangerous_command"


def test_sandboxed_guardrails_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp_factory.runner.guardrails import main as guardrails_main

    monkeypatch.setenv("ACPTERM_CWD", str(tmp_path))
    monkeypatch.setenv("ACPTERM_PERMISSION_KIND", "execute")
    monkeypatch.setenv("ACPTERM_PERMISSION_PATH", "/outside/workspace/file.py")
    monkeypatch.setenv("ACPTERM_PERMISSION_COMMAND", "echo ok")
    with pytest.raises(SystemExit) as exc:
        guardrails_main(["--sandboxed"])
    assert exc.value.code == 0

    monkeypatch.setenv("ACPTERM_PERMISSION_COMMAND", "git push origin main")
    with pytest.raises(SystemExit) as exc:
        guardrails_main(["--sandboxed"])
    assert exc.value.code == 1


def test_wrap_bwrap_auto_mounts_home_binary_dir_and_opencode_cache(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    ws = tmp_path / "repo"
    opencode_bin_dir = fake_home / ".opencode" / "bin"
    opencode_cache = fake_home / ".cache" / "opencode"
    for d in (fake_home, ws, opencode_bin_dir, opencode_cache):
        d.mkdir(parents=True, exist_ok=True)
    fake_bin = opencode_bin_dir / "opencode"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        agent_name="opencode",
        env={"PATH": f"{opencode_bin_dir}{os.pathsep}/usr/bin"},
        home_dir=fake_home,
    )
    wrapped = wrap_command(
        ["env", "OPENCODE_CONFIG=/tmp/factory.json", "opencode", "acp"],
        SandboxConfig(backend="bwrap"),
        ctx,
    )
    cmd = wrapped.command

    bin_idx = cmd.index(str(opencode_bin_dir.resolve()))
    assert cmd[bin_idx - 1] == "--ro-bind"
    cache_idx = cmd.index(str(opencode_cache.resolve()))
    assert cmd[cache_idx - 1] == "--bind"


@pytest.mark.asyncio
async def test_spawner_mounts_bundled_resources_even_when_resource_dirs_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp_factory.acp.spawn import AcptermProcessSpawner, SpawnSpec
    from acp_factory.resources.resolver import get_bundled_resources_dir

    captured_ctx: list[SandboxContext] = []

    def _fake_wrap(
        command: list[str], config: SandboxConfig, ctx: SandboxContext
    ) -> object:
        captured_ctx.append(ctx)
        raise RuntimeError("stop-after-capture")

    monkeypatch.setattr("acp_factory.acp.spawn.wrap_command", _fake_wrap)

    spawner = AcptermProcessSpawner()
    spec = SpawnSpec(
        command=["fake-agent"],
        workspace=tmp_path,
        sandbox=SandboxConfig(backend="bwrap"),
        sandbox_read_only=True,
        agent_name="opencode",
    )
    fake_agent: Any = object()
    with pytest.raises(RuntimeError, match="stop-after-capture"):
        await spawner.start(fake_agent, spec)

    assert len(captured_ctx) == 1
    assert get_bundled_resources_dir() in captured_ctx[0].resource_dirs


@pytest.mark.asyncio
async def test_audit_handshake_forwards_sandbox_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp_factory.audit import capture_agent_handshake
    from acp_factory.config import AgentConfig

    captured_kwargs: dict[str, object] = {}

    class _DummyClient:
        def __init__(self, **kwargs: object) -> None:
            captured_kwargs.update(kwargs)
            self.spawner = object()

        async def start(self, *, load_existing: bool = False) -> None:
            raise RuntimeError("stop-handshake")

    monkeypatch.setattr("acp_factory.audit.FactoryACPClient", _DummyClient)

    sandbox_cfg = SandboxConfig(backend="bwrap")
    caps = await capture_agent_handshake(
        tmp_path,
        AgentConfig(name="opencode"),
        sandbox=sandbox_cfg,
    )
    assert caps.error == "stop-handshake"
    assert captured_kwargs["sandbox"] == sandbox_cfg
    assert captured_kwargs["sandbox_read_only"] is True


def test_audit_skips_guardrails_disabled_warning_when_sandbox_active(
    tmp_path: Path,
) -> None:
    from acp_factory.audit import validate_config_and_stages
    from acp_factory.config import (
        FactoryConfig,
        GuardrailsConfig,
        StageConfig,
    )

    base_kwargs: dict[str, Any] = {
        "guardrails": GuardrailsConfig(enabled=False),
        "stages": {"build": StageConfig(read_only=False)},
    }

    unsandboxed = FactoryConfig(**base_kwargs, sandbox=SandboxConfig(backend="none"))
    findings_unsandboxed = validate_config_and_stages(unsandboxed, tmp_path, {})
    assert any(
        f.status == "WARN" and "with [guardrails] disabled" in f.title
        for f in findings_unsandboxed
    )

    sandboxed = FactoryConfig(**base_kwargs, sandbox=SandboxConfig(backend="bwrap"))
    findings_sandboxed = validate_config_and_stages(sandboxed, tmp_path, {})
    assert not any(
        f.status == "WARN" and "with [guardrails] disabled" in f.title
        for f in findings_sandboxed
    )

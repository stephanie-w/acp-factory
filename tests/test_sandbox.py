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


def test_check_sandbox_readiness_disabled_warns() -> None:
    findings = check_sandbox_readiness(SandboxConfig(backend="none"))
    assert len(findings) == 1
    finding = findings[0]
    assert finding.category == "sandbox"
    assert finding.status == "WARN"
    assert "disabled" in finding.title.lower()
    assert "containment" in finding.detail.lower()
    assert "bwrap" in finding.recommendation
    assert "podman" in finding.recommendation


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
# Sandbox-first guardrails: no userspace filesystem containment
# ---------------------------------------------------------------------------


def test_guardrails_allows_outside_paths_but_keeps_git_seatbelt(
    tmp_path: Path,
) -> None:
    from acp_factory.runner.guardrails import evaluate_permission_request

    # Filesystem containment is delegated to the OS sandbox.
    assert evaluate_permission_request(
        kind="execute",
        title="Run external tool",
        path="/tmp/other/file.txt",
        command="echo hello",
        cwd=tmp_path,
    ).allowed

    assert evaluate_permission_request(
        kind="edit",
        title="Edit file",
        path=str(tmp_path / "src/app.py"),
        cwd=tmp_path,
    ).allowed

    # Destructive git/remote seatbelts remain enforced.
    push_decision = evaluate_permission_request(
        kind="execute",
        title="Push branch",
        command="git push origin main",
        cwd=tmp_path,
    )
    assert not push_decision.allowed
    assert push_decision.category == "dangerous_command"

    auth_decision = evaluate_permission_request(
        kind="execute",
        title="Auth gh",
        command="gh auth status",
        cwd=tmp_path,
    )
    assert not auth_decision.allowed
    assert auth_decision.category == "dangerous_command"


def test_guardrails_cli_allows_outside_path_and_denies_seatbelts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp_factory.runner.guardrails import main as guardrails_main

    monkeypatch.setenv("ACPTERM_CWD", str(tmp_path))
    monkeypatch.setenv("ACPTERM_PERMISSION_KIND", "execute")
    monkeypatch.setenv("ACPTERM_PERMISSION_PATH", "/outside/workspace/file.py")
    monkeypatch.setenv("ACPTERM_PERMISSION_COMMAND", "echo ok")
    with pytest.raises(SystemExit) as exc:
        guardrails_main([])
    assert exc.value.code == 0

    monkeypatch.setenv("ACPTERM_PERMISSION_COMMAND", "git push origin main")
    with pytest.raises(SystemExit) as exc:
        guardrails_main([])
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


def test_audit_does_not_emit_removed_guardrails_disabled_warning(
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

    for backend in ("none", "bwrap"):
        cfg = FactoryConfig(**base_kwargs, sandbox=SandboxConfig(backend=backend))
        findings = validate_config_and_stages(cfg, tmp_path, {})
        assert not any(f.status == "WARN" and "guardrails" in f.title for f in findings)


# ---------------------------------------------------------------------------
# Check spill dir, custom uv Python toolchains, and inline COPILOT_HOME
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["bwrap", "podman"])
def test_wrap_mounts_spill_dir_read_only_when_present(
    tmp_path: Path, backend: str
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    spill_dir = tmp_path / "acp-factory-spill-abc" / "check"
    for d in (ws, fake_home, spill_dir):
        d.mkdir(parents=True, exist_ok=True)
    (spill_dir / "check-output-1.log").write_text("full output\n", encoding="utf-8")

    cfg = (
        SandboxConfig(backend="podman", image="localhost/test:latest")
        if backend == "podman"
        else SandboxConfig(backend="bwrap")
    )
    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        spill_dir=spill_dir,
        home_dir=fake_home,
        env={},
    )
    wrapped = wrap_command(["copilot", "--acp"], cfg, ctx)
    try:
        cmd = wrapped.command
        resolved = str(spill_dir.resolve())
        if backend == "bwrap":
            idx = cmd.index(resolved)
            assert cmd[idx - 1] == "--ro-bind"
        else:
            assert f"{resolved}:{resolved}:ro" in cmd
    finally:
        for path in wrapped.cleanup_paths:
            path.unlink(missing_ok=True)


def test_wrap_ignores_missing_spill_dir(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    for d in (ws, fake_home):
        d.mkdir(parents=True, exist_ok=True)
    missing_spill = tmp_path / "does-not-exist"

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        spill_dir=missing_spill,
        home_dir=fake_home,
        env={},
    )
    wrapped = wrap_command(["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx)
    assert str(missing_spill.resolve()) not in wrapped.command


def test_wrap_auto_mounts_custom_uv_python_dirs_read_only(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    uv_install_dir = tmp_path / "custom-uv-python"
    python_bin = fake_home / ".pyenv" / "versions" / "3.13" / "bin"
    for d in (ws, fake_home, uv_install_dir, python_bin, ws / ".venv" / "bin"):
        d.mkdir(parents=True, exist_ok=True)
    target = python_bin / "python"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    (ws / ".venv" / "bin" / "python").symlink_to(target)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        home_dir=fake_home,
        env={"UV_PYTHON_INSTALL_DIR": str(uv_install_dir)},
    )
    wrapped = wrap_command(["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx)
    cmd = wrapped.command

    uv_idx = cmd.index(str(uv_install_dir.resolve()))
    assert cmd[uv_idx - 1] == "--ro-bind"
    py_root = str(target.resolve().parent.parent)
    py_idx = cmd.index(py_root)
    assert cmd[py_idx - 1] == "--ro-bind"


def test_wrap_skips_custom_uv_dir_inside_workspace_or_missing(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    inside_ws = ws / "python-install"
    missing = tmp_path / "missing-uv"
    for d in (ws, fake_home, inside_ws, ws / ".venv" / "bin"):
        d.mkdir(parents=True, exist_ok=True)
    target = inside_ws / "bin" / "python"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    (ws / ".venv" / "bin" / "python").symlink_to(target)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        home_dir=fake_home,
        env={"UV_PYTHON_INSTALL_DIR": str(missing)},
    )
    wrapped = wrap_command(["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx)
    cmd = wrapped.command
    assert str(missing.resolve()) not in cmd
    assert f"--ro-bind {inside_ws.resolve()}" not in " ".join(cmd)


@pytest.mark.parametrize(
    ("command", "expected_attr"),
    [
        (["env", "COPILOT_HOME={dir}", "copilot", "--acp"], "inline"),
        (["copilot", "--acp", "--config-dir", "{dir}"], "config"),
        (["copilot", "--acp", "--config-dir={dir}"], "equals"),
    ],
)
def test_wrap_copilot_home_precedence_and_no_fallback_to_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    expected_attr: str,
) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    default_dir = fake_home / ".copilot"
    inline_dir = tmp_path / "inline-copilot"
    config_dir = tmp_path / "config-copilot"
    env_dir = tmp_path / "env-copilot"
    for d in (ws, fake_home, default_dir, inline_dir, config_dir, env_dir):
        d.mkdir(parents=True, exist_ok=True)
    expected = {"inline": inline_dir, "config": config_dir, "equals": config_dir}[
        expected_attr
    ]
    rendered = [part.replace("{dir}", str(expected)) for part in command]

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        agent_name="copilot",
        home_dir=fake_home,
        env={"COPILOT_HOME": str(env_dir)},
    )
    cmd = wrap_command(rendered, SandboxConfig(backend="bwrap"), ctx).command

    expected_resolved = str(expected.resolve())
    idx = cmd.index(expected_resolved)
    assert cmd[idx - 1] == "--bind"
    assert str(default_dir.resolve()) not in cmd
    if expected_attr == "inline":
        assert str(env_dir.resolve()) not in cmd
    else:
        assert str(env_dir.resolve()) not in cmd


@pytest.mark.parametrize(
    "prefix",
    [
        ["env", "-i"],
        ["env", "-u", "COPILOT_HOME"],
        ["env", "--unset", "COPILOT_HOME"],
        ["env", "--unset=COPILOT_HOME"],
    ],
)
def test_wrap_copilot_unset_env_falls_back_to_default_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefix: list[str],
) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    default_dir = fake_home / ".copilot"
    env_dir = tmp_path / "env-copilot"
    for d in (ws, fake_home, default_dir, env_dir):
        d.mkdir(parents=True, exist_ok=True)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        agent_name="copilot",
        home_dir=fake_home,
        env={"COPILOT_HOME": str(env_dir)},
    )
    cmd = wrap_command(
        ["env", *prefix[1:], "copilot", "--acp"],
        SandboxConfig(backend="bwrap"),
        ctx,
    ).command

    default_resolved = str(default_dir.resolve())
    idx = cmd.index(default_resolved)
    assert cmd[idx - 1] == "--bind"
    assert str(env_dir.resolve()) not in cmd


def test_wrap_copilot_reads_os_environ_when_env_mapping_omits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    os_dir = tmp_path / "os-copilot"
    for d in (ws, fake_home, os_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COPILOT_HOME", str(os_dir))

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        agent_name="copilot",
        home_dir=fake_home,
        env={},
    )
    cmd = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx
    ).command
    idx = cmd.index(str(os_dir.resolve()))
    assert cmd[idx - 1] == "--bind"


@pytest.mark.parametrize(
    "command",
    [
        ["env", "copilot", "--acp"],
        ["env", "FOO=bar", "copilot", "--acp"],
        ["env", "--", "copilot", "--acp"],
    ],
)
def test_wrap_copilot_non_unsetting_env_prefix_inherits_env_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    default_dir = fake_home / ".copilot"
    env_dir = tmp_path / "env-copilot"
    for d in (ws, fake_home, default_dir, env_dir):
        d.mkdir(parents=True, exist_ok=True)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        agent_name="copilot",
        home_dir=fake_home,
        env={"COPILOT_HOME": str(env_dir)},
    )
    cmd = wrap_command(command, SandboxConfig(backend="bwrap"), ctx).command

    env_resolved = str(env_dir.resolve())
    idx = cmd.index(env_resolved)
    assert cmd[idx - 1] == "--bind"
    assert str(default_dir.resolve()) not in cmd


def test_wrap_skips_venv_python_symlink_to_non_python_target(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    for d in (ws, fake_home, ssh_dir, ws / ".venv" / "bin"):
        d.mkdir(parents=True, exist_ok=True)
    secret = ssh_dir / "id_rsa"
    secret.write_text("secret\n", encoding="utf-8")
    secret.chmod(0o755)
    (ws / ".venv" / "bin" / "python").symlink_to(secret)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        home_dir=fake_home,
        env={},
    )
    cmd = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx
    ).command
    assert str(ssh_dir.resolve()) not in cmd
    assert str(secret.resolve()) not in cmd


@pytest.mark.parametrize("dir_name", [".ssh", "cpython-3.13-secrets"])
def test_wrap_skips_venv_python_symlink_outside_toolchain_layout(
    tmp_path: Path,
    dir_name: str,
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    binary_dir = fake_home / dir_name / "bin"
    for d in (ws, fake_home, binary_dir, ws / ".venv" / "bin"):
        d.mkdir(parents=True, exist_ok=True)
    target = binary_dir / "python"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    (ws / ".venv" / "bin" / "python").symlink_to(target)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        home_dir=fake_home,
        env={},
    )
    cmd = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx
    ).command
    assert str((fake_home / dir_name).resolve()) not in cmd


@pytest.mark.parametrize("target_kind", ["directory", "non_executable_file"])
def test_wrap_skips_venv_python_symlink_to_non_executable_target(
    tmp_path: Path,
    target_kind: str,
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    toolchain_root = tmp_path / "uv"
    target = toolchain_root / "bin" / "python"
    for d in (ws, fake_home, ws / ".venv" / "bin"):
        d.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True)
    if target_kind == "directory":
        target.mkdir()
    else:
        target.write_text("#!/bin/sh\n", encoding="utf-8")
        target.chmod(0o644)
    (ws / ".venv" / "bin" / "python").symlink_to(target)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        home_dir=fake_home,
        env={},
    )
    cmd = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx
    ).command
    assert str(toolchain_root.resolve()) not in cmd


def test_wrap_skips_venv_python_symlink_under_system_ro_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    fake_system = tmp_path / "uv"
    target = fake_system / "bin" / "python"
    for d in (ws, fake_home, ws / ".venv" / "bin"):
        d.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    (ws / ".venv" / "bin" / "python").symlink_to(target)
    resolved_system = str(fake_system.resolve())
    monkeypatch.setattr(
        "acp_factory.acp.sandbox._BWRAP_SYSTEM_RO_DIRS", (resolved_system,)
    )

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        home_dir=fake_home,
        env={},
    )
    cmd = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap"), ctx
    ).command
    # Only the standard system RO bind pair is present; no duplicate auto-mount.
    assert cmd.count(resolved_system) == 2


@pytest.mark.parametrize(
    ("command", "unsafe_path_attr"),
    [
        (["copilot", "--acp", "--config-dir", "/"], "root"),
        (
            ["copilot", "--acp", "--config-dir", "{home}"],
            "home",
        ),
        (
            ["copilot", "--acp", "--config-dir", "{home_parent}"],
            "home_parent",
        ),
        (["env", "COPILOT_HOME=/", "copilot", "--acp"], "root"),
        (
            ["env", "COPILOT_HOME={home}", "copilot", "--acp"],
            "home",
        ),
    ],
)
def test_wrap_copilot_rejects_unsafe_builtin_rw_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    unsafe_path_attr: str,
) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    default_dir = fake_home / ".copilot"
    for d in (ws, fake_home, default_dir):
        d.mkdir(parents=True, exist_ok=True)
    unsafe = {
        "root": Path("/"),
        "home": fake_home,
        "home_parent": fake_home.parent,
    }[unsafe_path_attr]
    rendered = [
        part.replace("{home_parent}", str(fake_home.parent)).replace(
            "{home}", str(fake_home)
        )
        for part in command
    ]

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=False,
        agent_name="copilot",
        home_dir=fake_home,
        env={},
    )
    cmd = wrap_command(rendered, SandboxConfig(backend="bwrap"), ctx).command

    bind_targets = [
        cmd[idx + 1] for idx, token in enumerate(cmd[:-1]) if token == "--bind"
    ]
    assert str(unsafe.resolve()) not in bind_targets
    assert str(default_dir.resolve()) not in bind_targets


def test_orchestrator_forwards_spill_dir_to_factory_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp_factory.acp.events import UsageTotals
    from acp_factory.config import AgentConfig, FactoryConfig
    from acp_factory.runner.orchestrator import _run_session_loop
    from acp_factory.ui.display import FactoryDisplay

    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)
            self.session_id = None
            self.forked = False

        async def __aenter__(self) -> _FakeClient:
            raise RuntimeError("stop-after-capture")

        async def __aexit__(self, *_args: Any) -> None:
            pass

    monkeypatch.setattr("acp_factory.runner.orchestrator.FactoryACPClient", _FakeClient)
    spill_dir = tmp_path / "spill"
    spill_dir.mkdir()
    config = FactoryConfig(task="review")

    outcome = asyncio.run(
        _run_session_loop(
            config=config,
            agent_config=AgentConfig(name="opencode"),
            task="review",
            checks=[],
            active_cwd=tmp_path,
            ui=FactoryDisplay(quiet=True),
            run_id="run-282",
            run_usage=UsageTotals(),
            cumulative_usage=UsageTotals(),
            turns_used=0,
            context_tag="review",
            spill_dir=spill_dir,
        )
    )

    assert outcome.succeeded is False
    assert captured["spill_dir"] == spill_dir


def test_client_threads_spill_dir_through_spawn_spec_to_sandbox_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp_factory.acp.client import FactoryACPClient
    from acp_factory.config import AgentConfig

    ws = tmp_path / "repo"
    ws.mkdir()
    spill_dir = tmp_path / "spill"
    spill_dir.mkdir()
    captured_ctx: list[SandboxContext] = []

    class _CapturingSpawner(AcptermProcessSpawner):
        def create_agent(self, **_kwargs: Any) -> Any:
            return MagicMock()

        def resolve_command(self, agent_cfg: Any) -> list[str]:
            return ["copilot", "--acp"]

    def _fake_wrap(
        command: list[str], config: SandboxConfig, ctx: SandboxContext
    ) -> Any:
        captured_ctx.append(ctx)
        raise RuntimeError("stop-after-capture")

    monkeypatch.setattr("acp_factory.acp.spawn.wrap_command", _fake_wrap)
    client = FactoryACPClient(
        ws,
        AgentConfig(name="copilot"),
        sandbox=SandboxConfig(backend="bwrap"),
        spill_dir=spill_dir,
        spawner=_CapturingSpawner(),
        silent=True,
    )
    with pytest.raises(RuntimeError, match="stop-after-capture"):
        asyncio.run(client.start())

    assert len(captured_ctx) == 1
    assert captured_ctx[0].spill_dir == spill_dir.resolve()


@pytest.mark.skipif(not _BWRAP_AVAILABLE, reason="bwrap / userns unavailable on host")
def test_live_bwrap_mounts_spill_uv_python_and_inline_copilot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    fake_home = tmp_path / "home"
    ws = tmp_path / "ws"
    spill_dir = tmp_path / "acp-factory-spill-live"
    custom_uv = tmp_path / "custom-uv"
    custom_python_bin = fake_home / ".pyenv" / "versions" / "3.13" / "bin"
    inline_copilot = tmp_path / "inline-copilot"
    default_copilot = fake_home / ".copilot"
    for d in (
        fake_home,
        ws,
        spill_dir,
        custom_uv,
        custom_python_bin,
        inline_copilot,
        default_copilot,
        ws / ".venv" / "bin",
    ):
        d.mkdir(parents=True, exist_ok=True)
    spill_file = spill_dir / "check-output-1.log"
    spill_file.write_text("full check output\n", encoding="utf-8")
    (custom_uv / "marker.txt").write_text("uv-python\n", encoding="utf-8")
    python_target = custom_python_bin / "python"
    python_target.write_text("#!/bin/sh\necho custom-python-ok\n", encoding="utf-8")
    python_target.chmod(0o755)
    (ws / ".venv" / "bin" / "python").symlink_to(python_target)
    (default_copilot / "marker").write_text("default\n", encoding="utf-8")

    cfg = SandboxConfig(backend="bwrap", use_default_agent_paths=True)

    # 1. Spill file readable RO despite --tmpfs /tmp
    spill_ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=True,
        spill_dir=spill_dir,
        home_dir=fake_home,
        env={"UV_PYTHON_INSTALL_DIR": str(custom_uv)},
        agent_name="copilot",
    )
    w_spill = wrap_command(
        ["env", f"COPILOT_HOME={inline_copilot}", "sh", "-c", f"cat {spill_file}"],
        cfg,
        spill_ctx,
    )
    r_spill = subprocess.run(w_spill.command, capture_output=True, text=True)
    assert r_spill.returncode == 0
    assert "full check output" in r_spill.stdout

    # 2. UV_PYTHON_INSTALL_DIR and .venv/bin/python target are mounted RO
    w_python = wrap_command(
        [
            "sh",
            "-c",
            f"cat {custom_uv / 'marker.txt'} && {ws / '.venv' / 'bin' / 'python'}",
        ],
        cfg,
        SandboxContext(
            workspace=ws,
            read_only_workspace=True,
            home_dir=fake_home,
            env={"UV_PYTHON_INSTALL_DIR": str(custom_uv)},
        ),
    )
    r_python = subprocess.run(w_python.command, capture_output=True, text=True)
    assert r_python.returncode == 0
    assert "uv-python" in r_python.stdout
    assert "custom-python-ok" in r_python.stdout

    # 3. Inline env COPILOT_HOME is mounted RW; default ~/.copilot stays hidden
    w_copilot = wrap_command(
        [
            "env",
            f"COPILOT_HOME={inline_copilot}",
            "sh",
            "-c",
            (
                f"printf ok > {inline_copilot}/probe && "
                f"test ! -e {default_copilot}/marker"
            ),
        ],
        cfg,
        SandboxContext(
            workspace=ws,
            read_only_workspace=True,
            home_dir=fake_home,
            env={},
            agent_name="copilot",
        ),
    )
    r_copilot = subprocess.run(w_copilot.command, capture_output=True, text=True)
    assert r_copilot.returncode == 0
    assert (inline_copilot / "probe").read_text(encoding="utf-8") == "ok"


def test_wrap_bwrap_mounts_symlinked_resolv_conf_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlinked /etc/resolv.conf targets (WSL2 / systemd-resolved) are mounted RO."""
    import acp_factory.acp.sandbox as sandbox_mod

    ws = tmp_path / "repo"
    ws.mkdir()
    wsl_resolv = tmp_path / "mnt" / "wsl" / "resolv.conf"
    wsl_resolv.parent.mkdir(parents=True)
    wsl_resolv.write_text("nameserver 10.255.255.254\n", encoding="utf-8")

    fake_resolv = tmp_path / "etc" / "resolv.conf"
    fake_resolv.parent.mkdir(parents=True)
    fake_resolv.symlink_to(wsl_resolv)

    monkeypatch.setattr(sandbox_mod, "_RESOLV_CONF_PATH", fake_resolv)

    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=True,
        home_dir=tmp_path / "home",
        env={},
    )
    wrapped_host = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap", network="host"), ctx
    )
    target_str = str(wsl_resolv.resolve())
    assert ["--ro-bind", target_str, target_str] in [
        wrapped_host.command[i : i + 3] for i in range(len(wrapped_host.command) - 2)
    ]

    # network = "none" skips mounting resolv.conf target
    wrapped_none = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap", network="none"), ctx
    )
    assert target_str not in wrapped_none.command

    # Regular (non-symlink) /etc/resolv.conf produces no extra mount
    regular_resolv = tmp_path / "etc" / "resolv-regular.conf"
    regular_resolv.write_text("nameserver 1.1.1.1\n", encoding="utf-8")
    monkeypatch.setattr(sandbox_mod, "_RESOLV_CONF_PATH", regular_resolv)
    wrapped_regular = wrap_command(
        ["copilot", "--acp"], SandboxConfig(backend="bwrap", network="host"), ctx
    )
    assert str(regular_resolv.resolve()) not in wrapped_regular.command


def _extract_podman_tmpfs(cmd: list[str]) -> list[str]:
    return [cmd[idx + 1] for idx, token in enumerate(cmd[:-1]) if token == "--tmpfs"]


def test_wrap_podman_mounts_home_and_intermediate_parents_as_user_tmpfs(
    tmp_path: Path,
) -> None:
    """Podman mounts $HOME and unmounted bind-mount parents as ``--tmpfs <dir>:U``."""
    fake_home = tmp_path / "home"
    ws = fake_home / "dev" / "repo"
    git_common = fake_home / "repos" / "main" / ".git"
    runs_dir = fake_home / "data" / "runs"
    nested_res = ws / "src" / "resources"
    local_bin = fake_home / ".local" / "bin"
    uv_share = fake_home / ".local" / "share" / "uv"
    uv_python_bin = uv_share / "python" / "cpython-3.14" / "bin"
    opencode_bin = fake_home / ".opencode" / "bin"
    opencode_share = fake_home / ".local" / "share" / "opencode"
    for d in (
        ws,
        git_common,
        runs_dir,
        nested_res,
        local_bin,
        uv_python_bin,
        opencode_bin,
        opencode_share,
        ws / ".venv" / "bin",
    ):
        d.mkdir(parents=True, exist_ok=True)
    py_exe = uv_python_bin / "python"
    py_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    py_exe.chmod(0o755)
    (ws / ".venv" / "bin" / "python").symlink_to(py_exe)
    oc_exe = opencode_bin / "opencode"
    oc_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    oc_exe.chmod(0o755)

    cfg = SandboxConfig(backend="podman", image="localhost/acp-dev:ubi10")
    ctx = SandboxContext(
        workspace=ws,
        read_only_workspace=True,
        git_common_dir=git_common,
        resource_dirs=(nested_res,),
        runs_dir=runs_dir,
        allow_runs=True,
        agent_name="opencode",
        env={"PATH": f"{opencode_bin}{os.pathsep}/usr/bin"},
        home_dir=fake_home,
    )
    wrapped = wrap_command(["opencode", "acp"], cfg, ctx)
    try:
        cmd = wrapped.command
        tmpfs_indices = [idx for idx, token in enumerate(cmd) if token == "--tmpfs"]
        bind_indices = [idx for idx, token in enumerate(cmd) if token == "-v"]
        assert tmpfs_indices and bind_indices
        assert max(tmpfs_indices) < min(bind_indices)

        tmpfs_specs = _extract_podman_tmpfs(cmd)
        home_r = fake_home.resolve()
        expected_parents = [
            f"{home_r}:U",
            f"{home_r / '.local'}:U",
            f"{home_r / '.opencode'}:U",
            f"{home_r / 'data'}:U",
            f"{home_r / 'dev'}:U",
            f"{home_r / 'repos'}:U",
            f"{home_r / '.local' / 'share'}:U",
            f"{home_r / 'repos' / 'main'}:U",
        ]
        assert tmpfs_specs[0] == "/tmp"
        assert tmpfs_specs[1:] == expected_parents
        # Must NOT collide with bind mounts or paths inside bind mounts
        assert f"{ws.resolve()}:U" not in tmpfs_specs
        assert f"{(ws / 'src').resolve()}:U" not in tmpfs_specs
        assert f"{git_common.resolve()}:U" not in tmpfs_specs
        assert f"{runs_dir.resolve()}:U" not in tmpfs_specs
        assert f"{uv_share.resolve()}:U" not in tmpfs_specs
        assert f"{(uv_share / 'python').resolve()}:U" not in tmpfs_specs
        assert f"{opencode_share.resolve()}:U" not in tmpfs_specs
    finally:
        for p in wrapped.cleanup_paths:
            p.unlink(missing_ok=True)


def test_wrap_podman_skips_home_tmpfs_when_covered_by_mount_or_tmp(
    tmp_path: Path,
) -> None:
    """Podman omits ``--tmpfs <home>:U`` when ``home`` is /tmp or already bind-mounted."""
    ws = tmp_path / "repo"
    fake_home = tmp_path / "home"
    for d in (ws, fake_home):
        d.mkdir(parents=True, exist_ok=True)

    # Case 1: home explicitly bind-mounted via extra_rw_paths -> no colliding tmpfs
    cfg_covered = SandboxConfig(
        backend="podman",
        image="localhost/acp-dev:ubi10",
        use_default_agent_paths=False,
        extra_rw_paths=[str(fake_home)],
    )
    wrapped_covered = wrap_command(
        ["true"],
        cfg_covered,
        SandboxContext(
            workspace=ws,
            read_only_workspace=True,
            home_dir=fake_home,
            env={},
        ),
    )
    try:
        assert _extract_podman_tmpfs(wrapped_covered.command) == ["/tmp"]
    finally:
        for p in wrapped_covered.cleanup_paths:
            p.unlink(missing_ok=True)

    # Case 2: home == /tmp -> skip duplicate /tmp:U, but still emit strict
    # intermediate parent tmpfs dirs for nested mounts under /tmp
    nested_tool_dir = tmp_path / "nested-home-tool" / "bin"
    nested_tool_dir.mkdir(parents=True, exist_ok=True)
    cfg_tmp_home = SandboxConfig(
        backend="podman",
        image="localhost/acp-dev:ubi10",
        use_default_agent_paths=False,
        extra_ro_paths=[str(nested_tool_dir)],
    )
    wrapped_tmp = wrap_command(
        ["true"],
        cfg_tmp_home,
        SandboxContext(
            workspace=ws,
            read_only_workspace=True,
            home_dir=Path("/tmp"),
            env={},
        ),
    )
    try:
        tmpfs_specs = _extract_podman_tmpfs(wrapped_tmp.command)
        assert tmpfs_specs[0] == "/tmp"
        assert "/tmp:U" not in tmpfs_specs
        assert f"{(tmp_path / 'nested-home-tool').resolve()}:U" in tmpfs_specs
    finally:
        for p in wrapped_tmp.cleanup_paths:
            p.unlink(missing_ok=True)

    # Case 3: home == / -> never emit tmpfs mounts under /
    cfg_root_home = SandboxConfig(
        backend="podman",
        image="localhost/acp-dev:ubi10",
        use_default_agent_paths=False,
        extra_ro_paths=[str(nested_tool_dir)],
    )
    wrapped_root = wrap_command(
        ["true"],
        cfg_root_home,
        SandboxContext(
            workspace=ws,
            read_only_workspace=True,
            home_dir=Path("/"),
            env={},
        ),
    )
    try:
        assert _extract_podman_tmpfs(wrapped_root.command) == ["/tmp"]
    finally:
        for p in wrapped_root.cleanup_paths:
            p.unlink(missing_ok=True)

"""OS-level process sandbox wrappers (``bwrap`` and ``podman``) per ADR-0004.

Wraps the spawned ACP agent command dynamically with stage-appropriate read-only
or read-write mounts, masked ``$HOME`` and ``.env``, linked-worktree ``.git``
handling, and ephemeral ``/tmp`` caches while preserving host networking for LLM
APIs and corporate proxies.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..config import SandboxConfig
from ..repo import resolve_main_repo_root

_BWRAP_SYSTEM_RO_DIRS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/lib",
    "/lib64",
    "/sbin",
    "/etc",
)

_PODMAN_TLS_RO_DIRS: tuple[str, ...] = (
    "/etc/pki/tls/certs",
    "/etc/ssl/certs",
)

_ENV_VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_PYTHON_EXE_NAME_RE = re.compile(r"^python(?:3(?:\.\d+)?)?t?$")
_KNOWN_PYTHON_TOOLCHAIN_REL_ROOTS: tuple[tuple[str, ...], ...] = (
    (".local", "share", "uv"),
    (".pyenv",),
    (".local", "share", "mise"),
    (".asdf",),
    ("miniconda3",),
    ("anaconda3",),
    ("miniforge3",),
    ("mambaforge",),
)

_DEFAULT_AGENT_RW_PATHS: dict[str, tuple[str, ...]] = {
    "kiro": ("~/.kiro", "~/.local/share/kiro-cli", "~/.aws/sso/cache"),
    "opencode": (
        "~/.local/share/opencode",
        "~/.config/opencode",
        "~/.cache/opencode",
    ),
    "agy": ("~/.gemini",),
}


@dataclass(frozen=True)
class SandboxContext:
    """Per-spawn stage and host context used to build sandbox mounts."""

    workspace: Path
    read_only_workspace: bool
    git_common_dir: Path | None = None
    resource_dirs: tuple[Path, ...] = ()
    runs_dir: Path | None = None
    allow_runs: bool = False
    spill_dir: Path | None = None
    agent_name: str = ""
    env: Mapping[str, str] | None = None
    home_dir: Path | None = None


@dataclass(frozen=True)
class WrappedCommand:
    """Result of wrapping an agent command with an OS sandbox backend."""

    command: list[str]
    extra_env: dict[str, str]
    cleanup_paths: tuple[Path, ...] = ()


@dataclass(frozen=True)
class SandboxProbeResult:
    """Zero-token preflight probe result for ``acp-factory audit``."""

    ok: bool
    backend: str
    detail: str
    recommendation: str | None = None


def resolve_git_common_dir(workspace: Path) -> Path | None:
    """Return ``<main_root>/.git`` when ``workspace`` is a linked git worktree.

    Returns ``None`` when ``workspace`` is itself the main repository checkout
    or is not a git repository (no extra mount needed beyond ``workspace``).
    """
    ws_resolved = workspace.resolve()
    main_root = resolve_main_repo_root(ws_resolved)
    if main_root == ws_resolved:
        return None
    dot_git = main_root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    return None


def _expand_path(raw: str, env: Mapping[str, str], home: Path) -> Path | None:
    """Expand ``$VAR`` / ``${VAR}`` and leading ``~`` against ``env`` and ``home``."""
    stripped = raw.strip()
    if not stripped:
        return None

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1) or match.group(2)
        if var_name in env:
            return env[var_name]
        return os.environ.get(var_name, "")

    expanded = _ENV_VAR_RE.sub(_replace, stripped).strip()
    if not expanded:
        return None
    if expanded == "~":
        return home
    if expanded.startswith("~/"):
        return (home / expanded[2:]).resolve()
    return Path(expanded).expanduser().resolve()


def _copilot_config_dir_arg(command: Sequence[str]) -> str | None:
    """Return the last ``--config-dir`` value in ``command``, if any."""
    config_dir: str | None = None
    idx = 0
    while idx < len(command):
        arg = command[idx]
        if arg == "--config-dir" and idx + 1 < len(command):
            value = command[idx + 1].strip()
            if value:
                config_dir = value
            idx += 2
            continue
        if arg.startswith("--config-dir="):
            value = arg.split("=", 1)[1].strip()
            if value:
                config_dir = value
        idx += 1
    return config_dir


def _leading_env_copilot_home(command: Sequence[str]) -> tuple[str | None, bool]:
    """Return ``(inline COPILOT_HOME, allow_inherited)`` from a leading ``env`` prefix."""
    if not command or Path(command[0]).name != "env":
        return None, True
    inline: str | None = None
    allow_inherited = True
    idx = 1
    while idx < len(command):
        arg = command[idx]
        if arg == "--":
            break
        if arg in ("-i", "--ignore-environment", "-"):
            allow_inherited = False
            inline = None
            idx += 1
            continue
        if arg in ("-u", "--unset", "-C", "--chdir"):
            if idx + 1 < len(command):
                if arg in ("-u", "--unset") and command[idx + 1] == "COPILOT_HOME":
                    allow_inherited = False
                    inline = None
                idx += 2
            else:
                idx += 1
            continue
        if arg.startswith("--unset="):
            if arg.split("=", 1)[1] == "COPILOT_HOME":
                allow_inherited = False
                inline = None
            idx += 1
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        if "=" in arg:
            name, value = arg.split("=", 1)
            if name == "COPILOT_HOME":
                if value.strip():
                    inline = value.strip()
                else:
                    inline = None
                    allow_inherited = False
            idx += 1
            continue
        break
    return inline, allow_inherited


def _default_agent_rw_paths(
    agent_name: str,
    command: Sequence[str],
    env: Mapping[str, str],
    home: Path,
) -> list[Path]:
    """Resolve built-in default RW auth/state paths for ``agent_name``."""
    normalized = agent_name.strip().lower()
    if not normalized:
        return []
    if normalized == "copilot":
        config_dir = _copilot_config_dir_arg(command)
        inline_home, allow_inherited = _leading_env_copilot_home(command)
        if config_dir:
            raw_paths: tuple[str, ...] = (config_dir,)
        elif inline_home:
            raw_paths = (inline_home,)
        else:
            copilot_home = (
                (env.get("COPILOT_HOME") or os.environ.get("COPILOT_HOME"))
                if allow_inherited
                else None
            )
            raw_paths = (copilot_home,) if copilot_home else ("~/.copilot",)
    else:
        raw_paths = _DEFAULT_AGENT_RW_PATHS.get(normalized, ())

    resolved: list[Path] = []
    for raw in raw_paths:
        path = _expand_path(raw, env, home)
        if path is not None and path.exists() and _is_safe_builtin_rw_path(path, home):
            resolved.append(path.resolve())
    return resolved


def _is_safe_builtin_rw_path(path: Path, home: Path) -> bool:
    """Reject auto-derived RW mounts that would expose root, home, or system dirs."""
    resolved = path.resolve()
    if resolved == Path("/"):
        return False
    if home.is_relative_to(resolved):
        return False
    system_roots = tuple(
        sorted(
            {
                candidate
                for raw in _BWRAP_SYSTEM_RO_DIRS
                for candidate in (Path(raw), Path(raw).resolve())
            }
        )
    )
    return not _is_under_any(resolved, system_roots)


def _is_under_any(path: Path, roots: tuple[Path, ...]) -> bool:
    """Return True when ``path`` is equal to or below any root in ``roots``."""
    return any(path.is_relative_to(root) for root in roots)


def _is_valid_python_toolchain_target(
    target: Path,
    install_root: Path,
    allowed_roots: tuple[Path, ...],
    system_roots: tuple[Path, ...],
    home: Path,
) -> bool:
    """Return True when a resolved ``.venv/bin/python`` target is a safe toolchain."""
    if not _PYTHON_EXE_NAME_RE.fullmatch(target.name):
        return False
    if not target.is_file() or not os.access(target, os.X_OK):
        return False
    if (
        install_root == Path("/")
        or home == install_root
        or home.is_relative_to(install_root)
    ):
        return False
    if _is_under_any(target, system_roots) or _is_under_any(install_root, system_roots):
        return False
    return _is_under_any(target, allowed_roots)


def _collect_uv_python_dirs(
    workspace: Path, env: Mapping[str, str], home: Path
) -> list[Path]:
    """Return custom ``uv`` Python toolchain dirs to mount read-only.

    Covers ``UV_PYTHON_INSTALL_DIR`` and resolved ``.venv/bin/python`` targets
    living outside standard system RO mounts and outside the workspace.
    """
    dirs: list[Path] = []

    def _add(path: Path | None) -> None:
        if path is not None and path.exists():
            resolved = path.resolve()
            if resolved not in dirs:
                dirs.append(resolved)

    raw_install_dir = env.get("UV_PYTHON_INSTALL_DIR") or os.environ.get(
        "UV_PYTHON_INSTALL_DIR"
    )
    custom_uv_root = (
        _expand_path(raw_install_dir, env, home) if raw_install_dir else None
    )
    if custom_uv_root is not None:
        _add(custom_uv_root)

    allowed_roots: list[Path] = [
        home.joinpath(*parts) for parts in _KNOWN_PYTHON_TOOLCHAIN_REL_ROOTS
    ]
    if custom_uv_root is not None:
        allowed_roots.append(custom_uv_root.resolve())
    allowed_root_tuple = tuple(allowed_roots)

    ws_resolved = workspace.resolve()
    system_roots: list[Path] = []
    for raw_root in _BWRAP_SYSTEM_RO_DIRS:
        root = Path(raw_root)
        for candidate in (root, root.resolve()):
            if candidate not in system_roots:
                system_roots.append(candidate)
    system_root_tuple = tuple(system_roots)

    for name in ("python", "python3"):
        venv_exe = ws_resolved / ".venv" / "bin" / name
        if not venv_exe.exists():
            continue
        try:
            target = venv_exe.resolve(strict=True)
        except OSError:
            continue
        if not target.exists() or target.is_relative_to(ws_resolved):
            continue
        install_root = (
            target.parent.parent if target.parent.name == "bin" else target.parent
        )
        if not _is_valid_python_toolchain_target(
            target, install_root, allowed_root_tuple, system_root_tuple, home
        ):
            continue
        _add(install_root)

    return dirs


def _collect_tmp_shim_dirs(env: Mapping[str, str]) -> list[Path]:
    """Return existing ``acp-factory`` shim dirs under temp that ``--tmpfs /tmp`` hides."""
    candidates: list[Path] = []
    path_env = env.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        p = Path(entry)
        if p.name == "acp-factory-gh-shim" and p.exists():
            candidates.append(p.resolve())
    rg_cfg = env.get("RIPGREP_CONFIG_PATH", "")
    if rg_cfg:
        rg_parent = Path(rg_cfg).parent
        if rg_parent.name == "acp-factory-ripgrep" and rg_parent.exists():
            candidates.append(rg_parent.resolve())
    return candidates


_RESOLV_CONF_PATH = Path("/etc/resolv.conf")


def _collect_tls_cert_paths(env: Mapping[str, str], home: Path) -> list[Path]:
    """Return custom CA bundle files referenced by ``SSL_CERT_FILE`` / ``REQUESTS_CA_BUNDLE``."""
    paths: list[Path] = []
    for var in (
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "CURL_CA_BUNDLE",
    ):
        val = env.get(var) or os.environ.get(var)
        if not val:
            continue
        resolved = _expand_path(val, env, home)
        if resolved is not None and resolved.exists():
            paths.append(resolved)
    return paths


def _collect_resolv_conf_target(
    resolv_path: Path | None = None,
) -> Path | None:
    """Return the resolved target of ``/etc/resolv.conf`` when it symlinks outside system RO dirs.

    On WSL2 (``/mnt/wsl/resolv.conf``) and ``systemd-resolved`` hosts
    (``/run/systemd/resolve/stub-resolv.conf``), ``--ro-bind /etc /etc`` alone
    leaves ``/etc/resolv.conf`` as a dangling symlink inside ``bwrap``.
    """
    path = _RESOLV_CONF_PATH if resolv_path is None else resolv_path
    if not path.is_symlink():
        return None
    try:
        target = path.resolve(strict=True)
    except OSError:
        return None
    system_roots = tuple(
        sorted(
            {
                candidate
                for raw in _BWRAP_SYSTEM_RO_DIRS
                for candidate in (Path(raw), Path(raw).resolve())
            }
        )
    )
    if _is_under_any(target, system_roots):
        return None
    return target


def _build_sandbox_env(
    config: SandboxConfig, base_env: Mapping[str, str]
) -> dict[str, str]:
    """Compute additional environment variables for ephemeral sandbox caches."""
    if not config.offline_uv:
        return {}
    extra: dict[str, str] = {
        "UV_OFFLINE": "1",
        "UV_CACHE_DIR": "/tmp/uv-cache",  # noqa: S108 - private sandbox tmpfs
        "RUFF_CACHE_DIR": "/tmp/ruff-cache",  # noqa: S108 - private sandbox tmpfs
    }
    existing_pytest = base_env.get("PYTEST_ADDOPTS", "").strip()
    if "cache_dir=" not in existing_pytest:
        cache_flag = "-o cache_dir=/tmp/pytest-cache"
        extra["PYTEST_ADDOPTS"] = (
            f"{existing_pytest} {cache_flag}".strip() if existing_pytest else cache_flag
        )
    return extra


def _resolve_command_executable(command: Sequence[str]) -> str | None:
    """Return the executable token in ``command``, unwrapping leading ``env KEY=VAL``."""
    idx = 0
    if command and Path(command[0]).name == "env":
        idx = 1
        while idx < len(command):
            arg = command[idx]
            if arg == "--":
                idx += 1
                break
            if arg in ("-u", "--unset", "-C", "--chdir") and idx + 1 < len(command):
                idx += 2
                continue
            if arg.startswith("-") or "=" in arg:
                idx += 1
                continue
            break
    if idx >= len(command):
        return None
    return command[idx]


def _collect_home_binary_dirs(
    command: Sequence[str], env: Mapping[str, str], home: Path
) -> list[Path]:
    """Return parent dirs of the executable in ``command`` when it lives inside ``home``."""
    raw_bin = _resolve_command_executable(command)
    if not raw_bin:
        return []
    candidate = Path(raw_bin).expanduser()
    if not candidate.is_absolute():
        found = shutil.which(raw_bin, path=env.get("PATH"))
        if not found:
            return []
        candidate = Path(found)
    dirs: list[Path] = []
    for target in (candidate, candidate.resolve()):
        parent = target.parent
        if parent.exists():
            try:
                parent.relative_to(home)
            except ValueError:
                continue
            if parent not in dirs:
                dirs.append(parent)
    return dirs


def _collect_mounts(
    command: Sequence[str],
    config: SandboxConfig,
    ctx: SandboxContext,
    env: Mapping[str, str],
    home: Path,
) -> tuple[list[Path], list[Path]]:
    """Return deduplicated ``(ro_mounts, rw_mounts)`` for ``ctx``."""
    ro_mounts: list[Path] = []
    rw_mounts: list[Path] = []
    seen_ro: set[Path] = set()
    seen_rw: set[Path] = set()

    def _add_ro(path: Path | None) -> None:
        if (
            path is not None
            and path.exists()
            and path not in seen_ro
            and path not in seen_rw
        ):
            seen_ro.add(path)
            ro_mounts.append(path)

    def _add_rw(path: Path | None) -> None:
        if path is not None and path.exists() and path not in seen_rw:
            if path in seen_ro:
                seen_ro.remove(path)
                ro_mounts.remove(path)
            seen_rw.add(path)
            rw_mounts.append(path)

    # 1. Re-bind factory's /tmp shim dirs (read-only gh shim & ripgrep config)
    for shim_dir in _collect_tmp_shim_dirs(env):
        _add_ro(shim_dir)

    # 2. Host toolchain binaries & uv-managed Python installs (never ~/.cache/uv)
    for tool_dir in (home / ".local" / "bin", home / ".local" / "share" / "uv"):
        _add_ro(tool_dir)
    for bin_dir in _collect_home_binary_dirs(command, env, home):
        _add_ro(bin_dir)
    for python_dir in _collect_uv_python_dirs(ctx.workspace, env, home):
        _add_ro(python_dir)

    # 2b. Check spill directory (hidden by --tmpfs /tmp unless re-bound RO)
    if ctx.spill_dir is not None and ctx.spill_dir.exists():
        _add_ro(ctx.spill_dir.resolve())

    # 3. Bundled/configured resources (skills, templates)
    for res_dir in ctx.resource_dirs:
        _add_ro(res_dir.resolve())

    # 4. Custom corporate TLS CA bundles
    for cert_path in _collect_tls_cert_paths(env, home):
        _add_ro(cert_path)

    # 5. Run artifacts (mounted RO only for `retro`; hidden on all other stages)
    if ctx.allow_runs and ctx.runs_dir is not None:
        _add_ro(ctx.runs_dir.resolve())

    # 6. User-configured extra RO paths
    for raw in config.extra_ro_paths:
        _add_ro(_expand_path(raw, env, home))

    # 7. Agent auth/state RW paths (built-in defaults + explicit overrides)
    if config.use_default_agent_paths:
        for default_path in _default_agent_rw_paths(ctx.agent_name, command, env, home):
            _add_rw(default_path)
    for raw in config.agent_rw_paths:
        _add_rw(_expand_path(raw, env, home))
    for raw in config.extra_rw_paths:
        _add_rw(_expand_path(raw, env, home))

    return ro_mounts, rw_mounts


def _wrap_bwrap(
    command: Sequence[str],
    config: SandboxConfig,
    ctx: SandboxContext,
    env: Mapping[str, str],
    home: Path,
    extra_env: dict[str, str],
) -> WrappedCommand:
    """Build a ``bwrap`` invocation wrapping ``command``."""
    ws = ctx.workspace.resolve()
    ro_mounts, rw_mounts = _collect_mounts(command, config, ctx, env, home)

    argv: list[str] = [
        config.bwrap_binary,
        "--die-with-parent",
        "--unshare-pid",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    if config.network == "none":
        argv.append("--unshare-net")

    for sys_dir in _BWRAP_SYSTEM_RO_DIRS:
        if Path(sys_dir).exists():
            argv.extend(["--ro-bind", sys_dir, sys_dir])

    argv.extend(["--tmpfs", "/tmp"])  # noqa: S108 - mount point inside sandbox
    argv.extend(["--tmpfs", str(home)])

    if config.network != "none":
        resolv_target = _collect_resolv_conf_target()
        if (
            resolv_target is not None
            and resolv_target not in ro_mounts
            and resolv_target not in rw_mounts
        ):
            argv.extend(["--ro-bind", str(resolv_target), str(resolv_target)])

    for path in ro_mounts:
        argv.extend(["--ro-bind", str(path), str(path)])
    for path in rw_mounts:
        argv.extend(["--bind", str(path), str(path)])

    ws_flag = "--ro-bind" if ctx.read_only_workspace else "--bind"
    if ctx.git_common_dir is not None and ctx.git_common_dir.exists():
        gdir = ctx.git_common_dir.resolve()
        argv.extend([ws_flag, str(gdir), str(gdir)])

    argv.extend([ws_flag, str(ws), str(ws)])

    env_file = ws / ".env"
    if config.mask_env_file and env_file.is_file():
        argv.extend(["--ro-bind", "/dev/null", str(env_file)])

    argv.extend(["--chdir", str(ws), "--"])
    argv.extend(command)
    return WrappedCommand(command=argv, extra_env=extra_env)


def _write_podman_env_file(env: Mapping[str, str]) -> Path:
    """Write ``env`` to a mode-0600 temporary file for ``podman --env-file``."""
    fd, raw_path = tempfile.mkstemp(prefix="acp-factory-sandbox-env-", suffix=".env")
    path = Path(raw_path)
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for key, value in sorted(env.items()):
                if "\n" in key or "\r" in key or "\n" in value or "\r" in value:
                    continue
                handle.write(f"{key}={value}\n")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _collect_podman_home_tmpfs_dirs(
    home: Path,
    mounted_paths: Sequence[Path],
) -> list[Path]:
    """Return ``home`` and intermediate parent dirs under ``home`` for writable tmpfs.

    Under ``podman run --userns=keep-id``, intermediate directories automatically
    created by the OCI runtime for nested bind mounts (e.g. ``$HOME/.local`` for
    ``-v $HOME/.local/bin:...``) are owned by ``root:root`` (``0755``). Tools
    creating sibling XDG dirs (such as ``opencode`` creating ``$HOME/.local/state``)
    then fail with ``EACCES``.

    Mounting ``home`` and each unmounted intermediate ancestor between ``home``
    and bind mounts beneath ``home`` as ``--tmpfs <dir>:U`` restores writable
    ephemeral ``$HOME`` semantics without colliding with any bind mount destination.
    """
    if home == Path("/"):
        return []
    tmp_roots = (Path("/tmp"), Path("/tmp").resolve())  # noqa: S108

    def _is_covered(candidate: Path) -> bool:
        return any(
            candidate == mounted or candidate.is_relative_to(mounted)
            for mounted in mounted_paths
        )

    parents: set[Path] = set()
    if home not in tmp_roots and not _is_covered(home):
        parents.add(home)

    for mounted in mounted_paths:
        try:
            rel = mounted.relative_to(home)
        except ValueError:
            continue
        current = home
        for part in rel.parts[:-1]:
            current = current / part
            if current not in tmp_roots and not _is_covered(current):
                parents.add(current)

    return sorted(parents, key=lambda path: (len(path.parts), str(path)))


def _wrap_podman(
    command: Sequence[str],
    config: SandboxConfig,
    ctx: SandboxContext,
    env: Mapping[str, str],
    home: Path,
    extra_env: dict[str, str],
) -> WrappedCommand:
    """Build a ``podman run`` invocation wrapping ``command`` with 1:1 mounts."""
    if not config.image:
        raise ValueError("sandbox.image is required when sandbox.backend = 'podman'")

    ws = ctx.workspace.resolve()
    ro_mounts, rw_mounts = _collect_mounts(command, config, ctx, env, home)
    merged_env = {**env, **extra_env}
    env_file_path = _write_podman_env_file(merged_env)

    tls_mounts = [
        Path(tls_dir) for tls_dir in _PODMAN_TLS_RO_DIRS if Path(tls_dir).exists()
    ]
    git_common_dir = (
        ctx.git_common_dir.resolve()
        if ctx.git_common_dir is not None and ctx.git_common_dir.exists()
        else None
    )
    all_bind_mounts: list[Path] = [*tls_mounts, *ro_mounts, *rw_mounts, ws]
    if git_common_dir is not None:
        all_bind_mounts.append(git_common_dir)

    argv: list[str] = [
        config.podman_binary,
        "run",
        "--rm",
        "-i",
        "--userns=keep-id",
        f"--network={config.network}",
        "--tmpfs",
        "/tmp",  # noqa: S108 - mount point inside container
    ]

    for tmpfs_dir in _collect_podman_home_tmpfs_dirs(home, all_bind_mounts):
        argv.extend(["--tmpfs", f"{tmpfs_dir}:U"])

    argv.extend(["--env-file", str(env_file_path)])

    for tls_dir in tls_mounts:
        argv.extend(["-v", f"{tls_dir}:{tls_dir}:ro"])

    for path in ro_mounts:
        argv.extend(["-v", f"{path}:{path}:ro"])
    for path in rw_mounts:
        argv.extend(["-v", f"{path}:{path}:rw"])

    ws_mode = "ro" if ctx.read_only_workspace else "rw"
    if git_common_dir is not None:
        argv.extend(["-v", f"{git_common_dir}:{git_common_dir}:{ws_mode}"])

    argv.extend(["-v", f"{ws}:{ws}:{ws_mode}"])

    ws_env_file = ws / ".env"
    if config.mask_env_file and ws_env_file.is_file():
        argv.extend(["-v", f"/dev/null:{ws_env_file}:ro"])

    argv.extend(["-w", str(ws), config.image])
    argv.extend(command)
    return WrappedCommand(
        command=argv,
        extra_env=extra_env,
        cleanup_paths=(env_file_path,),
    )


def wrap_command(
    command: Sequence[str],
    config: SandboxConfig,
    ctx: SandboxContext,
) -> WrappedCommand:
    """Wrap ``command`` according to ``config.backend`` and ``ctx``."""
    if config.backend == "none":
        return WrappedCommand(command=list(command), extra_env={})

    env = ctx.env if ctx.env is not None else os.environ
    home = (ctx.home_dir or Path.home()).resolve()
    extra_env = _build_sandbox_env(config, env)

    if config.backend == "bwrap":
        return _wrap_bwrap(command, config, ctx, env, home, extra_env)
    if config.backend == "podman":
        return _wrap_podman(command, config, ctx, env, home, extra_env)
    raise ValueError(f"Unsupported sandbox backend: {config.backend!r}")


def probe_sandbox(config: SandboxConfig) -> SandboxProbeResult:
    """Run a zero-token preflight check verifying the configured sandbox backend."""
    if config.backend == "none":
        return SandboxProbeResult(
            ok=True,
            backend="none",
            detail="OS sandbox disabled (backend = 'none')",
        )

    if config.backend == "bwrap":
        binary = shutil.which(config.bwrap_binary)
        if binary is None:
            return SandboxProbeResult(
                ok=False,
                backend="bwrap",
                detail=f"Bubblewrap binary '{config.bwrap_binary}' not found on PATH.",
                recommendation=(
                    "Install bubblewrap (e.g. 'sudo apt install bubblewrap' or build "
                    "into ~/.local/bin/bwrap; see docs/sandboxing.md)."
                ),
            )
        try:
            proc = subprocess.run(  # noqa: S603
                [
                    binary,
                    "--ro-bind",
                    "/",
                    "/",
                    "--dev",
                    "/dev",
                    "--proc",
                    "/proc",
                    "--unshare-pid",
                    "--",
                    "true",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return SandboxProbeResult(
                ok=False,
                backend="bwrap",
                detail=f"bwrap smoke probe failed to execute: {exc}",
                recommendation="Verify unprivileged user namespaces on this host or switch to backend = 'podman'.",
            )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()
            summary = err[0] if err else f"exit code {proc.returncode}"
            return SandboxProbeResult(
                ok=False,
                backend="bwrap",
                detail=f"bwrap smoke probe failed ({summary}).",
                recommendation=(
                    "Check 'unshare --user --mount --map-root-user echo ok' on this host, "
                    "or use sandbox.backend = 'podman'."
                ),
            )
        return SandboxProbeResult(
            ok=True,
            backend="bwrap",
            detail=f"bwrap operational ({binary})",
        )

    if config.backend == "podman":
        binary = shutil.which(config.podman_binary)
        if binary is None:
            return SandboxProbeResult(
                ok=False,
                backend="podman",
                detail=f"Podman binary '{config.podman_binary}' not found on PATH.",
                recommendation="Install podman or switch sandbox.backend to 'bwrap' or 'none'.",
            )
        image = config.image or ""
        try:
            proc = subprocess.run(  # noqa: S603
                [binary, "image", "exists", image],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return SandboxProbeResult(
                ok=False,
                backend="podman",
                detail=f"podman image check failed to execute: {exc}",
                recommendation=f"Ensure podman is operational and image '{image}' is available locally.",
            )
        if proc.returncode != 0:
            return SandboxProbeResult(
                ok=False,
                backend="podman",
                detail=f"Podman image '{image}' not found locally.",
                recommendation=f"Build or pull '{image}' before running sandboxed stages.",
            )
        return SandboxProbeResult(
            ok=True,
            backend="podman",
            detail=f"podman operational ({binary}, image '{image}')",
        )

    return SandboxProbeResult(
        ok=False,
        backend=str(config.backend),
        detail=f"Unknown sandbox backend: {config.backend!r}",
    )

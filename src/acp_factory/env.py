"""Workspace subprocess environment isolation, credential filtering, and CLI shims.

This leaf module owns the policy for preparing the environment handed to
subprocesses that run inside a target workspace/worktree: stripping host runner
leaks and sensitive credentials, applying low-noise CLI defaults, materializing
the ripgrep config and read-only ``gh`` shim, and attributing commits to the
factory bot identity. It has no dependency on the check runner or the ACP layer.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import tempfile
from pathlib import Path

from .resources import get_bundled_resources_dir, resolve_resource_dirs

FACTORY_BOT_NAME = "acp-factory[bot]"
FACTORY_BOT_EMAIL = "acp-factory[bot]@users.noreply.github.com"

_GH_READONLY_SHIM_SCRIPT = """\
#!/usr/bin/env python3
import os
import shutil
import sys

FORBIDDEN_SUBCOMMANDS = {
    "auth", "edit", "create", "comment", "close", "reopen", "delete",
    "merge", "lock", "unlock", "transfer", "pin", "unpin",
    "ready", "review",
}

args = [a for a in sys.argv[1:] if not a.startswith("-")]
if any(a in FORBIDDEN_SUBCOMMANDS for a in args[:3]):
    sys.stderr.write(
        "[acp-factory policy] Mutating 'gh' commands are disabled for agents. "
        "Output your specification, findings, and STATUS in your final response; "
        "the orchestrator or human will apply GitHub updates.\\n"
    )
    sys.exit(1)

shim_dir = os.path.dirname(os.path.abspath(__file__))
path_parts = [
    p for p in os.environ.get("PATH", "").split(os.pathsep)
    if p and os.path.abspath(p) != shim_dir
]
factory_token = os.environ.get("FACTORY_GH_TOKEN")
clean_env = dict(os.environ)
clean_env["PATH"] = os.pathsep.join(path_parts)
if factory_token:
    clean_env["GH_TOKEN"] = factory_token
real_gh = shutil.which("gh", path=clean_env["PATH"])
if not real_gh:
    sys.stderr.write("gh: command not found\\n")
    sys.exit(127)
os.execvpe(real_gh, [real_gh, *sys.argv[1:]], clean_env)
"""

# Environment variables from host orchestrator sessions that leak into
# and pollute child workspace subprocesses (checks, setup, ACP agent).
DEFAULT_HOST_ENV_STRIP: tuple[str, ...] = (
    # Python / Virtualenv / Conda
    "VIRTUAL_ENV",
    "VIRTUAL_ENV_PROMPT",
    "PYTHONPATH",
    "PYTHONHOME",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "CONDA_PROMPT_MODIFIER",
    # Node / npm / pnpm / yarn
    "NODE_PATH",
    "NODE_OPTIONS",
    "INIT_CWD",
    "npm_config_prefix",
    # Ruby / Bundler
    "BUNDLE_GEMFILE",
    "BUNDLE_BIN_PATH",
    "GEM_HOME",
    "GEM_PATH",
    "RUBYOPT",
    # Terminal / color forcing (Rich treats any non-empty FORCE_COLOR, even "0", as truthy)
    "FORCE_COLOR",
    "CLICOLOR_FORCE",
)

# Case-insensitive patterns identifying host credentials that must never leak
# into workspace subprocesses (checks, setup, ACP agents) by default.
DEFAULT_SENSITIVE_ENV_PATTERNS: tuple[str, ...] = (
    r"TOKEN",
    r"API_?KEY",
    r"SECRET",
    r"PASS(?:WORD|WD)",
    r"CREDENTIAL",
    r"^AWS_",
    r"PRIVATE_?KEY",
    r"ACCESS_?KEY",
)

_SENSITIVE_ENV_RE = re.compile(
    "|".join(f"(?:{pattern})" for pattern in DEFAULT_SENSITIVE_ENV_PATTERNS),
    re.IGNORECASE,
)


def is_sensitive_env(name: str) -> bool:
    """Return whether an environment variable name looks like a host credential."""
    return bool(_SENSITIVE_ENV_RE.search(name))


# Default low-noise CLI environment variables for workspace subprocesses
# to suppress ANSI escape codes, interactive pagers, and progress bars.
DEFAULT_LOW_NOISE_ENV: dict[str, str] = {
    "NO_COLOR": "1",
    "TERM": "dumb",
    "CLICOLOR": "0",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "UV_NO_PROGRESS": "1",
    "PIP_PROGRESS_BAR": "off",
    "npm_config_loglevel": "warn",
}

DEFAULT_PYTEST_ADDOPTS = "--tb=short --no-header"

_RIPGREP_CONFIG_CONTENT = """\
--max-columns=300
--max-columns-preview
--glob=!.git/*
--glob=!.venv/*
--glob=!node_modules/*
--glob=!.worktrees/*
--glob=!.factory/runs/*
--glob=!__pycache__/*
--glob=!.pytest_cache/*
--glob=!.ruff_cache/*
--glob=!.mypy_cache/*
--glob=!*.lock
--glob=!package-lock.json
"""


def _ensure_ripgrep_config_file() -> Path:
    """Create and return the default ripgrep config file path for workspace subprocesses."""
    rg_dir = Path(tempfile.gettempdir()) / "acp-factory-ripgrep"
    rg_dir.mkdir(parents=True, exist_ok=True)
    rg_file = rg_dir / "ripgreprc"
    if (
        not rg_file.exists()
        or rg_file.read_text(encoding="utf-8") != _RIPGREP_CONFIG_CONTENT
    ):
        rg_file.write_text(_RIPGREP_CONFIG_CONTENT, encoding="utf-8")
    return rg_file


def _ensure_readonly_gh_shim_dir() -> Path:
    """Create and return the directory containing the read-only `gh` shim for agents."""
    shim_dir = Path(tempfile.gettempdir()) / "acp-factory-gh-shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim_file = shim_dir / "gh"
    if (
        not shim_file.exists()
        or shim_file.read_text(encoding="utf-8") != _GH_READONLY_SHIM_SCRIPT
    ):
        shim_file.write_text(_GH_READONLY_SHIM_SCRIPT, encoding="utf-8")
        shim_file.chmod(
            stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
        )
    return shim_dir


def build_workspace_env(
    cwd: Path,
    *,
    restrict_gh_writes: bool = False,
    extra_env: dict[str, str] | None = None,
    resources_dir: Path | None = None,
    resource_dirs: list[Path] | None = None,
    strip_env: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_env: list[str] | set[str] | tuple[str, ...] | None = None,
) -> dict[str, str]:
    """Prepare the environment for subprocesses executing in the target workspace/worktree.

    Language-agnostic: strips host runner environment leaks and sensitive host
    credentials by default (unless allowlisted via `keep_env`), optionally prepends a
    read-only `gh` shim so agents cannot directly mutate GitHub issues, PRs, or labels,
    and applies any caller-provided overrides.
    """
    _ = cwd
    env = dict(os.environ)

    # 1. Purge host virtual environment bin paths from PATH before stripping keys
    host_venv = env.get("VIRTUAL_ENV")
    host_conda = env.get("CONDA_PREFIX")
    paths_to_clean: set[str] = set()
    if host_venv:
        paths_to_clean.add(
            os.path.abspath(Path(host_venv) / ("Scripts" if os.name == "nt" else "bin"))
        )
    if host_conda:
        paths_to_clean.add(
            os.path.abspath(
                Path(host_conda) / ("Scripts" if os.name == "nt" else "bin")
            )
        )

    if paths_to_clean and "PATH" in env:
        current_paths = env["PATH"].split(os.pathsep)
        env["PATH"] = os.pathsep.join(
            p for p in current_paths if os.path.abspath(p) not in paths_to_clean
        )

    # 2. Strip declarative host leaks plus pattern-matched sensitive credentials.
    # `keep_env` exempts exact names, while an explicit `strip_env` always wins.
    custom_strip = set(strip_env) if strip_env else set()
    allowlist = set(keep_env or ())
    keys_to_strip = (
        set(DEFAULT_HOST_ENV_STRIP) | {k for k in env if is_sensitive_env(k)}
    ) - allowlist
    keys_to_strip.update(custom_strip)

    for k in keys_to_strip:
        env.pop(k, None)

    # 3. Apply low-noise CLI defaults and ripgrep config (unless explicitly stripped)
    for low_noise_key, low_noise_val in DEFAULT_LOW_NOISE_ENV.items():
        if low_noise_key not in custom_strip:
            env[low_noise_key] = low_noise_val
    if "PYTEST_ADDOPTS" not in custom_strip:
        env.setdefault("PYTEST_ADDOPTS", DEFAULT_PYTEST_ADDOPTS)
    if "RIPGREP_CONFIG_PATH" not in custom_strip:
        with contextlib.suppress(OSError):
            env.setdefault("RIPGREP_CONFIG_PATH", str(_ensure_ripgrep_config_file()))

    # Attribute every subprocess commit to the factory bot, never the host developer.
    env["GIT_AUTHOR_NAME"] = FACTORY_BOT_NAME
    env["GIT_AUTHOR_EMAIL"] = FACTORY_BOT_EMAIL
    env["GIT_COMMITTER_NAME"] = FACTORY_BOT_NAME
    env["GIT_COMMITTER_EMAIL"] = FACTORY_BOT_EMAIL

    # Route `gh` subprocesses through the bot token when the orchestrator provides one.
    # Promote after stripping so the sensitive-looking bot token survives the filter.
    factory_token = os.environ.get("FACTORY_GH_TOKEN")
    if factory_token:
        env["GH_TOKEN"] = factory_token

    effective_dirs = resolve_resource_dirs(
        resources_dir=resources_dir,
        resource_dirs=resource_dirs,
        include_bundled=True,
    )
    bundled_skills_dir = str((get_bundled_resources_dir() / "skills").resolve())
    skills_dir: str | None = None
    for candidate_dir in effective_dirs:
        if (candidate_dir / "skills").is_dir():
            skills_dir = str((candidate_dir / "skills").resolve())
            break
    if skills_dir is None:
        skills_dir = bundled_skills_dir
    if "FACTORY_SKILLS_DIR" not in keys_to_strip:
        env["FACTORY_SKILLS_DIR"] = skills_dir
    if "FACTORY_BUNDLED_SKILLS_DIR" not in keys_to_strip:
        env["FACTORY_BUNDLED_SKILLS_DIR"] = bundled_skills_dir

    if restrict_gh_writes:
        shim_dir = str(_ensure_readonly_gh_shim_dir())
        current_path = env.get("PATH", "")
        env["PATH"] = (
            f"{shim_dir}{os.pathsep}{current_path}" if current_path else shim_dir
        )
    if extra_env:
        env.update(extra_env)
    return env

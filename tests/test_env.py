"""Unit tests for workspace environment isolation and the read-only `gh` shim."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from acp_factory.env import build_workspace_env, is_sensitive_env


def test_is_sensitive_env_matches_credential_names() -> None:
    assert is_sensitive_env("GITHUB_TOKEN") is True
    assert is_sensitive_env("OPENAI_API_KEY") is True
    assert is_sensitive_env("AWS_SECRET_ACCESS_KEY") is True
    assert is_sensitive_env("PATH") is False
    assert is_sensitive_env("USER") is False


def test_factory_bot_identity_reexported_from_task() -> None:
    from acp_factory import env, task

    assert task.FACTORY_BOT_NAME == env.FACTORY_BOT_NAME
    assert task.FACTORY_BOT_EMAIL == env.FACTORY_BOT_EMAIL


def test_acp_spawn_and_env_do_not_import_check_runner() -> None:
    """The env seam stays acyclic: importing spawn/env must not load runner.checks."""
    probe = (
        "import sys, acp_factory.env, acp_factory.acp.spawn; "
        "assert 'acp_factory.runner.checks' not in sys.modules, "
        "'acp_factory.runner.checks was imported'"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("extra_vars", "stripped_keys"),
    [
        (
            {
                "PYTHONPATH": "/opt/custom_python",
                "PYTHONHOME": "/opt/python",
                "USER": "developer",
            },
            ["PYTHONPATH", "PYTHONHOME"],
        ),
        (
            {
                "NODE_PATH": "/global/node_modules",
                "NODE_OPTIONS": "--inspect",
                "INIT_CWD": "/outer/caller/dir",
                "npm_config_prefix": "/opt/npm",
                "BUNDLE_GEMFILE": "/outer/Gemfile",
                "BUNDLE_BIN_PATH": "/outer/bin/bundle",
                "GEM_HOME": "/outer/gems",
                "GEM_PATH": "/outer/gems",
                "RUBYOPT": "-W3",
            },
            [
                "NODE_PATH",
                "NODE_OPTIONS",
                "INIT_CWD",
                "npm_config_prefix",
                "BUNDLE_GEMFILE",
                "BUNDLE_BIN_PATH",
                "GEM_HOME",
                "GEM_PATH",
                "RUBYOPT",
            ],
        ),
    ],
    ids=["python_venv_vars", "node_npm_ruby_vars"],
)
def test_build_workspace_env_strips_leak_vars(
    tmp_path: Path, extra_vars: dict[str, str], stripped_keys: list[str]
) -> None:
    fake_venv = tmp_path / "host_venv"
    fake_venv_bin = fake_venv / "bin"
    fake_venv_bin.mkdir(parents=True)

    fake_conda = tmp_path / "host_conda"
    fake_conda_bin = fake_conda / "bin"
    fake_conda_bin.mkdir(parents=True)

    mock_env = {
        "PATH": f"{fake_venv_bin}:/usr/local/bin:{fake_conda_bin}:/usr/bin",
        "VIRTUAL_ENV": str(fake_venv),
        "VIRTUAL_ENV_PROMPT": "(host_venv)",
        "CONDA_PREFIX": str(fake_conda),
        "CONDA_DEFAULT_ENV": "base",
        **extra_vars,
    }

    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(tmp_path)

    for key in [
        "VIRTUAL_ENV",
        "VIRTUAL_ENV_PROMPT",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        *stripped_keys,
    ]:
        assert key not in env

    if "USER" in extra_vars:
        assert env.get("USER") == "developer"

    path_entries = env["PATH"].split(":")
    assert str(fake_venv_bin) not in path_entries
    assert str(fake_conda_bin) not in path_entries
    assert "/usr/local/bin" in path_entries
    assert "/usr/bin" in path_entries


def test_workspace_env_git_identity(tmp_path: Path) -> None:
    mock_env = {
        "GIT_AUTHOR_NAME": "Human Dev",
        "GIT_AUTHOR_EMAIL": "human@example.com",
        "GIT_COMMITTER_NAME": "Human Dev",
        "GIT_COMMITTER_EMAIL": "human@example.com",
        "PATH": "/usr/bin",
    }

    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(tmp_path)

    assert env["GIT_AUTHOR_NAME"] == "acp-factory[bot]"
    assert env["GIT_AUTHOR_EMAIL"] == "acp-factory[bot]@users.noreply.github.com"
    assert env["GIT_COMMITTER_NAME"] == "acp-factory[bot]"
    assert env["GIT_COMMITTER_EMAIL"] == "acp-factory[bot]@users.noreply.github.com"


def test_workspace_env_token_override(tmp_path: Path) -> None:
    # Host personal tokens are stripped by default; only the factory bot token is promoted.
    with patch.dict(
        "os.environ", {"GH_TOKEN": "human-token", "PATH": "/usr/bin"}, clear=True
    ):
        inherited = build_workspace_env(tmp_path)
    assert "GH_TOKEN" not in inherited

    with patch.dict(
        "os.environ",
        {
            "GH_TOKEN": "human-token",
            "FACTORY_GH_TOKEN": "bot-token",
            "PATH": "/usr/bin",
        },
        clear=True,
    ):
        overridden = build_workspace_env(tmp_path)
    assert overridden["GH_TOKEN"] == "bot-token"
    assert "FACTORY_GH_TOKEN" not in overridden

    # An explicit keep_env opt-in preserves the host token.
    with patch.dict(
        "os.environ", {"GH_TOKEN": "human-token", "PATH": "/usr/bin"}, clear=True
    ):
        kept = build_workspace_env(tmp_path, keep_env=["GH_TOKEN"])
    assert kept["GH_TOKEN"] == "human-token"

    # An empty FACTORY_GH_TOKEN must not create a GH_TOKEN value.
    with patch.dict(
        "os.environ", {"FACTORY_GH_TOKEN": "", "PATH": "/usr/bin"}, clear=True
    ):
        blank = build_workspace_env(tmp_path)
    assert "GH_TOKEN" not in blank


@pytest.mark.parametrize(
    "sensitive_key",
    [
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_APIKEY",
        "MY_SECRET",
        "DB_PASSWORD",
        "DB_PASSWD",
        "GCP_CREDENTIAL",
        "AWS_SECRET_ACCESS_KEY",
        "SSH_PRIVATE_KEY",
        "ACCESS_KEY_ID",
    ],
)
def test_build_workspace_env_sensitive_pattern_stripping(
    tmp_path: Path, sensitive_key: str
) -> None:
    mock_env = {
        sensitive_key: "host-secret-value",
        "USER": "developer",
        "PATH": "/usr/bin",
    }

    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(tmp_path)

    assert sensitive_key not in env
    assert env.get("USER") == "developer"


def test_build_workspace_env_keep_env_override(tmp_path: Path) -> None:
    mock_env = {
        "PYTHONPATH": "/opt/custom_python",
        "OPENAI_API_KEY": "sk-host",
        "GITHUB_TOKEN": "gh-host",
        "PATH": "/usr/bin",
    }

    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(tmp_path, keep_env=["PYTHONPATH", "OPENAI_API_KEY"])

    assert env.get("PYTHONPATH") == "/opt/custom_python"
    assert env.get("OPENAI_API_KEY") == "sk-host"
    assert "GITHUB_TOKEN" not in env


def test_build_workspace_env_strip_overrides_keep(tmp_path: Path) -> None:
    mock_env = {
        "OPENAI_API_KEY": "sk-host",
        "NODE_OPTIONS": "--inspect",
        "PATH": "/usr/bin",
    }

    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(
            tmp_path,
            keep_env=["OPENAI_API_KEY", "NODE_OPTIONS"],
            strip_env=["OPENAI_API_KEY"],
        )

    assert "OPENAI_API_KEY" not in env
    assert env.get("NODE_OPTIONS") == "--inspect"


def test_build_workspace_env_custom_strip_and_extra_env(tmp_path: Path) -> None:
    mock_env = {
        "MY_SECRET_HOST_VAR": "secret",
        "NODE_OPTIONS": "--inspect",
        "PATH": "/usr/bin",
    }

    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(
            tmp_path,
            strip_env=["MY_SECRET_HOST_VAR"],
            extra_env={
                "TARGET_ENV": "production",
                "NODE_OPTIONS": "--max-old-space-size=4096",  # Explicit extra_env wins
            },
        )

    assert "MY_SECRET_HOST_VAR" not in env
    assert env.get("TARGET_ENV") == "production"
    # Explicit extra_env applied after default strip
    assert env.get("NODE_OPTIONS") == "--max-old-space-size=4096"


def test_build_workspace_env_injects_low_noise_and_ripgrep_defaults(
    tmp_path: Path,
) -> None:
    mock_env = {
        "TERM": "xterm-256color",
        "PAGER": "less",
        "PATH": "/usr/bin",
        "FORCE_COLOR": "1",
        "CLICOLOR_FORCE": "1",
    }
    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(tmp_path)

    assert env["NO_COLOR"] == "1"
    assert env["TERM"] == "dumb"
    assert env["CLICOLOR"] == "0"
    assert "FORCE_COLOR" not in env
    assert "CLICOLOR_FORCE" not in env
    assert env["GIT_PAGER"] == "cat"
    assert env["PAGER"] == "cat"
    assert env["UV_NO_PROGRESS"] == "1"
    assert env["PIP_PROGRESS_BAR"] == "off"
    assert env["npm_config_loglevel"] == "warn"
    assert env["PYTEST_ADDOPTS"] == "--tb=short --no-header"
    assert "-q" not in env["PYTEST_ADDOPTS"].split()

    rg_cfg_path = Path(env["RIPGREP_CONFIG_PATH"])
    assert rg_cfg_path.is_file()
    rg_content = rg_cfg_path.read_text(encoding="utf-8")
    assert "--max-columns=300" in rg_content
    assert "--glob=!*.lock" in rg_content
    assert "--glob=!.venv/*" in rg_content

    # extra_env overrides defaults and strip_env suppresses defaults
    with patch.dict("os.environ", mock_env, clear=True):
        overridden = build_workspace_env(
            tmp_path,
            extra_env={"PYTEST_ADDOPTS": "-vv", "NO_COLOR": "0"},
            strip_env=["RIPGREP_CONFIG_PATH"],
        )
    assert overridden["PYTEST_ADDOPTS"] == "-vv"
    assert overridden["NO_COLOR"] == "0"
    assert "RIPGREP_CONFIG_PATH" not in overridden


async def test_readonly_gh_shim_passes_factory_token(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text("#!/bin/sh\nprintf '%s' \"$GH_TOKEN\"\n", encoding="utf-8")
    fake_gh.chmod(0o755)

    mock_env = {
        "PATH": f"{fake_bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "GH_TOKEN": "human-token",
        "FACTORY_GH_TOKEN": "bot-token",
    }
    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(tmp_path, restrict_gh_writes=True)

    proc = await asyncio.create_subprocess_exec(
        "gh",
        "issue",
        "view",
        "1",
        cwd=str(tmp_path),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode("utf-8", errors="replace")
    assert stdout.decode("utf-8", errors="replace") == "bot-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("subcommand", ["token", "status", "login", "logout"])
async def test_readonly_gh_shim_blocks_auth_subcommands(
    tmp_path: Path, subcommand: str
) -> None:
    """The read-only gh shim rejects all `gh auth` subcommands."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_gh.chmod(0o755)

    mock_env = {
        "PATH": f"{fake_bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
    }
    with patch.dict("os.environ", mock_env, clear=True):
        env = build_workspace_env(tmp_path, restrict_gh_writes=True)

    proc = await asyncio.create_subprocess_exec(
        "gh",
        "auth",
        subcommand,
        cwd=str(tmp_path),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    assert proc.returncode == 1
    assert "disabled for agents" in stderr.decode("utf-8", errors="replace")

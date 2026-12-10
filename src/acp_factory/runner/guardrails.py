"""Security guardrails for ACP agent execution: workspace path containment and command filters."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

# Built-in patterns for catastrophic, unrecoverable, or unauthorized host operations.
# Modeled after the headless hard-block rules in coding-ai-resources/pi-extensions/bash-guard.
DANGEROUS_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(sudo|su|doas)\b", re.IGNORECASE),
        "Elevated privileges (sudo/su/doas) are strictly disallowed",
    ),
    (
        re.compile(
            r"\b(rm|rmdir|unlink)\b\s+.*-(?:[a-zA-Z]*r[a-zA-Z]*f|f[a-zA-Z]*r)\b",
            re.IGNORECASE,
        ),
        "Forced recursive deletion (rm -rf) is blocked",
    ),
    (
        re.compile(r"\b(rm|rmdir|unlink)\b\s+.*-[a-zA-Z]*r\b", re.IGNORECASE),
        "Recursive file deletion (rm -r) is blocked",
    ),
    (
        re.compile(
            r"\b(curl|wget)\b.*\|\s*(?:ba|z|da|a)?sh\b",
            re.IGNORECASE,
        ),
        "Piping remote scripts into a shell (curl/wget | sh) is blocked",
    ),
    (
        re.compile(
            r"\b(mkfs(?:\.[a-zA-Z0-9]+)?|newfs_[a-zA-Z0-9]+|wipefs|parted|fdisk|gdisk|sgdisk|cryptsetup)\b",
            re.IGNORECASE,
        ),
        "Filesystem/disk partition formatting commands are blocked",
    ),
    (
        re.compile(r"\bdd\b.*(?:of\s*=\s*/dev/|of=/dev/)", re.IGNORECASE),
        "Direct raw device overwrite (dd of=/dev/...) is blocked",
    ),
    (
        re.compile(r"\bgit\s+push\b", re.IGNORECASE),
        "Git push is reserved for human/orchestrator control and blocked for agents",
    ),
    (
        re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE),
        "Destructive git reset --hard is blocked",
    ),
    (
        re.compile(
            r"\bgit\s+clean\s+.*-(?:[a-zA-Z]*f[a-zA-Z]*|force)\b",
            re.IGNORECASE,
        ),
        "Forced git clean is blocked",
    ),
    (
        re.compile(
            r"\b(shutdown|reboot|poweroff|init\s+0)\b",
            re.IGNORECASE,
        ),
        "System shutdown or reboot commands are blocked",
    ),
    (
        re.compile(
            r"(?:>|>>)\s*(?:/dev/sd[a-z]|/dev/nvme|/etc/|/boot/|/root/|~?/\.ssh/|~?/\.aws/|~?/\.gnupg/|~?/\.config/gh/|~?/\.config/gcloud/)",
            re.IGNORECASE,
        ),
        "Output redirection targeting system or sensitive host credential paths is blocked",
    ),
    (
        re.compile(r"\bgh\s+auth\b", re.IGNORECASE),
        "GitHub auth commands (gh auth) are blocked for agents",
    ),
]

SENSITIVE_HOST_PATHS: list[re.Pattern[str]] = [
    re.compile(
        r"(?:/etc/(?:shadow|passwd|sudoers)|~?/\.(?:ssh|aws|gnupg|kube|docker/config\.json|config/gh|config/gcloud))",
        re.IGNORECASE,
    ),
]

_RUN_ARTIFACTS_CMD_RE = re.compile(
    r"(?:^|[\s/'\"=])\.factory/(?:runs(?:/|\b)|latest-(?:report|build-notes)\.md\b)",
    re.IGNORECASE,
)

_SAFE_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})

# Generated lockfiles are derived artifacts: agents should inspect the manifest
# that declares dependencies instead of dumping the resolved lock graph.
GENERATED_LOCKFILE_MANIFESTS: dict[str, str] = {
    "uv.lock": "pyproject.toml",
    "poetry.lock": "pyproject.toml",
    "package-lock.json": "package.json",
    "pnpm-lock.yaml": "package.json",
    "yarn.lock": "package.json",
    "Cargo.lock": "Cargo.toml",
}

# Pure cache/vendor directories whose contents are never useful source context.
# `.venv` is intentionally absent so agents can inspect installed dependencies.
NOISY_DIRECTORIES: frozenset[str] = frozenset(
    {
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".ty_cache",
        ".tox",
        ".nox",
    }
)

_FILE_DUMP_COMMANDS: frozenset[str] = frozenset({"cat", "head", "tail", "less", "more"})
_GREP_COMMANDS: frozenset[str] = frozenset({"grep", "egrep", "fgrep"})
_BROAD_FIND_ROOTS: frozenset[str] = frozenset({".", "./", "$PWD", "${PWD}"})
# Short/long grep options that consume a value. They must be skipped so a value
# such as `-r` passed to `-e` is not mistaken for recursive traversal.
_GREP_SHORT_OPTIONS_WITH_VALUE: frozenset[str] = frozenset(
    {"e", "f", "m", "A", "B", "C", "d", "D"}
)
_GREP_LONG_OPTIONS_WITH_VALUE: frozenset[str] = frozenset(
    {
        "--regexp",
        "--file",
        "--max-count",
        "--after-context",
        "--before-context",
        "--context",
        "--directories",
        "--devices",
        "--label",
        "--binary-files",
        "--exclude",
        "--exclude-from",
        "--exclude-dir",
        "--include",
    }
)


_ENV_FILE_CMD_RE = re.compile(
    r"(?:^|[\s/'\"=])\.env(?:\.(?!example\b|sample\b|template\b)[a-zA-Z0-9_.-]+)?(?=$|[\s'\";|&>])"
)

_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_NAME_RE = re.compile(r"(?:python|pythonw|pypy)\d*(?:\.\d+)*$")
_SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "ash", "ksh", "fish"})
_SHELL_CONTROL_CHARS = frozenset("|&;()")
_COMMAND_WRAPPERS = frozenset(
    {"eval", "command", "builtin", "time", "exec", "nice", "nohup", "xargs", "busybox"}
)
_WRAPPER_OPTIONS_WITH_VALUE: dict[str, frozenset[str]] = {
    "nice": frozenset({"-n", "--adjustment"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "exec": frozenset({"-a"}),
    "xargs": frozenset(
        {
            "-a",
            "--arg-file",
            "-d",
            "--delimiter",
            "-E",
            "--eof",
            "-I",
            "--replace",
            "-L",
            "--max-lines",
            "-n",
            "--max-args",
            "-P",
            "--max-procs",
            "-s",
            "--max-chars",
        }
    ),
}
_ENV_OPTIONS_WITH_VALUE = frozenset({"-u", "--unset", "-C", "--chdir"})
_ENV_OPTIONS_WITH_STRING = frozenset({"-S", "--split-string"})
_ENV_INLINE_STRING_PREFIXES = ("--unset=", "--chdir=", "--split-string=")
_UV_RUN_OPTIONS_WITH_VALUE = frozenset(
    {
        "-p",
        "--python",
        "-w",
        "--with",
        "--group",
        "--project",
        "--directory",
        "--env-file",
        "--extra",
        "--index",
        "--index-url",
        "--reinstall-package",
        "--resolution",
        "--prerelease",
        "--exclude-newer",
    }
)


def _is_assignment(arg: str) -> bool:
    """Return True for shell ``NAME=value`` environment assignments."""
    return _ASSIGNMENT_RE.match(arg) is not None


def _is_quote_noise(arg: str) -> bool:
    """Return True for fragments left behind by malformed or unbalanced quoting."""
    return bool(arg) and all(char in "'\"" for char in arg)


def _command_name(arg: str) -> str:
    """Return the lowercase basename of an executable argument."""
    return arg.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _environment_dump_reason(tool: str) -> str:
    return f"Environment-dumping command '{tool}' is blocked"


def _tokenize_command(cmd_str: str) -> list[str]:
    """Tokenize a shell command, falling back to whitespace splitting on bad quoting."""
    try:
        lexer = shlex.shlex(cmd_str, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except ValueError:
        return cmd_str.split()


def _is_redirection(arg: str) -> bool:
    """Return True for shell redirection operators such as ``>``, ``>>``, or ``2>&1``."""
    return (
        bool(arg)
        and any(char in "<>" for char in arg)
        and all(char in "<>&|" for char in arg)
    )


def _strip_redirections(tokens: Sequence[str]) -> list[str]:
    """Drop redirection operators and destinations so filenames are not read as commands."""
    cleaned: list[str] = []
    index = 0
    while index < len(tokens):
        arg = tokens[index]
        if (
            arg.isdigit()
            and index + 1 < len(tokens)
            and _is_redirection(tokens[index + 1])
        ):
            index += 2
        elif _is_redirection(arg):
            index += 1
        else:
            cleaned.append(arg)
            index += 1
            continue
        if index < len(tokens):
            index += 1
    return cleaned


def _is_shell_separator(arg: str) -> bool:
    """Return True for control operators, including process-substitution openers."""
    if not arg:
        return False
    if arg.endswith("<(") or arg.endswith(">("):
        return True
    return all(char in _SHELL_CONTROL_CHARS for char in arg)


def _iter_command_segments(tokens: Sequence[str]) -> list[list[str]]:
    """Split tokens into simple-command segments at shell control operators."""
    segments: list[list[str]] = []
    segment: list[str] = []
    for arg in tokens:
        if _is_shell_separator(arg):
            if segment:
                segments.append(segment)
                segment = []
            continue
        segment.append(arg)
    if segment:
        segments.append(segment)
    return segments


def _check_printenv_invocation(args: Sequence[str]) -> str | None:
    """Block ``printenv`` unless it queries specific variables."""
    variables = 0
    for arg in args:
        if arg in ("--help", "--version"):
            return None
        if arg == "--" or _is_quote_noise(arg):
            continue
        if arg.startswith("-") and arg != "-":
            continue
        variables += 1
    if variables == 0:
        return _environment_dump_reason("printenv")
    return None


def _check_export_invocation(args: Sequence[str]) -> str | None:
    """Block ``export``/``export -p`` forms that print the environment."""
    if any(arg in ("-p", "--print") for arg in args):
        return _environment_dump_reason("export")
    for arg in args:
        if arg == "--" or _is_quote_noise(arg):
            continue
        if arg.startswith("-") and arg != "-":
            continue
        return None
    return _environment_dump_reason("export")


def _python_code_dumps_environ(code: str) -> bool:
    """Return True when inline Python dumps ``os.environ``/``os.environb``.

    Single-variable reads via ``os.environ.get(...)`` or ``os.environ[...]`` are
    allowed, mirroring the permitted ``printenv USER`` query form. Malformed code
    falls back to a conservative substring check.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return "os.environ" in code

    module_aliases = {"os"}
    environ_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    module_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in ("environ", "environb"):
                    environ_names.add(alias.asname or alias.name)

    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if not (
                node.attr in ("environ", "environb")
                and isinstance(node.value, ast.Name)
                and node.value.id in module_aliases
            ):
                continue
        elif isinstance(node, ast.Name):
            if not (isinstance(node.ctx, ast.Load) and node.id in environ_names):
                continue
        else:
            continue
        parent = parents.get(node)
        if isinstance(parent, ast.Attribute) and parent.attr == "get":
            continue
        if isinstance(parent, ast.Subscript) and parent.value is node:
            continue
        return True
    return False


def _check_python_inline(tokens: Sequence[str], interpreter_index: int) -> str | None:
    """Block inline Python ``-c`` probes that dump ``os.environ``/``os.environb``."""
    index = interpreter_index + 1
    while index < len(tokens):
        arg = tokens[index]
        if arg == "-c":
            code = " ".join(tokens[index + 1 :])
            if _python_code_dumps_environ(code):
                return "Inline Python environment dump via 'os.environ' is blocked"
            return None
        if arg == "-m" or not arg.startswith("-"):
            return None
        if arg in ("-W", "-X"):
            index += 2
            continue
        index += 1
    return None


def _uv_python_index(tokens: Sequence[str], uv_index: int) -> int | None:
    """Return the token index of the Python interpreter passed to ``uv run``."""
    args = tokens[uv_index + 1 :]
    if not args or args[0] != "run":
        return None
    index = 1
    while index < len(args):
        arg = args[index]
        if arg in _UV_RUN_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        break
    if index < len(args) and _PYTHON_NAME_RE.fullmatch(_command_name(args[index])):
        return uv_index + 1 + index
    return None


def _split_command_text(cmd_str: str) -> list[list[str]]:
    """Tokenize a shell string into simple-command segments without redirections."""
    return _iter_command_segments(_strip_redirections(_tokenize_command(cmd_str)))


def _is_bundled_short_flag(arg: str, flag: str) -> bool:
    """Return True when *flag* is bundled in a short option cluster such as ``-lc``."""
    if not arg.startswith("-") or arg.startswith("--"):
        return False
    cluster = arg[1:]
    return bool(cluster) and cluster.isalpha() and flag in cluster


def _shell_wrapper_payload(args: Sequence[str]) -> str | None:
    """Return the command string passed to a shell wrapper's ``-c`` option."""
    for index, arg in enumerate(args):
        if _is_bundled_short_flag(arg, "c"):
            return args[index + 1] if index + 1 < len(args) else None
        if not arg.startswith("-"):
            return None
    return None


def _wrapper_payload_segments(name: str, args: Sequence[str]) -> list[list[str]] | None:
    """Return the simple commands wrapped by a shell keyword or prefix launcher."""
    if name == "eval":
        return _split_command_text(" ".join(args)) if args else None
    if name == "command":
        # ``-v``/``-V`` only resolve how a name would be interpreted.
        for index, arg in enumerate(args):
            if arg in ("-v", "-V"):
                return None
            if arg == "--":
                return [list(args[index + 1 :])] if index + 1 < len(args) else None
            if arg.startswith("-") and arg != "-":
                continue
            return [list(args[index:])]
        return None
    if name == "env":
        index = 0
        while index < len(args):
            arg = args[index]
            if _is_quote_noise(arg) or arg == "--":
                index += 1
                continue
            if arg in _ENV_OPTIONS_WITH_VALUE:
                index += 2
                continue
            if arg in _ENV_OPTIONS_WITH_STRING:
                if index + 1 >= len(args):
                    return None
                return _split_command_text(args[index + 1])
            if arg.startswith(_ENV_INLINE_STRING_PREFIXES):
                if arg.startswith("--split-string="):
                    return _split_command_text(arg.split("=", 1)[1])
                index += 1
                continue
            if (arg.startswith("-") and arg != "-") or _is_assignment(arg):
                index += 1
                continue
            return [list(args[index:])]
        return None

    options_with_value = _WRAPPER_OPTIONS_WITH_VALUE.get(name, frozenset())
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg in options_with_value:
            index += 2
            continue
        if arg.startswith("-") and arg != "-":
            index += 1
            continue
        break
    return [list(args[index:])] if index < len(args) else None


def _unwrap_command_segments(
    segments: Sequence[Sequence[str]], depth: int = 0
) -> list[list[str]]:
    """Return leaf simple commands after descending every wrapper prefix."""
    leaves: list[list[str]] = []
    for segment in segments:
        if depth > 6:
            continue
        index = 0
        while index < len(segment) and _is_assignment(segment[index]):
            index += 1
        if index >= len(segment):
            continue
        tokens = list(segment[index:])
        name = _command_name(tokens[0])
        args = tokens[1:]
        if name in _SHELL_WRAPPERS:
            payload = _shell_wrapper_payload(args)
            if payload is not None:
                leaves.extend(
                    _unwrap_command_segments(
                        _split_command_text(payload), depth=depth + 1
                    )
                )
            continue
        if name == "env" or name in _COMMAND_WRAPPERS:
            wrapped = _wrapper_payload_segments(name, args)
            if wrapped is not None:
                leaves.extend(_unwrap_command_segments(wrapped, depth=depth + 1))
            elif name == "env":
                # A bare ``env`` is itself a dump candidate, not a launcher.
                leaves.append(tokens)
            continue
        leaves.append(tokens)
    return leaves


def _iter_unwrapped_commands(cmd_str: str) -> list[list[str]]:
    """Return every leaf simple command in *cmd_str*, unwrapping shell prefixes."""
    return _unwrap_command_segments(_split_command_text(cmd_str))


def _check_env_dump_tokens(tokens: Sequence[str]) -> str | None:
    """Inspect one already-unwrapped simple command for environment dumping."""
    index = 0
    while index < len(tokens) and _is_assignment(tokens[index]):
        index += 1
    if index >= len(tokens):
        return None

    name = _command_name(tokens[index])
    args = tokens[index + 1 :]
    if name == "env":
        return _environment_dump_reason("env")
    if name == "printenv":
        return _check_printenv_invocation(args)
    if name == "export":
        return _check_export_invocation(args)
    if _PYTHON_NAME_RE.fullmatch(name):
        return _check_python_inline(tokens, index)
    if name == "uv":
        python_index = _uv_python_index(tokens, index)
        if python_index is not None:
            return _check_python_inline(tokens, python_index)
    return None


def _check_env_dump_command(cmd_str: str) -> str | None:
    """Return a denial reason when a command dumps the process environment."""
    for tokens in _iter_unwrapped_commands(cmd_str):
        reason = _check_env_dump_tokens(tokens)
        if reason:
            return reason
    return None


def _is_env_secret_path(target_resolved: Path) -> bool:
    """Return True if target_resolved is a .env secret file (excluding safe templates)."""
    name = target_resolved.name
    if name in _SAFE_ENV_TEMPLATES:
        return False
    return name == ".env" or name.startswith(".env.")


_SPILL_DIR_PREFIX = "acp-factory-spill-"


def _is_spill_path(target_resolved: Path) -> bool:
    """Return True if *target_resolved* is inside an ``acp-factory-spill-*`` temp dir.

    Only direct children of the system temp directory with that prefix qualify,
    so arbitrary temp paths and look-alike directories elsewhere stay blocked.
    """
    try:
        temp_root = Path(tempfile.gettempdir()).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    if not target_resolved.is_relative_to(temp_root):
        return False
    relative = target_resolved.relative_to(temp_root)
    return bool(relative.parts) and relative.parts[0].startswith(_SPILL_DIR_PREFIX)


_FACTORY_RUNS_DIR_CMD_RE = re.compile(r"\$\{?FACTORY_RUNS_DIR\}?", re.IGNORECASE)

# Default external runs bucket segment: ``$XDG_DATA_HOME/acp-factory/runs/<slug>-<hash>``.
_XDG_RUNS_BUCKET = "acp-factory/runs"


def _resolve_runs_dir(runs_dir: str | Path | None) -> Path | None:
    """Resolve a configured runs directory, treating blank values as unset."""
    if runs_dir is None or not str(runs_dir).strip():
        return None
    try:
        return Path(runs_dir).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def _command_references_runs_dir(cmd_str: str, runs_dir_resolved: Path) -> bool:
    """Return True if *cmd_str* names the resolved runs_dir or its default bucket."""
    if _FACTORY_RUNS_DIR_CMD_RE.search(cmd_str):
        return True
    if _XDG_RUNS_BUCKET in cmd_str:
        return True

    candidates = [str(runs_dir_resolved)]
    try:
        home_resolved = Path.home().resolve()
        if runs_dir_resolved.is_relative_to(home_resolved):
            candidates.append(f"~/{runs_dir_resolved.relative_to(home_resolved)}")
    except (OSError, RuntimeError):
        pass

    for candidate in candidates:
        for match in re.finditer(re.escape(candidate), cmd_str):
            preceding = cmd_str[match.start() - 1 : match.start()]
            following = cmd_str[match.end() : match.end() + 1]
            # A path-segment continuation means a sibling or parent directory
            # (e.g. ``runs-other`` or ``/mnt/home/u/runs`` for ``/home/u/runs``).
            if preceding and (preceding.isalnum() or preceding in "._-"):
                continue
            if following and (following.isalnum() or following in "._-"):
                continue
            return True
    return False


def _is_run_artifact_path(target_resolved: Path, ws_resolved: Path) -> bool:
    """Return True if target_resolved points inside .factory/runs or .factory/latest-* pointers."""
    factory_dir = ws_resolved / ".factory"
    runs_dir = factory_dir / "runs"
    if target_resolved == runs_dir or target_resolved.is_relative_to(runs_dir):
        return True
    return target_resolved in (
        factory_dir / "latest-report.md",
        factory_dir / "latest-build-notes.md",
    )


def _path_parts(path_text: str) -> tuple[str, ...]:
    """Return normalized path components without ``.`` or empty segments."""
    try:
        normalized = os.path.normpath(path_text)
    except (TypeError, ValueError):
        return ()
    return tuple(part for part in Path(normalized).parts if part not in ("", "."))


def _noisy_directory_in_parts(parts: Sequence[str]) -> str | None:
    """Return the first blocked cache/vendor directory component in *parts*."""
    for index, part in enumerate(parts):
        if part in NOISY_DIRECTORIES:
            return part
        if part == ".git" and "objects" in parts[index + 1 :]:
            return ".git/objects"
    return None


def _lockfile_reason(target: str, name: str) -> str:
    manifest = GENERATED_LOCKFILE_MANIFESTS[name]
    return (
        f"'{target}' is a generated lockfile ('{name}'); "
        f"read the manifest '{manifest}' instead"
    )


def _blocked_path_parts_match(
    parts: Sequence[str], blocked_path: str | Path
) -> str | None:
    """Return the matched blocked path entry when *parts* falls under it."""
    entry_text = str(blocked_path).strip()
    if not entry_text:
        return None
    entry_parts = _path_parts(entry_text)
    if not entry_parts:
        return None
    if str(blocked_path).startswith(("/", "~")):
        return entry_text if tuple(parts[: len(entry_parts)]) == entry_parts else None
    width = len(entry_parts)
    for start in range(len(parts) - width + 1):
        if tuple(parts[start : start + width]) == entry_parts:
            return entry_text
    return None


def _resolve_blocked_path(blocked_path: str | Path, ws_resolved: Path) -> Path | None:
    """Resolve a configured blocked path against the workspace, ignoring bad entries."""
    entry = Path(str(blocked_path).strip()).expanduser()
    if not entry.is_absolute():
        entry = ws_resolved / entry
    try:
        return entry.resolve()
    except (OSError, RuntimeError):
        return None


def _blocked_path_match(
    target_resolved: Path,
    ws_resolved: Path,
    blocked_paths: Sequence[str | Path] | None,
) -> str | None:
    """Return the configured blocked path entry containing *target_resolved*."""
    if not blocked_paths:
        return None
    for blocked in blocked_paths:
        if not str(blocked).strip():
            continue
        resolved = _resolve_blocked_path(blocked, ws_resolved)
        if resolved is None:
            continue
        if target_resolved == resolved or target_resolved.is_relative_to(resolved):
            return str(blocked).strip()
    return None


def _tool_available(injected: bool | None, *binaries: str) -> bool:
    """Resolve tool availability from an injected test value or ``PATH``."""
    if injected is not None:
        return injected
    return any(shutil.which(binary) for binary in binaries)


def _check_blocked_read_path(
    target_resolved: Path,
    ws_resolved: Path,
    blocked_paths: Sequence[str | Path] | None,
) -> str | None:
    """Return a denial reason for reads of lockfiles or noisy cache directories."""
    relative = target_resolved.relative_to(ws_resolved)
    parts = relative.parts
    if relative.name in GENERATED_LOCKFILE_MANIFESTS:
        return _lockfile_reason(str(relative), relative.name)
    noisy = _noisy_directory_in_parts(parts)
    if noisy is not None:
        return (
            f"'{relative}' is inside noisy cache/vendor directory '{noisy}', "
            "which is blocked by guardrails"
        )
    matched = _blocked_path_match(target_resolved, ws_resolved, blocked_paths)
    if matched is not None:
        return (
            f"'{relative}' matches configured blocked path '{matched}' "
            "from blocked_paths"
        )
    return None


def _dump_target_reason(
    target: str, blocked_paths: Sequence[str | Path] | None
) -> str | None:
    """Return a denial reason for a path passed to a file-dump command."""
    parts = _path_parts(target)
    if not parts:
        return None
    name = parts[-1]
    if name in GENERATED_LOCKFILE_MANIFESTS:
        return _lockfile_reason(target, name)
    noisy = _noisy_directory_in_parts(parts)
    if noisy is not None:
        return (
            f"'{target}' is inside noisy cache/vendor directory '{noisy}', "
            "which is blocked by guardrails"
        )
    for blocked in blocked_paths or []:
        matched = _blocked_path_parts_match(parts, blocked)
        if matched is not None:
            return (
                f"'{target}' matches configured blocked path '{matched}' "
                "from blocked_paths"
            )
    return None


def _check_dump_command(
    command: str, args: Sequence[str], blocked_paths: Sequence[str | Path] | None
) -> str | None:
    """Check paths passed to a file-dump command such as ``cat`` or ``head``."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            continue
        if arg.startswith("-") and arg != "-":
            index += 1
            continue
        reason = _dump_target_reason(arg, blocked_paths)
        if reason is not None:
            return f"File-dump command '{command}' is blocked: {reason}"
        index += 1
    return None


def _is_recursive_grep(args: Sequence[str]) -> bool:
    """Return True when grep arguments request recursive traversal."""
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            break
        if not arg.startswith("-") or arg == "-":
            continue
        if arg.startswith("--"):
            name, separator, value = arg.partition("=")
            if name in ("--recursive", "--dereference-recursive"):
                return True
            if name == "--directories":
                directories = (
                    value if separator else (args[index] if index < len(args) else "")
                )
                if directories == "recurse":
                    return True
                if not separator:
                    index += 1
            elif name in _GREP_LONG_OPTIONS_WITH_VALUE and not separator:
                index += 1
            continue

        # Short option clusters: consume the value of options such as ``-e`` so a
        # pattern/value that happens to be ``-r`` is not mistaken for recursion.
        position = 0
        short = arg[1:]
        while position < len(short):
            option = short[position]
            if option in _GREP_SHORT_OPTIONS_WITH_VALUE:
                value = short[position + 1 :]
                if not value and index < len(args):
                    value = args[index]
                    index += 1
                if option == "d" and value == "recurse":
                    return True
                break
            if option in "rR":
                return True
            position += 1
    return False


def _find_maxdepth(args: Sequence[str]) -> int | None:
    """Return a valid ``-maxdepth`` value, or None when absent or malformed."""
    for index, arg in enumerate(args):
        value: str | None = None
        if arg == "-maxdepth" and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith("-maxdepth="):
            value = arg.split("=", 1)[1]
        if value is None:
            continue
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _workspace_search_roots(workspace: str | Path | None) -> set[Path]:
    """Return resolved roots that represent workspace-wide ``find`` targets."""
    roots: set[Path] = set()
    for raw in (workspace, Path.cwd()):
        if raw is None:
            continue
        try:
            roots.add(Path(raw).expanduser().resolve())
        except (OSError, RuntimeError):
            continue
    return roots


def _is_broad_find(args: Sequence[str], workspace: str | Path | None = None) -> bool:
    """Return True for workspace-wide ``find`` invocations without a shallow bound."""
    if any(arg in ("--help", "--version") for arg in args):
        return False
    index = 0
    while index < len(args) and args[index] in ("-L", "-H", "-P"):
        index += 1
    roots: list[str] = []
    while index < len(args) and not args[index].startswith("-"):
        roots.append(args[index])
        index += 1

    maxdepth = _find_maxdepth(args)
    if maxdepth is not None and maxdepth <= 1:
        return False
    if not roots:
        return True

    search_roots = _workspace_search_roots(workspace)
    for root in roots:
        if os.path.normpath(root) in _BROAD_FIND_ROOTS:
            return True
        if not Path(root).is_absolute():
            continue
        try:
            if Path(root).expanduser().resolve() in search_roots:
                return True
        except (OSError, RuntimeError):
            continue
    return False


def _check_resource_tokens(
    tokens: Sequence[str],
    *,
    blocked_paths: Sequence[str | Path] | None,
    rg_available: bool,
    fd_available: bool,
    workspace: str | Path | None,
) -> str | None:
    """Inspect one already-unwrapped simple command for blocked resource access."""
    index = 0
    while index < len(tokens) and _is_assignment(tokens[index]):
        index += 1
    if index >= len(tokens):
        return None

    name = _command_name(tokens[index])
    args = tokens[index + 1 :]

    if name in _FILE_DUMP_COMMANDS:
        return _check_dump_command(name, args, blocked_paths)
    if name in _GREP_COMMANDS:
        if rg_available and _is_recursive_grep(args):
            return (
                "Recursive grep is blocked when 'rg' is available; "
                "use 'rg' instead for gitignore-aware searches"
            )
        return None
    if name == "find" and fd_available and _is_broad_find(args, workspace):
        return (
            "Broad find is blocked when 'fd' is available; "
            "use 'fd' instead for gitignore-aware searches"
        )
    return None


def _check_resource_command(
    cmd_str: str,
    *,
    blocked_paths: Sequence[str | Path] | None,
    rg_available: bool,
    fd_available: bool,
    workspace: str | Path | None = None,
) -> str | None:
    """Inspect every unwrapped command for blocked dumps and unbounded searches."""
    for tokens in _iter_unwrapped_commands(cmd_str):
        reason = _check_resource_tokens(
            tokens,
            blocked_paths=blocked_paths,
            rg_available=rg_available,
            fd_available=fd_available,
            workspace=workspace,
        )
        if reason:
            return reason
    return None


def is_path_contained(
    target_path: str | Path,
    workspace: str | Path,
    *,
    allowed_paths: list[str | Path] | None = None,
    blocked_paths: list[str | Path] | None = None,
    is_read: bool = False,
    resources_dir: str | Path | None = None,
    resource_dirs: Sequence[str | Path] | None = None,
    deny_runs: bool = False,
    allow_runs: bool = False,
    runs_dir: str | Path | None = None,
) -> tuple[bool, str | None]:
    """Verify that a target file path is contained within the workspace or explicitly permitted paths."""
    if not target_path:
        return True, None

    ws_resolved = Path(workspace).expanduser().resolve()
    target_str = str(target_path).strip()
    if not target_str:
        return True, None

    target = Path(target_str).expanduser()
    if not target.is_absolute():
        target = ws_resolved / target

    try:
        target_resolved = target.resolve()
    except (OSError, RuntimeError) as exc:
        return False, f"Invalid target path '{target_path}': {exc}"

    if _is_env_secret_path(target_resolved):
        return (
            False,
            f"Target path '{target_path}' references a '.env' file, which is blocked by guardrails",
        )

    # Spill files from truncated check output are read-only accessible so agents
    # can inspect omitted lines without exposing all of the system temp dir.
    if is_read and _is_spill_path(target_resolved):
        return True, None

    # Run artifacts must be isolated before the workspace and allowlist checks so a
    # runs_dir nested inside either boundary is still restricted.
    runs_dir_resolved = _resolve_runs_dir(runs_dir)
    if runs_dir_resolved is not None and (
        target_resolved == runs_dir_resolved
        or target_resolved.is_relative_to(runs_dir_resolved)
    ):
        if deny_runs:
            return (
                False,
                f"Target path '{target_path}' references run artifacts directory "
                f"'{runs_dir_resolved}', which is restricted for this stage",
            )
        if is_read and allow_runs:
            return True, None

    # 1. Target is inside current workspace
    if target_resolved == ws_resolved or target_resolved.is_relative_to(ws_resolved):
        if deny_runs and _is_run_artifact_path(target_resolved, ws_resolved):
            return (
                False,
                f"Target path '{target_path}' references '.factory/runs' or run artifacts, which are restricted for this stage",
            )
        if is_read:
            blocked_reason = _check_blocked_read_path(
                target_resolved, ws_resolved, blocked_paths
            )
            if blocked_reason is not None:
                return (
                    False,
                    f"Target path '{target_path}' is blocked by guardrails: {blocked_reason}",
                )
        else:
            matched = _blocked_path_match(target_resolved, ws_resolved, blocked_paths)
            if matched is not None:
                return (
                    False,
                    f"Target path '{target_path}' matches configured blocked path '{matched}' from blocked_paths",
                )
        return True, None

    # 2. Reading from external or bundled resources catalogs (e.g. skills, instructions, or prompts)
    if is_read:
        from ..resources import get_bundled_resources_dir

        read_roots: list[str | Path] = []
        if resources_dir:
            read_roots.append(resources_dir)
        if resource_dirs:
            read_roots.extend(resource_dirs)
        read_roots.append(get_bundled_resources_dir())

        for raw_root in read_roots:
            res_resolved = Path(raw_root).expanduser().resolve()
            if target_resolved == res_resolved or target_resolved.is_relative_to(
                res_resolved
            ):
                return True, None

    # 3. Explicitly allowed paths from configuration
    if allowed_paths:
        for allowed in allowed_paths:
            allowed_res = Path(allowed).expanduser().resolve()
            if target_resolved == allowed_res or target_resolved.is_relative_to(
                allowed_res
            ):
                return True, None

    return False, f"Target path '{target_path}' escapes workspace '{workspace}'"


def is_command_safe(
    command: str,
    *,
    custom_denied: list[str] | None = None,
    blocked_paths: list[str | Path] | None = None,
    deny_runs: bool = False,
    runs_dir: str | Path | None = None,
    rg_available: bool | None = None,
    fd_available: bool | None = None,
    workspace: str | Path | None = None,
) -> tuple[bool, str | None]:
    """Verify that a shell command does not match dangerous or unauthorized patterns."""
    cmd_str = command.strip()
    if not cmd_str:
        return True, None

    if deny_runs and _RUN_ARTIFACTS_CMD_RE.search(cmd_str):
        return (
            False,
            f"Command references '.factory/runs' or run artifacts, which are restricted for this stage: '{cmd_str}'",
        )

    runs_dir_resolved = _resolve_runs_dir(runs_dir)
    if (
        deny_runs
        and runs_dir_resolved is not None
        and _command_references_runs_dir(cmd_str, runs_dir_resolved)
    ):
        return (
            False,
            f"Command references run artifacts directory '{runs_dir_resolved}', which is restricted for this stage: '{cmd_str}'",
        )

    if _ENV_FILE_CMD_RE.search(cmd_str):
        return (
            False,
            f"Command targets a '.env' file, which is blocked by guardrails: '{cmd_str}'",
        )

    for pattern, reason in DANGEROUS_COMMAND_PATTERNS:
        if pattern.search(cmd_str):
            return False, f"Command blocked by guardrail: {reason} ('{cmd_str}')"

    for pattern in SENSITIVE_HOST_PATHS:
        if pattern.search(cmd_str):
            return False, f"Command targets sensitive host path: '{cmd_str}'"

    env_dump_reason = _check_env_dump_command(cmd_str)
    if env_dump_reason:
        return False, f"Command blocked by guardrail: {env_dump_reason} ('{cmd_str}')"

    resource_reason = _check_resource_command(
        cmd_str,
        blocked_paths=blocked_paths,
        rg_available=_tool_available(rg_available, "rg"),
        fd_available=_tool_available(fd_available, "fd", "fdfind"),
        workspace=workspace,
    )
    if resource_reason:
        return False, f"Command blocked by guardrail: {resource_reason} ('{cmd_str}')"

    if custom_denied:
        for denied in custom_denied:
            denied_clean = denied.strip()
            if denied_clean and denied_clean.lower() in cmd_str.lower():
                return (
                    False,
                    f"Command matched custom denied pattern '{denied_clean}': '{cmd_str}'",
                )

    return True, None


_READ_ONLY_GIT_SUBCOMMANDS = frozenset(
    {
        "blame",
        "diff",
        "log",
        "ls-files",
        "merge-base",
        "rev-parse",
        "shortlog",
        "show",
        "status",
    }
)
_READ_ONLY_GIT_GLOBAL_FLAGS = frozenset({"--no-pager", "-P"})
_READ_ONLY_GH_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "issue": frozenset({"list", "view"}),
    "pr": frozenset({"checks", "diff", "list", "status", "view"}),
}
_READ_ONLY_PIPE_FILTERS = frozenset({"cut", "head", "sort", "tail", "tr", "uniq", "wc"})
_READ_ONLY_EXTRA_MUTATING_FLAGS = frozenset(
    {
        "--exec",
        "--exec-batch",
        "--fix",
        "--fix-only",
        "--in-place",
        "--inplace",
        "--output",
        "--unsafe-fixes",
        "--write",
    }
)
_READ_ONLY_FORBIDDEN_EXTRA_HEAD_RE = re.compile(
    r"^(?:"
    r"(?:a|ba|c|da|fi|k|tc|z)?sh|"
    r"python(?:\d+(?:\.\d+)*)?|pypy(?:\d+(?:\.\d+)*)?|"
    r"php(?:\d+(?:\.\d+)*)?|lua(?:\d+(?:\.\d+)*)?|julia|node|deno|bun|ruby|perl|"
    r"awk|gawk|mawk|sed|tee|env|eval|exec|command|xargs|busybox|"
    r"nohup|timeout|nice|setsid|docker|podman|"
    r"git|rm|rmdir|mv|cp|dd|chmod|chown|touch|mkdir|ln|install|curl|wget"
    r")$",
    re.IGNORECASE,
)


def _is_forbidden_extra_head(token: str) -> bool:
    """Return True when ``token`` names an interpreter, wrapper, or mutating binary."""
    return bool(_READ_ONLY_FORBIDDEN_EXTRA_HEAD_RE.match(_command_name(token)))


DEFAULT_READ_ONLY_PROMPT_COMMANDS: tuple[str, ...] = (
    "git diff / log / status / show / rev-parse / merge-base / ls-files / blame",
    "rg",
    "fd",
    "jq",
    "yq (without -i/--inplace)",
    "gh issue list|view",
    "gh pr list|view|diff|checks|status",
    "just --list / --summary / --show",
    "pipe filters: head, tail, wc, sort, uniq, cut, tr",
)


def format_read_only_allowlist_for_prompt(
    extra_allowed: Sequence[str] | None = None,
) -> list[str]:
    """Return the human-readable list of allowed read-only commands for prompt injection."""
    items = list(DEFAULT_READ_ONLY_PROMPT_COMMANDS)
    if extra_allowed:
        for entry in extra_allowed:
            cleaned = entry.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _contains_unsafe_read_only_syntax(cmd_str: str) -> str | None:
    """Reject unquoted command substitution, newlines, and non-pipe control operators."""
    in_single = False
    in_double = False
    escaped = False
    length = len(cmd_str)
    index = 0

    while index < length:
        ch = cmd_str[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            index += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            index += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            index += 1
            continue

        if not in_single:
            if ch in ("\n", "\r"):
                return "multiline shell commands are blocked in read-only mode"
            if ch == "`":
                return "backtick command substitution is blocked in read-only mode"
            if ch == "$" and index + 1 < length and cmd_str[index + 1] == "(":
                return "command substitution '$(' is blocked in read-only mode"
            if (
                not in_double
                and ch in ("<", ">")
                and index + 1 < length
                and cmd_str[index + 1] == "("
            ):
                return "process substitution is blocked in read-only mode"

        index += 1

    if in_single or in_double or escaped:
        return "unterminated quote or escape in shell command"
    return None


def _split_read_only_pipeline(
    cmd_str: str,
) -> tuple[list[list[str]] | None, str | None]:
    """Tokenize a read-only command into pipeline segments, rejecting unsafe operators."""
    syntax_err = _contains_unsafe_read_only_syntax(cmd_str)
    if syntax_err is not None:
        return None, syntax_err

    try:
        lexer = shlex.shlex(cmd_str, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return None, "unparseable shell quoting in read-only mode"

    if not tokens:
        return None, "empty command"

    segments: list[list[str]] = []
    current: list[str] = []
    index = 0
    while index < len(tokens):
        tok = tokens[index]
        # Allow harmless stderr discard / merge: `2>/dev/null` and `2>&1`.
        if (
            tok == "2"
            and index + 2 < len(tokens)
            and (
                (tokens[index + 1] == ">" and tokens[index + 2] == "/dev/null")
                or (tokens[index + 1] == ">&" and tokens[index + 2] == "1")
            )
        ):
            index += 3
            continue

        if tok == "|":
            if not current:
                return None, "empty pipeline segment"
            segments.append(current)
            current = []
            index += 1
            continue

        if _is_redirection(tok) or tok in ("<", ">"):
            return None, f"shell redirection '{tok}' is blocked in read-only mode"

        if _is_shell_separator(tok):
            return (
                None,
                f"shell operator '{tok}' is blocked in read-only mode (only '|' pipes are allowed)",
            )

        current.append(tok)
        index += 1

    if not current:
        return None, "trailing pipe operator"
    segments.append(current)
    return segments, None


def _flag_matches_mutating(arg: str, blocked_flags: frozenset[str]) -> bool:
    """Return True when ``arg`` matches any flag in ``blocked_flags`` (including ``--flag=val``)."""
    if arg in blocked_flags:
        return True
    if arg.startswith("--") and "=" in arg:
        return arg.split("=", 1)[0] in blocked_flags
    return False


def _short_flag_with_attached_arg(arg: str, flag_char: str) -> bool:
    """Return True for ``-f``, attached ``-fVALUE``, or bundled ``-abcf`` / ``-abcfVALUE``."""
    if not arg.startswith("-") or arg.startswith("--") or len(arg) < 2:
        return False
    return flag_char in arg[1:]


def _is_valid_extra_read_only_prefix(prefix: Sequence[str]) -> bool:
    """Return True when ``prefix`` is a narrowed, non-interpreter read-only prefix.

    Rejects path-qualified executables, shell/script interpreters, mutating
    binaries (e.g. ``git``, ``rm``), bare ``uv run`` without a target tool, and
    single-token prefixes so extra allowlist entries cannot silently widen
    built-in restrictions or grant arbitrary code execution.
    """
    if len(prefix) < 2:
        return False
    raw_head = prefix[0]
    if "/" in raw_head or "\\" in raw_head:
        return False
    if _is_forbidden_extra_head(raw_head):
        return False
    # Require at least one non-flag narrowing argument (e.g. subcommand or recipe).
    if not any(tok and not tok.startswith("-") for tok in prefix[1:]):
        return False
    head = raw_head.lower()
    if head == "uv":
        # `uv run` must name a specific non-interpreter tool (not bare `uv run`).
        non_flags = [tok for tok in prefix[1:] if tok and not tok.startswith("-")]
        if non_flags and non_flags[0] == "run" and len(non_flags) < 2:
            return False
        for tok in prefix[1:]:
            if _is_forbidden_extra_head(tok):
                return False
    return True


def _segment_matches_builtin_read_only(
    segment: Sequence[str],
) -> tuple[bool, str | None]:
    """Return (allowed, reason) for a single pipeline segment against built-in read-only rules."""
    if not segment:
        return False, "empty command segment"
    if _is_assignment(segment[0]):
        return False, "environment variable assignments are blocked in read-only mode"
    if "/" in segment[0] or "\\" in segment[0]:
        return (
            False,
            f"path-qualified executable '{segment[0]}' is blocked in read-only mode",
        )

    cmd = segment[0]
    args = list(segment[1:])

    if cmd == "git":
        idx = 0
        while idx < len(args) and args[idx].startswith("-"):
            if args[idx] in _READ_ONLY_GIT_GLOBAL_FLAGS:
                idx += 1
                continue
            return (
                False,
                f"git global option '{args[idx]}' is blocked in read-only mode",
            )
        if idx >= len(args):
            return False, "git requires an explicit read-only subcommand"
        subcmd = args[idx]
        if subcmd not in _READ_ONLY_GIT_SUBCOMMANDS:
            return False, f"git subcommand '{subcmd}' is not in the read-only allowlist"
        sub_args = args[idx + 1 :]
        for arg in sub_args:
            if _flag_matches_mutating(
                arg, frozenset({"--output", "--ext-diff", "--textconv"})
            ):
                return (
                    False,
                    f"git {subcmd} option '{arg}' is blocked in read-only mode",
                )
        return True, None

    if cmd == "rg":
        for arg in args:
            if _flag_matches_mutating(arg, frozenset({"--pre", "--pre-glob"})):
                return False, f"rg option '{arg}' is blocked in read-only mode"
        return True, None

    if cmd in ("fd", "fdfind"):
        for arg in args:
            if (
                _flag_matches_mutating(arg, frozenset({"--exec", "--exec-batch"}))
                or _short_flag_with_attached_arg(arg, "x")
                or _short_flag_with_attached_arg(arg, "X")
            ):
                return False, f"{cmd} option '{arg}' is blocked in read-only mode"
        return True, None

    if cmd == "jq":
        return True, None

    if cmd == "yq":
        for arg in args:
            if _flag_matches_mutating(
                arg, frozenset({"--inplace", "--in-place"})
            ) or _short_flag_with_attached_arg(arg, "i"):
                return False, f"yq in-place flag '{arg}' is blocked in read-only mode"
        return True, None

    if cmd == "gh":
        if len(args) < 2:
            return False, "gh requires a read-only subcommand (e.g. 'gh issue view')"
        allowed_actions = _READ_ONLY_GH_SUBCOMMANDS.get(args[0])
        if allowed_actions is None or args[1] not in allowed_actions:
            return (
                False,
                f"gh subcommand '{args[0]} {args[1]}' is not in the read-only allowlist",
            )
        for arg in args[2:]:
            if _flag_matches_mutating(
                arg, frozenset({"--repo"})
            ) or _short_flag_with_attached_arg(arg, "R"):
                return (
                    False,
                    f"gh cross-repo option '{arg}' is blocked in read-only mode",
                )
        return True, None

    if cmd == "just":
        if args in (["--list"], ["-l"], ["--summary"]) or (
            len(args) == 2
            and args[0] in ("--list", "-l", "--summary")
            and args[1] == "--unsorted"
        ):
            return True, None
        if len(args) == 2 and args[0] == "--show" and not args[1].startswith("-"):
            return True, None
        return (
            False,
            "just only permits read-only introspection (--list, -l, --summary, --show <recipe>) by default",
        )

    if cmd in _READ_ONLY_PIPE_FILTERS:
        if cmd == "sort":
            for arg in args:
                if (
                    _flag_matches_mutating(
                        arg,
                        frozenset(
                            {
                                "--compress-program",
                                "--files0-from",
                                "--output",
                                "--temporary-directory",
                            }
                        ),
                    )
                    or _short_flag_with_attached_arg(arg, "o")
                    or _short_flag_with_attached_arg(arg, "T")
                ):
                    return (
                        False,
                        f"sort option '{arg}' is blocked in read-only mode",
                    )
        return True, None

    return False, f"command '{cmd}' is not in the read-only allowlist"


def _segment_matches_extra_read_only(
    segment: Sequence[str], extra_prefixes: Sequence[list[str]]
) -> tuple[bool, str | None]:
    """Match ``segment`` against configured ``read_only_allow_commands`` prefixes."""
    if not segment or _is_assignment(segment[0]):
        return False, None
    if "/" in segment[0] or "\\" in segment[0]:
        return False, None
    seg_head = segment[0]

    for prefix in extra_prefixes:
        if not _is_valid_extra_read_only_prefix(prefix) or len(segment) < len(prefix):
            continue
        if seg_head != prefix[0]:
            continue
        if list(segment[1 : len(prefix)]) != prefix[1:]:
            continue
        trailing = segment[len(prefix) :]
        for arg in trailing:
            if arg == "--":
                return (
                    False,
                    f"argument separator '--' is blocked in read-only mode for '{' '.join(prefix)}'",
                )
            if seg_head.lower() == "uv" and _is_forbidden_extra_head(arg):
                return (
                    False,
                    f"forbidden command '{arg}' is blocked in read-only mode for '{' '.join(prefix)}'",
                )
            if arg not in prefix and _flag_matches_mutating(
                arg, _READ_ONLY_EXTRA_MUTATING_FLAGS
            ):
                return (
                    False,
                    f"mutating flag '{arg}' is blocked in read-only mode for '{' '.join(prefix)}'",
                )
        return True, None
    return False, None


def is_read_only_command_allowed(
    cmd_str: str,
    *,
    extra_allowed: Sequence[str] | None = None,
) -> tuple[bool, str | None]:
    """Return ``(True, None)`` only when every pipeline segment is read-only allowed.

    Fails closed on any unknown command, redirection, command substitution,
    non-pipe shell control operator, or mutating flag.
    """
    if not cmd_str or not cmd_str.strip():
        return False, "Empty command is blocked in read-only mode"

    segments, split_err = _split_read_only_pipeline(cmd_str)
    if split_err is not None or segments is None:
        return (
            False,
            f"Read-only guardrail denied command ({split_err}): '{cmd_str}'",
        )

    extra_prefixes: list[list[str]] = []
    if extra_allowed:
        for entry in extra_allowed:
            cleaned = entry.strip()
            if not cleaned:
                continue
            try:
                parsed = shlex.split(cleaned)
            except ValueError:
                continue
            if parsed:
                extra_prefixes.append(parsed)

    for segment in segments:
        allowed, builtin_reason = _segment_matches_builtin_read_only(segment)
        if allowed:
            continue
        extra_ok, extra_reason = _segment_matches_extra_read_only(
            segment, extra_prefixes
        )
        if extra_ok:
            continue
        reason = extra_reason or builtin_reason or "command not in read-only allowlist"
        return False, f"Read-only guardrail denied command ({reason}): '{cmd_str}'"

    return True, None


def _parse_env_json_list(env_var: str) -> list[str]:
    """Parse a JSON list from *env_var*, warning to stderr if invalid."""
    raw = os.environ.get(env_var, "")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(
            f"guardrails: ignoring invalid JSON in {env_var}: {exc}",
            file=sys.stderr,
        )
        return []
    if not isinstance(parsed, list):
        print(
            f"guardrails: ignoring non-list value in {env_var}",
            file=sys.stderr,
        )
        return []
    return [str(item) for item in parsed]


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint invoked by acpterm permission hook."""
    parser = argparse.ArgumentParser(
        description="acp-factory permission hook guardrails"
    )
    parser.add_argument(
        "--resources-dir",
        action="append",
        default=[],
        help="Path to external resources dir (repeatable)",
    )
    parser.add_argument(
        "--allow-path", action="append", default=[], help="Allowed external path"
    )
    parser.add_argument(
        "--block-path",
        action="append",
        default=[],
        help="Workspace-relative path to block from reads and file dumps (repeatable)",
    )
    parser.add_argument(
        "--deny-cmd", action="append", default=[], help="Custom denied command pattern"
    )
    parser.add_argument(
        "--deny-runs",
        action="store_true",
        default=False,
        help="Block access to .factory/runs and .factory/latest-* run artifacts",
    )
    parser.add_argument(
        "--runs-dir",
        default=None,
        help="Resolved runs directory for stage isolation or read-only retro access",
    )
    parser.add_argument(
        "--allow-runs",
        action="store_true",
        default=False,
        help="Allow read-only access to --runs-dir (used by retro stage)",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=False,
        help="Enforce fail-closed read-only shell command allowlist on execute requests",
    )
    parser.add_argument(
        "--allow-read-only-cmd",
        action="append",
        default=[],
        help="Additional narrow read-only command prefix allowed in --read-only mode (repeatable)",
    )
    args = parser.parse_args(argv)

    kind = os.environ.get("ACPTERM_PERMISSION_KIND", "").strip().lower()
    title = os.environ.get("ACPTERM_PERMISSION_TITLE", "").strip()
    path = os.environ.get("ACPTERM_PERMISSION_PATH", "").strip()
    cwd = os.environ.get("ACPTERM_CWD", "").strip() or str(Path.cwd())
    res_dirs: list[str] = list(args.resources_dir)
    if not res_dirs:
        from ..resources.resolver import _parse_env_resource_dirs

        res_dirs.extend(_parse_env_resource_dirs())

    allowed_paths = [
        *args.allow_path,
        *_parse_env_json_list("FACTORY_GUARDRAILS_ALLOWED_PATHS"),
    ]
    blocked_paths = [
        *args.block_path,
        *_parse_env_json_list("FACTORY_GUARDRAILS_BLOCKED_PATHS"),
    ]
    custom_denied = [
        *args.deny_cmd,
        *_parse_env_json_list("FACTORY_GUARDRAILS_DENIED_COMMANDS"),
    ]
    read_only_allowed = [
        *args.allow_read_only_cmd,
        *_parse_env_json_list("FACTORY_GUARDRAILS_READ_ONLY_ALLOW_COMMANDS"),
    ]

    is_read = kind in ("read", "view")

    # 1. Path containment check
    if path:
        safe_path, path_reason = is_path_contained(
            path,
            cwd,
            allowed_paths=allowed_paths,
            blocked_paths=blocked_paths,
            is_read=is_read,
            resource_dirs=res_dirs,
            deny_runs=args.deny_runs,
            allow_runs=args.allow_runs,
            runs_dir=args.runs_dir,
        )
        if not safe_path:
            print(f"[guardrails] DENIED: {path_reason}", file=sys.stderr)
            sys.exit(1)

    # 2. Command safety check
    if kind in ("execute", "command", "bash") or (not kind and title):
        cmd_candidate = (
            path if kind in ("execute", "command", "bash") and path else title
        )
        safe_cmd, cmd_reason = is_command_safe(
            cmd_candidate,
            custom_denied=custom_denied,
            blocked_paths=blocked_paths,
            deny_runs=args.deny_runs,
            runs_dir=args.runs_dir,
            workspace=cwd,
        )
        if not safe_cmd:
            print(f"[guardrails] DENIED: {cmd_reason}", file=sys.stderr)
            sys.exit(1)
        if args.read_only:
            ro_ok, ro_reason = is_read_only_command_allowed(
                cmd_candidate,
                extra_allowed=read_only_allowed,
            )
            if not ro_ok:
                print(f"[guardrails] DENIED: {ro_reason}", file=sys.stderr)
                sys.exit(1)

    sys.exit(0)


if __name__ == "__main__":
    main()

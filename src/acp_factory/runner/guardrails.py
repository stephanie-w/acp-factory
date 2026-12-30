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
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GuardrailDecision:
    """Outcome of one guardrail evaluation.

    ``category`` names the rule that produced a denial so callers can attribute
    it and tailor configuration fix hints. ``is_nudge`` marks documented
    intentional redirects (lockfile dumps, ``grep``/``find`` alternatives) that
    agents can self-correct, distinguishing them from hard policy blocks.
    """

    allowed: bool
    reason: str | None = None
    category: str | None = None
    is_nudge: bool = False


def _allowed() -> GuardrailDecision:
    """Return an allow decision."""
    return GuardrailDecision(allowed=True)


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
_BROAD_SEARCH_ROOTS: frozenset[str] = frozenset({".", "./", "$PWD", "${PWD}"})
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


_FILE_OPERATION_KINDS = frozenset({"read", "view", "edit", "write", "delete", "move"})
_WRITE_OPERATION_KINDS = frozenset({"edit", "write", "delete", "move"})
_COMMAND_OPERATION_KINDS = frozenset({"execute", "command", "bash"})
_UNTYPED_PERMISSION_KINDS = frozenset({"", "unknown"})
_RAW_INPUT_PATH_KEYS = (
    "path",
    "file_path",
    "filePath",
    "target_path",
    "targetPath",
    "source_path",
    "sourcePath",
    "destination_path",
    "destinationPath",
    "old_path",
    "new_path",
    "oldPath",
    "newPath",
)
_RAW_INPUT_PATH_LIST_KEYS = ("paths", "files", "locations")
_RAW_INPUT_COMMAND_KEYS = ("command", "cmd")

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
    *,
    nudges: bool = True,
) -> GuardrailDecision:
    """Classify reads of lockfiles, noisy cache directories, or blocked paths."""
    relative = target_resolved.relative_to(ws_resolved)
    parts = relative.parts
    if nudges and relative.name in GENERATED_LOCKFILE_MANIFESTS:
        return GuardrailDecision(
            allowed=False,
            reason=_lockfile_reason(str(relative), relative.name),
            category="lockfile_redirect",
            is_nudge=True,
        )
    noisy = _noisy_directory_in_parts(parts)
    if noisy is not None:
        return GuardrailDecision(
            allowed=False,
            reason=(
                f"'{relative}' is inside noisy cache/vendor directory '{noisy}', "
                "which is blocked by guardrails"
            ),
            category="noisy_dir",
        )
    matched = _blocked_path_match(target_resolved, ws_resolved, blocked_paths)
    if matched is not None:
        return GuardrailDecision(
            allowed=False,
            reason=(
                f"'{relative}' matches configured blocked path '{matched}' "
                "from blocked_paths"
            ),
            category="blocked_path",
        )
    return _allowed()


def _dump_target_reason(
    target: str,
    blocked_paths: Sequence[str | Path] | None,
    *,
    nudges: bool = True,
) -> GuardrailDecision:
    """Classify a path passed to a file-dump command."""
    parts = _path_parts(target)
    if not parts:
        return _allowed()
    name = parts[-1]
    if nudges and name in GENERATED_LOCKFILE_MANIFESTS:
        return GuardrailDecision(
            allowed=False,
            reason=_lockfile_reason(target, name),
            category="lockfile_redirect",
            is_nudge=True,
        )
    noisy = _noisy_directory_in_parts(parts)
    if noisy is not None:
        return GuardrailDecision(
            allowed=False,
            reason=(
                f"'{target}' is inside noisy cache/vendor directory '{noisy}', "
                "which is blocked by guardrails"
            ),
            category="noisy_dir",
        )
    for blocked in blocked_paths or []:
        matched = _blocked_path_parts_match(parts, blocked)
        if matched is not None:
            return GuardrailDecision(
                allowed=False,
                reason=(
                    f"'{target}' matches configured blocked path '{matched}' "
                    "from blocked_paths"
                ),
                category="blocked_path",
            )
    return _allowed()


def _check_dump_command(
    command: str,
    args: Sequence[str],
    blocked_paths: Sequence[str | Path] | None,
    *,
    nudges: bool = True,
) -> GuardrailDecision:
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
        decision = _dump_target_reason(arg, blocked_paths, nudges=nudges)
        if not decision.allowed:
            return GuardrailDecision(
                allowed=False,
                reason=f"File-dump command '{command}' is blocked: {decision.reason}",
                category=decision.category,
                is_nudge=decision.is_nudge,
            )
        index += 1
    return _allowed()


def _is_broad_recursive_grep(
    args: Sequence[str], workspace: str | Path | None = None
) -> bool:
    """Return True for workspace-wide recursive ``grep`` invocations."""
    is_recursive = False
    has_explicit_pattern = False
    operands: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            operands.extend(args[index:])
            break
        if not arg.startswith("-") or arg == "-":
            operands.append(arg)
            continue
        if arg.startswith("--"):
            name, separator, value = arg.partition("=")
            if name in ("--recursive", "--dereference-recursive"):
                is_recursive = True
                continue
            if name == "--directories":
                directories = (
                    value if separator else (args[index] if index < len(args) else "")
                )
                if directories == "recurse":
                    is_recursive = True
                if not separator:
                    index += 1
            elif name in ("--regexp", "--file"):
                has_explicit_pattern = True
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
                    is_recursive = True
                if option in ("e", "f"):
                    has_explicit_pattern = True
                break
            if option in "rR":
                is_recursive = True
            position += 1
    if not is_recursive:
        return False
    targets = operands if has_explicit_pattern else operands[1:]
    return _targets_broad_root(targets, workspace)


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


def _targets_broad_root(targets: Sequence[str], workspace: str | Path | None) -> bool:
    """Return True when any search target is empty or resolves to a workspace root."""
    if not targets:
        return True
    search_roots = _workspace_search_roots(workspace)
    for target in targets:
        if os.path.normpath(target) in _BROAD_SEARCH_ROOTS:
            return True
        if not Path(target).is_absolute():
            continue
        try:
            if Path(target).expanduser().resolve() in search_roots:
                return True
        except (OSError, RuntimeError):
            continue
    return False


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
    return _targets_broad_root(roots, workspace)


def _check_resource_tokens(
    tokens: Sequence[str],
    *,
    blocked_paths: Sequence[str | Path] | None,
    rg_available: bool,
    fd_available: bool,
    workspace: str | Path | None,
    nudges: bool = True,
) -> GuardrailDecision:
    """Inspect one already-unwrapped simple command for blocked resource access."""
    index = 0
    while index < len(tokens) and _is_assignment(tokens[index]):
        index += 1
    if index >= len(tokens):
        return _allowed()

    name = _command_name(tokens[index])
    args = tokens[index + 1 :]

    if name in _FILE_DUMP_COMMANDS:
        return _check_dump_command(name, args, blocked_paths, nudges=nudges)
    if nudges and name in _GREP_COMMANDS:
        if rg_available and _is_broad_recursive_grep(args, workspace):
            return GuardrailDecision(
                allowed=False,
                reason=(
                    "Broad recursive grep is blocked when 'rg' is available; "
                    "use 'rg' instead for gitignore-aware searches"
                ),
                category="grep_redirect",
                is_nudge=True,
            )
        return _allowed()
    if nudges and name == "find" and fd_available and _is_broad_find(args, workspace):
        return GuardrailDecision(
            allowed=False,
            reason=(
                "Broad find is blocked when 'fd' is available; "
                "use 'fd' instead for gitignore-aware searches"
            ),
            category="find_redirect",
            is_nudge=True,
        )
    return _allowed()


def _check_resource_command(
    cmd_str: str,
    *,
    blocked_paths: Sequence[str | Path] | None,
    rg_available: bool,
    fd_available: bool,
    workspace: str | Path | None = None,
    nudges: bool = True,
) -> GuardrailDecision:
    """Inspect every unwrapped command for blocked dumps and unbounded searches."""
    for tokens in _iter_unwrapped_commands(cmd_str):
        decision = _check_resource_tokens(
            tokens,
            blocked_paths=blocked_paths,
            rg_available=rg_available,
            fd_available=fd_available,
            workspace=workspace,
            nudges=nudges,
        )
        if not decision.allowed:
            return decision
    return _allowed()


def _evaluate_path_containment(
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
    nudges: bool = True,
) -> GuardrailDecision:
    """Classify a target path against workspace, resource, and block rules."""
    if not target_path:
        return _allowed()

    ws_resolved = Path(workspace).expanduser().resolve()
    target_str = str(target_path).strip()
    if not target_str:
        return _allowed()

    target = Path(target_str).expanduser()
    if not target.is_absolute():
        target = ws_resolved / target

    try:
        target_resolved = target.resolve()
    except (OSError, RuntimeError) as exc:
        return GuardrailDecision(
            allowed=False,
            reason=f"Invalid target path '{target_path}': {exc}",
            category="missing_path",
        )

    if _is_env_secret_path(target_resolved):
        return GuardrailDecision(
            allowed=False,
            reason=(
                f"Target path '{target_path}' references a '.env' file, "
                "which is blocked by guardrails"
            ),
            category="env_secret",
        )

    # Spill files from truncated check output are read-only accessible so agents
    # can inspect omitted lines without exposing all of the system temp dir.
    if is_read and _is_spill_path(target_resolved):
        return _allowed()

    # Run artifacts must be isolated before the workspace and allowlist checks so a
    # runs_dir nested inside either boundary is still restricted.
    runs_dir_resolved = _resolve_runs_dir(runs_dir)
    if runs_dir_resolved is not None and (
        target_resolved == runs_dir_resolved
        or target_resolved.is_relative_to(runs_dir_resolved)
    ):
        if deny_runs:
            return GuardrailDecision(
                allowed=False,
                reason=(
                    f"Target path '{target_path}' references run artifacts directory "
                    f"'{runs_dir_resolved}', which is restricted for this stage"
                ),
                category="runs_dir",
            )
        if is_read and allow_runs:
            return _allowed()

    # 1. Target is inside current workspace
    if target_resolved == ws_resolved or target_resolved.is_relative_to(ws_resolved):
        if deny_runs and _is_run_artifact_path(target_resolved, ws_resolved):
            return GuardrailDecision(
                allowed=False,
                reason=(
                    f"Target path '{target_path}' references '.factory/runs' or run "
                    "artifacts, which are restricted for this stage"
                ),
                category="runs_dir",
            )
        if is_read:
            decision = _check_blocked_read_path(
                target_resolved, ws_resolved, blocked_paths, nudges=nudges
            )
            if not decision.allowed:
                return GuardrailDecision(
                    allowed=False,
                    reason=(
                        f"Target path '{target_path}' is blocked by guardrails: "
                        f"{decision.reason}"
                    ),
                    category=decision.category,
                    is_nudge=decision.is_nudge,
                )
        else:
            matched = _blocked_path_match(target_resolved, ws_resolved, blocked_paths)
            if matched is not None:
                return GuardrailDecision(
                    allowed=False,
                    reason=(
                        f"Target path '{target_path}' matches configured blocked path "
                        f"'{matched}' from blocked_paths"
                    ),
                    category="blocked_path",
                )
        return _allowed()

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
                return _allowed()

    # 3. Explicitly allowed paths from configuration
    if allowed_paths:
        for allowed in allowed_paths:
            allowed_res = Path(allowed).expanduser().resolve()
            if target_resolved == allowed_res or target_resolved.is_relative_to(
                allowed_res
            ):
                return _allowed()

    return GuardrailDecision(
        allowed=False,
        reason=f"Target path '{target_path}' escapes workspace '{workspace}'",
        category="outside_workspace",
    )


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
    decision = _evaluate_path_containment(
        target_path,
        workspace,
        allowed_paths=allowed_paths,
        blocked_paths=blocked_paths,
        is_read=is_read,
        resources_dir=resources_dir,
        resource_dirs=resource_dirs,
        deny_runs=deny_runs,
        allow_runs=allow_runs,
        runs_dir=runs_dir,
    )
    return decision.allowed, decision.reason


def _evaluate_command_safety(
    command: str,
    *,
    custom_denied: list[str] | None = None,
    blocked_paths: list[str | Path] | None = None,
    deny_runs: bool = False,
    runs_dir: str | Path | None = None,
    rg_available: bool | None = None,
    fd_available: bool | None = None,
    workspace: str | Path | None = None,
    nudges: bool = True,
    sandboxed: bool = False,
) -> GuardrailDecision:
    """Classify a shell command against dangerous and unauthorized patterns."""
    cmd_str = command.strip()
    if not cmd_str:
        return _allowed()

    if not sandboxed:
        if deny_runs and _RUN_ARTIFACTS_CMD_RE.search(cmd_str):
            return GuardrailDecision(
                allowed=False,
                reason=(
                    "Command references '.factory/runs' or run artifacts, which are "
                    f"restricted for this stage: '{cmd_str}'"
                ),
                category="runs_dir",
            )

        runs_dir_resolved = _resolve_runs_dir(runs_dir)
        if (
            deny_runs
            and runs_dir_resolved is not None
            and _command_references_runs_dir(cmd_str, runs_dir_resolved)
        ):
            return GuardrailDecision(
                allowed=False,
                reason=(
                    f"Command references run artifacts directory '{runs_dir_resolved}', "
                    f"which is restricted for this stage: '{cmd_str}'"
                ),
                category="runs_dir",
            )

        if _ENV_FILE_CMD_RE.search(cmd_str):
            return GuardrailDecision(
                allowed=False,
                reason=(
                    f"Command targets a '.env' file, which is blocked by guardrails: "
                    f"'{cmd_str}'"
                ),
                category="env_secret",
            )

    for pattern, reason in DANGEROUS_COMMAND_PATTERNS:
        if pattern.search(cmd_str):
            return GuardrailDecision(
                allowed=False,
                reason=f"Command blocked by guardrail: {reason} ('{cmd_str}')",
                category="dangerous_command",
            )

    if not sandboxed:
        for pattern in SENSITIVE_HOST_PATHS:
            if pattern.search(cmd_str):
                return GuardrailDecision(
                    allowed=False,
                    reason=f"Command targets sensitive host path: '{cmd_str}'",
                    category="dangerous_command",
                )

    env_dump_reason = _check_env_dump_command(cmd_str)
    if env_dump_reason:
        return GuardrailDecision(
            allowed=False,
            reason=(f"Command blocked by guardrail: {env_dump_reason} ('{cmd_str}')"),
            category="env_secret",
        )

    resource_decision = _check_resource_command(
        cmd_str,
        blocked_paths=blocked_paths,
        rg_available=_tool_available(rg_available, "rg"),
        fd_available=_tool_available(fd_available, "fd", "fdfind"),
        workspace=workspace,
        nudges=nudges,
    )
    if not resource_decision.allowed:
        return GuardrailDecision(
            allowed=False,
            reason=(
                f"Command blocked by guardrail: {resource_decision.reason} "
                f"('{cmd_str}')"
            ),
            category=resource_decision.category,
            is_nudge=resource_decision.is_nudge,
        )

    if custom_denied:
        for denied in custom_denied:
            denied_clean = denied.strip()
            if denied_clean and denied_clean.lower() in cmd_str.lower():
                return GuardrailDecision(
                    allowed=False,
                    reason=(
                        f"Command matched custom denied pattern '{denied_clean}': "
                        f"'{cmd_str}'"
                    ),
                    category="custom_denied",
                )

    return _allowed()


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
    decision = _evaluate_command_safety(
        command,
        custom_denied=custom_denied,
        blocked_paths=blocked_paths,
        deny_runs=deny_runs,
        runs_dir=runs_dir,
        rg_available=rg_available,
        fd_available=fd_available,
        workspace=workspace,
    )
    return decision.allowed, decision.reason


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


def _parse_raw_input_json(raw_input: str) -> dict[str, object] | None:
    """Parse the permission hook's raw input JSON, ignoring unusable payloads."""
    text = raw_input.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _non_empty_text(value: object) -> str | None:
    """Return *value* as stripped text when it is a non-empty string."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _raw_input_list_paths(value: object) -> list[str]:
    """Extract paths from list-valued raw input fields such as ``locations``."""
    if not isinstance(value, list):
        return []
    paths: list[str] = []
    for item in value:
        text = _non_empty_text(item)
        if text is None and isinstance(item, dict):
            text = _non_empty_text(item.get("path"))
        if text is not None:
            paths.append(text)
    return paths


def _extract_permission_paths(
    path: str, raw_input: dict[str, object] | None
) -> list[str]:
    """Collect every target path carried by a permission request."""
    candidates: list[str] = []
    path_text = _non_empty_text(path)
    if path_text is not None:
        candidates.append(path_text)
    if raw_input is not None:
        for key in _RAW_INPUT_PATH_KEYS:
            text = _non_empty_text(raw_input.get(key))
            if text is not None:
                candidates.append(text)
        for key in _RAW_INPUT_PATH_LIST_KEYS:
            candidates.extend(_raw_input_list_paths(raw_input.get(key)))
    return list(dict.fromkeys(candidates))


def _coerce_command(value: object) -> str | None:
    """Return a command string from a string or argv-style string list."""
    text = _non_empty_text(value)
    if text is not None:
        return text
    if (
        isinstance(value, list)
        and value
        and all(isinstance(item, str) for item in value)
    ):
        joined = shlex.join(value).strip()
        return joined or None
    return None


def _extract_permission_commands(
    command: str,
    raw_input: dict[str, object] | None,
    path: str,
    title: str,
    *,
    kind: str,
) -> list[str]:
    """Collect every command candidate a permission request may execute."""
    if kind not in _COMMAND_OPERATION_KINDS and kind not in _UNTYPED_PERMISSION_KINDS:
        return []

    candidates: list[str] = []
    command_text = _non_empty_text(command)
    if command_text is not None:
        candidates.append(command_text)
    if raw_input is not None:
        for key in _RAW_INPUT_COMMAND_KEYS:
            raw_command = _coerce_command(raw_input.get(key))
            if raw_command is not None:
                candidates.append(raw_command)
    if kind in _COMMAND_OPERATION_KINDS:
        path_text = _non_empty_text(path)
        if path_text is not None:
            candidates.append(path_text)
    title_text = _non_empty_text(title)
    if title_text is not None:
        candidates.append(title_text)
    return list(dict.fromkeys(candidates))


def evaluate_permission_request(
    *,
    kind: str,
    title: str = "",
    path: str = "",
    locations: Sequence[str] | None = None,
    command: str = "",
    raw_input: dict[str, object] | None = None,
    cwd: str | Path,
    resource_dirs: Sequence[str | Path] | None = None,
    allowed_paths: Sequence[str | Path] | None = None,
    blocked_paths: Sequence[str | Path] | None = None,
    custom_denied: Sequence[str] | None = None,
    deny_runs: bool = False,
    allow_runs: bool = False,
    runs_dir: str | Path | None = None,
    deny_writes: bool = False,
    nudges: bool = True,
    rg_available: bool | None = None,
    fd_available: bool | None = None,
    sandboxed: bool = False,
) -> GuardrailDecision:
    """Evaluate one ACP permission request against every guardrail rule.

    This is the single source of truth shared by the ``acpterm`` permission hook
    (:func:`main`) and the in-process denial observer, so attribution and policy
    evaluation cannot drift.

    Args:
        kind: Normalized ACP permission kind (``read``, ``edit``, ``execute``…).
        title: Human-readable tool title, used as a command candidate.
        path: Explicit target path carried by the hook environment.
        locations: ACP locations attached to the permission request.
        command: Explicit command carried by the hook environment.
        raw_input: Parsed ACP ``rawInput`` mapping.
        cwd: Workspace root used for containment checks.
        resource_dirs: Read-only resource roots permitted for reads.
        allowed_paths: Explicitly permitted external paths.
        blocked_paths: Configured blocked path entries.
        custom_denied: Configured denied command patterns.
        deny_runs: Whether run artifacts are restricted for this stage.
        allow_runs: Whether read-only run-artifact access is permitted.
        runs_dir: Resolved run artifacts directory.
        deny_writes: Whether mutating file operations are blocked.
        nudges: Whether token-economy redirect nudges are enforced.
        rg_available: Injected ``rg`` availability, or ``None`` to use ``PATH``.
        fd_available: Injected ``fd`` availability, or ``None`` to use ``PATH``.

    Returns:
        The decision with its denial category and nudge flag.
    """
    normalized_kind = kind.strip().lower()

    if not sandboxed:
        if deny_writes and normalized_kind in _WRITE_OPERATION_KINDS:
            return GuardrailDecision(
                allowed=False,
                reason=(
                    f"Write operation '{normalized_kind}' is blocked in clean-worktree "
                    "mode (--deny-writes)"
                ),
                category="deny_writes",
            )

        is_read = normalized_kind in ("read", "view")

        # Command executions carry tool summaries in path/location fields, so
        # containment checks are governed by command safety instead.
        if normalized_kind not in _COMMAND_OPERATION_KINDS:
            target_paths = _extract_permission_paths(path, raw_input)
            for location in locations or ():
                text = _non_empty_text(location)
                if text is not None and text not in target_paths:
                    target_paths.append(text)
            if normalized_kind in _FILE_OPERATION_KINDS and not target_paths:
                return GuardrailDecision(
                    allowed=False,
                    reason=(
                        f"File operation '{normalized_kind}' has no resolvable target path"
                    ),
                    category="missing_path",
                )

            for candidate_path in target_paths:
                decision = _evaluate_path_containment(
                    candidate_path,
                    cwd,
                    allowed_paths=list(allowed_paths or ()),
                    blocked_paths=list(blocked_paths or ()),
                    is_read=is_read,
                    resource_dirs=resource_dirs,
                    deny_runs=deny_runs,
                    allow_runs=allow_runs,
                    runs_dir=runs_dir,
                    nudges=nudges,
                )
                if not decision.allowed:
                    return decision

    commands = _extract_permission_commands(
        command, raw_input, path, title, kind=normalized_kind
    )
    for cmd_candidate in commands:
        decision = _evaluate_command_safety(
            cmd_candidate,
            custom_denied=list(custom_denied or ()),
            blocked_paths=list(blocked_paths or ()),
            deny_runs=deny_runs,
            runs_dir=runs_dir,
            rg_available=rg_available,
            fd_available=fd_available,
            workspace=cwd,
            nudges=nudges,
            sandboxed=sandboxed,
        )
        if not decision.allowed:
            return decision

    return _allowed()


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
        "--deny-writes",
        action="store_true",
        default=False,
        help=(
            "Block mutating ACP file-operation kinds (edit/write/delete/move) "
            "in clean-worktree stages; shell commands remain governed by "
            "is_command_safe() per ADR-0002"
        ),
    )
    parser.add_argument(
        "--no-nudges",
        action="store_true",
        default=False,
        help=(
            "Allow token-economy redirect nudges (grep/find/lockfile redirects) "
            "while keeping security and containment guardrails enforced"
        ),
    )
    parser.add_argument(
        "--sandboxed",
        action="store_true",
        default=False,
        help=(
            "Agent is running inside an OS sandbox (bwrap/podman); skip redundant "
            "userspace filesystem/path containment and keep destructive-command seatbelts"
        ),
    )
    args = parser.parse_args(argv)

    env_nudges = os.environ.get("FACTORY_GUARDRAILS_NUDGES", "")
    env_disables_nudges = env_nudges.strip().lower() in {"0", "false", "no", "off"}
    nudges = not (args.no_nudges or env_disables_nudges)

    kind = os.environ.get("ACPTERM_PERMISSION_KIND", "").strip().lower()
    title = os.environ.get("ACPTERM_PERMISSION_TITLE", "").strip()
    path = os.environ.get("ACPTERM_PERMISSION_PATH", "").strip()
    command = os.environ.get("ACPTERM_PERMISSION_COMMAND", "").strip()
    raw_input = _parse_raw_input_json(
        os.environ.get("ACPTERM_PERMISSION_RAW_INPUT", "")
    )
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

    decision = evaluate_permission_request(
        kind=kind,
        title=title,
        path=path,
        command=command,
        raw_input=raw_input,
        cwd=cwd,
        resource_dirs=res_dirs,
        allowed_paths=allowed_paths,
        blocked_paths=blocked_paths,
        custom_denied=custom_denied,
        deny_runs=args.deny_runs,
        allow_runs=args.allow_runs,
        runs_dir=args.runs_dir,
        deny_writes=args.deny_writes,
        nudges=nudges,
        sandboxed=args.sandboxed,
    )
    if not decision.allowed:
        print(f"[guardrails] DENIED: {decision.reason}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()

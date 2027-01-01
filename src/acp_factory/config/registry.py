"""Shared YAML/TOML parsing helpers and named factory manifest discovery."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from ..repo import resolve_main_repo_root

CONFIG_EXTENSIONS: tuple[str, ...] = (".yaml", ".yml", ".toml")

_FACTORY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def parse_mapping_file(path: Path, *, kind: str = "configuration") -> dict[str, Any]:
    """Parse a YAML or TOML file, validating its extension and mapping root.

    Args:
        path: Path to a ``.yaml``, ``.yml``, or ``.toml`` file.
        kind: Human-readable file kind used in error diagnostics.

    Returns:
        The parsed top-level mapping.

    Raises:
        ValueError: If the extension is unsupported, the file has invalid
            syntax, or the root is not a mapping.
        FileNotFoundError: If the file does not exist.
    """
    resolved = path.expanduser().resolve()
    suffix = resolved.suffix.lower()
    if suffix not in CONFIG_EXTENSIONS:
        raise ValueError(
            f"Unsupported {kind} file extension '{resolved.suffix}'. "
            "Use .yaml, .yml, or .toml."
        )
    if not resolved.is_file():
        raise FileNotFoundError(f"{kind.capitalize()} file not found: {resolved}")

    raw_text = resolved.read_text(encoding="utf-8")
    data: Any
    if suffix == ".toml":
        try:
            data = tomllib.loads(raw_text)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Invalid TOML in {kind} file {resolved}: {exc}") from exc
    else:
        try:
            data = yaml.safe_load(raw_text) or {}
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in {kind} file {resolved}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"{kind.capitalize()} file {resolved} must contain a mapping/object."
        )
    return data


def find_stem_in_dir(directory: Path, stem: str, *, kind: str) -> Path | None:
    """Find a config file with ``stem`` in ``directory`` across supported extensions.

    Raises:
        ValueError: If more than one extension exists for the same stem in the
            same directory.
    """
    matches = [
        directory / f"{stem}{ext}"
        for ext in CONFIG_EXTENSIONS
        if (directory / f"{stem}{ext}").is_file()
    ]
    if len(matches) > 1:
        paths = "\n".join(f"  - {path}" for path in matches)
        raise ValueError(
            f"Ambiguous {kind} '{stem}' in {directory}: multiple extensions exist:\n"
            f"{paths}\nKeep only one extension (.yaml, .yml, or .toml)."
        )
    return matches[0] if matches else None


def find_unique_candidate(candidates: Sequence[Path], *, kind: str) -> Path | None:
    """Return the first existing candidate, guarding same-directory stem ambiguity.

    Candidates are grouped by ``(parent, stem)`` in first-seen order. If a group
    contains multiple existing files (for example both ``config.yaml`` and
    ``config.toml``), a ``ValueError`` is raised instead of silently picking one.
    """
    groups: dict[tuple[Path, str], list[Path]] = {}
    order: list[tuple[Path, str]] = []
    for raw in candidates:
        candidate = raw.expanduser()
        key = (candidate.parent, candidate.stem)
        if key not in groups:
            groups[key] = []
            order.append(key)
        if candidate not in groups[key]:
            groups[key].append(candidate)

    for key in order:
        existing = [path for path in groups[key] if path.is_file()]
        if len(existing) > 1:
            paths = "\n".join(f"  - {path}" for path in existing)
            raise ValueError(
                f"Ambiguous {kind}: multiple files match stem '{key[1]}' in "
                f"{key[0]}:\n{paths}\nKeep only one extension (.yaml, .yml, or .toml)."
            )
        if existing:
            return existing[0]
    return None


def validate_factory_name(value: object) -> str:
    """Validate and normalize a named factory manifest identifier."""
    if not isinstance(value, str):
        raise ValueError("factory name must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError("factory name must be a non-empty string")
    if ".." in stripped:
        raise ValueError("factory name must not contain '..'")
    if (
        "/" in stripped
        or "\\" in stripped
        or "\x00" in stripped
        or any(char.isspace() for char in stripped)
    ):
        raise ValueError(
            "factory name must not contain path separators, NUL, or whitespace"
        )
    if not _FACTORY_NAME_RE.fullmatch(stripped):
        raise ValueError(
            "factory name must match ^[A-Za-z0-9][A-Za-z0-9._-]*$ "
            "(letters, digits, '.', '_', '-')"
        )
    return stripped


def resolve_factory_name(
    factory: str | None = None, env_factory: str | None = None
) -> str | None:
    """Resolve the active factory name, preferring explicit ``--factory``.

    Empty ``FACTORY_NAME`` is treated as unset.
    """
    if factory is not None:
        return validate_factory_name(factory)
    if env_factory not in (None, ""):
        return validate_factory_name(env_factory)
    return None


def find_factory_file(
    name: str,
    workspace: Path,
    *,
    allow_user_defaults: bool = True,
) -> Path:
    """Locate a named factory manifest in repo-local then user-global directories."""
    from .models import USER_FACTORY_DIRS, _config_const

    factory_name = validate_factory_name(name)
    raw_dirs: list[Path] = [
        workspace / ".factory" / "factories",
        resolve_main_repo_root(workspace) / ".factory" / "factories",
    ]
    if allow_user_defaults:
        raw_dirs.extend(
            path.expanduser()
            for path in _config_const("USER_FACTORY_DIRS", USER_FACTORY_DIRS)
        )

    directories: list[Path] = []
    seen: set[Path] = set()
    for directory in raw_dirs:
        try:
            key = directory.resolve()
        except OSError:
            key = directory.absolute()
        if key in seen:
            continue
        seen.add(key)
        directories.append(directory)

    searched: list[Path] = []
    for directory in directories:
        for ext in CONFIG_EXTENSIONS:
            searched.append(directory / f"{factory_name}{ext}")
        found = find_stem_in_dir(directory, factory_name, kind="factory config")
        if found is not None:
            return found

    searched_text = "\n".join(f"  - {path}" for path in searched)
    raise FileNotFoundError(
        f"Factory '{factory_name}' not found. Searched paths:\n{searched_text}"
    )

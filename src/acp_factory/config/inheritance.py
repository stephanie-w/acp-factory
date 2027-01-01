"""Offline config inheritance (``extends``) loading and deterministic merging."""

from __future__ import annotations

import re
import shlex
import tomllib
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from ..resources.resolver import _parse_env_resource_dirs

_SUPPORTED_SUFFIXES = frozenset({".toml", ".yaml", ".yml"})
_REMOTE_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
MAX_EXTENDS_DEPTH = 32
MAX_EXTENDS_FILES = 256
_TOP_LEVEL_NULLABLE_STRINGS = frozenset(
    {"resources_dir", "runs_dir", "base_branch", "default_profile"}
)
_SECTION_NULLABLE_STRINGS = frozenset(
    {
        "agent",
        "worker",
        "sandbox",
        "model",
        "mode",
        "thought_level",
        "persona",
        "prompt",
        "inject_prior_notes_from",
        "image",
    }
)
_SECTION_LIST_FIELDS = frozenset(
    {
        "skills",
        "instructions",
        "pre",
        "context_commands",
        "checks",
        "branches",
        "strip_env",
        "keep_env",
        "diff_ignore_patterns",
    }
)


class ConfigInheritanceError(ValueError):
    """Raised when a config ``extends`` declaration is invalid or cyclic."""


def normalize_extends_entries(value: object) -> list[str]:
    """Normalize a raw ``extends`` value to a validated list of local paths.

    Args:
        value: ``None``, a single path string, or a list of path strings.

    Returns:
        A list of trimmed, non-empty local path strings.

    Raises:
        ConfigInheritanceError: If the value has the wrong shape, contains a
            blank/non-string entry, or references a remote URI scheme.
    """
    if value is None:
        return []
    if isinstance(value, str):
        raw_entries: list[object] = [value]
    elif isinstance(value, list):
        raw_entries = value
    else:
        raise ConfigInheritanceError(
            "extends must be a path string or a list of path strings"
        )

    entries: list[str] = []
    for raw in raw_entries:
        if not isinstance(raw, str):
            raise ConfigInheritanceError("extends entries must be strings")
        stripped = raw.strip()
        if not stripped:
            raise ConfigInheritanceError("extends entries must not be empty")
        if _REMOTE_SCHEME_RE.match(stripped):
            raise ConfigInheritanceError(
                f"Remote extends target '{stripped}' is not supported; "
                "extends must reference local config files"
            )
        entries.append(stripped)
    return entries


def parse_config_file(path: Path) -> dict[str, Any]:
    """Parse a YAML or TOML config file into a raw mapping.

    Args:
        path: Config file path (``.yaml``, ``.yml``, or ``.toml``).

    Returns:
        The parsed top-level mapping.

    Raises:
        FileNotFoundError: If ``path`` does not exist.
        ValueError: If the file cannot be parsed or is not a mapping.
    """
    resolved = path.expanduser().resolve()
    suffix = resolved.suffix.lower()
    raw_text = resolved.read_text(encoding="utf-8")
    data: Any
    if suffix == ".toml":
        data = tomllib.loads(raw_text)
    else:
        data = yaml.safe_load(raw_text) or {}
    if not isinstance(data, dict):
        raise ValueError(
            f"Configuration file {resolved} must contain a mapping/object."
        )
    return data


def _validate_extends_suffix(path: Path) -> None:
    suffix = path.suffix.lower()
    if suffix not in _SUPPORTED_SUFFIXES:
        raise ValueError(
            f"Unsupported config file extension '{suffix}'. Use .yaml, .yml, or .toml."
        )


def _is_absolute_or_home(value: str) -> bool:
    if not value.startswith("~"):
        return Path(value).is_absolute()
    try:
        return Path(value).expanduser().is_absolute()
    except RuntimeError:
        # Unknown ``~user`` names are not home paths; leave them for relative lookup.
        return False


def resolve_extends_entry(
    entry: str,
    declaring_file: Path,
    search_resource_dirs: Sequence[str | Path] = (),
) -> Path:
    """Resolve one ``extends`` entry using the offline local-first search order.

    Precedence: absolute/``~``-expanded path, declaring config directory, then
    each configured resource directory. No network access is attempted.

    Args:
        entry: Raw ``extends`` entry.
        declaring_file: Config file that declared the entry.
        search_resource_dirs: Ordered resource directories to search last.

    Returns:
        The canonicalized resolved config path.

    Raises:
        ConfigInheritanceError: If the entry is blank.
        ValueError: If the resolved file has an unsupported extension.
        FileNotFoundError: If no candidate file exists.
    """
    stripped = entry.strip()
    if not stripped:
        raise ConfigInheritanceError("extends entries must not be empty")

    declaring_config = declaring_file.expanduser()
    if declaring_config.exists():
        declaring_config = declaring_config.resolve()
    else:
        declaring_config = declaring_config.absolute()
    declaring_dir = (
        declaring_config if declaring_config.is_dir() else declaring_config.parent
    )

    expanded = Path(stripped).expanduser()
    if expanded.is_absolute():
        if expanded.is_file():
            _validate_extends_suffix(expanded)
            return expanded.resolve()
        raise FileNotFoundError(
            f"Config extends target '{stripped}' declared in {declaring_config} "
            f"not found. Searched:\n  - {expanded}"
        )

    candidate_dirs = [declaring_dir]
    for raw_dir in search_resource_dirs:
        directory = Path(raw_dir).expanduser()
        if not directory.is_absolute():
            directory = declaring_dir / directory
        directory = directory.resolve()
        if directory not in candidate_dirs:
            candidate_dirs.append(directory)

    searched: list[Path] = []
    for directory in candidate_dirs:
        candidate = directory / stripped
        searched.append(candidate)
        if candidate.is_file():
            _validate_extends_suffix(candidate)
            return candidate.resolve()

    searched_lines = "\n".join(f"  - {path}" for path in searched)
    raise FileNotFoundError(
        f"Config extends target '{stripped}' declared in {declaring_config} "
        f"not found. Searched:\n{searched_lines}"
    )


def _normalize_resource_dir_value(value: object, base_dir: Path) -> object:
    if not isinstance(value, str) or not value.strip():
        return value
    if _is_absolute_or_home(value):
        return value
    return str((base_dir / value).resolve())


def _normalize_resource_dirs(value: object, base_dir: Path) -> object:
    if not isinstance(value, list):
        return value
    return [_normalize_resource_dir_value(item, base_dir) for item in value]


def _normalize_persona_or_prompt(value: object, base_dir: Path) -> object:
    if not isinstance(value, str):
        return value
    if "\n" in value or "\r" in value:
        return value
    stripped = value.strip()
    if not stripped or _is_absolute_or_home(stripped):
        return value
    for relative in (
        Path(stripped),
        *(Path(subdir) / stripped for subdir in ("agents", "prompts", "personas")),
    ):
        candidate = (base_dir / relative).resolve()
        if candidate.is_file():
            return str(candidate)
    return value


def _normalize_instruction_entry(entry: object, base_dir: Path) -> object:
    if not isinstance(entry, str):
        return entry
    stripped = entry.strip()
    if not stripped or _is_absolute_or_home(stripped):
        return entry
    for relative in (Path(stripped), Path("instructions") / stripped):
        candidate = (base_dir / relative).resolve()
        if candidate.is_file():
            return str(candidate)
    return entry


def _normalize_instruction_list(value: object, base_dir: Path) -> object:
    if not isinstance(value, list):
        return value
    return [_normalize_instruction_entry(item, base_dir) for item in value]


def _normalize_skill_entry(entry: object, base_dir: Path) -> object:
    if not isinstance(entry, str):
        return entry
    stripped = entry.strip()
    if not stripped or _is_absolute_or_home(stripped):
        return entry
    for candidate in (
        base_dir / stripped,
        base_dir / stripped / "SKILL.md",
        base_dir / "skills" / stripped / "SKILL.md",
    ):
        resolved = candidate.resolve()
        if resolved.is_file():
            return str(resolved)
    return entry


def _normalize_skill_list(value: object, base_dir: Path) -> object:
    if not isinstance(value, list):
        return value
    return [_normalize_skill_entry(item, base_dir) for item in value]


def _normalize_section_paths(
    section: dict[str, Any],
    base_dir: Path,
    *,
    include_prompt: bool = True,
) -> dict[str, Any]:
    if "persona" in section:
        section["persona"] = _normalize_persona_or_prompt(section["persona"], base_dir)
    if include_prompt and "prompt" in section:
        section["prompt"] = _normalize_persona_or_prompt(section["prompt"], base_dir)
    if "instructions" in section:
        section["instructions"] = _normalize_instruction_list(
            section["instructions"], base_dir
        )
    if "skills" in section:
        section["skills"] = _normalize_skill_list(section["skills"], base_dir)
    return section


def _normalize_check_entry_paths(entry: object, base_dir: Path) -> object:
    if isinstance(entry, dict):
        return _normalize_section_paths(entry, base_dir)
    return entry


def normalize_relative_paths(
    raw: dict[str, Any], declaring_dir: Path
) -> dict[str, Any]:
    """Rewrite relative resource/persona/instruction/skill paths to absolute paths.

    Paths are resolved against the file that declared them so provenance survives
    merging into a leaf config with a different ``_config_dir``. Persona/prompt
    and instruction/skill entries are only rewritten when a matching file exists
    on disk, preserving inline text and bundled/APM identifiers.

    Args:
        raw: Raw parsed config mapping for one file.
        declaring_dir: Directory containing the declaring config file.

    Returns:
        A normalized copy of ``raw``.
    """
    data = deepcopy(raw)
    base_dir = declaring_dir.resolve()

    if "resources_dir" in data:
        data["resources_dir"] = _normalize_resource_dir_value(
            data["resources_dir"], base_dir
        )
    if "resource_dirs" in data:
        data["resource_dirs"] = _normalize_resource_dirs(
            data["resource_dirs"], base_dir
        )
    if "instructions" in data:
        data["instructions"] = _normalize_instruction_list(
            data["instructions"], base_dir
        )

    agent = data.get("agent")
    if isinstance(agent, dict):
        _normalize_section_paths(agent, base_dir, include_prompt=False)

    workers = data.get("workers")
    if isinstance(workers, dict):
        for worker in workers.values():
            if isinstance(worker, dict):
                _normalize_section_paths(worker, base_dir, include_prompt=False)

    stages = data.get("stages")
    if isinstance(stages, dict):
        for stage in stages.values():
            if not isinstance(stage, dict):
                continue
            _normalize_section_paths(stage, base_dir)
            branches = stage.get("branches")
            if isinstance(branches, list):
                for branch in branches:
                    if isinstance(branch, dict):
                        _normalize_section_paths(branch, base_dir)
                        branch_checks = branch.get("checks")
                        if isinstance(branch_checks, list):
                            for chk in branch_checks:
                                _normalize_check_entry_paths(chk, base_dir)
            stage_checks = stage.get("checks")
            if isinstance(stage_checks, list):
                for chk in stage_checks:
                    _normalize_check_entry_paths(chk, base_dir)

    for checks_key in ("checks", "named_checks"):
        checks = data.get(checks_key)
        if isinstance(checks, dict):
            for name, entry in checks.items():
                checks[name] = _normalize_check_entry_paths(entry, base_dir)
        elif isinstance(checks, list):
            for idx, entry in enumerate(checks):
                checks[idx] = _normalize_check_entry_paths(entry, base_dir)

    return data


def _collect_search_resource_dirs(
    active_stack: Sequence[tuple[Path, dict[str, Any]]],
) -> list[Path]:
    dirs: list[Path] = []

    def add(raw: object, base_dir: Path) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        candidate = Path(raw.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = base_dir / candidate
        resolved = candidate.resolve()
        if resolved not in dirs:
            dirs.append(resolved)

    def collect(config: dict[str, Any], base_dir: Path) -> None:
        add(config.get("resources_dir"), base_dir)
        resource_dirs = config.get("resource_dirs")
        if isinstance(resource_dirs, list):
            for item in resource_dirs:
                add(item, base_dir)

    for path, raw in reversed(active_stack):
        collect(raw, path.parent)

    declaring_dir = active_stack[-1][0].parent
    for raw in _parse_env_resource_dirs():
        add(raw, declaring_dir)
    return dirs


def _traverse_config(
    path: Path,
    *,
    active_stack: list[tuple[Path, dict[str, Any]]],
    visited: set[Path],
    ordered: list[tuple[Path, dict[str, Any]]],
) -> None:
    resolved = path.expanduser().resolve()
    active_paths = [entry_path for entry_path, _ in active_stack]
    if resolved in active_paths:
        cycle_start = active_paths.index(resolved)
        cycle = [*active_paths[cycle_start:], resolved]
        cycle_text = " -> ".join(str(item) for item in cycle)
        name_text = " -> ".join(item.name for item in cycle)
        if name_text != cycle_text:
            raise ConfigInheritanceError(
                f"Circular config extends detected: {cycle_text} ({name_text})"
            )
        raise ConfigInheritanceError(f"Circular config extends detected: {cycle_text}")
    if resolved in visited:
        return
    if len(active_stack) >= MAX_EXTENDS_DEPTH:
        raise ConfigInheritanceError(
            f"Config extends chain exceeds maximum depth of {MAX_EXTENDS_DEPTH} "
            f"while loading {resolved}"
        )
    if len(ordered) + len(active_stack) + 1 > MAX_EXTENDS_FILES:
        raise ConfigInheritanceError(
            f"Config extends graph exceeds maximum of {MAX_EXTENDS_FILES} files "
            f"while loading {resolved}"
        )

    raw = parse_config_file(resolved)
    extends = normalize_extends_entries(raw.get("extends"))

    active_stack.append((resolved, raw))
    try:
        search_dirs = _collect_search_resource_dirs(active_stack)
        for entry in extends:
            target = resolve_extends_entry(entry, resolved, search_dirs)
            _traverse_config(
                target,
                active_stack=active_stack,
                visited=visited,
                ordered=ordered,
            )
    finally:
        active_stack.pop()

    if resolved not in visited:
        visited.add(resolved)
        ordered.append((resolved, normalize_relative_paths(raw, resolved.parent)))


def load_config_data_with_extends(path: Path) -> tuple[dict[str, Any], list[Path]]:
    """Load a config and its offline ``extends`` chain into one merged mapping.

    Args:
        path: Leaf config file path.

    Returns:
        ``(merged_data, chain)`` where ``chain`` is the ordered, deduplicated
        list of resolved ancestor paths ending with the leaf config.

    Raises:
        FileNotFoundError: If the leaf or any base config is missing.
        ConfigInheritanceError: If an ``extends`` declaration is invalid or cyclic.
        ValueError: If a config file cannot be parsed or has an unsupported suffix.
    """
    resolved_leaf = path.expanduser().resolve()
    if not resolved_leaf.exists():
        raise FileNotFoundError(f"Configuration file not found: {resolved_leaf}")
    _validate_extends_suffix(resolved_leaf)

    active_stack: list[tuple[Path, dict[str, Any]]] = []
    visited: set[Path] = set()
    ordered: list[tuple[Path, dict[str, Any]]] = []
    _traverse_config(
        resolved_leaf,
        active_stack=active_stack,
        visited=visited,
        ordered=ordered,
    )

    merged = merge_config_dicts([raw for _, raw in ordered])
    leaf_raw = ordered[-1][1]
    if "extends" in leaf_raw:
        merged["extends"] = normalize_extends_entries(leaf_raw.get("extends"))
    return merged, [config_path for config_path, _ in ordered]


def _command_is_empty(value: object) -> bool:
    if value in (None, ""):
        return True
    return isinstance(value, list) and len(value) == 0


def _command_parts(value: object) -> list[str]:
    if isinstance(value, str):
        return shlex.split(value)
    if isinstance(value, list):
        return [str(part) for part in value]
    return []


def _merge_string_map(base: object, child: object) -> object:
    if child is None:
        return {}
    if not isinstance(child, dict):
        return deepcopy(child)
    if not child:
        return {}
    result = deepcopy(base) if isinstance(base, dict) else {}
    for key, value in child.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = deepcopy(value)
    return result


def _merge_plain_table(
    base: object,
    child: object,
    *,
    nullable_fields: frozenset[str] = frozenset(),
) -> object:
    if child is None:
        return None
    if not isinstance(child, dict):
        return deepcopy(child)
    result = deepcopy(base) if isinstance(base, dict) else {}
    for key, value in child.items():
        if key in nullable_fields and value in (None, ""):
            result[key] = None
        else:
            result[key] = deepcopy(value)
    return result


def _merge_agent_table(base: object, child: object) -> object:
    if child is None:
        return None
    if isinstance(base, str):
        base_dict: dict[str, Any] = {"name": base}
    elif isinstance(base, dict):
        base_dict = deepcopy(base)
    else:
        base_dict = {}

    if isinstance(child, str):
        child_dict: dict[str, Any] = {"name": child}
    elif isinstance(child, dict):
        child_dict = deepcopy(child)
    else:
        return deepcopy(child)

    result = base_dict
    if "command" in child_dict:
        command = child_dict["command"]
        if _command_is_empty(command):
            result["command"] = None
        else:
            result["command"] = deepcopy(command)
            if "name" not in child_dict:
                parts = _command_parts(command)
                if parts:
                    result["name"] = Path(parts[0]).name
    if "name" in child_dict:
        result["name"] = deepcopy(child_dict["name"])
        if "command" not in child_dict:
            result["command"] = None

    for key, value in child_dict.items():
        if key in ("name", "command"):
            continue
        if key in ("model", "mode", "thought_level", "persona") and value in (
            None,
            "",
        ):
            result[key] = None
        elif key in ("skills", "instructions") and value is None:
            result[key] = []
        else:
            result[key] = deepcopy(value)
    return result


def _merge_identity_entry(base: object, child: object) -> object:
    if child is None:
        return None
    if not isinstance(child, dict):
        return deepcopy(child)
    result = deepcopy(base) if isinstance(base, dict) else {}

    if "command" in child:
        command = child["command"]
        if _command_is_empty(command):
            result["command"] = None
        else:
            result["command"] = deepcopy(command)
            if "agent" not in child:
                result["agent"] = None
    if "agent" in child:
        agent = child["agent"]
        if agent is None or agent == "":
            result["agent"] = None
        else:
            result["agent"] = deepcopy(agent)
            if "command" not in child:
                result["command"] = None

    for key, value in child.items():
        if key in ("agent", "command"):
            continue
        if key == "env":
            result["env"] = _merge_string_map(result.get("env"), value)
        elif key in _SECTION_NULLABLE_STRINGS and value in (None, ""):
            result[key] = None
        elif key in _SECTION_LIST_FIELDS and value is None:
            result[key] = []
        else:
            result[key] = deepcopy(value)
    return result


def _merge_flow_entry(base: object, child: object) -> object:
    if child is None:
        return None
    if not isinstance(child, dict):
        return deepcopy(child)
    result = deepcopy(base) if isinstance(base, dict) else {}

    for key, value in child.items():
        if key == "transitions":
            if value is None:
                result["transitions"] = {}
                continue
            if not isinstance(value, dict):
                result["transitions"] = deepcopy(value)
                continue
            if not value:
                result["transitions"] = {}
                continue
            merged_transitions = (
                deepcopy(result["transitions"])
                if isinstance(result.get("transitions"), dict)
                else {}
            )
            for stage_name, token_map in value.items():
                if token_map is None:
                    merged_transitions.pop(stage_name, None)
                    continue
                if not isinstance(token_map, dict):
                    merged_transitions[stage_name] = deepcopy(token_map)
                    continue
                if not token_map:
                    merged_transitions[stage_name] = {}
                    continue
                existing_tokens = merged_transitions.get(stage_name)
                normalized_tokens: dict[str, Any] = {}
                if isinstance(existing_tokens, dict):
                    normalized_tokens = {
                        str(token).strip().upper(): deepcopy(transition)
                        for token, transition in existing_tokens.items()
                    }
                for token, transition in token_map.items():
                    token_key = str(token).strip().upper()
                    if transition is None:
                        normalized_tokens.pop(token_key, None)
                    else:
                        normalized_tokens[token_key] = deepcopy(transition)
                merged_transitions[stage_name] = normalized_tokens
            result["transitions"] = merged_transitions
        elif key == "entry":
            result["entry"] = None if value in (None, "") else deepcopy(value)
        elif key == "open_questions_stages":
            result["open_questions_stages"] = (
                deepcopy(value)
                if isinstance(value, list)
                else ([] if value is None else deepcopy(value))
            )
        else:
            result[key] = deepcopy(value)
    return result


def _normalize_check_entry(entry: object) -> object:
    if isinstance(entry, str):
        return {"cmd": entry}
    if isinstance(entry, dict):
        normalized = deepcopy(entry)
        if "command" in normalized:
            command = normalized.pop("command")
            if "cmd" not in normalized:
                normalized["cmd"] = command
        return normalized
    return deepcopy(entry)


def _checks_list_to_map(items: list[Any]) -> dict[str, Any]:
    mapped: dict[str, Any] = {}
    for index, item in enumerate(items):
        if isinstance(item, str):
            mapped[item] = {"cmd": item}
        elif isinstance(item, dict):
            name = item.get("name")
            key = name.strip() if isinstance(name, str) and name.strip() else str(index)
            mapped[key] = deepcopy(item)
        else:
            mapped[str(index)] = deepcopy(item)
    return mapped


def _merge_check_entry(base: object, child: dict[str, Any]) -> object:
    base_normalized = _normalize_check_entry(base)
    result = deepcopy(base_normalized) if isinstance(base_normalized, dict) else {}
    for key, value in child.items():
        if key in ("skills", "instructions") and value is None:
            result[key] = []
        else:
            result[key] = deepcopy(value)

    child_has_cmd = bool(child.get("cmd"))
    child_has_prompt = bool(child.get("prompt"))
    if child_has_cmd and not child_has_prompt:
        result.pop("prompt", None)
    elif child_has_prompt and not child_has_cmd:
        result.pop("cmd", None)
    return result


def _merge_checks(base: object, child: object) -> object:
    if child is None:
        return []
    if isinstance(child, list):
        return deepcopy(child)
    if not isinstance(child, dict):
        return deepcopy(child)
    if not child:
        return {}
    if isinstance(base, dict):
        result = deepcopy(base)
    elif isinstance(base, list):
        result = _checks_list_to_map(base)
    else:
        result = {}
    for name, entry in child.items():
        if entry is None:
            result.pop(name, None)
            continue
        normalized = _normalize_check_entry(entry)
        if isinstance(normalized, dict):
            result[name] = _merge_check_entry(result.get(name), normalized)
        else:
            result[name] = deepcopy(normalized)
    return result


def _merge_fleet(base: object, child: object) -> object:
    if child is None:
        return None
    if not isinstance(child, dict):
        return deepcopy(child)
    result = deepcopy(base) if isinstance(base, dict) else {}
    for key, value in child.items():
        if key != "repositories":
            result[key] = deepcopy(value)
            continue
        if value is None:
            result["repositories"] = {}
            continue
        if not isinstance(value, dict):
            result["repositories"] = deepcopy(value)
            continue
        if not value:
            result["repositories"] = {}
            continue
        repositories = (
            deepcopy(result["repositories"])
            if isinstance(result.get("repositories"), dict)
            else {}
        )
        for repo, checkout in value.items():
            if checkout is None:
                repositories.pop(repo, None)
            else:
                repositories[repo] = deepcopy(checkout)
        result["repositories"] = repositories
    return result


def _merge_section_map(section: str, base: object, child: object) -> object:
    if child is None:
        return {}
    if not isinstance(child, dict):
        return deepcopy(child)
    if not child:
        return {}
    result = deepcopy(base) if isinstance(base, dict) else {}
    for key, value in child.items():
        if value is None:
            result.pop(key, None)
            continue
        if section == "workers":
            result[key] = _merge_identity_entry(result.get(key), value)
        elif section == "sandboxes":
            result[key] = _merge_plain_table(
                result.get(key), value, nullable_fields=frozenset({"image"})
            )
        elif section == "stages":
            result[key] = _merge_identity_entry(result.get(key), value)
        elif section == "flows":
            result[key] = _merge_flow_entry(result.get(key), value)
        else:
            result[key] = deepcopy(value)
    return result


def _merge_resource_dirs(base: object, child: object) -> object:
    if child is None:
        return []
    if not isinstance(child, list):
        return deepcopy(child)
    if not child:
        return []
    base_entries = base if isinstance(base, list) else []
    merged: list[Any] = []
    for item in [*child, *base_entries]:
        if item not in merged:
            merged.append(deepcopy(item))
    return merged


def merge_config_dicts(configs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Merge ordered raw config mappings left-to-right with child overrides winning.

    Args:
        configs: Ordered base-to-leaf raw config mappings.

    Returns:
        The merged raw mapping ready for ``FactoryConfig.model_validate``.
    """
    merged: dict[str, Any] = {}
    for config in configs:
        for key, value in config.items():
            if key == "env":
                merged["env"] = _merge_string_map(merged.get("env"), value)
            elif key == "checks":
                merged["checks"] = _merge_checks(merged.get("checks"), value)
            elif key in ("workers", "sandboxes", "stages", "flows"):
                merged[key] = _merge_section_map(key, merged.get(key), value)
            elif key == "fleet":
                merged["fleet"] = _merge_fleet(merged.get("fleet"), value)
            elif key == "agent":
                merged["agent"] = _merge_agent_table(merged.get("agent"), value)
            elif key in ("retry", "budget", "guardrails", "sandbox", "github"):
                nullable = frozenset({"image"}) if key == "sandbox" else frozenset()
                merged[key] = _merge_plain_table(
                    merged.get(key), value, nullable_fields=nullable
                )
            elif key == "resource_dirs":
                merged["resource_dirs"] = _merge_resource_dirs(
                    merged.get("resource_dirs"), value
                )
            elif key in _TOP_LEVEL_NULLABLE_STRINGS and value in ("", None):
                merged[key] = None
            else:
                merged[key] = deepcopy(value)
    return merged

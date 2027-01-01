"""JSON Schema export for acp-factory configuration and profile models."""

from __future__ import annotations

import copy
import json
from typing import Any, Literal

import yaml

from .factory import FactoryConfig
from .profiles import ProfileConfig

JSON_SCHEMA_DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
SchemaTarget = Literal["config", "profile"]
SchemaFormat = Literal["yaml", "json"]

_TARGET_METADATA: dict[SchemaTarget, tuple[str, str]] = {
    "config": (
        "acp-factory Configuration",
        "JSON Schema for acp-factory configuration files (.factory/config.yaml, "
        ".factory/config.toml, and named factory manifests).",
    ),
    "profile": (
        "acp-factory Profile",
        "JSON Schema for acp-factory named profile overlays "
        "(.factory/profiles/<name>.yaml or .toml).",
    ),
}

_ARRAY_OF_STRINGS: dict[str, Any] = {
    "items": {"type": "string"},
    "type": "array",
}
_COMMAND_ANY_OF = [
    _ARRAY_OF_STRINGS,
    {"type": "string"},
    {"type": "null"},
]


def _add_check_command_alias(check_schema: dict[str, Any]) -> None:
    """Document the ``command`` alias accepted by CheckConfig pre-validation."""
    check_schema["properties"]["command"] = {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "default": None,
        "description": "Alias for 'cmd' accepted in YAML/TOML configuration",
        "title": "Command",
    }


def _allow_string_command(definition: dict[str, Any]) -> None:
    """Accept a shell string as shorthand for an argv list on command fields."""
    command = definition["properties"]["command"]
    updated = dict(command)
    updated["anyOf"] = copy.deepcopy(_COMMAND_ANY_OF)
    definition["properties"]["command"] = updated


def _config_extends_schema(prop: dict[str, Any]) -> dict[str, Any]:
    updated = dict(prop)
    updated.pop("type", None)
    updated.pop("items", None)
    updated["anyOf"] = [
        {"type": "string"},
        {"items": {"type": "string"}, "type": "array"},
    ]
    return updated


def _config_agent_schema(prop: dict[str, Any]) -> dict[str, Any]:
    updated = dict(prop)
    updated.pop("$ref", None)
    updated["anyOf"] = [
        {"type": "string"},
        {"$ref": "#/$defs/AgentConfig"},
    ]
    return updated


def _config_checks_schema(prop: dict[str, Any]) -> dict[str, Any]:
    updated = dict(prop)
    updated.pop("type", None)
    updated.pop("items", None)
    updated["anyOf"] = [
        {
            "items": {
                "anyOf": [
                    {"type": "string"},
                    {"$ref": "#/$defs/CheckConfig"},
                ]
            },
            "type": "array",
        },
        {
            "additionalProperties": {
                "anyOf": [
                    {"type": "string"},
                    {"$ref": "#/$defs/NamedCheckConfig"},
                ]
            },
            "type": "object",
        },
    ]
    return updated


def _config_schema() -> dict[str, Any]:
    schema = copy.deepcopy(FactoryConfig.model_json_schema(mode="validation"))
    definitions: dict[str, Any] = schema["$defs"]

    check_schema = definitions["CheckConfig"]
    _add_check_command_alias(check_schema)

    # Mapping-form checks keyed by name omit the inline `name` field.
    named_check_schema = copy.deepcopy(check_schema)
    required = [
        name for name in named_check_schema.get("required", []) if name != "name"
    ]
    if required:
        named_check_schema["required"] = required
    else:
        named_check_schema.pop("required", None)
    named_check_schema["title"] = "NamedCheckConfig"
    definitions["NamedCheckConfig"] = named_check_schema

    for definition_name in ("AgentConfig", "WorkerConfig", "StageConfig"):
        _allow_string_command(definitions[definition_name])

    properties = schema["properties"]
    properties["extends"] = _config_extends_schema(properties["extends"])
    properties["agent"] = _config_agent_schema(properties["agent"])
    properties["checks"] = _config_checks_schema(properties["checks"])
    return schema


def _profile_schema() -> dict[str, Any]:
    schema = copy.deepcopy(ProfileConfig.model_json_schema(mode="validation"))
    _add_check_command_alias(schema["$defs"]["CheckConfig"])
    return schema


def build_json_schema(target: SchemaTarget = "config") -> dict[str, Any]:
    """Build a JSON Schema 2020-12 document for a config or profile model.

    Args:
        target: ``"config"`` for :class:`FactoryConfig` or ``"profile"`` for
            :class:`ProfileConfig`.

    Returns:
        Schema dictionary generated directly from the Pydantic model with
        YAML/TOML input-shape shorthands represented explicitly.

    Raises:
        ValueError: If ``target`` is not a supported schema target.
    """
    if target == "config":
        schema = _config_schema()
    elif target == "profile":
        schema = _profile_schema()
    else:
        raise ValueError(
            f"Unsupported schema target: {target!r} (expected 'config' or 'profile')"
        )

    title, description = _TARGET_METADATA[target]
    schema["$schema"] = JSON_SCHEMA_DRAFT_2020_12
    schema["title"] = title
    schema["description"] = description
    return schema


def render_schema(target: SchemaTarget = "config", fmt: SchemaFormat = "yaml") -> str:
    """Render a configuration or profile schema as deterministic YAML or JSON.

    Args:
        target: Schema target (``"config"`` or ``"profile"``).
        fmt: Output format (``"yaml"`` or ``"json"``).

    Returns:
        Serialized schema text ending with a single newline.

    Raises:
        ValueError: If ``target`` or ``fmt`` is unsupported.
    """
    schema = build_json_schema(target)
    if fmt == "json":
        return json.dumps(schema, indent=2, sort_keys=True) + "\n"
    if fmt == "yaml":
        rendered = yaml.safe_dump(
            schema,
            sort_keys=True,
            allow_unicode=True,
            default_flow_style=False,
        )
        return rendered.rstrip("\n") + "\n"
    raise ValueError(f"Unsupported schema format: {fmt!r} (expected 'yaml' or 'json')")

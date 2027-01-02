"""Tests for `acp-factory schema` and JSON Schema 2020-12 export."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from acp_factory.cli import app
from acp_factory.config import (
    JSON_SCHEMA_DRAFT_2020_12,
    FactoryConfig,
    ProfileConfig,
    build_json_schema,
    render_schema,
)

# ---------------------------------------------------------------------------
# Minimal JSON Schema evaluator (covers the validation keywords emitted by
# FactoryConfig/ProfileConfig; avoids adding a new runtime dependency).
# ---------------------------------------------------------------------------


def _resolve_pointer(root: dict[str, Any], ref: str) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported schema reference: {ref}")
    node: Any = root
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        node = node[part]
    if not isinstance(node, dict):
        raise ValueError(f"Reference does not resolve to an object schema: {ref}")
    return node


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    raise AssertionError(f"Unsupported JSON Schema type: {expected}")


def _validate(
    instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str
) -> list[str]:
    errors: list[str] = []
    if "$ref" in schema:
        errors.extend(
            _validate(instance, _resolve_pointer(root, schema["$ref"]), root, path)
        )
    if "anyOf" in schema:
        if not any(not _validate(instance, sub, root, path) for sub in schema["anyOf"]):
            errors.append(f"{path}: does not match any anyOf branch")
    if "type" in schema:
        expected_types = (
            schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        )
        if not any(_type_matches(instance, expected) for expected in expected_types):
            errors.append(
                f"{path}: expected type {expected_types!r}, got {type(instance).__name__}"
            )
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in enum {schema['enum']!r}")
    if (
        "minimum" in schema
        and _type_matches(instance, "number")
        and instance < schema["minimum"]
    ):
        errors.append(f"{path}: {instance!r} is below minimum {schema['minimum']!r}")
    if (
        "minLength" in schema
        and isinstance(instance, str)
        and len(instance) < schema["minLength"]
    ):
        errors.append(f"{path}: string shorter than minLength {schema['minLength']!r}")
    if isinstance(instance, dict):
        for required in schema.get("required", []):
            if required not in instance:
                errors.append(f"{path}: missing required property {required!r}")
        properties = schema.get("properties", {})
        for key, value in instance.items():
            if key in properties:
                errors.extend(_validate(value, properties[key], root, f"{path}.{key}"))
            elif "additionalProperties" in schema:
                additional = schema["additionalProperties"]
                if additional is False:
                    errors.append(f"{path}: unexpected property {key!r}")
                elif isinstance(additional, dict):
                    errors.extend(_validate(value, additional, root, f"{path}.{key}"))
    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            errors.extend(_validate(item, schema["items"], root, f"{path}[{index}]"))
    return errors


def _assert_valid(instance: Any, schema: dict[str, Any]) -> None:
    errors = _validate(instance, schema, schema, "$")
    assert not errors, "; ".join(errors)


def _assert_invalid(instance: Any, schema: dict[str, Any]) -> None:
    errors = _validate(instance, schema, schema, "$")
    assert errors, f"Expected schema to reject {instance!r}"


def _exported_schemas() -> dict[tuple[str, str], dict[str, Any]]:
    return {
        ("config", "yaml"): yaml.safe_load(render_schema("config", "yaml")),
        ("config", "json"): json.loads(render_schema("config", "json")),
        ("profile", "yaml"): yaml.safe_load(render_schema("profile", "yaml")),
        ("profile", "json"): json.loads(render_schema("profile", "json")),
    }


# ---------------------------------------------------------------------------
# AC-1: default config YAML output
# ---------------------------------------------------------------------------


def test_schema_cli_default_yaml() -> None:
    result = CliRunner().invoke(app, ["schema"])

    assert result.exit_code == 0, result.output
    schema = yaml.safe_load(result.stdout)
    assert schema["$schema"] == JSON_SCHEMA_DRAFT_2020_12
    assert isinstance(schema["title"], str) and schema["title"]
    assert isinstance(schema["description"], str) and schema["description"]
    properties = schema["properties"]
    for key in ("extends", "workers", "sandboxes", "checks", "stages"):
        assert key in properties

    # CLI default equals the public builder defaults.
    assert schema == build_json_schema("config")


# ---------------------------------------------------------------------------
# AC-2: profile target
# ---------------------------------------------------------------------------


def test_schema_cli_profile_target() -> None:
    result = CliRunner().invoke(app, ["schema", "--target", "profile"])

    assert result.exit_code == 0, result.output
    schema = yaml.safe_load(result.stdout)
    assert schema["$schema"] == JSON_SCHEMA_DRAFT_2020_12
    assert schema["additionalProperties"] is False
    expected = {
        "agent",
        "workers",
        "sandboxes",
        "stage_defaults",
        "stages",
        "budget",
        "retry",
        "guardrails",
        "sandbox",
    }
    assert set(schema["properties"]) == expected
    for definition in schema["$defs"].values():
        if definition.get("type") == "object" and "additionalProperties" in definition:
            assert definition["additionalProperties"] is False
    assert "command" in schema["$defs"]["CheckConfig"]["properties"]


# ---------------------------------------------------------------------------
# AC-3: --output file handling and CLI error exits
# ---------------------------------------------------------------------------


def test_schema_cli_output_and_errors(tmp_path: Path) -> None:
    runner = CliRunner()
    out = tmp_path / "nested" / "schemas" / "config.json"

    result = runner.invoke(app, ["schema", "--format", "json", "-o", str(out)])
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["$schema"] == JSON_SCHEMA_DRAFT_2020_12
    assert written == json.loads(render_schema("config", "json"))

    # Existing files are overwritten.
    out.write_text("stale", encoding="utf-8")
    result = runner.invoke(app, ["schema", "--format", "json", "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert json.loads(out.read_text(encoding="utf-8")) == written

    # Writing to a directory fails with exit code 1.
    result = runner.invoke(app, ["schema", "-o", str(tmp_path)])
    assert result.exit_code == 1
    assert "Schema Error" in result.stderr
    assert result.stdout == ""

    # A parent path that is a regular file also fails cleanly with exit code 1.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    result = runner.invoke(app, ["schema", "-o", str(blocker / "config.yaml")])
    assert result.exit_code == 1
    assert "Schema Error" in result.stderr
    assert result.stdout == ""

    # Invalid option values are rejected by Typer validation with exit code 2.
    result = runner.invoke(app, ["schema", "--target", "bogus"])
    assert result.exit_code == 2
    result = runner.invoke(app, ["schema", "--format", "xml"])
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# AC-4: deterministic and equivalent rendering
# ---------------------------------------------------------------------------


def test_schema_deterministic_and_equivalent() -> None:
    runner = CliRunner()
    for target in ("config", "profile"):
        yaml_text = render_schema(target, "yaml")
        json_text = render_schema(target, "json")
        assert yaml_text.endswith("\n")
        assert json_text.endswith("\n")
        assert not yaml_text.endswith("\n\n")
        assert not json_text.endswith("\n\n")
        assert yaml.safe_load(yaml_text) == json.loads(json_text)
        assert render_schema(target, "yaml") == yaml_text
        assert render_schema(target, "json") == json_text

        first_yaml = runner.invoke(app, ["schema", "--target", target])
        second_yaml = runner.invoke(app, ["schema", "--target", target])
        assert first_yaml.exit_code == second_yaml.exit_code == 0
        assert first_yaml.stdout == second_yaml.stdout == yaml_text

        first_json = runner.invoke(
            app, ["schema", "--target", target, "--format", "json"]
        )
        second_json = runner.invoke(
            app, ["schema", "--target", target, "--format", "json"]
        )
        assert first_json.exit_code == second_json.exit_code == 0
        assert first_json.stdout == second_json.stdout == json_text

    bad_target: Any = "bogus"
    bad_format: Any = "toml"
    with pytest.raises(ValueError):
        build_json_schema(bad_target)
    with pytest.raises(ValueError):
        render_schema("config", bad_format)


# ---------------------------------------------------------------------------
# AC-5: real YAML/TOML samples and negative validation cases
# ---------------------------------------------------------------------------

_YAML_CONFIG_MAPPING_CHECKS = """
version: "1"
extends: base.yaml
agent: copilot
workers:
  coder:
    agent: copilot
    command: copilot --acp
sandboxes:
  strict:
    backend: bwrap
stages:
  build:
    worker: coder
    sandbox: strict
    checks:
      - lint
      - name: inline-review
        prompt: prompts/review.md
checks:
  lint:
    command: uv run ruff check
  test:
    cmd: uv run pytest
  fmt: uv run ruff format --check
"""

_TOML_CONFIG_MAPPING_CHECKS = """
version = "1"
extends = ["base.toml"]

[agent]
name = "copilot"
command = "copilot --acp"

[workers.coder]
agent = "copilot"
command = ["copilot", "--acp"]

[sandboxes.strict]
backend = "bwrap"

[stages.build]
worker = "coder"
sandbox = "strict"
checks = ["lint", "test"]

[checks.lint]
command = "uv run ruff check"

[checks.test]
cmd = "uv run pytest"

[checks.fmt]
command = "uv run ruff format --check"
"""

_YAML_CONFIG_ARRAY_CHECKS = """
version: "1"
checks:
  - lint
  - name: test
    cmd: uv run pytest
"""

_YAML_PROFILE = """
agent:
  name: copilot
  command: copilot --acp
workers:
  coder:
    agent: copilot
    command: [copilot, --acp]
sandboxes:
  strict:
    backend: bwrap
stage_defaults:
  sandbox: strict
  agent: copilot
stages:
  build:
    worker: coder
    checks: [lint]
    command: copilot --acp
budget:
  max_turns: 8
  max_cost_usd: 1.5
retry:
  max_attempts: 2
guardrails:
  enabled: true
  denied_commands: ["rm -rf"]
sandbox:
  backend: bwrap
  network: host
"""

_TOML_PROFILE = """
[agent]
name = "copilot"
command = ["copilot", "--acp"]

[workers.coder]
agent = "copilot"
command = "copilot --acp"

[sandboxes.strict]
backend = "bwrap"

[stage_defaults]
sandbox = "strict"

[stages.review]
agent = "copilot"
checks = ["validate-review"]

[budget]
max_tokens_per_run = 250000
max_turns = 8

[retry]
max_attempts = 3

[guardrails]
enabled = true

[sandbox]
backend = "bwrap"
"""


def test_schema_validates_real_samples() -> None:
    schemas = _exported_schemas()

    config_samples = [
        ("yaml-mapping-checks", yaml.safe_load(_YAML_CONFIG_MAPPING_CHECKS)),
        ("toml-mapping-checks", tomllib.loads(_TOML_CONFIG_MAPPING_CHECKS)),
        ("yaml-array-checks", yaml.safe_load(_YAML_CONFIG_ARRAY_CHECKS)),
    ]
    for _label, sample in config_samples:
        # The samples are genuinely accepted by runtime validation too.
        FactoryConfig.model_validate(sample)
        for fmt in ("yaml", "json"):
            _assert_valid(sample, schemas[("config", fmt)])

    profile_samples = [
        ("yaml-profile", yaml.safe_load(_YAML_PROFILE)),
        ("toml-profile", tomllib.loads(_TOML_PROFILE)),
    ]
    for _label, sample in profile_samples:
        ProfileConfig.model_validate(sample)
        for fmt in ("yaml", "json"):
            _assert_valid(sample, schemas[("profile", fmt)])

    invalid_cases = [
        ("profile", {"unknown_profile_key": True}),
        ("profile", {"agent": {"bogus": 1}}),
        ("profile", {"sandbox": {"backend": "docker"}}),
        ("config", {"sandbox": {"backend": "docker"}}),
        ("config", {"extends": 123}),
        ("config", {"extends": ["ok", 3]}),
        ("config", {"checks": {"lint": 42}}),
        ("config", {"checks": {"lint": {"command": 42}}}),
        ("config", {"checks": [{"cmd": "echo hi"}]}),
        ("profile", {"guardrails": {"allowed_paths": ["/tmp/allowed"]}}),
    ]
    for target, instance in invalid_cases:
        for fmt in ("yaml", "json"):
            _assert_invalid(instance, schemas[(target, fmt)])


def test_schema_omits_deprecated_allowed_paths() -> None:
    """Removed deprecated no-op field is absent from exported schemas."""
    schemas = _exported_schemas()
    for fmt in ("yaml", "json"):
        config_properties = schemas[("config", fmt)]["$defs"]["GuardrailsConfig"][
            "properties"
        ]
        assert "allowed_paths" not in config_properties
        profile_properties = schemas[("profile", fmt)]["$defs"][
            "GuardrailsProfileConfig"
        ]["properties"]
        assert "allowed_paths" not in profile_properties


# ---------------------------------------------------------------------------
# AC-6: help and documentation
# ---------------------------------------------------------------------------


def test_schema_cli_help_and_docs() -> None:
    result = CliRunner().invoke(app, ["schema", "--help"])
    assert result.exit_code == 0, result.output
    for option in ("--target", "--format", "--output", "-o"):
        assert option in result.output

    docs = Path(__file__).resolve().parents[1] / "docs" / "configuration.md"
    text = docs.read_text(encoding="utf-8")
    for needle in (
        "acp-factory schema",
        "yaml-language-server",
        ".taplo.toml",
        "--target",
        "--format",
        "--output",
    ):
        assert needle in text

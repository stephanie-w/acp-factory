"""Unit tests for offline config inheritance via top-level ``extends``."""

from __future__ import annotations

from pathlib import Path

import pytest

from acp_factory.config import (
    CheckConfig,
    ConfigInheritanceError,
    FactoryConfig,
    ProfileConfig,
    load_config_data_with_extends,
)
from acp_factory.config.inheritance import (
    MAX_EXTENDS_DEPTH,
    merge_config_dicts,
    normalize_extends_entries,
    resolve_extends_entry,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_extends_single_yaml_path_and_chain_order(tmp_path: Path) -> None:
    base = _write(
        tmp_path / "catalog" / "base.yaml",
        """\
agent:
  name: claude
  model: sonnet
checks:
  lint:
    command: ruff check .
  test:
    command: pytest
""",
    )
    leaf = _write(
        tmp_path / "repo" / ".factory" / "config.yaml",
        """\
extends: ../../catalog/base.yaml
checks:
  test:
    command: pytest -m "not slow"
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    assert cfg.extends == ["../../catalog/base.yaml"]
    assert cfg.agent.name == "claude"
    assert cfg.agent.model == "sonnet"
    assert cfg.named_checks["lint"].cmd == "ruff check ."
    assert cfg.named_checks["test"].cmd == 'pytest -m "not slow"'
    assert cfg.config_chain == (base.resolve(), leaf.resolve())


def test_extends_mixed_formats_multi_path_left_to_right(tmp_path: Path) -> None:
    first = _write(
        tmp_path / "first.yaml",
        """\
agent:
  name: first
  model: m1
checks:
  lint:
    command: lint-first
  test:
    command: test-first
env:
  A: first
  B: first
""",
    )
    second = _write(
        tmp_path / "second.toml",
        """\
[agent]
model = "m2"

[checks.lint]
command = "lint-second"

[env]
B = "second"
C = "second"
""",
    )
    third = _write(
        tmp_path / "third.yml",
        """\
checks:
  lint:
    command: lint-third
env:
  C: third
""",
    )
    leaf = _write(
        tmp_path / "repo" / "config.toml",
        'extends = ["../first.yaml", "../second.toml", "../third.yml"]\n',
    )

    cfg = FactoryConfig.from_file(leaf)

    assert cfg.agent.name == "first"
    assert cfg.agent.model == "m2"
    assert cfg.named_checks["lint"].cmd == "lint-third"
    assert cfg.named_checks["test"].cmd == "test-first"
    assert cfg.env == {"A": "first", "B": "second", "C": "third"}
    assert cfg.config_chain == (
        first.resolve(),
        second.resolve(),
        third.resolve(),
        leaf.resolve(),
    )


def test_extends_normalization_and_extends_field_preserved(tmp_path: Path) -> None:
    base = _write(tmp_path / "base.yaml", "agent:\n  name: base\n")
    leaf = _write(
        tmp_path / "leaf.yaml",
        "extends: base.yaml\nagent:\n  name: leaf\n",
    )

    assert normalize_extends_entries(None) == []
    assert normalize_extends_entries(" base.yaml ") == ["base.yaml"]
    assert FactoryConfig(extends=None).extends == []
    assert FactoryConfig(extends="a.yaml").extends == ["a.yaml"]
    assert FactoryConfig(extends=["a.yaml", "b.toml"]).extends == [
        "a.yaml",
        "b.toml",
    ]

    cfg = FactoryConfig.from_file(leaf)
    assert cfg.extends == ["base.yaml"]
    assert cfg.config_chain == (base.resolve(), leaf.resolve())


@pytest.mark.parametrize(
    "raw",
    [
        'extends: ""\n',
        'extends: "   "\n',
        "extends: 42\n",
        "extends:\n  - 123\n",
        "extends:\n  - null\n",
    ],
)
def test_extends_rejects_bad_shapes(tmp_path: Path, raw: str) -> None:
    leaf = _write(tmp_path / "bad.yaml", raw)
    with pytest.raises(ConfigInheritanceError):
        FactoryConfig.from_file(leaf)


@pytest.mark.parametrize(
    "uri",
    [
        "https://example.com/base.yaml",
        "http://example.com/base.toml",
        "git://example.com/repo.git",
        "ssh://host/path/base.yaml",
        "custom+scheme://host/base.yaml",
    ],
)
def test_extends_rejects_remote_uris(tmp_path: Path, uri: str) -> None:
    leaf = _write(tmp_path / "remote.yaml", f'extends: "{uri}"\n')
    with pytest.raises(ConfigInheritanceError, match="Remote extends target"):
        FactoryConfig.from_file(leaf)
    with pytest.raises(ConfigInheritanceError):
        normalize_extends_entries([uri])


def test_extends_resolution_precedence_absolute_tilde_declaring_and_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    abs_base = _write(tmp_path / "abs" / "base.yaml", "agent:\n  name: absolute\n")
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    tilde_base = _write(home / "base.yaml", "agent:\n  name: tilde\n")

    declaring = _write(
        tmp_path / "declaring" / "config.yaml",
        f'extends:\n  - "{abs_base}"\n  - "~/base.yaml"\n',
    )
    cfg = FactoryConfig.from_file(declaring)
    assert cfg.agent.name == "tilde"
    assert cfg.config_chain == (
        abs_base.resolve(),
        tilde_base.resolve(),
        declaring.resolve(),
    )

    sibling = _write(tmp_path / "declaring" / "base.yaml", "agent:\n  name: sibling\n")
    relative_leaf = _write(
        tmp_path / "declaring" / "relative.yaml",
        "extends: base.yaml\n",
    )
    cfg = FactoryConfig.from_file(relative_leaf)
    assert cfg.agent.name == "sibling"
    assert cfg.config_chain == (sibling.resolve(), relative_leaf.resolve())

    catalog = tmp_path / "catalog"
    resource_base = _write(
        catalog / "factories" / "python.yaml", "agent:\n  name: resource\n"
    )
    resource_leaf = _write(
        tmp_path / "repo" / ".factory" / "config.toml",
        f"""\
extends = ["factories/python.yaml"]
resource_dirs = ["{catalog}"]
""",
    )
    cfg = FactoryConfig.from_file(resource_leaf)
    assert cfg.agent.name == "resource"
    assert cfg.config_chain == (resource_base.resolve(), resource_leaf.resolve())

    env_catalog = tmp_path / "env-catalog"
    env_base = _write(env_catalog / "base.yml", "agent:\n  name: env\n")
    env_leaf = _write(
        tmp_path / "repo2" / "config.yaml",
        "extends: base.yml\n",
    )
    monkeypatch.setenv("FACTORY_RESOURCES_DIR", str(env_catalog))
    cfg = FactoryConfig.from_file(env_leaf)
    assert cfg.agent.name == "env"
    assert cfg.config_chain == (env_base.resolve(), env_leaf.resolve())


def test_extends_resolution_uses_env_resource_dirs_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_one = tmp_path / "one"
    catalog_two = tmp_path / "two"
    env_base = _write(catalog_two / "nested.yaml", "agent:\n  name: second\n")
    monkeypatch.setenv(
        "FACTORY_RESOURCES_DIRS",
        f'["{catalog_one}", "{catalog_two}"]',
    )

    leaf = _write(tmp_path / "repo" / "config.yaml", "extends: nested.yaml\n")
    cfg = FactoryConfig.from_file(leaf)

    assert cfg.agent.name == "second"
    assert cfg.config_chain == (env_base.resolve(), leaf.resolve())


def test_extends_missing_base_lists_searched_locations(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    leaf = _write(
        tmp_path / "repo" / "config.yaml",
        "extends: factories/missing.yaml\nresource_dirs:\n  - ../catalog\n",
    )

    with pytest.raises(FileNotFoundError) as exc_info:
        FactoryConfig.from_file(leaf)

    message = str(exc_info.value)
    assert "factories/missing.yaml" in message
    assert str(leaf.resolve()) in message
    assert str(leaf.parent.resolve()) in message
    assert str(catalog.resolve()) in message


def test_extends_rejects_unsupported_extension(tmp_path: Path) -> None:
    _write(tmp_path / "base.json", '{"agent": {"name": "x"}}')
    leaf = _write(tmp_path / "config.yaml", "extends: base.json\n")

    with pytest.raises(ValueError, match="Unsupported config file extension"):
        FactoryConfig.from_file(leaf)

    with pytest.raises(ValueError, match="Unsupported config file extension"):
        resolve_extends_entry("base.json", leaf)

    leaf_json = _write(tmp_path / "config.json", "{}")
    with pytest.raises(ValueError, match="Unsupported config file extension"):
        FactoryConfig.from_file(leaf_json)


def test_extends_recursive_chain_multi_level(tmp_path: Path) -> None:
    root = _write(
        tmp_path / "root.toml",
        """\
[agent]
name = "root"
model = "root-model"

[checks.test]
command = "root-test"
""",
    )
    middle = _write(
        tmp_path / "middle.yaml",
        """\
extends: root.toml
agent:
  model: middle-model
checks:
  test:
    timeout: 90
""",
    )
    leaf = _write(
        tmp_path / "leaf.yml",
        """\
extends: middle.yaml
checks:
  test:
    command: leaf-test
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    assert cfg.agent.name == "root"
    assert cfg.agent.model == "middle-model"
    assert cfg.named_checks["test"].cmd == "leaf-test"
    assert cfg.named_checks["test"].timeout == 90
    assert cfg.config_chain == (root.resolve(), middle.resolve(), leaf.resolve())


def test_extends_direct_cycle_detected(tmp_path: Path) -> None:
    leaf = _write(tmp_path / "a.yaml", "extends: a.yaml\n")
    with pytest.raises(ConfigInheritanceError) as exc_info:
        FactoryConfig.from_file(leaf)
    message = str(exc_info.value)
    assert "Circular config extends detected" in message
    assert f"{leaf.resolve()} -> {leaf.resolve()}" in message


def test_extends_indirect_cycle_detected(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.yaml", "extends: b.yaml\n")
    b = _write(tmp_path / "b.yaml", "extends: a.yaml\n")
    with pytest.raises(ConfigInheritanceError) as exc_info:
        FactoryConfig.from_file(a)
    message = str(exc_info.value)
    assert "Circular config extends detected" in message
    assert f"{a.resolve()} -> {b.resolve()} -> {a.resolve()}" in message


def test_extends_diamond_deduplicates_without_clobbering(tmp_path: Path) -> None:
    common = _write(
        tmp_path / "common.yaml",
        """\
agent:
  name: common
  model: common-model
checks:
  lint:
    command: common-lint
""",
    )
    left = _write(
        tmp_path / "left.yaml",
        """\
extends: common.yaml
agent:
  model: left-model
checks:
  lint:
    command: left-lint
""",
    )
    right = _write(
        tmp_path / "right.yaml",
        """\
extends: common.yaml
checks:
  test:
    command: right-test
""",
    )
    leaf = _write(
        tmp_path / "child.yaml",
        """\
extends:
  - left.yaml
  - right.yaml
agent:
  name: child
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    assert cfg.config_chain == (
        common.resolve(),
        left.resolve(),
        right.resolve(),
        leaf.resolve(),
    )
    assert cfg.agent.name == "child"
    assert cfg.agent.model == "left-model"
    assert cfg.named_checks["lint"].cmd == "left-lint"
    assert cfg.named_checks["test"].cmd == "right-test"


def test_extends_config_chain_preserved_through_overlays(tmp_path: Path) -> None:
    base = _write(
        tmp_path / "base.yaml",
        """\
agent:
  name: base
stages:
  build:
    agent: base
    prompt: "Build the thing."
""",
    )
    leaf = _write(
        tmp_path / "leaf.yaml",
        "extends: base.yaml\n",
    )
    expected_chain = (base.resolve(), leaf.resolve())

    cfg = FactoryConfig.from_file(leaf)
    assert cfg.config_chain == expected_chain
    assert FactoryConfig().config_chain == ()

    profiled = cfg.with_profile(ProfileConfig(), name="ci")
    assert profiled.config_chain == expected_chain

    resolved = cfg.resolve_stage("build")
    assert resolved.config_chain == expected_chain

    overridden = cfg.with_overrides(stage="build", model="override-model")
    assert overridden.config_chain == expected_chain

    fleet = cfg.with_fleet_overlay()
    assert fleet.config_chain == expected_chain


def test_extends_merges_map_sections_and_clears_entries(tmp_path: Path) -> None:
    _write(
        tmp_path / "base.yaml",
        """\
workers:
  impl:
    agent: opencode
    model: sonnet
    timeout: 300
    env:
      A: base-a
      B: base-b
  reviewer:
    agent: copilot
sandboxes:
  box:
    backend: bwrap
    image: base-image
    extra_ro_paths: ["/base"]
stages:
  build:
    worker: impl
    model: sonnet
    checks: [lint]
    env:
      BASE: "1"
      OVERRIDE: old
flows:
  pr:
    entry: triage
    open_questions_stages: [spec]
    transitions:
      build:
        READY:
          label: factory:review
          action: none
env:
  A: base
  B: base
checks:
  lint:
    command: ruff check .
    timeout: 120
  test:
    cmd: pytest
fleet:
  repositories:
    org/a: /tmp/a
    org/b: /tmp/b
""",
    )
    leaf = _write(
        tmp_path / "leaf.yaml",
        """\
extends: base.yaml
workers:
  impl:
    model: opus
    command: ["claude", "acp"]
  extra:
    agent: codex
  reviewer: null
sandboxes:
  box:
    image: ""
  other:
    backend: podman
    image: other-image
stages:
  build:
    model: opus
    checks: []
    env:
      OVERRIDE: new
      C: "3"
flows:
  pr:
    entry: ""
    open_questions_stages: []
    transitions:
      build:
        READY:
          label: factory:pr-ready
        DEFAULT:
          label: factory:needs-human
env:
  B: child
  C: new
checks:
  lint:
    command: ruff check --fix .
  review:
    prompt: Review this
  test: null
fleet:
  repositories:
    org/b: /tmp/b2
    org/c: /tmp/c
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    assert set(cfg.workers) == {"impl", "extra"}
    impl = cfg.workers["impl"]
    assert impl.agent is None
    assert impl.command == ["claude", "acp"]
    assert impl.model == "opus"
    assert impl.timeout == 300
    assert impl.env == {"A": "base-a", "B": "base-b"}
    assert cfg.workers["extra"].agent == "codex"

    box = cfg.sandboxes["box"]
    assert box.backend == "bwrap"
    assert box.image is None
    assert box.extra_ro_paths == ["/base"]
    assert cfg.sandboxes["other"].backend == "podman"
    assert cfg.sandboxes["other"].image == "other-image"

    build = cfg.stages["build"]
    assert build.worker == "impl"
    assert build.model == "opus"
    assert build.checks == []
    assert build.env == {"BASE": "1", "OVERRIDE": "new", "C": "3"}

    flow = cfg.flows["pr"]
    assert flow.entry is None
    assert flow.open_questions_stages == []
    assert flow.transitions["build"]["READY"].label == "factory:pr-ready"
    assert flow.transitions["build"]["DEFAULT"].label == "factory:needs-human"

    assert cfg.env == {"A": "base", "B": "child", "C": "new"}
    assert set(cfg.named_checks) == {"lint", "review"}
    assert cfg.named_checks["lint"].cmd == "ruff check --fix ."
    assert cfg.named_checks["lint"].timeout == 120
    assert cfg.named_checks["review"].prompt == "Review this"
    assert cfg.fleet is not None
    assert cfg.fleet.repositories == {
        "org/a": "/tmp/a",
        "org/b": "/tmp/b2",
        "org/c": "/tmp/c",
    }


def test_extends_empty_maps_clear_inherited_maps(tmp_path: Path) -> None:
    _write(
        tmp_path / "base.yaml",
        """\
env:
  A: base
workers:
  impl:
    agent: opencode
checks:
  test:
    command: pytest
fleet:
  repositories:
    org/a: /tmp/a
""",
    )
    leaf = _write(
        tmp_path / "leaf.yaml",
        """\
extends: base.yaml
env: {}
workers: {}
checks: {}
fleet:
  repositories: {}
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    assert cfg.env == {}
    assert cfg.workers == {}
    assert cfg.named_checks == {}
    assert cfg.checks == []
    assert cfg.fleet is not None
    assert cfg.fleet.repositories == {}


def test_extends_checks_switch_cmd_prompt_and_shorthand(tmp_path: Path) -> None:
    _write(
        tmp_path / "base.yaml",
        """\
checks:
  test:
    cmd: old-test
    timeout: 30
  review:
    prompt: old-review
    timeout: 60
  lint:
    cmd: old-lint
    timeout: 10
""",
    )
    leaf = _write(
        tmp_path / "leaf.yaml",
        """\
extends: base.yaml
checks:
  test: new-test
  review:
    command: new-review-command
  lint:
    prompt: new-lint-prompt
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    test_check = cfg.named_checks["test"]
    assert test_check.cmd == "new-test"
    assert test_check.timeout == 30
    assert test_check.prompt is None

    review_check = cfg.named_checks["review"]
    assert review_check.cmd == "new-review-command"
    assert review_check.prompt is None
    assert review_check.timeout == 60

    lint_check = cfg.named_checks["lint"]
    assert lint_check.cmd is None
    assert lint_check.prompt == "new-lint-prompt"
    assert lint_check.timeout == 10


def test_extends_checks_list_replaces_inherited_checks(tmp_path: Path) -> None:
    _write(
        tmp_path / "base.yaml",
        """\
checks:
  lint:
    command: lint-base
""",
    )
    leaf = _write(
        tmp_path / "leaf.yaml",
        """\
extends: base.yaml
checks:
  - pytest
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    assert [check.cmd for check in cfg.checks] == ["pytest"]
    assert cfg.named_checks == {}


def test_extends_agent_and_stage_identity_mutual_exclusion(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path / "base.yaml",
        """\
agent:
  name: claude
  command: ["claude", "acp"]
  model: sonnet
stages:
  build:
    agent: claude
    command: ["claude", "acp"]
    model: sonnet
  review:
    agent: claude
    model: haiku
""",
    )
    leaf = _write(
        tmp_path / "leaf.yaml",
        """\
extends: base.yaml
agent:
  name: opencode
stages:
  build:
    command: ["opencode", "acp"]
  review:
    agent: copilot
""",
    )

    cfg = FactoryConfig.from_file(leaf)

    assert cfg.agent.name == "opencode"
    assert cfg.agent.command is None
    assert cfg.agent.model == "sonnet"

    assert cfg.stages["build"].agent is None
    assert cfg.stages["build"].command == ["opencode", "acp"]
    assert cfg.stages["build"].model == "sonnet"

    assert cfg.stages["review"].agent == "copilot"
    assert cfg.stages["review"].command is None
    assert cfg.stages["review"].model == "haiku"

    command_base = _write(
        tmp_path / "command_base.yaml",
        "agent:\n  name: claude\n  command: ['claude', 'acp']\n  model: sonnet\n",
    )
    command_leaf = _write(
        tmp_path / "command_leaf.yaml",
        "extends: command_base.yaml\nagent:\n  command: 'copilot acp'\n",
    )
    cfg = FactoryConfig.from_file(command_leaf)
    assert cfg.agent.name == "copilot"
    assert cfg.agent.command == ["copilot", "acp"]
    assert cfg.agent.model == "sonnet"
    assert cfg.config_chain == (command_base.resolve(), command_leaf.resolve())


def test_extends_clears_nullable_strings_lists_and_resource_dirs(
    tmp_path: Path,
) -> None:
    base_res = tmp_path / "res-base"
    child_res = tmp_path / "res-child"
    _write(
        tmp_path / "base.yaml",
        f"""\
resources_dir: res-base
resource_dirs: ["{base_res}"]
runs_dir: /tmp/base-runs
base_branch: develop
default_profile: ci
instructions: [base-instructions.md]
setup: ["uv sync"]
context_commands: ["git status"]
strip_env: [OLD]
keep_env: [KEEP]
diff_ignore_patterns: ["*.lock"]
agent:
  model: sonnet
  persona: base-persona
  mode: plan
sandbox:
  image: base-image
""",
    )
    leaf = _write(
        tmp_path / "leaf.yaml",
        f"""\
extends: base.yaml
resources_dir: ""
resource_dirs: ["{child_res}", "{base_res}"]
runs_dir: ""
base_branch: ""
default_profile: ""
instructions: []
setup: []
context_commands: []
strip_env: []
keep_env: []
diff_ignore_patterns: []
agent:
  model: ""
  persona: ""
  mode: ""
sandbox:
  image: ""
""",
    )
    cfg = FactoryConfig.from_file(leaf)

    assert cfg.resources_dir is None
    assert cfg.resource_dirs == [str(child_res.resolve()), str(base_res.resolve())]
    assert cfg.runs_dir is None
    assert cfg.base_branch is None
    assert cfg.default_profile is None
    assert cfg.instructions == []
    assert cfg.setup == []
    assert cfg.context_commands == []
    assert cfg.strip_env == []
    assert cfg.keep_env == []
    assert cfg.diff_ignore_patterns == []
    assert cfg.agent.model is None
    assert cfg.agent.persona is None
    assert cfg.agent.mode is None
    assert cfg.sandbox.image is None

    clear_leaf = _write(
        tmp_path / "clear_leaf.yaml",
        "extends: base.yaml\nresource_dirs: []\n",
    )
    cleared = FactoryConfig.from_file(clear_leaf)
    assert cleared.resource_dirs == []


def test_extends_relative_path_provenance_resolves_against_declaring_file(
    tmp_path: Path,
) -> None:
    catalog_dir = tmp_path / "catalog"
    _write(
        catalog_dir / "agents" / "reviewer.agent.md",
        "Reviewer persona from catalog.",
    )
    _write(catalog_dir / "prompts" / "build.md", "Build prompt from catalog.")
    _write(catalog_dir / "personas" / "p.md", "Persona p from catalog.")
    _write(catalog_dir / "instructions" / "style.md", "Style instructions.")
    _write(catalog_dir / "skills" / "foo" / "SKILL.md", "Foo skill.")
    _write(catalog_dir / "prompts" / "check.md", "Prompt check from catalog.")
    (catalog_dir / "resources").mkdir(parents=True)
    (catalog_dir / "extra-catalog").mkdir(parents=True)

    base = _write(
        catalog_dir / "base.yaml",
        """\
resources_dir: resources
resource_dirs: [extra-catalog]
instructions: [style.md, missing-style.md]
agent:
  persona: agents/reviewer.agent.md
  skills: [foo, bundled-identifier]
  instructions: [style.md]
workers:
  w:
    persona: agents/reviewer.agent.md
    skills: [foo]
    instructions: [style.md]
stages:
  build:
    persona: p.md
    prompt: prompts/build.md
    skills: [foo]
    instructions: [style.md]
    branches:
      - name: security
        persona: agents/reviewer.agent.md
        prompt: prompts/build.md
        skills: [foo]
        instructions: [style.md]
    checks:
      - name: inline
        prompt: prompts/build.md
        persona: agents/reviewer.agent.md
        skills: [foo]
        instructions: [style.md]
checks:
  rev:
    prompt: prompts/check.md
    persona: agents/reviewer.agent.md
    skills: [foo]
    instructions: [style.md]
  inline_text:
    prompt: |
      Multi-line inline
      prompt stays inline.
""",
    )
    leaf = _write(
        tmp_path / "repo" / ".factory" / "config.yaml",
        "extends: ../../catalog/base.yaml\n",
    )

    cfg = FactoryConfig.from_file(leaf)

    reviewer = str((catalog_dir / "agents" / "reviewer.agent.md").resolve())
    build_prompt = str((catalog_dir / "prompts" / "build.md").resolve())
    persona_p = str((catalog_dir / "personas" / "p.md").resolve())
    style = str((catalog_dir / "instructions" / "style.md").resolve())
    foo_skill = str((catalog_dir / "skills" / "foo" / "SKILL.md").resolve())
    check_prompt = str((catalog_dir / "prompts" / "check.md").resolve())

    assert cfg.resources_dir == str((catalog_dir / "resources").resolve())
    assert cfg.resource_dirs == [str((catalog_dir / "extra-catalog").resolve())]
    assert cfg.instructions == [style, "missing-style.md"]

    assert cfg.agent.persona == reviewer
    assert cfg.agent.skills == [foo_skill, "bundled-identifier"]
    assert cfg.agent.instructions == [style]

    worker = cfg.workers["w"]
    assert worker.persona == reviewer
    assert worker.skills == [foo_skill]
    assert worker.instructions == [style]

    stage = cfg.stages["build"]
    assert stage.persona == persona_p
    assert stage.prompt == build_prompt
    assert stage.skills == [foo_skill]
    assert stage.instructions == [style]
    branch = stage.branches[0]
    assert branch.persona == reviewer
    assert branch.prompt == build_prompt
    assert branch.skills == [foo_skill]
    assert branch.instructions == [style]
    inline_check = stage.checks[0]
    assert isinstance(inline_check, CheckConfig)
    assert inline_check.prompt == build_prompt
    assert inline_check.persona == reviewer
    assert inline_check.skills == [foo_skill]
    assert inline_check.instructions == [style]

    rev_check = cfg.named_checks["rev"]
    assert rev_check.prompt == check_prompt
    assert rev_check.persona == reviewer
    assert rev_check.skills == [foo_skill]
    assert rev_check.instructions == [style]
    assert "Multi-line inline" in (cfg.named_checks["inline_text"].prompt or "")
    assert cfg.config_chain == (base.resolve(), leaf.resolve())


def test_extends_absolute_and_tilde_path_provenance_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    catalog_dir = tmp_path / "catalog"
    literal_tilde_style = _write(
        catalog_dir / "~literal-style.md", "Literal tilde style."
    )
    _write(
        catalog_dir / "base.yaml",
        """\
resources_dir: /opt/catalog/resources
resource_dirs:
  - /opt/catalog/extra
  - ~/extra-resources
instructions:
  - /opt/catalog/style.md
  - ~/style.md
  - ~literal-style.md
agent:
  persona: /opt/catalog/agent.md
  skills: [/opt/catalog/skill, ~/skill]
  instructions: [/opt/catalog/agent-inst.md]
workers:
  w:
    persona: ~/worker.md
    skills: [/opt/catalog/skill]
    instructions: [~/worker-inst.md]
stages:
  build:
    persona: /opt/catalog/stage.md
    prompt: ~/prompt.md
    skills: [~/skill]
    instructions: [/opt/catalog/stage-inst.md]
    branches:
      - name: security
        persona: ~/branch.md
        prompt: /opt/catalog/branch.md
        skills: [/opt/catalog/skill]
        instructions: [~/branch-inst.md]
    checks:
      - name: inline
        prompt: /opt/catalog/inline.md
        persona: ~/inline.md
        skills: [~/skill]
        instructions: [/opt/catalog/inline-inst.md]
checks:
  rev:
    prompt: ~/check.md
    persona: /opt/catalog/check.md
    skills: [/opt/catalog/skill]
    instructions: [~/check-inst.md]
""",
    )
    leaf = _write(tmp_path / "leaf.yaml", "extends: catalog/base.yaml\n")

    cfg = FactoryConfig.from_file(leaf)

    assert cfg.resources_dir == "/opt/catalog/resources"
    assert cfg.resource_dirs == ["/opt/catalog/extra", "~/extra-resources"]
    assert cfg.instructions == [
        "/opt/catalog/style.md",
        "~/style.md",
        str(literal_tilde_style.resolve()),
    ]

    assert cfg.agent.persona == "/opt/catalog/agent.md"
    assert cfg.agent.skills == ["/opt/catalog/skill", "~/skill"]
    assert cfg.agent.instructions == ["/opt/catalog/agent-inst.md"]

    worker = cfg.workers["w"]
    assert worker.persona == "~/worker.md"
    assert worker.skills == ["/opt/catalog/skill"]
    assert worker.instructions == ["~/worker-inst.md"]

    stage = cfg.stages["build"]
    assert stage.persona == "/opt/catalog/stage.md"
    assert stage.prompt == "~/prompt.md"
    assert stage.skills == ["~/skill"]
    assert stage.instructions == ["/opt/catalog/stage-inst.md"]
    branch = stage.branches[0]
    assert branch.persona == "~/branch.md"
    assert branch.prompt == "/opt/catalog/branch.md"
    assert branch.skills == ["/opt/catalog/skill"]
    assert branch.instructions == ["~/branch-inst.md"]
    inline_check = stage.checks[0]
    assert isinstance(inline_check, CheckConfig)
    assert inline_check.prompt == "/opt/catalog/inline.md"
    assert inline_check.persona == "~/inline.md"
    assert inline_check.skills == ["~/skill"]
    assert inline_check.instructions == ["/opt/catalog/inline-inst.md"]

    rev_check = cfg.named_checks["rev"]
    assert rev_check.prompt == "~/check.md"
    assert rev_check.persona == "/opt/catalog/check.md"
    assert rev_check.skills == ["/opt/catalog/skill"]
    assert rev_check.instructions == ["~/check-inst.md"]
    assert str(home) not in str(cfg.config_chain)


def test_extends_recursive_depth_limit_rejected(tmp_path: Path) -> None:
    count = MAX_EXTENDS_DEPTH + 2
    for index in range(count):
        if index + 1 < count:
            content = f"extends: config-{index + 1}.yaml\n"
        else:
            content = "agent:\n  name: leaf\n"
        _write(tmp_path / f"config-{index}.yaml", content)

    with pytest.raises(ConfigInheritanceError, match="maximum depth"):
        FactoryConfig.from_file(tmp_path / "config-0.yaml")


def test_extends_file_count_limit_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acp_factory.config import inheritance

    monkeypatch.setattr(inheritance, "MAX_EXTENDS_FILES", 2)
    _write(tmp_path / "base.yaml", "agent:\n  name: base\n")
    _write(tmp_path / "other.yaml", "agent:\n  model: sonnet\n")
    leaf = _write(tmp_path / "leaf.yaml", "extends: [base.yaml, other.yaml]\n")

    with pytest.raises(ConfigInheritanceError, match="maximum of 2 files"):
        FactoryConfig.from_file(leaf)


def test_extends_inline_prompt_and_bundled_skill_unchanged(tmp_path: Path) -> None:
    _write(
        tmp_path / "base.yaml",
        """\
agent:
  persona: You are a careful inline persona without a newline
  skills: [tdd-builder]
stages:
  build:
    prompt: Inline prompt text that is not a file
""",
    )
    leaf = _write(tmp_path / "leaf.yaml", "extends: base.yaml\n")
    cfg = FactoryConfig.from_file(leaf)

    assert cfg.agent.persona == "You are a careful inline persona without a newline"
    assert cfg.agent.skills == ["tdd-builder"]
    assert cfg.stages["build"].prompt == "Inline prompt text that is not a file"


def test_load_config_data_with_extends_returns_merged_mapping_and_chain(
    tmp_path: Path,
) -> None:
    base = _write(tmp_path / "base.toml", '[agent]\nname = "base"\n')
    leaf = _write(
        tmp_path / "leaf.toml",
        'extends = ["base.toml"]\n[agent]\nname = "leaf"\n',
    )

    data, chain = load_config_data_with_extends(leaf)

    assert data["agent"]["name"] == "leaf"
    assert data["extends"] == ["base.toml"]
    assert chain == [base.resolve(), leaf.resolve()]


def test_merge_config_dicts_direct_oracle() -> None:
    merged = merge_config_dicts(
        [
            {"checks": {"lint": {"cmd": "base", "timeout": 10}}},
            {
                "checks": {"lint": {"command": "child"}},
                "resource_dirs": ["/child", "/shared"],
            },
            {"resource_dirs": ["/shared", "/base"]},
        ]
    )
    assert merged["checks"] == {"lint": {"cmd": "child", "timeout": 10}}
    assert merged["resource_dirs"] == ["/shared", "/base", "/child"]

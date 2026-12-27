"""Tests for `.factory/scripts/diff_coverage.py` and `.factory/scripts/diff_mutate.py`."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / ".factory" / "scripts"


def _load_script(name: str) -> ModuleType:
    path = _SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_factory_script_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_parse_diff_added_lines_extracts_hunks() -> None:
    diff_cov = _load_script("diff_coverage")
    diff_text = (
        "diff --git a/src/acp_factory/task.py b/src/acp_factory/task.py\n"
        "--- a/src/acp_factory/task.py\n"
        "+++ b/src/acp_factory/task.py\n"
        "@@ -10,0 +11,3 @@ def foo():\n"
        "+    x = 1\n"
        "+    y = 2\n"
        "+    return x + y\n"
        "@@ -40,2 +43,0 @@ def bar():\n"
        "-    old = 1\n"
        "-    old2 = 2\n"
        "@@ -50 +51 @@ def baz():\n"
        "+    return True\n"
    )
    assert diff_cov.parse_diff_added_lines(diff_text) == {
        "src/acp_factory/task.py": {11, 12, 13, 51}
    }


def test_src_path_to_module_handles_modules_and_init() -> None:
    diff_cov = _load_script("diff_coverage")
    assert diff_cov.src_path_to_module("src/acp_factory/task.py") == "acp_factory.task"
    assert (
        diff_cov.src_path_to_module("src/acp_factory/runner/__init__.py")
        == "acp_factory.runner"
    )
    assert diff_cov.src_path_to_module("tests/test_task.py") is None


def test_summarize_diff_coverage_intersects_changed_lines() -> None:
    diff_cov = _load_script("diff_coverage")
    cov_data = {
        "files": {
            "src/acp_factory/example.py": {
                "executed_lines": [10, 11, 20],
                "missing_lines": [12, 30],
                "missing_branches": [[11, 12], [29, 30]],
            }
        }
    }
    report = diff_cov.summarize_diff_coverage(
        cov_data, {"src/acp_factory/example.py": {10, 11, 12}}
    )
    assert "2/3 changed lines covered (66.7%)" in report
    assert "Uncovered lines: L12" in report
    assert "Uncovered branches: L11->L12" in report
    assert "L30" not in report


def test_generate_mutants_scopes_strictly_to_changed_lines() -> None:
    diff_mut = _load_script("diff_mutate")
    source = (
        "def check(x: int, flag: bool) -> bool:\n"
        "    if x > 0 and flag:\n"
        "        return True\n"
        "    return False\n"
    )
    mutants = diff_mut.generate_mutants(
        "src/acp_factory/example.py",
        "acp_factory.example",
        source,
        changed_lines={2},
    )
    assert mutants
    assert all(m.lineno == 2 for m in mutants)
    mutated_lines = {m.mutated_line for m in mutants}
    assert "if x >= 0 and flag:" in mutated_lines
    assert "if x > 0 or flag:" in mutated_lines


def test_run_mutant_kills_and_leaves_workspace_untouched(tmp_path: Path) -> None:
    diff_mut = _load_script("diff_mutate")
    pkg_dir = tmp_path / "src" / "demo_pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    mod_file = pkg_dir / "logic.py"
    orig_source = "def is_positive(n: int) -> bool:\n    return n > 0\n"
    mod_file.write_text(orig_source, encoding="utf-8")

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_logic.py").write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(tmp_path / 'src')!r})\n"
        "from demo_pkg.logic import is_positive\n"
        "def test_boundary():\n"
        "    assert is_positive(0) is False\n"
        "    assert is_positive(1) is True\n",
        encoding="utf-8",
    )

    mutants = diff_mut.generate_mutants(
        "src/demo_pkg/logic.py",
        "demo_pkg.logic",
        orig_source,
        changed_lines={2},
    )
    assert len(mutants) == 1
    status = diff_mut.run_mutant(
        mutants[0],
        ["tests/test_logic.py"],
        tmp_path,
        per_mutant_timeout=10.0,
    )
    assert status == "killed"
    assert mod_file.read_text(encoding="utf-8") == orig_source


def test_extract_changed_test_nodeids_handles_functions_and_classes(
    tmp_path: Path,
) -> None:
    diff_mut = _load_script("diff_mutate")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "test_sample.py"
    test_file.write_text(
        "def helper():\n"
        "    return 1\n\n"
        "def test_alpha():\n"
        "    assert True\n\n"
        "def test_beta():\n"
        "    assert True\n\n"
        "class TestGroup:\n"
        "    def test_method(self):\n"
        "        assert True\n",
        encoding="utf-8",
    )
    nodeids = diff_mut.extract_changed_test_nodeids(
        tmp_path, {"tests/test_sample.py": {5, 12}}
    )
    assert nodeids == [
        "tests/test_sample.py::test_alpha",
        "tests/test_sample.py::TestGroup::test_method",
    ]


def test_find_target_tests_prioritizes_diff_nodeids_over_monolithic_files(
    tmp_path: Path,
) -> None:
    diff_mut = _load_script("diff_mutate")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    small_direct = tests_dir / "test_store.py"
    small_direct.write_text("import store\ndef test_ok(): pass\n", encoding="utf-8")
    giant_cli = tests_dir / "test_cli.py"
    giant_cli.write_text("import store\n" + ("# padding\n" * 15_000), encoding="utf-8")

    targets = diff_mut.find_target_tests(
        tmp_path,
        "src/pkg/store.py",
        changed_test_nodeids=["tests/test_cli.py::test_new_feature"],
    )
    assert targets == [
        "tests/test_cli.py::test_new_feature",
        "tests/test_store.py",
    ]
    assert "tests/test_cli.py" not in targets

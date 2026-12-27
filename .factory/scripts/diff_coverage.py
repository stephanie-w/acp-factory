#!/usr/bin/env python3
"""Diff-scoped line & branch coverage reporter for acp-factory review context_commands.

Runs targeted pytest coverage in an isolated temp directory (never writing `.coverage`
into the workspace) and reports uncovered lines/branches within the current branch diff.
Always exits 0 so `context_commands` can inject partial diagnostics cleanly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_diff_added_lines(diff_text: str) -> dict[str, set[int]]:
    """Extract added/modified 1-indexed line numbers per file from `git diff -U0` output."""
    changed: dict[str, set[int]] = {}
    current_file: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            changed.setdefault(current_file, set())
        elif line.startswith("@@ ") and current_file is not None:
            match = _HUNK_RE.match(line)
            if not match:
                continue
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count > 0:
                changed[current_file].update(range(start, start + count))
    return {path: lines for path, lines in changed.items() if lines}


def src_path_to_module(rel_path: str) -> str | None:
    """Convert a `src/<pkg>/.../mod.py` path to a dotted Python module name."""
    path = Path(rel_path)
    parts = path.parts
    if len(parts) < 2 or parts[0] != "src" or path.suffix != ".py":
        return None
    mod_parts = list(parts[1:])
    if mod_parts[-1] == "__init__.py":
        mod_parts = mod_parts[:-1]
    else:
        mod_parts[-1] = Path(mod_parts[-1]).stem
    return ".".join(mod_parts) if mod_parts else None


def find_target_tests(repo_root: Path, changed_files: dict[str, set[int]]) -> list[str]:
    """Select test files relevant to the changed `src/` modules for fast execution."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    stems = {
        Path(rel).stem
        for rel in changed_files
        if Path(rel).stem not in {"__init__", "__main__"}
    }
    selected: list[str] = []
    for test_file in sorted(tests_dir.rglob("test_*.py")):
        rel_test = str(test_file.relative_to(repo_root))
        if any(stem in test_file.stem for stem in stems):
            selected.append(rel_test)
            continue
        try:
            text = test_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(
            f".{stem}" in text or f"import {stem}" in text or f"from {stem}" in text
            for stem in stems
        ):
            selected.append(rel_test)
    return selected


def summarize_diff_coverage(
    cov_data: dict[str, object],
    changed_files: dict[str, set[int]],
) -> str:
    """Intersect coverage JSON data with diff line numbers and format a compact report."""
    files_map = cov_data.get("files")
    if not isinstance(files_map, dict):
        return ""
    lines_out: list[str] = []
    total_exec = 0
    total_cov = 0
    for rel_path, diff_lines in sorted(changed_files.items()):
        entry = files_map.get(rel_path)
        if not isinstance(entry, dict):
            continue
        executed = set(entry.get("executed_lines", []))
        missing = set(entry.get("missing_lines", []))
        executable_in_diff = (executed | missing) & diff_lines
        if not executable_in_diff:
            continue
        covered_in_diff = executed & diff_lines
        missing_in_diff = sorted(missing & diff_lines)
        total_exec += len(executable_in_diff)
        total_cov += len(covered_in_diff)

        missing_branches_raw = entry.get("missing_branches", [])
        partial_branches = [
            f"L{b[0]}->L{b[1]}"
            for b in missing_branches_raw
            if isinstance(b, list) and len(b) == 2 and b[0] in diff_lines
        ]
        pct = 100.0 * len(covered_in_diff) / len(executable_in_diff)
        lines_out.append(
            f"- {rel_path}: {len(covered_in_diff)}/{len(executable_in_diff)} "
            f"changed lines covered ({pct:.1f}%)"
        )
        if missing_in_diff:
            fmt_missing = ", ".join(f"L{n}" for n in missing_in_diff[:25])
            suffix = (
                f" (+{len(missing_in_diff) - 25} more)"
                if len(missing_in_diff) > 25
                else ""
            )
            lines_out.append(f"  Uncovered lines: {fmt_missing}{suffix}")
        if partial_branches:
            fmt_branches = ", ".join(partial_branches[:15])
            lines_out.append(f"  Uncovered branches: {fmt_branches}")

    if not lines_out:
        return ""
    total_pct = 100.0 * total_cov / total_exec if total_exec else 100.0
    header = f"Diff coverage summary: {total_cov}/{total_exec} changed lines covered ({total_pct:.1f}%)"
    return "\n".join([header, *lines_out])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-ref",
        default=os.environ.get("FACTORY_BASE_REF") or "main",
        help="Git base ref to diff against (default: $FACTORY_BASE_REF or main).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=22.0,
        help="Timeout in seconds for the pytest coverage run.",
    )
    args = parser.parse_args()
    repo_root = Path.cwd()

    git_bin = shutil.which("git")
    if git_bin is None:
        return 0
    diff_proc = subprocess.run(  # noqa: S603
        [git_bin, "diff", "-U0", f"{args.base_ref}...HEAD", "--", ":(glob)src/**/*.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_proc.returncode != 0:
        return 0

    changed_files = parse_diff_added_lines(diff_proc.stdout)
    if not changed_files:
        return 0

    modules = sorted(
        {m for path in changed_files if (m := src_path_to_module(path)) is not None}
    )
    if not modules:
        return 0

    target_tests = find_target_tests(repo_root, changed_files)
    if not target_tests:
        print(
            "Diff coverage: no matching test files found for changed modules: "
            + ", ".join(modules)
        )
        return 0

    with tempfile.TemporaryDirectory(prefix="factory-diff-cov-") as tmpdir:
        tmp_path = Path(tmpdir)
        cov_json = tmp_path / "cov.json"
        env = {**os.environ, "COVERAGE_FILE": str(tmp_path / ".coverage")}
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            *target_tests,
            *(f"--cov={mod}" for mod in modules),
            "--cov-branch",
            f"--cov-report=json:{cov_json}",
            "-q",
            "-m",
            "not slow",
        ]
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=args.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print(
                f"Diff coverage: timed out after {args.timeout:.0f}s "
                f"({len(target_tests)} test file(s))."
            )
            return 0

        if not cov_json.is_file():
            if proc.returncode != 0:
                print(
                    f"Diff coverage: targeted pytest exited {proc.returncode} without coverage output."
                )
            return 0

        cov_data = json.loads(cov_json.read_text(encoding="utf-8"))
        report = summarize_diff_coverage(cov_data, changed_files)
        if report:
            print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

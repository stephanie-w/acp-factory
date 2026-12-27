#!/usr/bin/env python3
"""Zero-write, diff-scoped AST mutation checker for acp-factory review context_commands.

Mutates only changed `src/**/*.py` lines relative to `$FACTORY_BASE_REF` (or `main`),
injects each mutant into a temp directory via `sitecustomize.py` + `MetaPathFinder`
(never touching the live worktree), runs fast diff-scoped + direct pytest targets
under a strict time budget, and prints surviving mutants for the reviewer.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SMALL_TEST_FILE_BYTES = 100_000

_CMP_MUTATIONS: dict[type[ast.cmpop], tuple[str, str]] = {
    ast.Eq: ("==", "!="),
    ast.NotEq: ("!=", "=="),
    ast.Lt: ("<", "<="),
    ast.LtE: ("<=", "<"),
    ast.Gt: (">", ">="),
    ast.GtE: (">=", ">"),
    ast.Is: (" is ", " is not "),
    ast.IsNot: (" is not ", " is "),
    ast.In: (" in ", " not in "),
    ast.NotIn: (" not in ", " in "),
}


@dataclass(frozen=True)
class Mutant:
    """A single AST-derived line-scoped mutation candidate."""

    rel_path: str
    module_name: str
    lineno: int
    original_line: str
    mutated_line: str
    mutated_source: str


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


def extract_changed_test_nodeids(
    repo_root: Path, changed_test_files: dict[str, set[int]]
) -> list[str]:
    """Return exact pytest node IDs (`path::test_fn` or `path::Cls::test_fn`) overlapping changed lines."""
    nodeids: list[str] = []
    for rel_path, changed_lines in sorted(changed_test_files.items()):
        file_path = repo_root / rel_path
        if not file_path.is_file():
            continue
        try:
            tree = ast.parse(file_path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("test_"):
                    continue
                start = node.lineno
                end = node.end_lineno or start
                if any(start <= ln <= end for ln in changed_lines):
                    nodeids.append(f"{rel_path}::{node.name}")
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not item.name.startswith("test_"):
                            continue
                        start = item.lineno
                        end = item.end_lineno or start
                        if any(start <= ln <= end for ln in changed_lines):
                            nodeids.append(f"{rel_path}::{node.name}::{item.name}")
    return nodeids


def _replace_span(
    lines: list[str],
    lineno: int,
    col_start: int,
    col_end: int,
    replacement: str,
) -> tuple[str, str, str] | None:
    """Replace a single-line slice and return `(orig_line, new_line, full_src)`."""
    idx = lineno - 1
    if idx < 0 or idx >= len(lines):
        return None
    orig_line = lines[idx]
    new_line = orig_line[:col_start] + replacement + orig_line[col_end:]
    if new_line == orig_line:
        return None
    new_lines = list(lines)
    new_lines[idx] = new_line
    return orig_line.strip(), new_line.strip(), "".join(new_lines)


def generate_mutants(
    rel_path: str,
    module_name: str,
    source: str,
    changed_lines: set[int],
    *,
    max_mutants: int = 12,
) -> list[Mutant]:
    """Generate valid AST-guided mutants strictly on `changed_lines`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    lines = source.splitlines(keepends=True)
    mutants: list[Mutant] = []
    seen_sources: set[str] = set()

    def _try_add(lineno: int, col_start: int, col_end: int, replacement: str) -> None:
        if len(mutants) >= max_mutants:
            return
        res = _replace_span(lines, lineno, col_start, col_end, replacement)
        if res is None:
            return
        orig_line, new_line, full_src = res
        if full_src in seen_sources:
            return
        try:
            ast.parse(full_src)
        except SyntaxError:
            return
        seen_sources.add(full_src)
        mutants.append(
            Mutant(
                rel_path=rel_path,
                module_name=module_name,
                lineno=lineno,
                original_line=orig_line,
                mutated_line=new_line,
                mutated_source=full_src,
            )
        )

    for node in ast.walk(tree):
        if len(mutants) >= max_mutants:
            break
        lineno = getattr(node, "lineno", None)
        end_lineno = getattr(node, "end_lineno", None)
        if lineno is None or end_lineno != lineno or lineno not in changed_lines:
            continue

        col_start = getattr(node, "col_offset", None)
        col_end = getattr(node, "end_col_offset", None)
        if col_start is None or col_end is None:
            continue

        segment = lines[lineno - 1][col_start:col_end]

        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            op_pair = _CMP_MUTATIONS.get(type(node.ops[0]))
            if op_pair and op_pair[0] in segment:
                _try_add(
                    lineno,
                    col_start,
                    col_end,
                    segment.replace(op_pair[0], op_pair[1], 1),
                )
        elif isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And) and " and " in segment:
                _try_add(
                    lineno, col_start, col_end, segment.replace(" and ", " or ", 1)
                )
            elif isinstance(node.op, ast.Or) and " or " in segment:
                _try_add(
                    lineno, col_start, col_end, segment.replace(" or ", " and ", 1)
                )
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            flipped = "False" if node.value else "True"
            if segment in {"True", "False"}:
                _try_add(lineno, col_start, col_end, flipped)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            if segment.startswith("not "):
                _try_add(lineno, col_start, col_end, segment[4:])

    return mutants


def find_target_tests(
    repo_root: Path,
    rel_path: str,
    *,
    changed_test_nodeids: list[str] | None = None,
) -> list[str]:
    """Select fast, high-signal pytest targets for `rel_path`.

    Prioritizes:
    1. Exact test node IDs added/modified in the current PR diff (avoids running
       thousands of unrelated tests in monolithic test files).
    2. Small direct stem-matched test files (e.g. `tests/test_<stem>.py` < 100 KB).
    3. Fallback: smallest referencing test files if neither (1) nor (2) exists.
    """
    targets: list[str] = []
    covered_files: set[str] = set()

    if changed_test_nodeids:
        for nid in changed_test_nodeids:
            targets.append(nid)
            covered_files.add(nid.split("::", 1)[0])

    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return targets

    stem = Path(rel_path).stem
    if stem in {"__init__", "__main__"}:
        return targets

    direct_small: list[tuple[int, str]] = []
    ref_files: list[tuple[int, str]] = []

    for test_file in sorted(tests_dir.rglob("test_*.py")):
        rel_test = str(test_file.relative_to(repo_root))
        if rel_test in covered_files:
            continue
        try:
            size = test_file.stat().st_size
        except OSError:
            continue
        if stem in test_file.stem:
            if size <= _SMALL_TEST_FILE_BYTES:
                direct_small.append((size, rel_test))
            else:
                ref_files.append((size, rel_test))
            continue
        try:
            text = test_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if f".{stem}" in text or f"import {stem}" in text or f"from {stem}" in text:
            ref_files.append((size, rel_test))

    for _, rel_test in sorted(direct_small):
        targets.append(rel_test)

    if not targets and ref_files:
        for _, rel_test in sorted(ref_files)[:3]:
            targets.append(rel_test)

    return targets


def run_mutant(
    mutant: Mutant,
    target_tests: list[str],
    repo_root: Path,
    *,
    per_mutant_timeout: float = 8.0,
) -> str:
    """Run targeted tests against `mutant` in an isolated temp dir; return status."""
    with tempfile.TemporaryDirectory(prefix="factory-mut-") as tmpdir:
        tmp_path = Path(tmpdir)
        mut_file = tmp_path / "mutated_module.py"
        mut_file.write_text(mutant.mutated_source, encoding="utf-8")

        sitecustomize = tmp_path / "sitecustomize.py"
        sitecustomize.write_text(
            "import importlib.abc, importlib.util, sys\n"
            "class _FactoryMutFinder(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, fullname, path, target=None):\n"
            f"        if fullname == {mutant.module_name!r}:\n"
            f"            return importlib.util.spec_from_file_location(fullname, {str(mut_file)!r})\n"
            "        return None\n"
            "sys.meta_path.insert(0, _FactoryMutFinder())\n",
            encoding="utf-8",
        )

        existing_pp = os.environ.get("PYTHONPATH", "")
        pythonpath = (
            f"{tmp_path}{os.pathsep}{existing_pp}" if existing_pp else str(tmp_path)
        )
        env = {**os.environ, "PYTHONPATH": pythonpath}
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            *target_tests,
            "-x",
            "-q",
            "--no-header",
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
                timeout=per_mutant_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "timeout"
        return "survived" if proc.returncode == 0 else "killed"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-ref",
        default=os.environ.get("FACTORY_BASE_REF") or "main",
        help="Git base ref to diff against (default: $FACTORY_BASE_REF or main).",
    )
    parser.add_argument(
        "--budget",
        type=float,
        default=20.0,
        help="Total wall-clock time budget in seconds.",
    )
    parser.add_argument(
        "--max-mutants",
        type=int,
        default=12,
        help="Maximum number of mutants to evaluate across the diff.",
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

    test_diff_proc = subprocess.run(  # noqa: S603
        [
            git_bin,
            "diff",
            "-U0",
            f"{args.base_ref}...HEAD",
            "--",
            ":(glob)tests/**/*.py",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    changed_test_nodeids = (
        extract_changed_test_nodeids(
            repo_root, parse_diff_added_lines(test_diff_proc.stdout)
        )
        if test_diff_proc.returncode == 0
        else []
    )

    per_file_buckets: list[list[tuple[Mutant, list[str]]]] = []
    for rel_path, changed_lines in sorted(changed_files.items()):
        module_name = src_path_to_module(rel_path)
        file_path = repo_root / rel_path
        if module_name is None or not file_path.is_file():
            continue
        target_tests = find_target_tests(
            repo_root, rel_path, changed_test_nodeids=changed_test_nodeids
        )
        if not target_tests:
            continue
        source = file_path.read_text(encoding="utf-8")
        file_mutants = [
            (mutant, target_tests)
            for mutant in generate_mutants(
                rel_path,
                module_name,
                source,
                changed_lines,
                max_mutants=args.max_mutants,
            )
        ]
        if file_mutants:
            per_file_buckets.append(file_mutants)

    # Interleave mutants round-robin across changed files so one file cannot starve others.
    candidates: list[tuple[Mutant, list[str]]] = []
    idx = 0
    while len(candidates) < args.max_mutants and per_file_buckets:
        progressed = False
        for bucket in per_file_buckets:
            if idx < len(bucket) and len(candidates) < args.max_mutants:
                candidates.append(bucket[idx])
                progressed = True
        if not progressed:
            break
        idx += 1

    if not candidates:
        return 0

    started = time.monotonic()
    killed = 0
    timed_out = 0
    survived: list[Mutant] = []

    for mutant, target_tests in candidates:
        elapsed = time.monotonic() - started
        remaining_budget = args.budget - elapsed
        if remaining_budget < 2.0:
            break
        status = run_mutant(
            mutant,
            target_tests,
            repo_root,
            per_mutant_timeout=min(8.0, remaining_budget),
        )
        if status == "killed":
            killed += 1
        elif status == "survived":
            survived.append(mutant)
        else:
            timed_out += 1

    evaluated = killed + len(survived) + timed_out
    elapsed = time.monotonic() - started
    header = (
        f"Diff mutation check: {killed}/{evaluated} killed, "
        f"{len(survived)} survived"
        + (f", {timed_out} timed out" if timed_out else "")
        + f" ({elapsed:.1f}s)"
    )
    lines_out = [header]
    for m in survived:
        lines_out.append(
            f"- SURVIVED {m.rel_path}:{m.lineno}: `{m.original_line}` -> `{m.mutated_line}`"
        )
    print("\n".join(lines_out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

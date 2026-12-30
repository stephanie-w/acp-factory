---
name: tdd-builder
description: Implement approved specifications using AC-first test-driven development, bad-input probing, root-cause minimal scope, and a 7-point quality standard.
---

# TDD Builder & Implementation Quality Skill

Use this skill during the `build` stage to turn an approved specification into clean, tested, locally committed code that passes review on the first round.

## Resources in This Skill Package
- **Template**: `templates/implementation-notes.md` — concise implementation summary skeleton.
- **Validation Script**: `scripts/check_build_scope.py [ref_or_range] [--cwd PATH]` — deterministic check scanning `git diff` for leaked local host paths (`/home/...`, `/Users/...`).

## 1. Execution Workflow

1. **Read First**:
   - Read the repository's `AGENTS.md` / `CLAUDE.md`, the approved specification in the issue context (especially `## Behavior`, `## Files to Touch`, `## Decisions`, and the `AC-n` table), and the surrounding code and tests.
   - If `## Latest PR Review Findings`, `## PR Review Feedback`, or `## Human Review Comments` are present (whether from a revision round or a passed review with minor findings), fixing every actionable finding (`[blocking]`, `[major]`, and `[minor]`) at its root cause plus obvious variants is part of your job.
2. **Checks & Tests First (`AC-n` Driven)**:
   - Turn each `AC-n` row from `## Acceptance Criteria` into an executable test (or local validation check for declarative/IaC files) and watch it fail before or alongside your implementation.
   - For bug fixes, write a test that reproduces the exact bug first.
   - **Feedback Cadence (Tight Inner Loop vs. Outer Loop)**:
     - *Tight Inner Loop*: Run only the focused test target (and fast static/type check, if applicable) for the current seam using the repository's configured test runner (`AGENTS.md` / repo instructions). Do not rerun the whole project test suite on minor line edits.
     - *Outer Loop*: Satisfy the repository's configured checks (`## Verification Checks`, `AGENTS.md`, and repo instructions) before committing; skip re-running a full project test suite inside your turn when the orchestrator already runs it under `## Verification Checks`.
3. **Minimal Root-Cause Implementation**:
   - Implement the smallest change at the root cause that satisfies the specification.
   - Stay strictly within `## Files to Touch`; do not perform drive-by refactors or reformat unrelated files.
4. **Probe Bad & Borderline Inputs**:
   - Whenever code parses or accepts input (CLI arguments, payloads, configs, files, dates, strings, batches, numerical features), test realistic bad and borderline inputs:
     - Empty values, whitespace-only strings, missing fields, out-of-range numbers, `NaN`/`Inf`/`null` values, malformed paths, or duplicate entries.
   - Every bad input must be understood or rejected clearly with an explicit error—never silently coerced into wrong data.
5. **Self-Review & Local Commit**:
   - Inspect `git diff` against every `AC-n` row and the 7-point quality standard below, and run `scripts/check_build_scope.py [base_ref | commit_range]` if needed (e.g. `python3 scripts/check_build_scope.py <sha>^..HEAD` or `python3 scripts/check_build_scope.py "$FACTORY_BASE_REF"`).
   - Remove temporary debug code, scratch files, or comments that only make sense with the ticket in mind.
   - Summarize implementation notes following `templates/implementation-notes.md`, including concrete before/after evidence (failing reproduction &rarr; passing test suite) and Door / Blast Radius confirmation.
   - Commit locally on the issue branch with a clear commit message. Never push or merge directly.

## 2. The 7-Point Quality Standard

The repository's own `AGENTS.md` comes first. The reviewer will hold your work to this rubric:

1. **Scope**: Only what the spec requires. Fix causes, not symptoms. No unrequested features or refactors.
2. **Fit**: Match existing naming, typing, and architectural patterns. Reuse existing utilities; never add dependencies unless explicitly approved in the spec.
3. **Correctness**: Handle real failure modes explicitly. Never swallow exceptions silently. Preserve public contracts unless the spec changes them (and update all callers).
4. **Clarity**: Prefer small functions, descriptive names, and straightforward control flow over clever abstractions.
5. **Comments**: Explain *why*, never *what*. Comments must read naturally to an engineer who never saw the ticket.
6. **Verification & Tests**:
   - **Vertical Slices**: Work one `AC-n` seam at a time (failing test &rarr; minimal implementation &rarr; next seam) rather than writing bulk tests upfront against imagined code.
   - **Keep Tests Concise & Parametrized**: Prefer one cohesive test per `AC-n` or behavior, and use parametrized or table-driven test cases for edge-case and bad-input variants instead of duplicating setup-heavy test functions. Keep any test helpers local to the test file.
   - **No Tautological Assertions**: Assertions must verify against independent, known-good literals or spec fixtures, never by recomputing expected values using the same formula as the implementation.
   - **Property-Based Testing for Pure Seams**: When the repository has a property-based testing library installed (e.g. Hypothesis, fast-check, proptest), prefer invariant or round-trip property tests for pure parsers, serializers, state machines, and sanitizers instead of duplicating brittle example tests — and never re-implement production logic as the test oracle.
   - **Mock at System Boundaries Only**: Mock external network APIs, clocks/time, or random sources. Never mock internal collaborators, helpers, or your own package classes. Prefer typed interface fakes or strict spec-checked doubles over unconstrained mocks so test doubles cannot drift from real signatures.
   - Test behavior through public interfaces rather than private internals. Never weaken, skip, or mock away core logic just to get green checks.
7. **Security**: No hardcoded secrets, tokens, or local host paths (`/home/...`, `/Users/...`). Parameterize queries and shell invocations; validate paths and external inputs.

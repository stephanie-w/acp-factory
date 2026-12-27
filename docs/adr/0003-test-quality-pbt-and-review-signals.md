# ADR 0003: Property-Based Testing & Zero-Write Review Quality Signals (A/B Experiment)

- **Status:** Proposed (A/B Experiment via `--profile test-quality`)
- **Date:** 2026-12-27

## Context

LLM-generated tests commonly suffer from happy-path bias, tautological assertions, structure-sensitive mocks that drift from real signatures, and unverified branches. Previously, catching these defects relied on subjective diff inspection in `code-reviewer` and periodic manual test-suite audits.

Introducing property-based testing (PBT) and mutation testing directly into `acp-factory` carries two concrete risks:
1. **Language coupling:** Bundled stage skills (`tdd-builder`, `code-reviewer`) must remain language-agnostic across Python, TypeScript, Rust, Go, and IaC repositories.
2. **Retry/runtime bloat & worktree safety:** Hard mutation gates in `build` can burn agent attempts on equivalent mutants, and in-place mutation tools (`mutmut`) risk dirtying the worktree on timeout (`require_clean_worktree = true` in `stages.review`) or lagging behind Python 3.14.

## Options Considered

1. **Hard `build` check gate (full `mutmut` + Hypothesis):** High risk of slow `build` loops, token burn on equivalent mutants, and Python 3.14 / dirty-worktree issues.
2. **Global `AGENTS.md` instructions + immediate `.factory/config.toml` rollout:** Mixes baseline and treatment, preventing controlled measurement of token/latency overhead vs. defects caught.
3. **Language-agnostic skills + repo-scoped A/B profile (`--profile test-quality`) with zero-write `review` `context_commands` (Chosen):**
   - Keep bundled `tdd-builder` and `code-reviewer` guidance language-agnostic.
   - Inject Python/Hypothesis conventions via `.factory/instructions/python-testing.md` in a named profile overlay (`.factory/profiles/test-quality.toml`).
   - Run diff-scoped coverage (`.factory/scripts/diff_coverage.py`) and zero-write AST diff-mutation (`.factory/scripts/diff_mutate.py`, isolating each mutant via `sitecustomize.py` + `MetaPathFinder` in a temp dir) as advisory `stages.review.context_commands` under the existing 30s timeout.

## Decision

Adopt Option 3 as an opt-in A/B experiment profile (`--profile test-quality`):

- **Foundation (always-on, zero runtime impact):**
  - Add `hypothesis` and `pytest-cov` to `[dependency-groups] dev`, configure `default` (`max_examples=50`) and `ci` (`max_examples=500`) profiles in `tests/conftest.py`, and add language-agnostic PBT/review-signal bullets to bundled `tdd-builder` and `code-reviewer` skills.
- **Treatment (`--profile test-quality`):**
  - `stages.build.instructions` / `stages.refactor-apply.instructions`: `.factory/instructions/python-testing.md`.
  - `stages.review.context_commands`: `code-indexer outline` + `.factory/scripts/diff_coverage.py` + `.factory/scripts/diff_mutate.py`.
- **Evaluation Plan (`factory-experiment`):**
  - Compare baseline vs. `--profile test-quality` on representative feature/bugfix issues using `acp-factory stats` and review outcomes:
    1. **Build metrics:** attempts used, tokens, wall-clock duration, and whether Hypothesis tests are used appropriately on pure seams.
    2. **Review metrics:** wall-clock overhead of `context_commands`, false-positive rate on equivalent mutants, and genuine `[major]` test gaps caught that baseline review missed.
  - Promote winning pieces into default `.factory/config.toml` (and supersede/accept this ADR) once validated.

## Consequences

- **Positive:** Zero-token deterministic evidence for `code-reviewer` Axis 1 (*Test Effectiveness*); impossible to dirty the review worktree even if a mutation run times out; bundled skills remain language-agnostic; clean A/B attribution via `--profile test-quality`.
- **Negative / Trade-offs:** Targeted test discovery in `.factory/scripts/diff_*.py` is heuristic (module-stem and import matching) and bounded by a 20–22s budget, so it complements rather than replaces full CI test runs.

## Initial Experiment Results (`stephanie-w/acpterm#160`)

Run in isolated `FACTORY_RUNS_DIR=/tmp/factory-exp-test-quality-160` (`--dry-run`, zero GitHub mutations) on `feat(sessions): add sessions prune with --dry-run, --older-than, and --before`.

### Experiment 1 — `build` (`opencode` / `deepseek/deepseek-flash`)

| Metric | Baseline (`20261227-145850-2a9853`) | `--profile test-quality` (`20261227-150920-76dd97`) | Delta |
| :--- | ---: | ---: | ---: |
| Passed / Attempts | `True` / 1 | `True` / 1 | — |
| Total Tokens | 92,958 | 100,774 | +8.4% |
| Cost (USD) | $0.0274 | $0.0337 | +$0.0063 |
| Duration (s) | 150.7s | 179.8s | +29.1s |
| Hypothesis `@given` Tests | 0 | 2 (no-crash + UTC round-trip) | +2 |

### Experiment 2 — `review` (`opencode` / `deepseek/deepseek-v4-pro`, same commit `4cde9e2b`)

| Metric | Baseline (`20261227-151912-9fdde0`) | `--profile test-quality` (`20261227-175338-e1d6f4`) | Delta |
| :--- | ---: | ---: | ---: |
| Verdict / Attempts | `ACCEPTED` / 1 | `ACCEPTED` / 1 | — |
| Total Tokens | 42,415 | 57,565 | +35.7% |
| Cost (USD) | $0.0610 | $0.0739 | +$0.0129 |
| Duration (s) | 187.9s | 179.3s | -8.6s |
| Context Truncation | Truncated at 16k (`test_cli.py`) | **None** (all 3 signals injected) | Fixed |

### Key Findings & Follow-Ups
1. **Budget starvation bug uncovered & resolved**: Before `code-indexer#5`, full-file `code-indexer outline` on a 6,436-line test file exhausted `_DEFAULT_CONTEXT_MAX_CHARS` (16k) and starved downstream `context_commands`. Reordering `.factory/profiles/test-quality.toml` + using `code-indexer outline --diff "${FACTORY_BASE_REF:-main}" --max-sig-chars 120` dropped outline size from >16k chars to ~2.6k chars with zero truncation.
2. **Reviewer adoption**: The reviewer directly cited `diff coverage 89/89 (100%)` in AC-6 and completed 8.6s faster overall despite ~30s of pre-Turn-1 coverage/mutation work.
3. **Next follow-ups before promoting to default**:
   - Add per-command `max_chars` / fair-share protection and budget-exhaustion warning in `_collect_context_commands` (`src/acp_factory/runner/orchestrator.py`).
   - Speed up `diff_mutate.py` on monolithic test files (e.g. `pytest -k` filtering or running smaller test files first) so more than 5 mutants evaluate within the 20s budget.
   - Run 2–3 more issues (including one with an intentional weak test / missing branch) to measure defect-catch lift.

## Related

- `.factory/profiles/test-quality.toml`
- `.factory/instructions/python-testing.md`
- `.factory/scripts/diff_coverage.py`
- `.factory/scripts/diff_mutate.py`
- `tests/test_task_properties.py`
- `tests/test_diff_quality_scripts.py`

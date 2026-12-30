---
name: spec-writer
description: Write verified, unambiguous technical specifications with falsifiable AC-n acceptance tables and a strict cost-to-undo filter for human questions vs. assumptions.
---

# Specification Writer & Acceptance Rubric Skill

Use this skill during the `spec` stage to turn a triaged ticket into a self-contained specification that an implementer and reviewer can execute and verify deterministically.

## Resources in This Skill Package
- **Template**: `templates/spec.md` — canonical Markdown specification skeleton.
- **Validation Script**: `scripts/validate_spec.py` — deterministic validator verifying headings, `AC-n` table format, `## Open Questions` rules, privacy guardrails, and terminal `STATUS:`.

## 1. Pre-Specification Verification

1. **Read All Context**:
   - Read the original issue description, prior triage findings in the `<!-- factory:start -->` block, and **all human comments** in chronological order.
   - Read `AGENTS.md` / `CLAUDE.md` and inspect every file and interface the change will touch.
2. **Verify Every Reference**:
   - Every `path/file:line` you cite must exist in the repository.
   - Never guess existing function signatures, schemas, or configuration keys—read them first.
3. **Read Economically (Bounded Slices)**:
   - Locate targets first with `rg -n` (or `rg -n "^(def |async def |class )" <file>` for an outline), then read only bounded line ranges (`<=150` lines).
   - Never read full files over ~200 lines or re-read lines you already read in the same turn.
4. **Challenge the Proposed Solution Against Runtime Contracts & Repo Invariants**:
   - Treat any `Solution` in the ticket and scope notes from `triage` as hypotheses, not binding designs.
   - Before introducing a new wrapper, adapter, or normalization layer, inspect the **actual runtime types and capabilities of installed dependencies/SDKs** (not just local source files and test mocks/doubles) to check whether the problem is already solved upstream or is an artifact of legacy code or synthetic tests.
   - **Check stale premises & architectural invariants**: Verify whether core claims in the ticket are already implemented, and whether the proposal weakens, bypasses, or contradicts an existing guardrail, security boundary, or documented design invariant (e.g., stage isolation, restricted directories, statelessness).
   - **Internal test doubles are not immutable contracts**: synthetic unit-test mocks/stubs (e.g. `SimpleNamespace`) may be migrated to real SDK/domain models when that removes unnecessary production plumbing. Do not invent or retain a production abstraction solely to avoid updating internal test fixtures.
   - **Escalate premise & invariant contradictions early**: if inspection reveals that the ticket's premise is mostly stale, conflicts with an existing guardrail/invariant, or has a simpler root-cause alternative that materially contradicts the ticket's explicit `Solution`, do **not** silently defer to the ticket, do **not** record an unapproved choice under `## Decisions` (`## Decisions` is only for choices already settled by a human or parent issue), and do **not** author a full specification for a disputed premise. Emit a **concise escalation** (`# Specification`, `## Problem`, `## Open Questions` with 2–3 concrete options and your recommendation, and `STATUS: NEEDS_HUMAN`).

## 2. Two-Tier Ambiguity & Risk Filter (`## Assumptions` vs. `## Open Questions`)

Evaluate every architectural decision through the **Door** and **Blast Radius** lens. Ask the human **only what is theirs to decide**:

- **Two-way door** (reversible, code-local, internal refactor, zero migration cost):
  - Record as `## Assumptions` (`STATUS: SPEC_READY`).
  - Do not block the factory for routine, low-blast-radius choices.
  - **Not a free pass**: Adding an opt-in config flag defaulting to `false` does **not** make a change a two-way door if it introduces multi-module plumbing across core subsystems or tensions an existing isolation, security, or statelessness invariant.
- **One-way door** (costly to undo, permanent, or high blast radius):
  - Escalate in `## Open Questions` (`STATUS: NEEDS_HUMAN`).
  - Must include:
    - Adding or modifying project dependencies (`pyproject.toml`, `package.json`, `Cargo.toml`, lockfiles, container base images, Terraform providers) not explicitly requested in the issue.
    - Bumping a core/shared dependency across a major version or introducing a breaking public change without deciding whether to bump the package's own `version` (and release tag/changelog) for downstream consumers.
    - Choosing missing project-wide test, build, or validation tooling.
    - Breaking public API/CLI/event/model payload contracts.
    - Materially contradicting or replacing a ticket's explicit proposed `Solution` when runtime/SDK inspection reveals a simpler root-cause alternative, when core claims in the ticket are already implemented, or when the proposal conflicts with an existing guardrail or architectural invariant.
    - Cloud/MLOps cost, compute, or security decisions (GPU/instance types, scaling bounds, IAM permissions, network exposure, data retention/deletion policies).
  - For every open question, provide **2–3 concrete options** and state your **recommended option** with a one-line rationale under a `## Open Questions` heading. When the premise itself is in doubt, stop after `## Problem` + `## Open Questions` + `STATUS: NEEDS_HUMAN` instead of writing a full spec.
- **Fold Answered Questions into `## Decisions`**:
  - When human comments answer prior open questions, record the chosen option and rationale under `## Decisions` and remove the resolved `## Open Questions` section.

## 3. High-Density Visual Sketches (The "Show-Me" Palette)

Avoid chatty prose and bloated, 20-box Mermaid sequence diagrams that merely rehash the text. Pick the **smallest visual** that makes the structural change instantly obvious to the implementer (`tdd-builder`):

1. **Call-tree diff** (for runtime control flow changes):
   ```diff
    submitForm
      createSession
   +    validatePayload
        launchAgent
   ```
2. **Logic / State pseudocode diff** (for algorithmic or state machine changes):
   ```diff
    on(event)
   -  executeDirectly()
   +  if isCached(): return cache
   +  executeDirectly()
   ```
3. **Interface / schema diff** (for signature, model, or type adjustments):
   ```diff
   -def run(command: str) -> None:
   +def run(command: str, *, timeout: float = 30.0) -> RunResult:
   ```
4. **Shallow directory diff** (for structural reorganization or new modules):
   ```diff
    src/
    ├── runner/
   +│   └── checks.ext
   ```
> *Use Mermaid diagrams ONLY when illustrating multi-process or multi-service protocol choreography, never for standard intra-service sequential calls.*

## 4. Falsifiable Acceptance Criteria Table (`AC-n`) & Testability Rules

Every `SPEC_READY` specification MUST include an `## Acceptance Criteria` table using stable `AC-1`, `AC-2`, ... identifiers (never renumber existing IDs on spec revisions):

| ID | Done when | How to check |
| :--- | :--- | :--- |
| `AC-1` | <Observable behavior, state change, or contract outcome> | <Deterministic local check: specific test to write/run, CLI command + expected output, DAG/schema compile check, or static IaC validation> |

Rules for `AC-n` rows and testability:
- **No vague words** ("appropriately", "correctly", "properly", "fast"). State exact inputs, outputs, status codes, or error messages.
- **Must be falsifiable**: Every `How to check` must be a concrete test or command that runs locally inside an isolated worktree without requiring live production credentials or external cloud mutations, and would fail if the requirement is not met.
- **Mandatory documentation check**: If the change introduces or modifies user-facing CLI commands, flags, configuration options/precedence, public interfaces, or workflows, include an explicit `AC-n` row verifying that relevant documentation (e.g. `README.md`, `docs/`, or CLI `--help`) is updated.
- **Mandatory `## How to Test` guide**: If the change touches user-facing CLI commands, flags, or configuration options, include a concrete `## How to Test` section with a minimal working configuration snippet, exact terminal command, and expected output.

## 5. Specification Revision Workflow (Incremental Mode)

When an existing specification is present in the context or when a `# Spec Revision Brief` is supplied:
1. **Incremental over Scratch**: Do not restart broad codebase exploration. Focus your attention exclusively on the requests and questions raised in `## Human Comments`.
2. **Stable Criteria**: Never delete or renumber existing `AC-n` rows that have already been vetted. Append newly requested criteria as `AC-(n+1)`.
3. **Resolve Open Questions**: Move answered questions from `## Open Questions` into `## Decisions` with the human's rationale.
4. **Targeted Diffs**: Only update `## Behavior`, `## Files to Touch`, or `## Out of Scope` where the human comment explicitly modifies scope or settles a question.
5. **Output Full Document**: Always emit the entire updated Markdown specification matching `templates/spec.md` (checked by `scripts/validate_spec.py`).

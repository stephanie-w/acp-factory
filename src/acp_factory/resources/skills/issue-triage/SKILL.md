---
name: issue-triage
description: Evaluate incoming tickets against the codebase, detect duplicates or related issues, and verify single-PR sizing (<400 lines) with build-order split suggestions.
---

# Issue Triage & Scope Heuristic Skill

Use this skill during the `triage` stage to ensure the builder never starts from a vague, duplicate, or oversized ticket.

## Resources in This Skill Package
- **Template**: `templates/triage-report.md` — canonical Markdown output skeleton.
- **Validation Script**: `scripts/validate_triage.py` — deterministic validator verifying required sections, privacy rules, and terminal `STATUS:` token.

## 1. Triage Procedure

1. **Read & Ground in the Codebase**:
   - Read the issue title, description, and any human comments or linked parent issues.
   - Read the repository's agent guidance (`AGENTS.md`, `CLAUDE.md`, `README.md`) and inspect the actual files and modules the ticket touches.
   - Verify every claim about current behavior against the code. For bug reports, trace the root cause in the codebase.
   - Report observed facts and existing touched files only: do **not** prescribe new module names or implementation designs (leave solution architecture to `spec`), and distinguish actual runtime behavior from synthetic test doubles/mocks.

2. **Validate the Premise & Check Architectural Invariants (`NEEDS_HUMAN` Gate)**:
   - Do **not** silently re-scope a stale or contradictory ticket and pass `STATUS: OK` to `spec`. Stop and emit `STATUS: NEEDS_HUMAN` (with a `### Questions for Human` section stating the facts and 2–3 concrete options) when either condition holds:
     - **Stale / mostly-implemented premise**: Core claims in the ticket's Problem or Acceptance Criteria are already implemented in the codebase, leaving only a residual or re-interpreted slice (ask whether to close, move minor test/hygiene remnants to an existing tracker, or proceed with the narrowed scope).
     - **Guardrail / invariant conflict**: The proposed solution weakens, bypasses, or contradicts an existing guardrail, security boundary, or documented architectural invariant (e.g., stage isolation, restricted artifact directories, statelessness, read-only boundaries). Flag the tension explicitly before `spec` spends effort designing it.

3. **Check for Duplicates & Related Work**:
   - Inspect existing open and recently closed issues and pull requests — use the pre-injected issue/PR lists in this prompt when present (do not re-run `gh`), and only fall back to `gh issue list --state all --limit 100` / `gh pr list --state all --limit 50` if they were not pre-injected.
   - Two tickets are duplicates when a single change fixes both:
     - **`DUPLICATE`**: If this ticket is a copy of an earlier open issue or the work is already merged, stop and report `STATUS: DUPLICATE` citing the canonical issue/PR number.
     - **`ALSO_FIXES`**: If this ticket is the primary one and a newer open issue duplicates it, continue and list the related issue under `ALSO_FIXES`.

4. **Size It (One Ticket = One Reviewable PR)**:
   - A valid ticket must fit a single pull request that a human can review in one sitting: **one cohesive area, roughly under ~400 changed lines**.
   - **`TRIVIAL`**: If the ticket is small (single file or single cohesive subsystem), completely unambiguous, requires no architectural or contract decisions, and you can state exact `AC-n` acceptance criteria + verification command right away, report `STATUS: TRIVIAL` and include `### Acceptance Criteria` (with `AC-1`, ...) so it can fast-track past `spec` directly to Human Gate 1 (`factory:spec-ready`).
   - **`TOO_BIG`**: If the ticket spans multiple independent subsystems or exceeds a single reviewable PR, report `STATUS: TOO_BIG` and provide a **Suggested Split**:
     - A numbered list of smaller ticket titles in **build order**, with one line of concrete scope each.
     - Keep every split PR **break-safe (green-`main` invariant)**: each ticket must leave `main` working and passing on its own — land new schemas, models, or plumbing first without flipping default configs, templates, or user-facing callers until the runtime that consumes them has landed.
     - Never create the split issues yourself; let the human review the split first.

5. **Check Project Infrastructure**:
   - Note which existing verification commands (linters, typecheckers, test runners, DAG compilers, or IaC validators) apply to the touched area, or flag if project-wide test/validation infrastructure is missing so the `spec` stage can escalate it.

## 2. Output Contract

Format your triage report strictly matching `templates/triage-report.md` (with no conversational intro or outro). Your output is validated by `scripts/validate_triage.py`.

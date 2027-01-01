---
name: retro
description: Conduct an engineering retrospective on coding sessions or automated factory runs to improve the agent environment, automated guardrails, reviewer rubrics, and navigation pointers.
---

# Engineering Retrospective Skill (`retro`)

Use this skill to analyze completed coding sessions, multi-attempt transcripts, or review loops and recommend concrete, minimal improvements to the **agent environment** so future runs succeed faster and with fewer retries.

## Resources in This Skill Package
- **Template**: `templates/retro-report.md` — canonical Markdown output skeleton.

## Core Principle: Implementation vs. Review Context Pressure

All engineering work flows through two distinct cognitive postures:
1. **Implementation (`build` / interactive coding)**: Has the **highest context pressure**. The agent must explore the codebase, edit files, run tests, and debug failures. Keep always-on context (`AGENTS.md` / `CLAUDE.md`) as lean as possible—primarily **navigation pointers** and non-negotiable operational commands.
2. **Review (`review` / automated checks)**: Has the **lowest context pressure**. The reviewer inspects a bounded diff (`git diff`) and does not need to write or debug code. Push subjective or cross-file coding standards to the **reviewer** (or deterministic checks), never into bloated implementation prompts.

---

## Retrospective Procedure

### Step 1: Read Primary Session Sources
Use the deterministic `acp-factory` CLI telemetry commands instead of reading raw `transcript.json` / `transcript.summary.json` files on disk:

- **Triage which runs matter**:
  - `acp-factory history -n 20 --json` — spot multi-attempt runs (`attempts_used > 1`), failures, high token/cost outliers, or multi-round reviews.
  - `acp-factory stats --limit 20 --json` — aggregate tool-call mix (`by_kind`), `failed_count`, `slowest_calls`, and `largest_calls` across recent runs.
- **Inspect a specific run (`<run-id>` or `latest`)**:
  - `acp-factory stats <run-id> --json [--branch <slug>] [--attempt <n>]` — per-run `by_kind`, `slowest_calls`, `largest_calls`, `failed_count`, and `check_transcripts`.
  - `acp-factory inspect <run-id> --failed [--attempt <n>] [--branch <slug>]` — list failed, denied, or non-zero-exit tool calls.
  - `acp-factory inspect <run-id> --call <index> --json` — drill into a single call's `raw_input`, `raw_output`, and `status` without dumping the whole transcript.
  - `acp-factory inspect <run-id> --kind read --json` (or `--kind search --json`, `--kind execute --json`) — spot genuinely overlapping re-reads (check `StartLine`/`EndLine` ranges—non-overlapping slices of a large file are good tool economy, not redundant), repeated searches, or noisy shell commands.
  - `acp-factory inspect <run-id> --grep <regex> --raw` — search thoughts, calls, and outputs for guardrail denials, policy blocks, or recurring error patterns.
  - Use `--attempt 1` vs `--attempt 2` for retry loops, `--branch <slug>` for branched reviews, and `--check <slug>` for prompt-check transcripts.

**Scope & stop discipline:** Stay strictly within the workspace and CLI telemetry—never `cat` raw transcripts or probe host paths outside the workspace (`~/`, `~/.config/`, `~/.opencode/`, `~/.acpterm/`), which trigger `factory-guardrails` denials. Once you have concrete evidence for your top findings, stop investigating and emit the ranked report.

### Step 2: Evaluate Across 7 Environment Categories

Look for evidence-backed improvement candidates in these categories:

1. **Navigation**:
   - How many tool calls did the agent spend finding the right files, entrypoints, or runtime artifacts?
   - Are there hidden couplings between modules or undocumented directories?
   - *Action*: Propose a 1–2 line **navigation pointer** in `AGENTS.md` (or a codebase map) when the agent wasted turns hunting for where something lives.

2. **Automated Checks (Highest Leverage)**:
   - Did the agent or reviewer catch a mistake that a deterministic check (`[checks.*]`, linter rule, typecheck, schema/template validator, or task-runner recipe) could catch automatically?
   - Read the repo's existing check commands first (repo manifests, task runners, `.factory/config.yaml`/`.toml`, CI workflows) so an existing check that sits unwired is wired up rather than reinvented.
   - *Rule*: Any **mechanical** requirement (syntactic pattern, forbidden API/path, required heading/status format, import boundary) gets a **deterministic check**, full stop—never a prose instruction.

3. **Coding Standards & Reviewer Rubric**:
   - Did the reviewer miss a real defect, or conversely flag noisy false positives?
   - Classify the issue first: if it is mechanical, build an automated check (Category 2). Reserve reviewer skills/rubrics (`code-reviewer`, `security-auditor`, `CODING_STANDARDS.md`) for genuine **judgment calls** (test effectiveness, revert-test heuristic, domain edge cases).

4. **`AGENTS.md` Diet**:
   - Are there long prose rules in `AGENTS.md` (local or global) that belong in an automated check, a domain skill, or a reviewer rubric instead?
   - *Use when*: `AGENTS.md` is growing large or contains task-specific instructions that do not apply to every turn.

5. **Tool Economy**:
   - Did the agent run expensive, un-truncated, or redundant tool calls (e.g., raw `curl` instead of `html2md --stdout`, `grep` over vendor dirs instead of `rg`, running the full slow test suite instead of targeted tests, or re-reading overlapping line ranges of the same file)? Note: multiple non-overlapping sliced reads of a large file are **good** economy—do not flag them as redundant.
   - *Action*: Recommend helper scripts, CLI flags, or check scoping to save tokens and wall-clock time.

6. **No-ops**:
   - Identify instructions in steering files (`AGENTS.md`, prompts, personas, or skills) that agents consistently ignore or that do not change behavior.
   - *Action*: Propose deleting or tightening them.

7. **Information Access**:
   - Was the agent blocked or forced to guess because crucial local context (environment variables, CLI `--help`, dry-run output, or fixture schemas) was inaccessible?
   - *Action*: Expose read-only inspection commands or environment pointers.

---

## Step 3: Output Ranked Findings (No Over-Engineering)

Format your retrospective strictly matching `templates/retro-report.md` (no conversational preamble/postscript, and no spec-style `## Open Questions`, `## Assumptions`, `## How to Test`, or `STATUS:` boilerplate).

Present findings ordered by **impact / severity** (`HIGH`, `MEDIUM`, `LOW`), omitting categories with no evidence-backed finding. For every finding, include:
1. **Category & Severity**: e.g., `[HIGH] Automated Checks` or `[MEDIUM] Navigation`.
2. **Evidence**: Exact run ID, transcript turn/call index, check failure, or file/command that demonstrated the friction.
3. **Impact**: Concrete effect on tokens, turns, retries, review rounds, or telemetry accuracy.
4. **Recommended Action**:
   - For **environment/config/doc/rubric tweaks** (`AGENTS.md`, `.factory/config.yaml`, skill/prompt wording): state the exact 1–2 line change (a tiny snippet is fine).
   - For **codebase bugs or missing features** discovered during the retro: state the root cause and recommend opening a follow-up GitHub issue (with a suggested title and 1-line scope). **Do not** write full implementation diffs or test suites—leave design and implementation to `spec`/`build`.

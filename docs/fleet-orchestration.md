# Stateless Fleet Orchestration & Review Loop Hardening

This document specifies the design for scaling `acp-factory` across multiple repositories (or a GitHub organization) and hardening the `build <-> review -> publish` loop.

The design adapts battle-tested patterns from [`owainlewis/software-factory`](https://github.com/owainlewis/software-factory) (single-ticket review invariants) and [`owainlewis/machinist`](https://github.com/owainlewis/machinist) (multi-repo admission control), while keeping `acp-factory` **lightweight and 100% stateless on disk**—requiring no background daemon, SQLite database, or web server.

---

## 1. Architectural Philosophy: GitHub & Git as the Only State

Instead of maintaining a local database that can drift out of sync with GitHub, `acp-factory` derives all orchestration state directly from GitHub and Git on every invocation:

| State Dimension | Canonical Storage | Lifecycle |
| :--- | :--- | :--- |
| **Workflow Stage & Gates** | GitHub Issue `factory:*` labels | Replaced atomically by the orchestrator or human at Gates 1 & 2 |
| **Living Specification** | GitHub Issue Body (`<!-- factory:start -->` block) | Updated in-place via `gh issue edit --body-file -` |
| **Review Round & SHA Cursor** | HTML metadata comment inside factory block (`<!-- factory:meta ... -->`) | Incremented on `REVISION_NEEDED`; cleared or finalized on `ACCEPTED` |
| **In-Flight Code & Commits** | Issue-keyed git worktree (`.worktrees/issue-<id>` on `factory/issue-<id>`) | Created from `origin/<base>` on `build`; deleted on `done` / PR merge |
| **Audit & Debug Logs** | `.factory/runs/<run-id>/` (`run.json`, transcripts, check logs) | Append-only local artifacts; safe to delete at any time |

---

## 2. Five Core Mechanisms & The Problems They Solve

### 2.1 Central Governance + Zero-Scaffolding Target Repositories

#### Problems Solved
1. **Configuration Drift**: Copying `.factory/config.toml`, `.factory/personas/`, and `.factory/prompts/` into every repository creates maintenance drift whenever prompts or rubrics improve.
2. **Onboarding Friction**: Requiring `acp-factory init` commits inside every target repository before the factory can triage or build an issue slows adoption.

#### Design
- **Central Prompts, Personas & Skills**: A single fleet `.factory/config.toml` provides `[agent]`, `[stages.*]`, role personas, stage prompts, and orchestration skills (resolved from `.factory/`, optional `resource_dirs`, or `acp-factory`'s package-bundled defaults). When a stage is absent, `acp-factory` falls back to built-in read-only/agent defaults but applies **no** bundled persona/prompt/skills automatically. Target repos can optionally append domain `skills`/`instructions` in their local `.factory/config.toml`, and `apm`-installed skills/instructions are auto-discovered from `apm.lock.yaml` / `.agents/` / `apm_modules/`.
- **Repo-Local Checks & `AGENTS.md`**:
  - Target repositories require **zero `.factory/` files** to participate. Coding conventions come from the target repository's own `AGENTS.md` / `CLAUDE.md`.
  - If a target repository *does* contain `.factory/config.toml` (or `factory.yaml`), its repository-specific `pre` setup commands and `[checks.*]` (`lint`, `test`, Terraform/DAG validators) override the fleet defaults while inheriting central governance.

---

### 2.2 Hybrid Workspace Registry (Existing Local Checkouts + On-Demand Clones)

#### Problems Solved
1. **Duplicate Checkouts vs. Dirty Working Trees**: Developers already have active checkouts under `~/DEV/` for core projects, while secondary or org-wide repositories may not be cloned locally.
2. **Stale Default Branches**: Creating a worktree from a stale local `main` causes immediate divergence from `origin/main`.

#### Operator-Level Fleet Files

`[fleet.repositories]` maps operator-specific, machine-local checkouts (e.g. `"owner/repo" = "~/DEV/repo"`). Committing that registry into a project's `.factory/config.toml` would leak personal paths and force each repository to list its siblings. Fleet discovery therefore supports a separate, uncommitted operator-level file:

1. `~/.acp-factory/fleet.{yaml,yml,toml}` (primary)
2. `~/.config/acp-factory/fleet.{yaml,yml,toml}` (XDG fallback)

When the active configuration has no `[fleet]` section, `acp-factory next --fleet` and `acp-factory status --fleet` (and the programmatic `run_fleet_next` / `collect_fleet_status` entrypoints) overlay the first discoverable operator-level file. An explicit `--fleet-config <path>` overrides both repo-local and operator-level definitions; a repo-local `[fleet]` is otherwise preserved. Fleet files accept YAML or TOML and either a `fleet:`/`[fleet]` wrapper or flat root-level keys (`repositories`, `max_active_branches_per_repo`, `max_review_rounds`). If both `fleet.yaml` and `fleet.toml` exist in the same directory, discovery fails fast with an ambiguity error.

#### Named Multi-Factory Manifests

Operators running distinct factories (for example `python-apps`, `ml-pipelines`, `iac-terraform`) can define named manifests under `factories/` and select one with `--factory <name>` or `FACTORY_NAME=<name>` (mutually exclusive with `--config`):

```yaml
# ~/.acp-factory/factories/python-apps.yaml
extends:
  - ~/DEV/coding-ai-resources/factories/python-uv.yaml

fleet:
  max_active_branches_per_repo: 1
  repositories:
    stephanie-w/acp-factory: ~/DEV/factory
    stephanie-w/acpterm: ~/DEV/acpterm
```

```bash
acp-factory next --factory python-apps --profile work-copilot
acp-factory status --factory iac-terraform
```

Lookup precedence: `<workspace>/.factory/factories/<name>.{yaml,yml,toml}`, then `<main_repo_root>/.factory/factories/<name>.{yaml,yml,toml}`, then `~/.config/acp-factory/factories/<name>.{yaml,yml,toml}`, then `~/.acp-factory/factories/<name>.{yaml,yml,toml}`. Same-directory extension ambiguity fails fast. `--factory` is orthogonal to `--profile`/`FACTORY_PROFILE`; fleet target-repo discovery ignores `FACTORY_NAME` so operator manifests never leak into target checkouts.

#### Design
```toml
# ~/.acp-factory/fleet.toml (operator-level, not committed)
max_active_branches_per_repo = 1
max_review_rounds = 3

[repositories]
"owner/core-lib" = "~/DEV/core-lib"        # Existing local checkout
"owner/service-api" = "~/DEV/service-api"  # Existing local checkout
```
```toml
# Central .factory/config.toml (still supported; omit [fleet] to inherit the operator file)
[fleet]
max_active_branches_per_repo = 1

[fleet.repositories]
"owner/core-lib" = "~/DEV/core-lib"
"owner/service-api" = "~/DEV/service-api"
```
- **Zero Impact on Active Working Trees**: Because `triage` and `spec` are strictly read-only and `build`/`review` execute inside `.worktrees/issue-<id>`, pointing `[fleet.repositories]` to an existing `~/DEV/<repo>` checkout never switches branches or modifies uncommitted work in the developer's main working directory.
- **Fresh Baseline Guarantee**: Before creating a new `.worktrees/issue-<id>` worktree, `WorktreeManager` runs `git fetch --prune origin` and branches `factory/issue-<id>` from `origin/<default-branch>` (rather than a potentially lagging local `HEAD`).

---

### 2.3 Stage-Aware Per-Repo Admission Guard ("Skip-If-Busy")

#### Problems Solved
1. **Merge-Conflict Cascades**: If a repository has 3 open tickets (`#10`, `#11`, `#12`) and a fleet runner builds all 3 simultaneously off today's `main`, the moment PR `#10` merges at Human Gate 2, PRs `#11` and `#12` immediately suffer stale baselines or merge conflicts in shared files (`pyproject.toml`, `cli.py`, lockfiles), requiring fragile rebase loops.
2. **Cross-Repo Head-of-Line Blocking**: An unhandled failure or timeout in `repo-a` must never prevent `repo-b` and `repo-c` from advancing.

#### Subtlety: Separating Read-Only Preparation from Branch Contention
Not all stages contend on `main`. `acp-factory next --fleet` applies a **stage-aware per-repository admission policy**:

1. **Always Run Orchestrator-Only Cleanup (`done`) First (Unblock Phase)**:
   - Any closed/merged issue that still has a local `.worktrees/issue-<id>` (or carries a stage with `orchestrator_only = true`, such as `factory:done`) is cleaned up **first**. Cleaning up merged PRs immediately frees the repository's branch slot.
2. **Non-Worktree Stages (`worktree = false`) Never Conflict**:
   - Because read-only/prep stages (`triage`, `spec`, `refactor-plan`, or custom audit/RCA flows) have `worktree = false` and create no branches or PRs, they can safely advance queued tickets up to their human gate (e.g. `factory:spec-ready`, `factory:plan-ready`) without consuming a branch slot.
3. **At Most One In-Flight Code Branch/PR per Repository (`worktree = true` & `publish_pr` gates)**:
   - Branch contention is derived automatically from stage capabilities (`worktree = true`, such as `build`, `review`, `refactor-apply`, `refactor-review`) and `publish_pr` gate labels (`factory:pr-ready`). If a repository already has an issue holding a branch slot, `acp-factory` continues advancing *that* active issue or skips starting a *second* branch-contending issue in that repository until the open PR merges.
   - `max_active_branches_per_repo` is **reserved for future concurrency**; setting it above `1` currently has no effect (the runner still advances one branch per pass).
   - As a result, every new `build` branches off a freshly fast-forwarded `origin/main` that already includes the prior ticket's merged changes—eliminating merge-conflict cascades by construction.
4. **Per-Repo Error Isolation**:
   - Each repository pass runs inside an isolated exception boundary; failures are logged in the fleet summary table without aborting subsequent repositories.
   - **Provider Rate-Limit / Quota Deferral**: When an ACP agent fails due to transient rate limiting (HTTP 429 / throttling) or hard quota/credit exhaustion, the run is marked deferred instead of failed: the issue's current `factory:*` label is preserved (never escalated to `factory:needs-human`), remaining issues in the repository are skipped, and the current fleet pass stops early so other repositories are not hit by the same throttled provider. The deferral kind and reason are recorded in `run.json` and reported in the fleet summary with a non-zero exit code.

#### Blocker-Gated Admission Across All Runnable Stages

Admission is also gated on dependency blockers, not just branch contention:

- Any issue with at least one `OPEN` or unresolved blocker (same-repo or cross-repo, from native GitHub `blockedBy` relationships only) is withheld from **every** runnable stage (`triage`, `spec`, `build`, `review`, and custom flows). Read-only stages therefore never run against a `main` that is missing their prerequisites.
- Only an explicit `CLOSED` state resolves a blocker. Eligibility is derived statelessly from the live blocker states returned by `gh issue list` / `gh issue view`, so once all prerequisites merge the dependent issue becomes runnable automatically with no label edits.
- Withheld issues are reported on `RepoAdmission.blocked_issues` alongside the unresolved `IssueBlocker` references, and branch slots are sliced **after** filtering so a blocked lower-numbered issue cannot starve the next unblocked `build`/`review` issue. `publish_pr` gate labels (e.g. `factory:pr-ready`) are always retained in `pr_ready_issues` so branch-slot accounting stays accurate, while orchestrator-only cleanup stages (e.g. `done`) remain exempt.
- Dependency cycles (e.g. `#10 -> #11 -> #10`) among the admission batch are detected without hanging and canonicalized on `RepoAdmission.dependency_cycles`. Cyclic issues stay blocked, a warning is printed, and the command still exits `0` so unrelated unblocked issues and repositories continue to advance.
- `acp-factory status` and `acp-factory status --fleet` render open blockers inline in the `State / Gate` column (`Blocked (<stage>; blocked by #N, owner/repo#N)`) and print `⚠ Dependency cycle detected:` warnings below the table, giving operators the same admission view that `next` uses.
- A manual `acp-factory issue <N>` run is guarded by the same blocker check: it exits with `Issue Stage Error` listing the unresolved blockers unless `--force` is passed. Orchestrator-only cleanup stages (e.g. `done`) stay exempt, and `--force` also bypasses the `--stage` mismatch/CLOSED sanity guard.
- The `[github] blocked_by` setting drives the fleet's `blockedBy` queries. `"auto"` (default) falls back without `blockedBy` on older `gh`/GHES with a one-time per-host warning, `"required"` fails closed, and `"off"` skips native dependency queries entirely. With no native edges available, fleet admission treats issues as unblocked — it never falls back to parsing `Blocked by #N` from issue-body text (`#135`).

---

### 2.4 Stateless Delta-Focused Review Rounds, Finding Replacement & 3-Round Circuit Breaker

#### Problems Solved
1. **LLM "Moving Goalposts" on Round 2+**: When a fresh reviewer re-reviews an entire branch from scratch on Round 2, LLMs frequently invent brand-new stylistic or architectural findings on files that were untouched since Round 1, preventing convergence.
2. **Infinite Builder–Reviewer Oscillation**: In unattended or scheduled fleet runs, a disagreement between `implementer` and `reviewer` could bounce `factory:review -> factory:build -> factory:review` indefinitely, burning tokens.
3. **Issue Body Stacking & PR Specification Pollution**:
   - Naively appending `## Latest Review Findings` on every `REVISION_NEEDED` causes stacked, contradictory findings blocks to accumulate in the GitHub Issue Body.
   - Worse, if Round 1 findings remain inside `task.factory_block` when Round 2 returns `STATUS: ACCEPTED`, obsolete Round 1 failure notes leak into the `## Specification` section of the generated Pull Request body.

#### Design
1. **Stateless Metadata Header inside `<!-- factory:start -->`**:
   - Track review state directly in an HTML comment at the top of the managed factory block:
     ```markdown
     <!-- factory:start -->
     <!-- factory:meta stage=review review_round=1 last_reviewed_sha=9f3a1c2 -->
     ```
2. **Delta-Focused Round 2+ Prompting**:
   - When `review_round >= 1` and `last_reviewed_sha` is present, the orchestrator injects a **Delta Review Brief** into the reviewer's task context:
     - Prior round's `[blocking]` / `[major]` findings.
     - Explicit delta command: `git diff <last_reviewed_sha>..HEAD` (plus full diff against base for context).
     - Strict instruction: *Verify every prior finding was resolved and audit all code touched in `<last_reviewed_sha>..HEAD` for regressions or security issues; do not invent new findings on untouched lines.*
3. **In-Place Finding Replacement & Clean Strip on `ACCEPTED`**:
   - Review reports and findings are published to the **PR body** inside `<!-- factory:review:start --> ... <!-- factory:review:end -->`, keeping the Issue Body focused on the specification and machine metadata.
   - Each review round **replaces** the managed PR section in-place instead of appending, preserving any human-written PR description outside the markers; the PR body is re-fetched immediately before `gh pr edit` so concurrent human edits are never overwritten.
   - Before a PR exists, findings fall back to the Issue Body's `<!-- factory:findings:start --> ... <!-- factory:findings:end -->` block (rendered under `## Latest Review Findings (Round N/3)`). Subsequent rounds that publish to the PR strip any leftover Issue findings block.
   - When `review` returns `STATUS: ACCEPTED`, the temporary findings section is **stripped** from `task.factory_block` so both the Issue Body specification and the Pull Request's `## Specification` remain clean, while the accepted review report is placed in the PR body.
   - `_merge_open_pr_feedback` also ingests the PR body's managed review section into `TaskContext.pr_review_body`, so the next `build` or `review` stage sees the latest findings under `## Latest PR Review Findings`.
4. **Deterministic 3-Round Circuit Breaker & Early Stagnation Escalation**:
   - If `review_round >= 3` (configurable via `max_review_rounds = 3`) and the verdict is still `REVISION_NEEDED`, [`parse_stage_verdict`](../src/acp_factory/verdict.py) deterministically transitions the issue to `factory:needs-human` (instead of `factory:build`) with an escalation banner explaining the remaining findings.
   - Between rounds, blocking `[blocking]` findings are normalized into `blocking_findings=<count>:<branch>:<path>,...` in `<!-- factory:meta -->` (line numbers stripped, fenced examples ignored). On Round 2+, if the blocking count did not decrease and any normalized `(branch, file)` fingerprint repeats from the prior round, [`parse_stage_verdict`](../src/acp_factory/verdict.py) escalates early to `factory:needs-human` with a `## Review Stagnation Escalation` banner listing the repeated findings. Genuine progress (fewer blocking findings or a distinct regression) continues normally up to the 3-round limit, and `STATUS: ACCEPTED` clears `blocking_findings`.

---

### 2.5 Cryptographic `REVIEWED_AT == HEAD` & Clean Working Tree Publish Guard

#### Problems Solved
1. **`read_only` Is an ACP Policy, Not an OS Kernel Sandbox**: Even when file-edit tools are disabled in `read_only = true`, a shell subprocess, git hook, or another terminal session in `.worktrees/issue-<id>` could theoretically modify files or amend `HEAD` between review start and `git push`.
2. **"Passed Locally Because of an Uncommitted File"**: If `build` left an untracked helper or unstaged edit in `.worktrees/issue-<id>`, local `pytest` and file-based review could succeed while `git push` pushes a broken tree to GitHub CI.
3. **Stale Prose vs. Immutable Git Tree**: Prevents status prose from authorizing a commit SHA that no independent reviewer actually inspected.

#### Design
Both `run_issue_stage` (during `review`) and standalone `acp-factory review --create-pr` enforce a two-point Git integrity check:

1. **Pre-Review Snapshot**:
   - Before starting the reviewer ACP session in the worktree/branch:
     - Verify `git status --porcelain` is empty. If dirty, capture the porcelain lines and fail fast: issue stages bounce to the flow's revision label (`factory:build` / `factory:refactor-apply`) with a `## Dirty Worktree Abort (Bounce N/2)` note listing the dirty paths and increment `dirty_bounces` in `<!-- factory:meta -->`; standalone review aborts with the same path list.
     - On the second consecutive dirty abort (`MAX_DIRTY_BOUNCES = 2`), escalate to `factory:needs-human` with a `## Dirty Worktree Escalation` note instead of bouncing forever. A successful clean review clears `dirty_bounces`, so a later unrelated dirty abort starts fresh at `1`.
     - Record `pre_review_sha = git rev-parse HEAD` and `pre_review_tree = git rev-parse HEAD^{tree}`.
     - Check `pre_review_tree` against `seen_trees` in `<!-- factory:meta seen_trees=<t1>,<t2> -->`. If it matches a previously rejected round (no-op retry when matching the latest tree, or A -> B -> A oscillation when matching an earlier entry), abort before spawning the reviewer with zero reviewer tokens and escalate to `factory:needs-human` via a `## Review Oscillation Escalation` note citing the commit SHA, Git tree SHA, and matched prior round. Dirty worktrees are evaluated first so uncommitted changes still take the dirty-worktree path. Distinct trees proceed normally, append `pre_review_tree` to `seen_trees` on `REVISION_NEEDED`, and `ACCEPTED` clears `seen_trees`.
   - Builder stages (`build`, `refactor-apply`) also run a post-builder `clean-worktree` gate after configured checks pass: a dirty tree is reported as a failed retrying check (with the dirty paths) so the builder can commit or clean it before review ever starts.
2. **Pre-Publish Verification Gate**:
   - Immediately before executing `git push` and `gh pr create` / `gh pr edit`:
     - Re-run `post_review_sha = git rev-parse HEAD` and `git status --porcelain`.
     - Require `post_review_sha == pre_review_sha` **and** `porcelain == ""`.
     - If violated, **never push**; abort publication and escalate to `factory:needs-human` (or exit non-zero in standalone `review`) with the SHA mismatch diagnostic.
3. **Immutable Provenance Stamp**:
   - Stamp `Reviewed-SHA: <pre_review_sha>` into the Pull Request body and `<!-- factory:meta -->` block so humans (and future follow-up checks) know the exact commit tree that passed independent review.
   - The PR body is split into two factory-managed sections: the description (`<!-- factory:pr-description:start/end -->`, containing `## Summary`, `## Specification`, and `Reviewed-SHA`) and the review report (`<!-- factory:review:start/end -->`). On every re-accept or revision round the orchestrator re-fetches the PR body immediately before `gh pr edit` and refreshes only those sections, byte-preserving any human-written text outside the markers. `--dry-run` plans write the same merged body (based on the body fetched at run start) so following the plan does not clobber human text or the `Closes #<id>` line; when no body could be fetched, the plan emits an explicit overwrite warning.

---

## 3. End-to-End Fleet & Review Integrity Flow

```mermaid
flowchart TD
    Start(["acp-factory next --fleet"]) --> LoopRepos["For each repo in [fleet.repositories]"]
    LoopRepos --> Sync["Resolve local checkout or clone + git fetch origin"]
    Sync --> DoneCheck{"Closed / factory:done issues\nwith local worktrees?"}
    DoneCheck -->|Yes| Cleanup["Clean .worktrees/issue-id\n& set factory:completed"]
    DoneCheck -->|No| PrepCheck{"Open factory:triage\nor factory:spec?"}
    Cleanup --> PrepCheck

    PrepCheck -->|Yes| RunPrep["Run read-only triage / spec\nup to Human Gate 1"]
    PrepCheck -->|No| BusyCheck{"Active branch/PR in repo?\n(build / review / pr-ready)"}
    RunPrep --> BusyCheck

    BusyCheck -->|"pr-ready (awaiting Gate 2)"| SkipRepo["Skip new build in this repo\n(prevent merge-conflict cascade)"]
    BusyCheck -->|"build (or none active + queued build)"| RunBuild["Branch from origin/main in .worktrees/issue-id\nRun build + sequential checks + local commit"]
    BusyCheck -->|"review"| PreSnap["Verify clean git status\nCapture pre_review_sha = HEAD"]
    RunBuild -->|Checks pass| SetReview["Set factory:review"]

    PreSnap --> RoundCheck{"review_round >= 1?"}
    RoundCheck -->|Yes| DeltaPrompt["Inject Delta Brief:\nlast_reviewed_sha..HEAD + prior findings"]
    RoundCheck -->|No| FullPrompt["Full Spec + AC-n Review"]
    DeltaPrompt --> RunReview["Run read-only Reviewer ACP Session"]
    FullPrompt --> RunReview

    RunReview --> Verdict{"Review Verdict?"}
    Verdict -->|"REVISION_NEEDED & round < 3"| ReplaceFindings["Replace findings block in-place\nIncrement review_round -> set factory:build"]
    Verdict -->|"REVISION_NEEDED & round >= 3"| Breaker["3-Round Circuit Breaker\nSet factory:needs-human"]
    Verdict -->|"ACCEPTED"| ShaGuard{"HEAD == pre_review_sha\n& working tree clean?"}

    ShaGuard -->|No| IntegrityHalt["Abort git push!\nSet factory:needs-human"]
    ShaGuard -->|Yes| Publish["Strip temp findings from spec\nPush branch, open/update PR (Reviewed-SHA)\nSet factory:pr-ready (Human Gate 2)"]
```

---

## 4. Planned Implementation Map

| Component | Target Module(s) | Key Additions |
| :--- | :--- | :--- |
| **1. Fleet Config & Optional Repo Check Override** | [`src/acp_factory/config.py`](../src/acp_factory/config.py) | `FleetConfig` (`repositories`, `max_active_branches_per_repo`, `max_review_rounds`); helper to overlay target repo's `pre` and `[checks.*]` onto central stage config. |
| **2. Stateless `factory:meta` & Findings Replacement / 3-Round Cap** | [`src/acp_factory/task.py`](../src/acp_factory/task.py) | Parse/render `<!-- factory:meta ... -->`, `<!-- factory:findings:start/end -->`, and the PR body's `<!-- factory:pr-description:start/end -->` + `<!-- factory:review:start/end -->`; replace instead of stacking sections; ingest PR review findings into `TaskContext`; strip findings on `ACCEPTED`; enforce 3-round `factory:needs-human` circuit breaker. |
| **3. Repo Checkout Sync & Cross-Repo Issue Queries** | [`src/acp_factory/github.py`](../src/acp_factory/github.py), [`src/acp_factory/runner/worktree.py`](../src/acp_factory/runner/worktree.py) | `ensure_fleet_repo_checkout` (explicit local `~` path resolution + `git fetch --prune origin`); branch new issue worktrees from `origin/<default-branch>`; Git SHA & clean-tree helpers (`get_head_sha`, `is_worktree_clean`). |
| **4. `REVIEWED_AT == HEAD` Guard, Delta Review Brief & Fleet Runner** | [`src/acp_factory/runner/loop.py`](../src/acp_factory/runner/loop.py) | Pre-review clean-tree & SHA snapshot + pre-publish SHA guard in `run_issue_stage` and `run_branch_review`; Round 2+ delta review context builder; `run_fleet_next` and `collect_fleet_status` with stage-aware per-repo admission and error isolation. |
| **5. CLI Surface (`status --fleet`, `next --fleet`)** | [`src/acp_factory/cli.py`](../src/acp_factory/cli.py) | `--fleet` flag (auto-enabled when `[fleet]` is configured in the active config) and `--fleet-config <path>` on `acp-factory status` (adds `Repository` column) and `acp-factory next`. Operator-level files live at `~/.acp-factory/fleet.toml` (XDG fallback `~/.config/acp-factory/fleet.toml`). |
| **6. Automated Test Suite** | `tests/test_fleet.py`, [`tests/test_github_task.py`](../tests/test_github_task.py) | Unit tests covering `factory:meta` round tracking, findings replacement/stripping, 3-round circuit breaker, SHA mismatch publish abort, stage-aware per-repo busy guard, and cross-repo error isolation. |

---

## 5. How to Test & Verify Fleet Mode

Follow these steps to deterministically verify fleet orchestration behavior:

1. **Minimal Test Configuration**:
   Ensure an operator-level `~/.acp-factory/fleet.toml` (or `--fleet-config <path>`) contains
   at least one mapped local repository. A repo-local `.factory/config.toml` may omit `[fleet]`
   entirely, or define its own `[fleet]` to take precedence over the operator default:
   ```toml
   max_active_branches_per_repo = 1

   [repositories]
   "owner/repo" = "~/DEV/repo"
   ```

2. **Read-Only Status Verification**:
   ```bash
   acp-factory status --fleet
   ```
   - Verifies that GitHub issues are pulled via `gh issue list --repo owner/repo` without cloning.
   - Checks that active worktrees (`.worktrees/issue-<id>`) are correctly reported.

3. **Safe Dry-Run Execution**:
   ```bash
   acp-factory next --fleet -n 1 --dry-run
   ```
   - Verifies per-repo admission control (done cleanup first, then read-only triage/spec, then at most 1 build/review branch).
   - Verifies that dry-run mode writes artifacts locally under `.factory/runs/<run-id>/` and prints copy-pasteable `gh` commands without mutating remote issues or branches.

4. **Automated Test Suite**:
   ```bash
   just test-fast && just typecheck
   ```
   - Executes all unit tests covering admission invariants, circuit breakers, SHA mismatch aborts, and `--limit` capping.

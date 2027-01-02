# `acp-factory` Workflow & Core Concepts

`acp-factory` is an automated software engineering orchestrator built on the **Agent Client Protocol (ACP)** via [`acpterm`](/home/stephanie/DEV/acpterm) and **APM (Agent Package Manager)**.

Inspired by `owainlewis/factory` and `owainlewis/software-factory`, it turns a GitHub Issue into a verified specification, builds and tests it in an isolated git worktree, reviews the branch with an independent reviewer persona, and delivers a reviewed Pull Request for a human to merge.

---

## 1. Core Concepts

### A. What is a Task?
In `acp-factory`, a **Task** (`TaskContext`) is a stateful work item backed by a **GitHub Issue** (or an ad-hoc CLI prompt for local one-off runs):
- **Identity**: GitHub Issue number (`#42`), title, and original description.
- **Living Specification**: Stored in-place inside the **GitHub Issue Body** between `<!-- factory:start -->` and `<!-- factory:end -->` markers.
- **Human Feedback**: Stored in **GitHub Issue Comments** (written strictly by humans).
- **Stage State**: Controlled by `factory:*` **GitHub Labels** on the issue.
- **Workspace**: An issue-dedicated git worktree (`.worktrees/issue-42` on branch `factory/issue-42`) that persists across `build` and `review` rounds until the `done` stage.

---

### B. Who Writes Where on GitHub (Zero Bot Comment Spam)

To keep issues clean and readable, `acp-factory` enforces a strict separation between the Issue Body and Issue Comments:

| GitHub Surface | Written By | Purpose |
| :--- | :--- | :--- |
| **Issue Body (Top)** | **Human** (or issue creator) | Original problem statement. Never overwritten. |
| **Issue Body (`<!-- factory:start -->` block)** | **Orchestrator** (and **Human** if editing directly) | Single canonical source of truth for Triage status, the Specification, `## Assumptions`, `## Decisions`, and any `## Open Questions`. Updated in-place via `gh issue edit`. |
| **Issue Comments** | **Human Only** | Human answers to open questions, review feedback, or revision requests. The orchestrator **never** posts bot comments on the issue thread. |
| **Issue Labels (`factory:*`)** | **Orchestrator** (on stage pass/halt) & **Human** (at Gates 1 & 2) | Drives the 5-stage workflow state machine. Agents cannot mutate labels directly. |
| **Pull Request** | **Orchestrator** (opens/updates PR after `review` passes) | Delivers the reviewed branch and PR description for **Human Gate 2**. Never auto-merged. The factory-managed description (`<!-- factory:pr-description:start/end -->`) and review report (`<!-- factory:review:start/end -->`) sections are refreshed in place on every bounce-back, preserving human-written text outside the markers. |

### C. Bot Identity & Credential Isolation

Automated runs must never masquerade as the human developer or borrow their interactive credentials:

- **Git attribution**: Issue worktrees (`.worktrees/issue-<id>`) enable `extensions.worktreeConfig` and set worktree-local `user.name = "acp-factory[bot]"` and `user.email = "acp-factory[bot]@users.noreply.github.com"`. The parent repository's interactive `user.name`/`user.email` are left untouched. Note: enabling `extensions.worktreeConfig` writes an idempotent repository-level flag into the shared `.git/config` so that per-worktree config files are honored; this flag is safe and applies to all worktrees, but it is the one repository-scoped state change the factory makes. Every subprocess, agent, and check also receives `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME`, and `GIT_COMMITTER_EMAIL` set to the same bot identity as an environment fallback (fully covering legacy Git builds without worktree config support).
- **GitHub CLI token isolation**: Set `FACTORY_GH_TOKEN` to a dedicated bot token. Internal `gh` calls (`run_gh`), workspace subprocesses, and the read-only `gh` shim export it as `GH_TOKEN`, overriding any inherited `GH_TOKEN` for that subprocess only. Interactive `gh auth` state in `~/.config/gh/` is never read or modified. When `FACTORY_GH_TOKEN` is unset, `gh` inherits the environment unchanged (personal login fallback for interactive development).
- **Issue body attribution banner**: The managed `<!-- factory:start --> ... <!-- factory:end -->` block displays the bot attribution immediately after the `<!-- factory:meta ... -->` line (or at the top of the block when no metadata is present):

  ```markdown
  <!-- factory:start -->
  <!-- factory:meta stage=spec tokens=1200 cost=0.02 turns=2 -->
  > 🤖 **acp-factory** | Stage: spec | Agent: opencode

  ## Specification
  ...
  <!-- factory:end -->
  ```

  `clean_spec_block()` strips the banner from the clean specification markdown used in PR bodies and downstream task prompts.

---

## 2. The 5-Stage GitHub Label State Machine

> 💡 See **[docs/github-project-setup.md](github-project-setup.md)** for tracking options, including direct **[GitHub Global Search Filters](github-project-setup.md#1-zero-setup-github-global-search-filters-recommended)** for your browser bookmarks and optional GitHub Projects (v2) boards.

```mermaid
stateDiagram-v2
    [*] --> Triage : Issue labeled `factory:triage`

    state "1. Triage (Agent)" as Triage
    Triage --> Spec : Valid & sized for 1 PR (`OK`) -> Orchestrator sets `factory:spec`
    Triage --> SpecReady : Small & unambiguous (`TRIVIAL`) -> Orchestrator sets `factory:spec-ready`
    Triage --> NeedsHuman : Duplicate / Too big / Unclear -> Orchestrator sets `factory:needs-human`

    state "2. Spec (Agent)" as Spec
    Spec --> SpecReady : Writes spec in Issue Body -> Orchestrator sets `factory:spec-ready`
    Spec --> NeedsHuman : Blocking open questions -> Writes `## Open Questions` in Issue Body & sets `factory:needs-human`
    NeedsHuman --> Spec : Human answers in comment (or edits body) & sets `factory:spec`

    state "🛑 HUMAN GATE 1 (Spec Approval)" as SpecReady
    SpecReady --> Build : Human approves spec & sets `factory:build`
    SpecReady --> Spec : Human comments with changes & sets `factory:spec`

    state "3. Build (Agent + Checks in Worktree)" as Build
    Build --> Review : Lint & tests pass, committed locally -> Orchestrator sets `factory:review`
    Build --> NeedsHuman : Max retry attempts exceeded -> Orchestrator sets `factory:needs-human`

    state "4. Review (Agent)" as Review
    Review --> Build : Changes needed -> Updates findings & sets `factory:build`
    Review --> PrReady : Accepted -> Pushes branch, opens/updates PR & sets `factory:pr-ready`

    state "🛑 HUMAN GATE 2 (PR Review & Manual Merge)" as PrReady
    PrReady --> Done : Human merges PR (`Closes #<id>` closes issue) or sets `factory:done`
    PrReady --> Build : Human requests changes & sets `factory:build`

    state "5. Done (Orchestrator Cleanup)" as Done
    Done --> [*] : Cleans up local `.worktrees/issue-<id>` & sets `factory:completed`
```

> **Fail-fast guard:** If a stage run's agent produces no output (the session aborts or fails before emitting any messages), the run fails immediately and the Issue transitions to `factory:needs-human` instead of advancing.
>
> **Provider rate-limit / quota deferral:** If the agent fails because of a provider rate limit (HTTP 429 / RPM or TPM throttling) or hard quota/credit exhaustion, the run defers instead of escalating. Transient rate limits get bounded backoff retries (`[retry] rate_limit_max_retries` / `rate_limit_backoff_seconds`), while quota exhaustion aborts immediately with 0 retries. The Issue's current `factory:*` label is left unchanged (never flipped to `factory:needs-human`), `run.json` records `failure_kind` (`rate_limited` or `quota_exhausted`) and the reason, and `next --all` / `next --fleet` stop early so remaining issues and repositories are skipped for the next run.

> **Human Gate 2 feedback ingestion:** When a human requests changes on the Pull Request and sends the issue back to `factory:build`, the orchestrator checks for an open PR on `factory/issue-<id>`. If found, it ingests the PR conversation comments (`gh pr view --json comments`), review submissions such as `CHANGES_REQUESTED` (`gh pr view --json reviews`), and the managed review section from the PR body (`gh pr view --json body`) into the task context. Build and review agents therefore see the reviewer's PR feedback, rendered chronologically alongside Issue comments and under `## Latest PR Review Findings`, without relying on a separate Issue comment.

### Stage Reference

1. **`triage` (`factory:triage`)**:
   - **Mode**: Read-only (`read_only = true`, `mode = "plan"`).
   - **Action**: Inspects the codebase and existing issues to check for duplicates and verify the ticket fits a single reviewable PR.
   - **Transition**: Updates the `<!-- factory:start -->` block in the Issue Body and transitions to `factory:spec` (`OK`), `factory:spec-ready` (`TRIVIAL`, skipping `spec` while preserving Human Gate 1), or `factory:needs-human` (`DUPLICATE` / `TOO_BIG` / `NEEDS_HUMAN`).

2. **`spec` (`factory:spec`)**:
   - **Mode**: Read-only (`read_only = true`, `mode = "plan"`).
   - **Action**: Reads the Issue Body + all human comments, analyzes the codebase, and writes the specification into the Issue Body (`## Behavior`, `## Files to Touch`, `## Assumptions`, `## Decisions`, `## Out of Scope`, `## Acceptance Criteria`).
   - **Handling Ambiguities (Two-Tier Rule)**:
     - **Reversible choices**: Recorded under `## Assumptions`; transitions to `factory:spec-ready` (**Human Gate 1**).
     - **Blocking questions**: Recorded under `## Open Questions` with recommended options in the Issue Body; transitions to `factory:needs-human`. Once the human answers in a comment and flips the label back to `factory:spec`, the next run folds those answers into `## Decisions` and clears `## Open Questions`.

3. **`build` (`factory:build`)**:
   - **Mode**: Read/Write inside isolated git worktree `.worktrees/issue-<id>` on branch `factory/issue-<id>`.
   - **Pre-Setup**: Runs configured `pre` commands (`apm install --frozen`, `uv sync`) once in the worktree.
   - **Action**: Implements the spec with unit/integration tests and runs sequential verification checks (`lint`, `test`) in a self-healing retry loop (up to `max_attempts`). Commits locally without pushing.
   - **Transition**: Sets `factory:review` on pass, or `factory:needs-human` if retries are exhausted.

4. **`review` (`factory:review`)**:
   - **Mode**: Read-only (`read_only = true`), using a skeptical Reviewer persona and `llm_judge` skill (optionally with a distinct model or agent for cross-model verification).
   - **Action**: Reviews the local branch diff, commit messages, and test coverage against the spec in the Issue Body.
    - **Transition**:
      - If **accepted**: Orchestrator pushes `factory/issue-<id>`, opens/updates the GitHub Pull Request (`Closes #<id>`), writes the review report into the PR body's managed `<!-- factory:review:start --> ... <!-- factory:review:end -->` section, and sets `factory:pr-ready` (**Human Gate 2**).
      - If **revision needed**: Writes the review findings into the managed `<!-- factory:review:start/end -->` section of the **PR body** (preserving human-written text outside the markers) and sets `factory:build` for another build round (up to 3 review rounds). If no PR exists yet, findings fall back to the Issue Body's `<!-- factory:findings:start/end -->` block so the builder still receives feedback; once a PR exists, any stale Issue findings block is stripped.
      - When an existing PR is updated (accepted re-runs or dry-run plans), the factory-managed description section (summary, specification, `Reviewed-SHA`) is also refreshed so it never goes stale; human-written text outside the managed markers is preserved.
      - The Issue Body's `<!-- factory:meta -->` comment continues to track `stage`, `review_round`, `last_reviewed_sha`, `seen_trees` (comma-separated reviewed `HEAD^{tree}` hashes, cleared on `ACCEPTED`), `dirty_bounces` (consecutive dirty-worktree aborts, capped at `2`), `tokens`, `cost`, and `turns` for every review outcome.
   - **Dirty worktree handling**: A pre-review dirty worktree is reported with its `git status --porcelain` paths. The first abort increments `dirty_bounces` and bounces to the flow's builder label (`factory:build` / `factory:refactor-apply`); the second consecutive abort escalates to `factory:needs-human` with a `## Dirty Worktree Escalation` note. A successful clean review clears `dirty_bounces`. Builder stages additionally run a post-builder `clean-worktree` gate so forgotten commits are caught as a retrying check before review.
   - **Oscillation / no-op guard**: Before spawning the reviewer, the pre-review snapshot captures `HEAD^{tree}` alongside `HEAD`. If that tree hash already appears in `seen_trees` (from a prior rejected round), the orchestrator aborts with zero reviewer tokens and escalates to `factory:needs-human` via a `## Review Oscillation Escalation` note citing the commit SHA, tree SHA, and matched prior round. A repeat of the latest recorded tree is classified as a no-op retry; matching an earlier tree is an A -> B -> A oscillation. Dirty worktrees are checked first so uncommitted edits still bounce via the dirty-worktree flow. Distinct trees proceed normally and are recorded in `seen_trees` on `REVISION_NEEDED`; `seen_trees` is stripped on `ACCEPTED`.

5. **`done` (`factory:done` or Issue `CLOSED`)**:
   - **Mode**: Orchestrator cleanup (no automatic PR merging).
   - **Action**: Triggered automatically when the GitHub Issue is `CLOSED` (e.g. when the human merges the PR containing `Closes #<id>` at **Human Gate 2**) or when `factory:done` is set. The orchestrator removes the local `.worktrees/issue-<id>` worktree and local branch, removes prior stage labels, and sets `factory:completed`.

---

## 3. Per-Stage Agent Customization, Domain-Agnostic Core & `apm` Skills

> 📖 **See [docs/model-selection.md](model-selection.md) for stage-by-stage model recommendations, reasoning strategies, and cross-model verification setups.**

### A. Domain-Agnostic Factory Core vs. Pluggable Domain Skills
`acp-factory` separates **universal factory governance** from **domain/tech-stack specifics**:

1. **Universal Factory Core (bundled `agents/*.agent.md`, `prompts/*.md`, and `skills/`, with optional `.factory/` overrides)**:
   - **Triage (`issue-triage`)**: Fact-checks claims against the repository, distinguishes `DUPLICATE` vs. `ALSO_FIXES`, and enforces single-PR sizing (**< ~400 changed lines** in one cohesive area) or outputs a build-order `### Suggested Split` (`STATUS: TOO_BIG`).
   - **Specification (`spec-writer`)**: Produces a falsifiable `## Acceptance Criteria` table (`| ID | Done when | How to check |` using `AC-1`, `AC-2`, ...) and applies the **cost-to-undo + dependency/compute/IAM filter** to decide between `## Assumptions` (`STATUS: SPEC_READY`) and `## Open Questions` (`STATUS: NEEDS_HUMAN` with 2-3 options + recommendation).
   - **Builder (`tdd-builder`)**: Turns each `AC-n` row into an executable local check/test first, implements minimal root-cause changes within `## Files to Touch`, probes bad/borderline inputs (including `NaN`/`Inf`/`null`/batch boundaries), and follows the 7-point quality standard.
   - **Reviewer (`code-reviewer` & `security-auditor`)**: Skeptically verifies `git diff` against every `AC-n` row, checks test effectiveness (revert-test heuristic: would existing tests fail if the fix were broken?), traces untrusted input from source to sink with concrete exploit/trigger proof, classifies risk (`LOW` / `MEDIUM` / `HIGH` with path elevation rules), and grades findings (`blocking`, `major`, `minor`).

2. **Adapting `AC-n` ("How to check") Across Software, MLOps & Cloud IaC**:
   - Because agents run inside isolated local git worktrees without live production cloud credentials or GPU clusters, `How to check` in `AC-n` is generalized by domain:
     - **Python / Application / ML Serving Endpoints**: `pytest` unit/contract tests using lightweight model stubs/fixtures and borderline payload checks (`NaN`, `Inf`, empty/oversized batches).
     - **ML & Data Pipelines (Kubeflow, Vertex, Airflow, Argo, CI)**: Offline DAG/workflow compilation and artifact schema dry-run checks.
     - **Cloud IaC & Containers (Terraform/OpenTofu, Helm, K8s, Docker)**: Static and plan-time local validation (`terraform fmt -check && terraform validate`, `tflint`, `helm template`, `kubeconform`) — **never** live cloud mutations.

3. **Bundled Core, Layered `resource_dirs`, & `apm` Auto-Discovery**:
   - Core orchestration personas, stage prompts, and skills/validators (`issue-triage`, `spec-writer`, `tdd-builder`, `code-reviewer`, `security-auditor`, `retro`) are bundled inside `acp_factory/resources/` as the lowest-precedence fallback.
   - Additional catalogs (e.g., org policy auditors or custom overrides) can be layered via `resource_dirs = [...]` (or legacy `resources_dir`), `FACTORY_RESOURCES_DIRS` / `FACTORY_RESOURCES_DIR`, or `.factory/`.
   - **Explicit vs. auto-discovered resources**: Explicitly configured `skills` and `instructions` are **inlined directly** into the Turn 1 prompt (frontmatter stripped, up to `16,384` chars per file, falling back to an attached ACP resource link above the cap) under `# Active Skills` and `# Domain & Policy Instructions`, so every agent receives them even without `additionalDirectories` or an extra file-read call. Target workspaces can also bring their own `apm.yml` + `apm.lock.yaml` and run `apm install --frozen` in `pre` / `setup`: when `discover_apm_resources = true` (the default), `acp-factory` auto-discovers deployed domain skills and `*.instructions.md` files from `apm.lock.yaml` (`deployed_files`) and standard directories (`.agents/skills/`, `.apm/skills/`, `.github/instructions/`, `apm_modules/`)—injecting those lazily as path-only references with YAML frontmatter summaries (`applyTo` / `description`) so they are only read when relevant.

### B. Stage Configuration Reference

Each `[stages.<name>]` section accepts the following stage-specific overrides:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `agent` | string | inherited | acpterm agent alias for this stage. |
| `command` | string or list | inherited | Explicit agent command. |
| `model` | string | inherited | LLM model override. |
| `mode` | string | inherited | Agent mode (e.g. `plan`, `code`). |
| `thought_level` | string | inherited | ACP reasoning/thinking level applied via `session/set_config_option`. Values are agent-defined (e.g. `low`, `medium`, `high`). Inherits `[agent].thought_level`; ignored with a warning when the agent does not advertise a `thought_level` option. |
| `read_only` | bool | inherited | Enforce read-only mode. |
| `persona` | string | inherited | Persona Markdown path or inline text. |
| `skills` | list | inherited | Skill paths or APM skill names (inlined on Turn 1 up to 16,384 chars each). |
| `instructions` | list | inherited | Explicit domain/policy Markdown paths (inlined on Turn 1 up to 16,384 chars each; works even without `additionalDirectories`). |
| `prompt` | string | inherited | Stage prompt Markdown path or inline text. |
| `pre` | list | inherited | Pre-stage setup commands. |
| `context_commands` | list of string or table | `[]` | Optional shell commands (plain strings or `[[stages.<name>.context_commands]]` with `cmd`/`command`, optional `name`, `description`, `max_chars` ≥ 1 capping a single command's injected output body, and `timeout` ≥ 1 overriding the 30s per-command timeout) run before Turn 1 (30s timeout each by default, best-effort, strictly capped to 16,000 chars total; budget exhaustion logs a `WARNING` naming skipped commands) whose stdout is injected as `# Pre-Injected Repository Context` in unbranched, `prime`, and non-forked branch prompts (`FACTORY_BASE_BRANCH` and `FACTORY_BASE_REF` are exposed). |
| `checks` | list | inherited | Check names or inline check definitions. |
| `timeout` | int | inherited | Per-turn timeout in seconds. |
| `env` | table | inherited | Stage-specific environment variables. |
| `strip_env` | list | inherited | Additional environment variable names to strip. |
| `keep_env` | list | inherited | Environment variable names to preserve even if they match sensitive credential patterns; `strip_env` wins on conflict. |
| `thought_max_chars` | int or null | `null` | Agent thought visibility/length in transcripts. `0` omits thoughts from `transcript.md` and `transcript.summary.json`; `N > 0` truncates to `N` characters; unset keeps full thoughts in `transcript.md`/`transcript.json` and the default 500-character `thought_preview`. Full reasoning is always preserved in `transcript.json` for `retro`. |
| `max_changed_files` | int ≥ 1 or null | `null` | Optional post-build diff blast-radius limit on changed files (excluding lockfiles and `diff_ignore_patterns`). When exceeded after `[checks.*]` pass, the stage fails as a retrying `diff-blast-radius` check before transitioning to review. Unset disables the guardrail with zero subprocess overhead. |
| `max_diff_lines` | int ≥ 1 or null | `null` | Optional post-build diff blast-radius limit on total added + deleted lines (`git diff --numstat <base_ref>...HEAD`). Unset disables the line-count limit. |
| `diff_ignore_patterns` | list | `[]` | Glob patterns excluded from blast-radius counting, matched against the repo-relative POSIX path or (for patterns without `/`) the basename. Generated lockfiles in `GENERATED_LOCKFILE_MANIFESTS` are always excluded. |
| `worktree` | bool or null | built-in default | Run this stage inside the persistent `.worktrees/issue-<id>` worktree and mark it as branch-contending for fleet admission (`true` by default for `build`, `review`, `refactor-apply`, `refactor-review`). |
| `require_clean_worktree` | bool or null | built-in default | Snapshot `HEAD` before starting and abort (bouncing back to the flow's revision label with `dirty_bounces` incremented, or escalating to `factory:needs-human` at the cap) if the worktree has uncommitted changes; also verifies `HEAD` is unchanged and clean before `publish_pr`. |
| `delta_review` | bool or null | built-in default | Inject Round 2+ delta review briefs using `last_reviewed_sha` and persist `report.md` / `latest-report-*.md` artifacts. |
| `inject_prior_notes_from` | string or null | built-in default | Attach the latest scoped `implementation-notes.md` produced by the named prior stage (e.g. `"build"` or `"refactor-apply"`). |
| `revision_brief` | bool or null | built-in default | Inject an incremental revision brief when updating an existing factory block with new human comments. |
| `orchestrator_only` | bool or null | built-in default | Execute the stage's transition action directly without spawning an ACP agent (e.g. `done` → `cleanup_worktree`). |
| `branches` | list | `[]` | Declarative forked sub-branches (e.g. `code-reviewer`, `security-auditor`, `policy-auditor`) declared as `[[stages.<name>.branches]]` (TOML) or `stages.<name>.branches` (YAML). See below. |
| `branch_concurrency` | int ≥ 1 | `1` | Maximum number of stage branches executed concurrently. Values greater than `1` require `read_only = true` (or `[agent].read_only = true`) because branches share the stage worktree; concurrent writable branches are rejected at resolution time. Default `1` preserves the existing sequential live streaming output. When greater than `1`, concurrent branches emit isolated `[branch-name]` output (a compact Rich `Live` status table on TTYs, atomic prefixed lines otherwise) and declared-order post-run summaries so streams cannot interleave. |

#### Stage Branches (`StageBranchConfig`)

A stage may declare any number of named branches. Each branch inherits the resolved stage agent and prompt, then applies its own overrides. The bundled `[stages.review]` uses a short read-only prime turn followed by two branches (executed concurrently when `branch_concurrency = 2`):

```toml
[stages.review]
read_only = true
persona = "agents/reviewer.agent.md"
prompt = "prompts/review-prime.md"
checks = []

[[stages.review.branches]]
name = "code-reviewer"
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"
checks = ["validate-review"]

[[stages.review.branches]]
name = "security-auditor"
persona = "agents/security.agent.md"
skills = ["security-auditor"]
prompt = "prompts/security.md"
checks = ["validate-security"]
```

To add a custom review branch, append another block to your workspace `.factory/config.toml`:

```toml
[[stages.review.branches]]
name = "policy-auditor"
title = "Policy Audit"
persona = "agents/reviewer.agent.md"
skills = ["policy-auditor"]
prompt = "Audit compliance with repository policies and emit STATUS: ACCEPTED or STATUS: REVISION_NEEDED."
checks = ["validate-review"]
```

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `name` | string | required | Unique branch name within the stage. Surrounding whitespace is stripped; blank or duplicate names are rejected. |
| `title` | string | humanized `name` | Optional report heading override used by combined branch reports (e.g. `"Policy Audit"`). Surrounding whitespace is stripped and blank values fall back to the default heading. |
| `persona` | string | inherited | Persona Markdown path or inline text; inherits the resolved stage persona. |
| `skills` | list | inherited | Replaces the inherited stage skills when non-empty. |
| `instructions` | list | appended | Appended (deduplicated, order-preserving) to the inherited stage instructions. |
| `prompt` | string | inherited | Prompt Markdown path or inline text; inherits the resolved stage prompt when omitted. |
| `checks` | list | `[]` | Check names, inline definitions, or shell shorthands resolved per branch (including prompt files). |
| `agent` | string | inherited | Agent alias override; inherits the resolved stage agent name. |
| `model` | string | inherited | Model override; inherits the resolved stage model. |
| `thought_level` | string | inherited | ACP reasoning/thinking level override; inherits the resolved stage level. |
| `timeout` | int ≥ 1 | inherited | Per-turn timeout override; inherits the resolved stage timeout. |

In fleet runs (`resolve_repo_stage`), a target repository may overlay branches by `name`: central governance (`persona`, `prompt`, `agent`, `model`, `thought_level`, `timeout`, and `branch_concurrency`) is preserved while repo `skills`/`instructions` are appended and repo `checks` replace the branch check list. Repo-only branch names are appended as new branches; a repo-only stage adopts its own `branch_concurrency`.

When `branches` is configured, the runner now executes a single read-only **prime** turn to establish shared task context, captures its session ID, and then runs each branch via `session/fork` (using each branch's own persona, skills, instructions, prompt, checks, retries, and `FACTORY_BRANCH` check environment), bounded by `branch_concurrency`. With `branch_concurrency = 1` branches run sequentially and keep the existing live streaming output; read-only branches may run concurrently, emitting isolated `[branch-name]` progress lines (with a Rich `Live` status table on TTYs) and declared-order post-run summaries so concurrent streams cannot interleave. If the agent does not advertise `session/fork`, or a branch overrides `agent` to a different binary, the runner logs a warning and falls back to a fresh session while preserving the `## Task Context` section. The bundled review stage, standalone `acp-factory review`, and the workspace `.factory/config.toml` all use this prime + `code-reviewer` + `security-auditor` layout by default.

#### Multi-Branch Verdict Aggregation & Headed Reports

Branched stages aggregate every branch's terminal token instead of trusting only the last branch. Precedence is order-independent:

1. **Escalation (highest):** `NEEDS_HUMAN`, `HUMAN_DECISION_NEEDED`, `STOP`, `NEEDS_INPUT`, `OPEN_QUESTIONS`, `SPLIT_NEEDED`, `TOO_BIG` → merged `NEEDS_HUMAN`.
2. **Revision / fail-closed:** `REVISION_NEEDED`, `REJECTED`, `FAIL`, `FAILED`, `CHANGES_REQUESTED`, a missing token, or any unrecognized token → merged `REVISION_NEEDED`.
3. **Acceptance (lowest):** `ACCEPTED`, `PASS`, `APPROVED`, `OK`, `READY`, `SPEC_READY`. Acceptance wins only when every branch is in this tier; an identical non-`PASS` token is preserved (e.g. all `SPEC_READY`), otherwise the merged token is `ACCEPTED`.

The combined response ends with exactly one terminal `STATUS:` line so issue label transitions, standalone PR bodies, `report.md`, and `latest-report-*.md` all consume the same deterministic verdict. Each branch report renders under `## <Heading>` in declaration order: `title` when configured, else built-in defaults (`code-reviewer` → `Code Review`, `security-auditor` → `Security Audit`), else a humanized branch name (`policy-auditor` → `Policy Auditor`). Branch preambles and non-fenced `STATUS:`/`VERDICT:` lines are stripped, ATX headings are demoted to nest under the branch heading (`H1`/`H2` → `H3`+), fenced code blocks are preserved verbatim, and empty branches render `_No report output._`.


### C. Configurable Flows & Built-in Refactoring Flow (`flow:refactor`)

`acp-factory` models each workflow as a declarative state machine (`[flows.<name>]`) over reusable `[stages.<name>]` definitions. Two presets are bundled out of the box:

- **`pr` (default):** `triage → spec → (Gate 1: factory:spec-ready) → build → review → (Gate 2: factory:pr-ready) → done`
- **`refactor` (`flow:refactor`):** Behavior-preserving structural refactoring flow:
  1. **`refactor-plan` (`factory:refactor-plan`, read-only):** Produces a Refactor Contract (`## Invariant`, `## Target Seam & Dependency Direction`, `## Compatibility & Re-export Policy`, `## Files to Touch`, `## Baseline & Seam Tests`) sized by seam cohesion and blast radius rather than the 400-line PR cap. Pauses at **Human Gate 1 (`factory:plan-ready`)** on `STATUS: READY`, or escalates on `SPLIT_NEEDED` / `NEEDS_HUMAN`. *(Fast-path: label `flow:refactor` + `factory:refactor-apply` directly if a contract is already written.)*
  2. **`refactor-apply` (`factory:refactor-apply`, worktree):** Verifies green baseline first, performs the behavior-preserving move, syncs doc pointers (`AGENTS.md`), runs checks, and commits locally → `factory:refactor-review`.
  3. **`refactor-review` (`factory:refactor-review`, read-only worktree):** Audits behavior preservation, seam depth, acyclic dependency direction, test integrity, and doc sync. Transitions to `factory:pr-ready` (pushing/opening PR) on `ACCEPTED`, or bounces to `factory:refactor-apply` (max 3 rounds) on `REVISION_NEEDED`.
  4. **`done` (`factory:done` / Issue `CLOSED`):** Orchestrator-only cleanup of `.worktrees/issue-<id>` → `factory:completed`.

#### Label Selection & CLI Overrides
- Add `flow:<name>` (e.g. `flow:refactor`) alongside the 1:1 stage label (`factory:<stage_key>`).
- When `flow:<name>` is omitted, `acp-factory` automatically infers the flow if the stage label uniquely belongs to a single configured flow (e.g. `factory:refactor-plan` → `refactor`); otherwise it defaults to `pr` and fails fast on mismatch.
- Override explicitly per command with `acp-factory issue <n> --flow <name>`, and inspect active flows in `acp-factory status` and `acp-factory history`.

#### Custom Flows & Partial Overrides of Built-in Presets
You can define arbitrary custom flows (`[flows.<custom>]`, requiring `entry = "<stage>"`) or partially override a single transition of a built-in preset (`[flows.pr]` / `[flows.refactor]`):

```toml
# Partial override: skip Human Gate 1 in the default `pr` flow while inheriting all other transitions
[flows.pr.transitions.spec]
DEFAULT = { label = "factory:build", action = "update_issue_block", block_mode = "replace", status = "spec_ready" }
```

Each transition supports `label`, `action` (`none`, `update_issue_block`, `publish_pr`, `cleanup_worktree`), `block_mode` (`preserve`, `replace`, `append_section`, `findings`, `clear_findings`), `max_rounds`, and `on_max_rounds_label` (default `factory:needs-human`).

A top-level `thought_max_chars` acts as the global default and is overridden by any stage-level value:

```toml
thought_max_chars = 500

[stages.build]
thought_max_chars = 0

[stages.review]
thought_max_chars = 1000
```

`thought_max_chars` only controls how recorded reasoning is displayed/truncated in transcripts; it never changes how deeply the model thinks. To control the ACP agent's actual reasoning effort, set `thought_level` globally under `[agent]`, per stage, or per invocation with `acp-factory run --thought-level`:

```toml
[agent]
name = "opencode"
thought_level = "medium"          # Default ACP reasoning level

[stages.build]
thought_level = "low"             # Fast tool-calling loop
thought_max_chars = 0             # Transcript only: omit thoughts

[stages.review]
thought_level = "high"            # Deep reasoning for review
```

```bash
acp-factory run "Summarize README.md" --thought-level low
```

Stage values override `[agent].thought_level`. Because ACP option values are agent-defined, `thought_level` is validated at session setup against the options the agent advertises; agents without a `thought_level` config option (or with an unrecognized value) produce a warning and the run continues normally.

---

## 4. Standalone Branch Review & Pull Request Creation (`acp-factory review`)

When you have an existing working branch in a repository without a GitHub Issue, you can run the standalone `review` command:

```bash
# Review current branch in read-only mode and preview PR creation:
acp-factory review "Short claim/description of what the branch does" \
  --workspace /path/to/repo \
  --create-pr \
  --dry-run

# If REVISION_NEEDED, run a fresh builder revision round on the branch:
acp-factory run \
  "Revision round: Read <runs-dir>/<run-id>/pr-<branch>-body.md, fix [blocking]/[major] findings, and commit." \
  --stage build \
  --skill tdd-builder \
  --workspace /path/to/repo
```

---

## 5. Safe Iteration with `--dry-run` & Read-Only Agent `gh` Guardrail

While tuning personas, stage prompts, and `apm` skills, you can run in **Dry-Run Mode** (`--dry-run` on the CLI or `dry_run = true` in `.factory/config.toml`):

1. **Read-Only Agent `gh` Shim (Always Active)**:
   - Worker and reviewer agents are spawned with a `gh` PATH shim that allows read subcommands (`gh issue view`, `gh issue list`, `gh pr view`, `gh search`) and **blocks all mutating `gh` subcommands** (`edit`, `create`, `comment`, `close`, `merge`).
2. **Human-Only GitHub Writes (`--dry-run`)**:
   - `acp-factory issue 42 --dry-run` fetches Issue `#42` and runs the full ACP stage live in your terminal.
   - Instead of mutating GitHub, it saves the proposed Issue Body to `<runs-dir>/dry-run/issue-42-body.md` (and PR body if applicable) and prints a **Manual GitHub Commands** panel with the exact `gh issue edit` / `gh pr create` commands for you to execute manually. `<runs-dir>` is the resolved `runs_dir` (`FACTORY_RUNS_DIR` > `runs_dir` config > repo-scoped XDG data directory), so repositories without a `.factory/` directory still stage dry-run plans.
3. **Stage Sanity Check & `--force`**:
   - `acp-factory issue <id> --stage <name>` verifies that `<name>` matches the issue's current `factory:*` stage (closed issues without `factory:completed` may also run `done`).
   - If the issue is at a different stage, paused at a human gate (`factory:spec-ready`, `factory:plan-ready`, `factory:pr-ready`, `factory:needs-human`), or `CLOSED`, the command exits with `Issue Stage Error: ...` before spawning an agent.
   - `acp-factory issue <id>` also refuses to run an issue with any `OPEN` or unresolved blocker (same-repo or cross-repo, from native GitHub `blockedBy` relationships only). The error lists the unresolved blockers; orchestrator-only cleanup stages (e.g. `done`) remain exempt.
   - `acp-factory status` surfaces those blockers inline as `Blocked (<stage>; blocked by #N, owner/repo#N)` and prints a `⚠ Dependency cycle detected:` warning when issues form a cycle, so you can see why `acp-factory next` skipped an issue.
   - Native `blockedBy` support is configurable via `[github] blocked_by` in `.factory/config.toml`: `"auto"` (default) probes `blockedBy` and, on older `gh` CLI or GHES without Issue Dependencies, retries without it with a one-time warning; `"required"` fails closed with an actionable error; `"off"` omits `blockedBy` from every query to skip the probe on GHES. When `blockedBy` is unavailable or disabled, issues are treated as having no dependency edges — `Blocked by #N` text in issue bodies is never parsed, preserving the `#135` security boundary.
   - Pass `--force` (long-only; `-f` remains bound to `--flow`) to bypass the sanity check and blocker guard intentionally:
     ```bash
     acp-factory issue 42 --stage triage --dry-run --force
     ```

---

## 6. Engineering Retrospectives (`retro`)

Retrospectives close the continuous improvement loop by having an architect agent analyze completed runs, multi-attempt failures, and check logs to propose concrete improvements to the agent environment (`AGENTS.md`, `.factory/config.toml`, automated checks, and prompts).

### A. How to Run a Retrospective

You can trigger a retrospective directly via the CLI using the dedicated `acp-factory retro` subcommand (which skips pre-flight `git fetch` and injects the selected runs into the Turn-1 prompt):

```bash
# Default window: all non-retro runs since the previous completed retro (capped at 20)
acp-factory retro

# Target specific runs, the last N runs, or runs filtered by issue/branch/stage
acp-factory retro latest
acp-factory retro 20261112-120000-abc123
acp-factory retro --last 5 --stage build --focus "Check retry loops and tool economy"
acp-factory retro --issue 303
acp-factory retro --branch factory/issue-303

# Target a specific workspace:
acp-factory retro --workspace /path/to/repo

# Backwards-compatible: run the configured retro stage through the generic runner
acp-factory run --stage retro
```

Positional `TARGETS...` (`latest` or run IDs/unambiguous prefixes) are mutually exclusive with `--last`, `--issue`, `--branch`, and `--stage`; conflicting or unresolved selectors exit `1` with a `Selection Error`. Explicitly named retro run IDs are allowed, while retro runs are excluded from default and filter selection unless `--stage retro` is passed. If zero runs match, the command prints a no-match message and exits `0` without spawning an agent.

### B. Structured Run Artifacts & Fast Querying with `jq`

Each execution stores structured artifacts under `<runs-dir>/<run-id>/`, where `<runs-dir>` is the resolved `runs_dir` (see `README.md` for precedence). Runs are persisted unconditionally, including in target repositories that have no `.factory/` directory:
- **`run.json`**: Top-level run metadata (attempts used, total duration, stage outcome, failure reason and additive `failure_kind`: `null`, `"rate_limited"`, or `"quota_exhausted"`, the `head_sha` of the working tree when the run finished, and the agent's `session_id` with its human-readable `session_title` when the agent reports one via `session/list`). It also records `skills` (explicit stage skills plus deduplicated skills configured on prompt checks), `discovered_skills` (APM/workspace skills offered on turn 1), and `used_skills` (offered skills referenced by recorded tool-call inputs; sorted and deduplicated, unioned across `prime`, branches, and prompt-check results for branched runs). Its `usage` block records the token, cost, and turn consumption of this single run, including prompt-check usage (and each branch entry's `usage` includes its prompt-check usage); cumulative issue totals across stages are tracked separately in the issue's `<!-- factory:meta -->` block. When prompt checks consume non-zero turns, tokens, or cost, an additive `check_usage` block records that prompt-check portion. Legacy runs without `session_title` parse unchanged.
- **`attempt-<N>/transcript.summary.json`**: Condensed event snapshot with truncated tool output previews and omitted raw scratchpads. Tailored for token efficiency during `retro`.
- **`attempt-<N>/transcript.json`**: Complete structured JSON event tree containing all tool invocations, inputs, file operations, permissions, and duration.
- **`attempt-<N>/transcript.md`**: Full raw Markdown transcript for human deep dives.
- **`attempt-<N>/check-<N>-<slug>.log`**: Raw stdout/stderr execution output from verification checks.
- **`attempt-<N>/check-<N>-<slug>/`**: Prompt-check session transcripts (`transcript.md`, `transcript.json`, `transcript.summary.json`) captured when the check reported telemetry; shell checks and transcript-less prompt checks write only the sibling `.log` file.
- **Branched runs (configured `branches`)**: per-branch artifacts live under `prime/attempt-<N>/` (the read-only prime session) and `<branch-slug>/attempt-<N>/` (one directory per configured branch, e.g. `code-reviewer/`, `security-auditor/`). Each branch directory holds only that branch's `transcript.md`, `transcript.json`, `transcript.summary.json`, `check-<N>-<slug>.log`, and optional prompt-check `check-<N>-<slug>/` transcripts, with no duplicated prime turns. Branch slugs are lowercased, sanitized to `[a-zA-Z0-9_-]`, and suffixed (`-2`, `-3`, …) on collision; `prime` is reserved. `run.json` additionally records a `prime` object (`dir`, `session_id`, `session_title`, `agent`, `succeeded`, `attempts_used`, `failure_reason`, `usage`) and a `branches` list (`name`, `dir`, `agent`, `session_id`, `parent_session_id`, `forked`, `succeeded`, `attempts_used`, `failure_reason`, `usage`). `parent_session_id` equals the prime `session_id` only for forked branches; fresh-session fallbacks record `null`. Top-level `usage` aggregates prime plus every branch when the caller does not supply a total.
- **`report.md`**: Standalone clean Markdown review report (verdict, acceptance-criteria verification, findings, and security audit) written when the `review` stage completes. Non-review stages do not produce it.
- **`implementation-notes.md`**: Standalone clean Markdown implementation summary (acceptance-criteria test mapping, Before/After evidence, Door & Blast Radius, and tested edge cases) extracted from the builder's response when the `build` stage completes. Non-build stages, or build responses without an `### Implementation Summary`, do not produce it.
- **`retro-report.md`**: Secret-redacted Markdown retrospective report written when a `retro` run completes (via `acp-factory retro` or `acp-factory run --stage retro`). Non-retro stages and empty retro responses do not produce it.

Every completed non-dry-run execution with at least one attempt refreshes the run directory pointer, regardless of stage:
- **`<runs-dir>/latest`**: Symlink to the newest run directory (all stages).

Stage-specific pointers surface the newest report or notes without scanning run IDs. They live inside `<runs-dir>` and are scoped per issue and/or branch so notes from unrelated runs cannot leak into a review:
- **`<runs-dir>/latest-report-issue-<n>.md`** / **`latest-report-branch-<slug>.md`**: Symlinks to `<run-id>/report.md` (or a direct copy when the platform refuses symlinks), written for `review` runs. Unscoped `latest-report.md` is used only when neither issue nor branch is known.
- **`<runs-dir>/latest-build-notes-issue-<n>.md`** / **`latest-build-notes-branch-<slug>.md`**: Symlinks to `<run-id>/implementation-notes.md` (or a direct copy when the platform refuses symlinks), written for `build` runs. An issue build on `factory/issue-<n>` updates both its issue and branch pointers; unscoped `latest-build-notes.md` is used only when neither issue nor branch is known.
- **`<runs-dir>/latest-retro.md`**: Symlink to `<run-id>/retro-report.md` (or a direct copy when the platform refuses symlinks), updated whenever a `retro` run completes. The pointer is intentionally unscoped because retrospectives span multiple runs across a workspace.
- Standalone `acp-factory review` only injects prior build notes when the backing build run records the same branch and (when both sides have one) the same `head_sha`, so earlier commits or unrelated branches never attach stale notes.

```bash
cat <runs-dir>/latest/report.md
# or
cat <runs-dir>/latest-report-issue-42.md

cat <runs-dir>/latest/implementation-notes.md
# or
cat <runs-dir>/latest-build-notes-issue-42.md
```

You can easily query and analyze transcripts using `jq`:

```bash
# Quick attempt summary (duration, stop reason, tool count, tokens):
jq '.summary' <runs-dir>/<run-id>/attempt-1/transcript.summary.json

# List all tool calls with status and title:
jq '.tool_calls[] | {title: .title, status: .status}' <runs-dir>/<run-id>/attempt-1/transcript.json

# Find failed tool calls:
jq '.tool_calls[] | select(.status != "completed")' <runs-dir>/<run-id>/attempt-1/transcript.json

# Calculate tool frequencies (tool economy):
jq '.tool_calls | group_by(.title) | map({tool: .[0].title, count: length})' <runs-dir>/<run-id>/attempt-1/transcript.json

# List unique files touched during the turn:
jq '.file_operations | map(.path) | unique' <runs-dir>/<run-id>/attempt-1/transcript.summary.json
```

### C. The 7 Retrospective Categories

The `retro` agent evaluates session evidence across 7 specific areas:
1. **Navigation**: Did the agent waste turns hunting for files or entrypoints? (*Fix*: Add a 1–2 line pointer in `AGENTS.md`).
2. **Automated Checks (Highest Leverage)**: Can a recurring error be caught by a deterministic check (`just`, linter rule, or validator) rather than a prose rule?
3. **Coding Standards & Reviewer Rubric**: Did the reviewer catch genuine bugs, or did it flag noisy subjective patterns?
4. **`AGENTS.md` Diet**: Are there bloated task-specific instructions in steering files that should be trimmed or moved to checks?
5. **Tool Economy**: Were expensive tools or un-truncated commands run repeatedly?
6. **No-ops**: Are there instructions that agents consistently ignore?
7. **Information Access**: Was the agent blocked by missing local environment context or documentation?

Output is formatted as a ranked Markdown report (`HIGH`, `MEDIUM`, `LOW`) with concrete unified diff proposals for human review.

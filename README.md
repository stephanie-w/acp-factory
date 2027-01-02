# acp-factory

An automated multi-stage software engineering runner built on the **Agent Client Protocol (ACP)** via [`acpterm`](/home/stephanie/DEV/acpterm) and **APM (Agent Package Manager)**.

Inspired by `owainlewis/factory` and `owainlewis/software-factory`, `acp-factory` runs ACP-compliant coding agents (`opencode`, `kiro`, `copilot`, `agy`, etc.) across a **5-stage GitHub label workflow** with per-stage personas, `apm` skills, deterministic verification checks, and two mandatory human gates:

```mermaid
flowchart TD
    Issue(["GitHub Issue"]) --> Triage["1 · triage"]
    Triage -->|"sized for 1 PR"| Spec["2 · spec"]
    Triage -->|"duplicate / too big / unclear"| NeedsHuman["needs-human"]
    Spec -->|"spec written"| Gate1{"🛑 Human Gate 1<br/>spec approval"}
    Spec -->|"blocking questions"| NeedsHuman
    NeedsHuman -->|"human answers"| Spec
    Gate1 -->|"approve"| Build["3 · build + checks"]
    Gate1 -->|"changes requested"| Spec
    Build -->|"checks pass"| Review["4 · review"]
    Build -->|"retries exhausted"| NeedsHuman
    Review -->|"changes needed"| Build
    Review -->|"accepted"| Gate2{"🛑 Human Gate 2<br/>PR review & merge"}
    Gate2 -->|"merge"| Done["5 · done"]
    Gate2 -->|"changes requested"| Build
    Done --> Completed(["completed"])
```

📖 **New to the team? Check out the [Team Onboarding Guide](docs/team-onboarding.md) to get set up in 5 minutes.**  
📖 **See [docs/workflow.md](docs/workflow.md) for the complete architecture, GitHub label state machine, and core concepts.**

---

## Key Capabilities

- **Powered by `acpterm`**: Reuses `acpterm`'s `ACPAgent` connection engine, `~/.acpterm/config.json` agent registry, auth token resolution, permission hooks, Rich streaming output, and Markdown transcript recording.
- **Per-Stage Agent, Persona, Instruction & `apm` Skill Customization**: Each stage (`triage`, `spec`, `build`, `review`) configures its own `agent`, `model`, `mode` (`plan` vs `code`), `thought_level` (ACP reasoning effort), `read_only` enforcement, role `persona`, `instructions`, and `skills`—backed by package-bundled orchestration defaults, layered `resource_dirs`, and automatic `apm.lock.yaml` discovery for repo domain skills/instructions. Note that `thought_level` changes the agent's actual reasoning depth, whereas `thought_max_chars` only truncates/omits recorded thoughts in transcripts.
- **Clean GitHub Integration (Zero Bot Comment Spam)**:
  - The **Issue Body** (`<!-- factory:start -->` block) is updated in-place as the single source of truth for the specification, assumptions, decisions, and any open questions.
  - **Issue Comments** are reserved strictly for humans (answering open questions or providing feedback).
  - **Two Mandatory Human Gates** (`factory:spec-ready` and `factory:pr-ready`) and **no automatic PR merging**.
- **Sequential Fail-Fast Checks & Self-Healing Loop**: Keeps the ACP session alive across retry turns with intelligent output truncation.

---

## Installation

```bash
uv sync
```

Or install globally as a CLI tool:

```bash
uv tool install -e .
```

---

## Configuration Precedence

`acp-factory` resolves configuration from the highest-precedence source available (explicit `--config` > repo-local > user-level > built-in defaults), in this order:

1. **Explicit `--config` CLI argument** (`-c`) — the highest precedence.
2. **Repo-local config** — `.factory/config.toml`, `.factory/config.yaml`, `.factory/config.yml`, `factory.toml`, `factory.yaml`, or `factory.yml` in the workspace.
3. **User-level config** — `~/.acp-factory/config.toml`, then `~/.config/acp-factory/config.toml` (the first existing file wins).
4. **Built-in defaults** — `FactoryConfig()`.

Persona, prompt, and skill paths in a config file resolve relative to that config file's directory, so a user-level config can reference shared assets without copying them into every repository. Fleet runs intentionally skip the user-level fallback so bare target repos never inherit the operator's personal `pre`/`checks` settings.

### Named Profiles

For machine- or agent-specific overrides without editing tracked `.factory/config.toml`, use a named profile: `--profile <name>` on `run`, `issue`, `review`, `next`, `status`, or `audit`, or `FACTORY_PROFILE=<name>`, or `default_profile` in your user/base config. Precedence is `--profile` > `FACTORY_PROFILE` > user `default_profile` > repo `default_profile`. Profiles are looked up at `<workspace>/.factory/profiles/<name>.toml`, then the main repo root's `.factory/profiles/<name>.toml`, then `~/.config/acp-factory/profiles/<name>.toml`, then `~/.acp-factory/profiles/<name>.toml`.

Profiles overlay any subset of `[agent]`, `[stage_defaults]`, `[stages.<name>]`, `[budget]`, `[retry]`, and `[guardrails]`. Use `""` to clear an inherited string (e.g. `mode = ""`) and `[]` to clear an inherited list (e.g. `branches = []`). `acp-factory audit --profile work-copilot --json` validates the merged config at 0 tokens. See [`docs/configuration.md`](docs/configuration.md#named-profiles---profile-factory_profile-default_profile) for the full schema and an ADR-0002-aligned `work-copilot` example.

Run artifacts are stored outside the workspace. `runs_dir` (top-level) selects the run-artifact directory, and `FACTORY_RUNS_DIR` takes precedence over it. Relative values anchor at the main repository root, so the main checkout and `.worktrees/issue-*` worktrees share one directory. When both are unset, artifacts go to a repo-scoped XDG data directory:

```text
${XDG_DATA_HOME:-~/.local/share}/acp-factory/runs/<repo-slug>-<sha256[:12]>
```

Every run persists its artifacts (`run.json`, attempts, reports, and implementation notes) to the resolved `runs_dir` even when the target repository has no `.factory/` directory. `latest` pointers live there too, scoped as `latest-report-issue-<n>.md` / `latest-report-branch-<slug>.md` and `latest-build-notes-issue-<n>.md` / `latest-build-notes-branch-<slug>.md` (unscoped `latest-*.md` only when neither is known), so build notes never leak into unrelated reviews. `history`, `inspect`, and `stats` read the resolved `runs_dir` and also surface legacy `<workspace>/.factory/runs/` entries.

```toml
version = "1"
runs_dir = ".factory/runs"   # overridden by FACTORY_RUNS_DIR when set

# Optional integration/base branch for worktrees, reviews, and PRs.
# When omitted, acp-factory auto-detects the repository default branch.
base_branch = "develop"
```

`base_branch` is useful for GitFlow repositories where the GitHub default branch is `main` but feature branches and pull requests target `develop`. The resolved branch (`FACTORY_BASE_BRANCH`) and a verified git ref resolved against the active checkout (`FACTORY_BASE_REF`, preferring a local branch and falling back to `origin/<branch>`) are exported to agent sessions and check subprocesses, including prompt checks such as `[checks.security]`. Review and prompt-check contexts also carry the resolved `Base Ref`, so agents can diff with `git diff "$FACTORY_BASE_REF"...HEAD` instead of guessing at `origin/HEAD`. The bundled lint check can diff against `"${FACTORY_BASE_BRANCH:-main}"` instead of a hardcoded `main`.

Example `~/.acp-factory/config.toml`:

```toml
version = "1"

[agent]
name = "opencode"
persona = "agents/architect.agent.md"

task = "personal-default-task"
```

Place agent personas and skills alongside the config file (e.g. `~/.acp-factory/agents/architect.agent.md`, `~/.acp-factory/skills/<skill>/SKILL.md`).

---

## Quick Start

### 1. Scaffold a Multi-Stage `.factory/` Workspace

```bash
acp-factory init
```

This creates:
- `.factory/config.toml` — Stage definitions (`triage`, `spec`, `build`, `review`, `retro`) and reusable checks (`lint`, `test`, `review`)
- Core orchestration personas (`agents/*.agent.md`), prompts (`prompts/*.md`), and skills are bundled in `acp-factory`; optional local `.factory/agents/`, `.factory/prompts/`, and `.factory/skills/` overrides are not scaffolded
- `apm.yml` — Agent Package Manager manifest for domain skills, instructions, and MCP dependencies (auto-discovered via `apm.lock.yaml` / `.agents/`)

Plain `init` now defaults to this multi-stage layout. For backward compatibility, `--multi-stage` remains accepted as a no-op, and `acp-factory init --single-stage` still scaffolds a simple single-file `factory.yaml`.

Scaffold for a different ACP agent or a multi-agent stage mix:

```bash
acp-factory init --agent copilot
acp-factory init --agent opencode --stage-agent spec=agy --stage-agent review=copilot
```

`--agent <name>` adapts `.factory/config.toml` to a built-in profile (`opencode`, `copilot`, `agy`, `kiro`) or custom agent, and repeatable `--stage-agent <stage>=<agent>` overrides individual stages. `init` also checks `~/.acpterm/config.json` read-only and prints any missing `"agents"` entries. See the [ACP Agent Guides](docs/agents/README.md) for per-agent configuration and capability details.

### 2. Run a GitHub Issue Workflow (or Dry-Run)

Check the queue of open `factory:*` issues and local `.worktrees/`:

```bash
acp-factory status
```

Run the current stage for a specific GitHub issue (add `--dry-run` to preview the proposed Issue/PR bodies locally and get copy-pasteable `gh` commands without mutating GitHub):

```bash
acp-factory issue 1 --dry-run
acp-factory issue 1
```

Or automatically process the next actionable issue in the repository queue:

```bash
acp-factory next
```

View a chronological history of local runs (from the resolved `runs_dir`, plus legacy `<workspace>/.factory/runs/` entries) as a table showing each run's stage, model, issue, repo, branch, retry attempts, and usage; `--json` exposes full metadata including agent, model, `session_id`, and the agent-reported `session_title` (nullable for agents that do not expose titles):

```bash
acp-factory history
acp-factory history --json
```

Pass `--fleet` to merge runs from every repository in the active fleet configuration into a single timeline (`Repo` is populated from each `run.json`'s `repo_slug`, falling back to the fleet map key). `--limit` is global across the merged timeline, `--fleet` is auto-enabled when a `[fleet]` section is configured, and `--fleet-config <path>` overrides the operator fleet file:

```bash
acp-factory history --fleet
acp-factory history --fleet --json
acp-factory history --fleet-config /path/to/custom-fleet.toml
```

### Fleet Orchestration (Multi-Repo)

Run the same 5-stage workflow across many repositories. Each `owner/repo` maps to an explicit local checkout path (no on-demand cloning).

Fleet registries are operator-specific and should **not** be committed to project repositories. Keep them in an operator-level file instead:

1. `~/.acp-factory/fleet.toml` (primary)
2. `~/.config/acp-factory/fleet.toml` (XDG fallback, used when the primary is absent)

```toml
# ~/.acp-factory/fleet.toml
max_active_branches_per_repo = 1   # default
max_review_rounds = 3              # optional; overrides top-level

[repositories]
"acme/core-lib" = "~/DEV/core-lib"    # existing local checkout
"acme/service-api" = "~/DEV/service-api"
```

The `[fleet]` table wrapper is optional: both `[repositories]` at the root and `[fleet.repositories]` are accepted. When the active config (e.g. a repo-local `.factory/config.toml`) has no `[fleet]` section, `--fleet` automatically overlays the operator-level file. A repo-local `[fleet]` section is preserved; pass `--fleet-config <path>` to override it explicitly:

```toml
# Any project's .factory/config.toml (still supported)
[fleet]
max_active_branches_per_repo = 1

[fleet.repositories]
"acme/core-lib" = "~/DEV/core-lib"
"acme/service-api" = "~/DEV/service-api"
```

Advance one step per repo (with stage-aware admission control so each repo has at most one in-flight `build`/`review`/`pr-ready` branch) and inspect per-repo status:

```bash
acp-factory next --fleet
acp-factory status --fleet
acp-factory history --fleet
acp-factory next --fleet-config /path/to/custom-fleet.toml
acp-factory history --fleet-config /path/to/custom-fleet.toml
```

`--fleet` is auto-enabled whenever a `[fleet]` section is present in the active config, or when `--fleet-config` is supplied (unless `--no-fleet` is also given). `--fleet-config <path>` must point to an existing TOML file.

#### How to Test Fleet Mode

1. **Configure local checkouts** in `~/.acp-factory/fleet.toml` (or pass a custom file with `--fleet-config`):
   ```toml
   [repositories]
   "owner/repo-a" = "~/DEV/repo-a"
   "owner/repo-b" = "~/DEV/repo-b"
   ```

2. **Inspect multi-repo status** across all configured repositories:
   ```bash
   acp-factory status --fleet
   ```
   *Expected*: A consolidated table listing each repository, its open `factory:*` issues, human gates, and local worktrees without mutating git or GitHub state.

3. **Dry-run a single fleet pass** (safe verification without GitHub writes):
   ```bash
   acp-factory next --fleet -n 1 --dry-run
   ```
   *Expected*: The orchestrator selects the next actionable issue, runs its stage in dry-run mode, logs the active repository/issue/stage in the terminal header, saves proposed run artifacts under the resolved `runs_dir` (`<runs-dir>/<run-id>/` and `<runs-dir>/dry-run/`), and prints manual `gh` commands without mutating GitHub.

### 3. Review a Standalone Working Branch (With Optional PR Creation)

Review any checked-out branch in a target repository (even without a GitHub Issue or `.factory/` setup) using the bundled branched review pipeline: a read-only diff-prime turn followed sequentially by the `code-reviewer` and `security-auditor` branches, with their validator checks and a single combined report:

```bash
acp-factory review "Short description of what this branch changes" \
  --workspace /path/to/repo \
  --create-pr \
  --dry-run
```

`--base` is optional: when omitted, the review compares against the configured `base_branch`, or the repository's auto-detected default branch. Pass `--base <ref>` to override either.

### 4. Run an Ad-Hoc Stage or Task Locally

Run the `build` stage with its configured persona, skills, and checks:

```bash
acp-factory run "Implement pagination for GET /items" --stage build
```

Override agent, persona, or attach a skill on the CLI:

```bash
acp-factory run "Review the pagination implementation" \
  --stage review \
  --agent opencode \
  --persona .factory/agents/reviewer.agent.md \
  --skill code-reviewer \
  --read-only
```

Export a full Markdown transcript of all attempts:

```bash
acp-factory run "Fix edge case in parser" --stage build --export transcript.md
```

Override the agent's reasoning effort for a single invocation (values are agent-defined):

```bash
acp-factory run "Triage this change" --thought-level low --read-only
```

`--thought-level` controls the ACP agent's actual reasoning depth via `session/set_config_option`; it is distinct from `thought_max_chars`, which only controls how thoughts are recorded in transcripts.

Diagnose permission denials without burning retries:

```bash
acp-factory run "Create probe.txt" --read-only --stop-on-denial
acp-factory issue 42 --stop-on-denial
```

With `--stop-on-denial`, the first observed `session/request_permission` denial (or cancellation) cancels the in-flight turn immediately, skips validation and remaining attempts, prints a redacted pinpoint diagnostic (tool kind, title, paths, `rawInput`, plus the effective `agent`, `read_only`, and `guardrails.enabled` settings), and exits non-zero. The default (`False`) leaves retry behavior unchanged.

Each denial is attributed to the layer that blocked it (`source:` in the diagnostic):

- `acpterm read_only` — a non-read tool call is hard-denied before permission hooks run because `read_only = true`.
- `factory-guardrails` — the `[guardrails]` policy denied the path or command; the diagnostic includes the redacted `[guardrails] DENIED: <reason>` and a category-tailored hint (for example `[guardrails] blocked_paths`, `denied_commands`, or `nudges`).
- `gh read-only shim` — a mutating `gh` command exited with a `[acp-factory policy]` message inside the tool subprocess; the agent must report findings so the orchestrator or a human applies GitHub changes.

The diagnostic also prints a `hint:` line with the concrete configuration change that unblocks the call. Intentional guardrail redirect nudges (`uv.lock` → `pyproject.toml`, recursive `grep` → `rg`, broad `find` → `fd`) are exempt by default so the agent can self-correct; any subsequent hard denial still aborts. Pass `--strict-denials` (which implies `--stop-on-denial` on both `run` and `issue`) to abort on every denial, including those redirects.

### 5. Run Targeted Retrospectives

Run a retrospective over deterministically selected local runs without hand-writing a prompt. With no selectors, `acp-factory retro` selects all non-retro runs since the previous completed retro (capped at 20, falling back to the last 20 non-retro runs when no prior retro exists) and exits `0` without spawning an agent when nothing matches:

```bash
# Default window: non-retro runs since the last completed retro
acp-factory retro

# Explicit selectors (mutually exclusive with the default window filters)
acp-factory retro latest
acp-factory retro 20261201-120000-abc123
acp-factory retro --last 5 --stage build --focus "Check retry loops"
acp-factory retro --issue 303
acp-factory retro --branch factory/issue-303
```

Positional `TARGETS...` (`latest` or run IDs/prefixes) cannot be combined with `--last`, `--issue`, `--branch`, or `--stage`. Selected runs are injected as a compact Markdown table into the Turn-1 prompt, and `acp-factory retro` skips the pre-flight `git fetch`. A completed retro persists a secret-redacted `<runs-dir>/<run-id>/retro-report.md` and updates the `<runs-dir>/latest-retro.md` pointer (also when invoked via `acp-factory run --stage retro`).

---

## Execution Budget Guardrails

`acp-factory` can cap cumulative token usage, financial cost, and agent turns to protect against runaway tool loops, prompt inflation, and unexpected LLM API spend. Configure limits via the `[budget]` section (TOML or YAML):

```toml
[budget]
max_tokens_per_run = 100000   # cumulative token cap across all turns (optional, disabled when omitted)
max_cost_usd = 2.00           # cumulative cost cap in USD (optional, disabled when omitted; 0.0 allows zero spend)
max_turns = 10                # maximum agent turns per run (optional, disabled when omitted)
```

Each cap is optional and disabled when omitted. Note that in GitHub issue lifecycle mode (`issue` / `next`), `tokens`, `cost`, and `turns` counters accumulate across stages in the issue factory meta comment for telemetry and auditing, while `max_turns` is evaluated as a per-run execution budget cap. When a cap is breached mid-run, execution halts deterministically, the run is marked failed, and (in issue workflow mode) the issue is escalated to `factory:needs-human` with a `## Budget Escalation` banner. Cumulative tokens, cost, and turns are recorded in `<runs-dir>/<run-id>/run.json` under `"usage"` and `"budget"`.

The same limits can be overridden per invocation with CLI flags on `acp-factory` (global) or on subcommands (`run`, `issue`, `next`):

```bash
acp-factory run --task "Run test task" --max-tokens 50000 --max-cost 1.50 --max-turns 2
acp-factory issue 42 --max-turns 5
```

---

## Documentation & Roadmap

- **[Configuration Guide (`docs/configuration.md`)](docs/configuration.md)**: Full `.factory/config.toml` reference with named profiles (`--profile` / `FACTORY_PROFILE`), diff-scoped linting, Git-hook isolation, secret scanning, `uv audit`, GitFlow `base_branch`, parallel vs. sequential review, and ADR-0002 agent setups.
- **[ACP Agent Guides (`docs/agents/README.md`)](docs/agents/README.md)**: Per-agent setup for `~/.acpterm/config.json` and `.factory/config.toml` (`opencode`, `copilot`, `agy`, `kiro`), capability matrix, and multi-agent stage mixing.
- **[Workflow & Core Concepts (`docs/workflow.md`)](docs/workflow.md)**: Detailed guide to the 5-stage GitHub label state machine, Task definition, in-place Issue Body spec contract, two-tier open questions handling, and worktree lifecycle.
- **[Model Selection & Reasoning Strategy (`docs/model-selection.md`)](docs/model-selection.md)**: Guide to choosing models across stages, cognitive postures, turn timeout prevention on builds, and cross-model skeptical verification.
- **[Token Economy, Prompt Caching & Budget Caps (`docs/token-economy.md`)](docs/token-economy.md)**: How `acp-factory` measures tokens, excludes `cached_read_tokens` from per-run caps, and tracks cross-stage usage.
- **[Tracking & Daily Routine Guide (`docs/github-project-setup.md`)](docs/github-project-setup.md)**: Operator cheat sheet, daily morning routine, worktree management, and GitHub search bookmark filters.
- **[Stateless Fleet Orchestration & Review Hardening (`docs/fleet-orchestration.md`)](docs/fleet-orchestration.md)**: Architecture and invariants for multi-repo admission control, delta-focused review rounds, 3-round circuit breakers, and `REVIEWED_AT == HEAD` publish guards.
- **[Unattended Scheduling (`docs/scheduling.md`)](docs/scheduling.md)**: Running `acp-factory next` on a cron or systemd timer, with environment requirements, overlap protection, and ready-to-use recipes.
- **[Implementation Roadmap (`TODO.md`)](TODO.md)**: Current status and upcoming milestones.

---

## License

This project is licensed under the [MIT License](LICENSE).

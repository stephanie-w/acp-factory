# Agent Operational Guidelines & Protocols

This document defines the **mandatory operational behaviors and protocols** for AI Agents working within this environment.

## 1. Core Operational Directives

### 🛡️ Safety & Integrity
1.  **Read Before Write**: You must read `pyproject.toml` and related source files (except for `uv.lock`) *before* proposing changes. Never guess the stack.
2.  **Atomic Changes**: Do not rewrite entire files for small changes. Target specific lines or blocks to minimize regression risk and minimize context/output volume.
3.  **No Hallucinations**: Do not import libraries that are not explicitly installed in `pyproject.toml`. Use `uv add` only if strictly necessary and authorized.
4.  **Secrets Management**: **NEVER** output, log, or commit API keys, passwords, or tokens. Use `os.environ` or `pydantic-settings`.

### 🐙 Version Control (Git)

1.  **Commit Format**: Use [Conventional Commits](https://www.conventionalcommits.org/):
    *   `feat(scope): description`
    *   `fix(scope): description`
    *   `docs(scope): description`
    *   `refactor(scope): description`
2.  **Atomic Commits**: One logical change per commit. Do not bundle formatting changes with logic changes.
3.  **Safety**:
    *   Never commit directly to `main` or `develop`.
    *   Never force push (`git push -f`) to shared branches.
    *   Never commit `.env` files or secrets.
4.  **Checkpoint Commits**: For major feature implementations or architectural changes, perform a commit once a significant sub-task is verified, rather than waiting for the entire request to be finished.
5. **Git Worktrees**: For major feature implementations with some uncertainties, perform a checkpoint commit and use a git worktree

### 🔄 Development Workflow
1.  **Pattern Recognition**: Analyze `src/` to mimic existing architectural patterns (naming, typing, structure).
2.  **Test-Driven Mindset**: If you write logic, you must write a test for it.
3.  **Verification Loop**: You are responsible for the quality of your output. When you make changes to executable code or tests, always check your LSP diagnostics and if no LSP available for you always run:
    ```bash
	just fix
	just typecheck
	just test-fast
    ```
	 You can also `uv run pytest` to run specific test(s).
    *Autonomous `acp-factory` runs*: run focused tests (`uv run pytest <path> -q`) plus fast `just fix && just typecheck` before committing, and skip running the full `just test-fast` suite inside your turn when `[checks.test]` is listed under `## Verification Checks` (the orchestrator runs it once deterministically after commit).
    *Do NOT run tests or linters for documentation-only, markdown, or text changes.*
    *Fix all errors reported by these linting and typechecking tools before asking the user to review.*
4.  **UI Testing Protocol**: For UI implementations that require user interaction (modals, keyboard navigation, visual layout), explicitly ask the user to test before marking tasks complete. Create test scripts in `demos/` directory when debugging complex UI issues.
5.  **Task Completion Verification**: Never mark a task as completed without explicit user verification when the task involves user-facing functionality. Always ask "Could you test this?" before updating TODO.md.
6.  **Centralize First**: Group related code (e.g., Pydantic models) in a single module first. Split into separate files only when the file grows too large or has clear independent re-usability.

### Conversational Coding Workflow

> **Interactive coding sessions only**: Autonomous factory stage runs (`triage`, `spec`, `build`, `review`, `retro`) execute without confirmation per the injected runner prompt — do not block waiting for user approval.

To ensure a safe and collaborative development experience, follow this interactive workflow for all code modifications:

1.  **Research & Analysis**: Thoroughly investigate the codebase to understand the current implementation and dependencies.
2.  **Proposed Strategy**: Before writing any code, provide a concise summary of the intended changes, including:
    *   **The "Why"**: Technical rationale for the approach.
    *   **The "How"**: Specific files to be modified and new logic to be added.
    *   **Impact**: Potential side effects or architectural considerations.
3.  **Review & Confirmation**: Explicitly ask the user to review and confirm the strategy. **Wait for user approval** before proceeding with the implementation.
4.  **Surgical Execution**: Once confirmed, apply the changes iteratively, providing clear intent for each step.
5.  **Validation**: Verify the changes through testing and quality checks (linting, type checking) as defined in this project.

## 2. Strict Anti-Patterns (The "Do Not Use" List)

Typing/modern-syntax and bug-bear rules are enforced deterministically by `just check` (ruff `E,W,F,I,B,C4,UP,RUF`). Subjective standards (test effectiveness, revert-test heuristic, domain edge cases) live in the reviewer rubric, not here.

## 3. Python Tech Stack Summary

- **Minimum Version**: 3.14+
- **Manager**: `uv` (Command: `uv run ...`)
- **Task Runner**: `just` (Preferred) or `make` (Legacy)
- **Linter/Formatter**: `ruff`
- **Type Checker**: `ty`
- **Testing**: `pytest`

## 4. Quality Assurance Checklist

Before signaling completion, verify:

- [ ] **Context**: Did I read the existing code to match the style?
- [ ] **Types**: Are all functions fully type-hinted?
- [ ] **Docs**: Do public functions have Google-style docstrings?
- [ ] **Tests**: Did I add/update tests? Do they pass?
- [ ] **Lint**: Did `ruff` and `ty` pass?
- [ ] **Safety**: Did I avoid hardcoding secrets or paths?


## 5. Living Documentation (this file - `AGENTS.md`)

- This document (`AGENTS.md`) serves as the primary instruction for you. If you learn new information or receive important guidance, update the section below. If you encounter something in the project that surprises you or confuses you, please, alert the developer and update the section below with this information to help prevent agents from having the same issue. 
- Append only, do not remove or modify existing content unless it is incorrect or outdated.
- If you find useful documentation (for example about libraries, tools, or techniques) from external sources, add links to it here, so that you can get back to it later.
- Keep notes about your development process, decisions made, the current architecture of the project.

## 6. Important Things to Keep in Mind

- Always assume the user's time is valuable; provide high-signal updates.
- **Verification Scoping**: Only run test and typecheck commands (`just fix`, `just typecheck`, `just test-fast`) when code logic or tests were modified. Never run tests for documentation-only, markdown, or planning updates.
- Prioritize stability and protocol correctness over visual flair.
- There is a `demos` repository dedicated to implement simplified UI to test UI features or modifications. USE IT...
- **Textual Modal Patterns**: When using `ModalScreen` with `push_screen_wait()`, always use `run_worker()` to avoid `NoActiveWorker` errors. Modal screens require proper worker context for async operations.
- **Widget ID Rules**: Textual widget IDs must contain only letters, numbers, underscores, or hyphens, and must not begin with a number. Sanitize dynamic IDs (replace `/`, `.`, `:` with hyphens).
- **Keyboard Navigation**: Use `ListView` with `ListItem` widgets instead of `Static` widgets for selectable lists. `Static` widgets don't support keyboard navigation.
- **Search & Filtering Tool Preference**: Always prefer `rg` over `grep`, `fd` over `find`, and `jq` over ad-hoc `sed`/`awk`/Python for JSON parsing. These tools respect `.gitignore`, avoid vendor noise, and are faster and more precise.
- **Hygiene & Minor Findings Tracker (`#118`)**: GitHub issue `#118` (*Periodic test & codebase hygiene*) is kept open to collect minor reviewer findings (e.g., test adaptations, deduplication, small follow-ups) instead of opening separate one-off issues.
- **Splitting `TOO_BIG` Issues into Sub-Issues** *(acp-factory-managed repos)*: When splitting a triaged `TOO_BIG` issue, keep the parent open with `factory:*` labels removed, attach child tickets as native GitHub sub-issues (`addSubIssue` with `GraphQL-Features: sub_issues`), wire native `blockedBy` (`addBlockedBy`) edges for build order, and start feature sub-issues directly at `factory:spec` (or `flow:refactor` + `factory:refactor-plan` for pure refactors) instead of re-running `factory:triage`.
- **Architecture Decision Records (`docs/adr/`)**: Check `docs/adr/README.md` before proposing architectural or security-boundary changes so specs and refactors stay aligned with settled decisions; supersede accepted ADRs with a new numbered ADR rather than editing them in place.

## 7. Breaking Loops & Isolation

**CRITICAL:** If you find yourself stuck in a loop or struggling with a persistent issue:
- **Isolate the Problem**: Do not keep modifying the core application. Create small, standalone reproduction scripts or mockups in the `demos` folder (e.g., `repro_issue.py`, `mock_agent.py`) to verify assumptions in a controlled environment.
- **Verify the Layer**: Determine if the bug is in the communication layer (JSON-RPC), the process management, or the UI before applying broad changes.

## 8. Requesting Assistance

- **Interactive Commands**: If a task requires running an interactive CLI or a command that depends on a specific terminal state (like `uv run acp-client`), **request the developer to run it**.
- **Observational Data**: Ask the developer for specific output or logs if the environment prevents you from seeing them directly.

## 9. Project Architecture & Navigation Pointers

`acp-factory` is a pure multi-stage software engineering orchestrator built on `acpterm` (Agent Client Protocol). Default stage personas (`agents/*.agent.md`), prompts (`prompts/*.md`), and skills (`skills/*/SKILL.md`) are bundled under `src/acp_factory/resources/` (and can be overridden or extended via `resource_dirs` / `resources_dir` or `FACTORY_RESOURCES_DIR`).

### Codebase Map (`src/acp_factory/`)
- `cli.py`: Typer CLI entrypoints (`run`, `issue`, `next`, `review`, `status`, `init`, `audit`, `history`, `inspect`, `stats`).
- `audit.py`: Zero-token ACP capability, alias/env/config/stage audit engine, `--check-pre`, and opt-in `--live` guardrail/read-only probes.
- `config/`: Modular configuration package. `flows.py` owns `TransitionConfig`, `FlowConfig`, and built-in flow presets (`pr`, `refactor`); `models.py` owns core Pydantic models (`AgentConfig`, `StageConfig`, `CheckConfig`, `SandboxConfig`, `FleetConfig`, etc.), path constants, and pure resolvers (`resolve_runs_dir`, `validate_base_branch`, `discover_fleet_config`); `profiles.py` owns named profile discovery, validation, and overlay rules; `factory.py` owns `FactoryConfig` discovery/stage resolution/CLI overrides; `__init__.py` re-exports the full `acp_factory.config` facade.
- `env.py`: Workspace subprocess environment isolation (`build_workspace_env`), sensitive-env detection, bot identity, ripgrep config, and read-only `gh` shim.
- `repo.py`: Stdlib-only repository-root detection (`resolve_main_repo_root`) with `.git` fast path, `git rev-parse` common-dir resolution, and linked-worktree `gitdir:` fallback.
- `acp/client.py`: `FactoryACPClient` wrapping `acpterm.acp_agent.ACPAgent` (Turn-1 prompt decoration, instruction/skill inlining, and permission/sandbox wiring).
- `resources/resolver.py`: Host-side resource resolution (`resolve_resource_dirs`, `resolve_persona_text`, `resolve_skill_paths`, `resolve_instruction_paths`, `resolve_resources`, `get_bundled_resources_dir`).
- `acp/spawn.py`: Process-spawn adapter sealing `acpterm` command resolution, workspace env, and stdio transport spawn.
- `acp/events.py`: `TurnEventTracker` and Markdown transcript recorder.
- `runner/orchestrator.py`: Top-level `run_factory` execution loop and `FactoryRunOutcome`.
- `runner/loop.py`: Issue, branch, and fleet stage dispatchers (`run_issue_stage`, `run_fleet_next`, `run_branch_review`), plus the default `_LoopGitHubAdapter` preserving patch compatibility.
- `runner/stage_config.py`: Pure four-way `FactoryConfig` stage resolver (`resolve_stage_config`) for fleet, configured-stage, fallback, and budget-override paths.
- `runner/verdict_applier.py`: Post-run verdict state machine (`IssueGitHubAdapter` seam, orchestrator/dirty-abort/failure escalation, integrity drift, dry-run planning, and live GitHub/worktree mutations).
- `runner/integrity.py`: Pre/post review integrity snapshots (`ReviewSnapshot`), publish drift detection (`IntegrityDrift`), and failure-verdict projection shared by issue and branch reviews.
- `runner/artifacts.py`: `RunArtifactStore` for persisting `run.json`, transcripts, reports, build notes, and `latest*` pointers.
- `runner/prompts.py`: Initial/retry/revision/delta-review prompt builders and budget-cap checks.
- `runner/checks.py`: Sequential shell & agent review check runner (`$FACTORY_RESPONSE_FILE`) with output truncation and verdict parsing.
- `runner/worktree.py`: Git worktree lifecycle (`.worktrees/issue-<id>`) and fleet checkout validation.
- `task.py`: `TaskContext`, `<!-- factory:start/end -->` and `<!-- factory:meta -->` parsers, and markdown renderers.
- `verdict.py`: `StageVerdict`, `parse_stage_verdict`, and the status/verdict state machine that maps stage responses to label transitions.
- `github.py`: `gh` CLI wrappers, stage admission control, PR creation, and `--dry-run` plan builders.

### Runtime & Artifact Directories
- `.factory/config.toml`: Central multi-stage (`triage`, `spec`, `build`, `review`, `retro`) and `[fleet]` configuration.
- `<runs-dir>/<run-id>/`: Structured per-run artifacts, where `<runs-dir>` is the resolved `runs_dir` (`FACTORY_RUNS_DIR` > `FactoryConfig.runs_dir` > repo-scoped `$XDG_DATA_HOME/acp-factory/runs/<slug>-<hash12>`): `run.json` (stage, `succeeded`, `attempts_used`, `head_sha`, `usage`), `attempt-N/transcript.summary.json` (condensed `tool_calls[]` for retro/jq), `attempt-N/transcript.json`, `attempt-N/transcript.md` (raw), `attempt-N/check-<n>-<slug>.log`, and `--dry-run` proposed Issue/PR bodies under `<runs-dir>/dry-run/`. Runs persist even when the workspace has no `.factory/` directory.
- `.worktrees/issue-<id>/`: Persistent git worktrees created on branch `factory/issue-<id>` during `build` and `review`, cleaned up on `done`.
- `docs/workflow.md` & `docs/fleet-orchestration.md`: Full stage state machine and stateless fleet design specs.
- `docs/acp-schema.json`: JSON Schema generated from the installed `agent-client-protocol` SDK (`just acp-schema`); query with `jq '."$defs".<Type>'` (e.g. `jq '."$defs" | keys' docs/acp-schema.json`) instead of reading `.venv/.../acp/schema.py`.

### Check & Validator Wiring
- Stage check commands: `.factory/config.toml` `[checks.<name>]` vs bundled defaults in `src/acp_factory/cli.py`.
- Validator scripts live in `$FACTORY_SKILLS_DIR/<skill>/scripts/validate_*.py` (bundled under `src/acp_factory/resources/skills/<skill>/scripts/`, e.g. `issue-triage/scripts/validate_triage.py`).
- `justfile` recipes (`just test`, `just test-fast`, `just fix`, `just typecheck`) vs `[checks.*]` — `[checks.lint]` runs diff-scoped `ruff check` + `ruff format --check`, `[checks.typecheck]` runs `ty check`, and `[checks.test]` runs `pytest -m 'not slow'`.
- `<runs-dir>/latest/` is a symlink pointing to the most recent run directory for every completed non-dry-run stage (use `<runs-dir>/latest/attempt-1/transcript.summary.json` directly with `jq`).
- `<runs-dir>/latest-report-issue-<n>.md` / `latest-report-branch-<slug>.md` and `latest-build-notes-issue-<n>.md` / `latest-build-notes-branch-<slug>.md` are scoped stage pointers (symlinks with a plain-copy fallback); unscoped `latest-*.md` is written only when neither issue nor branch is known. Standalone `acp-factory review` injects prior build notes only when the build run's recorded `branch` (and `head_sha` when both are present) matches, preventing stale-note leakage.
- `history` (including `--fleet`), `inspect`, and `stats` read the resolved `runs_dir` and still surface legacy `<workspace>/.factory/runs/` entries (resolved `run_id`s win collisions).
- `acp-factory inspect [TARGET]` defaults to the latest run and lists tool calls by default; supported selection/view/filter flags are `--branch` (`-b`), `--check <slug-or-index>`, `--calls` (`-c`), `--thoughts` (`-t`), `--response` (`-r`), `--call <index>`, `--kind` (`-k`), `--failed`, `--grep` (`-g`), `--attempt` (`-a`), `--json`, and `--raw` (unboxed stdout; `--json` takes precedence). Panels are also unboxed automatically when stdout is not a TTY (there is no `--view` option).
- `docs/transcript-inspection.md`: `jq` recipes and reproducible Before/After (A/B) token & performance benchmarking workflow using `acp-factory history`, `acp-factory stats <run-id> [--json]`, and `acp-factory inspect <run-id>`.



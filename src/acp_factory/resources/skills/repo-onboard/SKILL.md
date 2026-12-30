---
name: repo-onboard
description: Inspect a repository's stack, git workflow, and tooling to generate or adapt `.factory/config.toml` and verify compatibility using `acp-factory audit --check-pre --check-shell`.
---

# Repository Onboarding & Compatibility Skill (`repo-onboard`)

Use this skill when onboarding a repository to `acp-factory` or adapting a `.factory/config.toml` to match a repository's actual language stack, test/lint toolchain, and git branching model.

## Core Principle: Inspect First, Verify Deterministically

Never copy a Python/`uv` `.factory/config.toml` blindly into another repository. Always inspect the repository's manifests and CI recipes first, then use `acp-factory audit` as your zero-token verification loop.

---

## Onboarding Procedure

### Step 1: Inspect Repository Stack & Git Workflow
Read only the high-signal top-level files that exist in the workspace:
- **Git & GitHub:** default branch (`git symbolic-ref refs/remotes/origin/HEAD` or `git branch -a`), GitFlow (`develop`) vs. trunk (`main`).
- **Build / Task Runners:** `justfile`, `Makefile`, `Taskfile.yml`, `.github/workflows/*.yml` (to reuse the repo's exact lint/typecheck/test commands).
- **Language Manifests & Lockfiles:**
  - Python: `pyproject.toml`, `uv.lock` / `poetry.lock` / `requirements*.txt`
  - Node / TypeScript: `package.json`, `pnpm-lock.yaml` / `package-lock.json` / `yarn.lock`
  - Rust: `Cargo.toml`, `Cargo.lock`
  - Go: `go.mod`

### Step 2: Run Baseline Zero-Token Audit
Run `acp-factory audit` (adding `--profile <name>` if validating against a named agent/environment profile) to see what already works vs. what is missing on the host and in `.factory/config.toml`:
```bash
acp-factory audit
# Or with a named profile:
acp-factory audit --profile <name>
```
Check the report for:
- **`workspace` findings:** git repo, `base_branch` resolution, `rg` / `gh` / `gh auth status`.
- **`repo` findings:** missing executables on `PATH`, manifest mismatches (`pyproject.toml`/`uv.lock`/`package.json`/`Cargo.toml`), and `$FACTORY_SKILLS_DIR` validator script resolution.
- **`env` findings:** `NODE_OPTIONS` or credential vars stripped by `env.py` that may require `keep_env`.
- **`sandbox`, `handshake`, & `stage:*` findings:** `[sandbox]` readiness (`bwrap`/`podman`, or `WARN` when `backend = "none"`), `session/fork` support, and advertised `modes`/`models`/`thought_level`.

### Step 3: Create or Adapt `.factory/config.toml`
If `.factory/config.toml` does not exist, initialize it with `acp-factory init` — pass `--agent <agent>` (`opencode`, `copilot`, `agy`, `kiro`, or a custom name) and repeatable `--stage-agent <stage>=<agent>` to scaffold agent-aware defaults (and inspect missing `~/.acpterm/config.json` aliases). Keep tracked `.factory/config.toml` agent-agnostic when developers share a repo across environments, and put machine-specific overrides in named profiles (`~/.acp-factory/profiles/<name>.toml` or `.factory/profiles/<name>.toml`, selected via `--profile`, `FACTORY_PROFILE`, or `default_profile`). Then tailor:
1. **`base_branch`:** Set explicitly if the repo uses `develop` or another non-`main` default branch.
2. **`[stages.build].pre` & `[stages.refactor-apply].pre`:** Wire the repo's fast, deterministic dependency-sync and **check-only** baseline lint/format/typecheck commands (e.g., `uv sync --frozen` + `ruff format --check` + `ruff check` + `ty check`, or `pnpm install --frozen-lockfile` + `pnpm typecheck`, or `cargo fmt --check` + `cargo check`). Never put mutating auto-formatters (like `ruff format` without `--check`) in `pre`—they modify tracked files and leave the worktree dirty before Turn 1.
3. **`[checks.lint]`, `[checks.typecheck]`, & `[checks.test]`:** Match the repo's fast check-only lint + format check (diff-scoped where possible), typecheck (when the repo uses one), and fast test suite (`checks = ["lint", "typecheck", "test"]`). Putting format and typecheck in `[checks.*]` surfaces them in Turn-1 `## Verification Checks` and enforces them deterministically at 0 tokens even if `AGENTS.md` omits them.
4. **Validator checks (`validate-triage`, `validate-spec`, `validate-refactor-plan`, `validate-review`):** Keep the bundled `$FACTORY_SKILLS_DIR/.../scripts/validate_*.py` commands using `python3` or `uv run` depending on the host's Python setup.
5. **Agent & stage posture:** Match `session/fork` (branched vs. unbranched `[stages.review]`), `read_only`, `mode`, `thought_level`, and `[budget]` to the audited agent capabilities (use `acpterm -a <agent> models list` / `modes list` to inspect valid IDs). Pin an explicit strong reasoning `model` on `[stages.spec]` (and `[stages.refactor-plan]`) rather than leaving it on an agent's `auto` model router. Ensure host `~/.acpterm/config.json` aliases use recommended isolation flags without permission bypasses (e.g. `copilot --acp --excluded-tools skill task glob --no-ask-user`, or `kiro-cli acp --workspace-trust untrusted`), and configure `[sandbox]` (`bwrap` or `podman`) in a machine profile (see `docs/sandboxing.md`).

### Step 4: Verify Deterministically (0 Tokens)
Run both pre-checks and standalone shell checks inside `acp-factory`'s real isolated environment (`build_workspace_env`):
```bash
acp-factory audit --check-pre --check-shell
# Or with a named profile:
acp-factory audit --profile <name> --check-pre --check-shell
```
Fix any failing `pre`, `lint`, `test`, or `keep_env` issues until `acp-factory audit --check-pre --check-shell` exits `0` with no hard failures.

### Step 5: Optional Live Sanity Check (1–2 Turns)
If onboarding a new agent or corporate proxy environment, finish with:
```bash
acp-factory audit --live
```
Report the final audit summary and any remaining manual host prerequisites (e.g., `gh auth login`, installing `rg`, or setting `keep_env` for CI tokens).

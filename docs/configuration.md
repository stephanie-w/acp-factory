# Configuration Guide (`.factory/config.toml`)

This guide covers how `acp-factory` discovers configuration, the key sections of `.factory/config.toml`, and practical recipes for diff-scoped linting, disabling Git commit hooks, secret scanning, dependency auditing, GitFlow branches, and strict ACP agents like GitHub Copilot.

---

## 1. Discovery & Precedence

`acp-factory` resolves configuration in this order (highest precedence first):

1. **Explicit CLI flag**: `--config <path>` (`-c`) or `--factory <name>` (mutually exclusive).
2. **Named factory manifest**: selected via `--factory <name>` or `FACTORY_NAME=<name>` (see below).
3. **Repo-local config**: `.factory/config.toml`, `.factory/config.yaml`, `.factory/config.yml`, `factory.toml`, `factory.yaml`, or `factory.yml`.
4. **User-level config**: `~/.acp-factory/config.{yaml,yml,toml}`, then `~/.config/acp-factory/config.{yaml,yml,toml}`.
5. **Built-in defaults**: `FactoryConfig()` + bundled resources (`agents/`, `prompts/`, `skills/`).

> **Note:** Fleet runs (`acp-factory next --fleet`) intentionally skip user-level fallback so target repositories do not inherit personal `pre`/`checks` settings.

### Named Factory Manifests (`--factory`, `FACTORY_NAME`)

`--factory <name>` (or `FACTORY_NAME=<name>`) selects a named factory manifest that combines
`extends`, `[fleet.repositories]`, workers, sandboxes, and stage defaults. It is available on
`run`, `issue`, `next`, `status`, `review`, and `audit`. `--config` and `--factory` are
mutually exclusive and fail fast with an error; an explicit `--config` also overrides an
ambient `FACTORY_NAME`.

Manifest lookup order (first match wins):

1. `<workspace>/.factory/factories/<name>.{yaml,yml,toml}`
2. `<main_repo_root>/.factory/factories/<name>.{yaml,yml,toml}` (for linked worktrees)
3. `~/.config/acp-factory/factories/<name>.{yaml,yml,toml}`
4. `~/.acp-factory/factories/<name>.{yaml,yml,toml}`

If multiple extensions exist for the same stem in the same directory (for example both
`python-apps.yaml` and `python-apps.toml`), discovery fails fast with an error listing the
conflicting files instead of silently picking one. `--factory` and `--profile` are orthogonal:
`--factory` selects the domain/fleet/stack base manifest while `--profile` (or `FACTORY_PROFILE`)
overlays machine/harness settings such as agent model or guardrails.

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
acp-factory status --factory python-apps
acp-factory next --factory iac-terraform --profile work-copilot
```

### Named Profiles (`--profile`, `FACTORY_PROFILE`, `default_profile`)

Named profiles keep `.factory/config.toml` agent-agnostic in git and overlay machine-
or agent-specific settings at runtime. Selection precedence (highest first):

1. `--profile <name>` on `run`, `issue`, `review`, `next`, `status`, or `audit`.
2. `FACTORY_PROFILE=<name>` (empty string is treated as unset).
3. `default_profile` in the first existing user-level config (`~/.acp-factory/config.{yaml,yml,toml}`, then `~/.config/acp-factory/config.{yaml,yml,toml}`) that defines it.
4. `default_profile` in the loaded repo/base config.

Profile files are looked up in order (first existing wins) and accept YAML or TOML
(`<name>.{yaml,yml,toml}`); same-directory extension ambiguity fails fast:

1. `<workspace>/.factory/profiles/<name>.{yaml,yml,toml}`
2. `<main_repo_root>/.factory/profiles/<name>.{yaml,yml,toml}` (for linked worktrees)
3. `~/.config/acp-factory/profiles/<name>.{yaml,yml,toml}`
4. `~/.acp-factory/profiles/<name>.{yaml,yml,toml}`

A profile may overlay any subset of `[agent]`, `[workers.<name>]`, `[sandboxes.<name>]`,
`[stage_defaults]` (applied to every existing stage), `[stages.<name>]`, `[budget]`,
`[retry]`, `[guardrails]`, and `[sandbox]`. Omitted fields inherit the base config.
Explicit clearing removes inherited values: `""` clears nullable strings (`model`,
`mode`, `thought_level`, `persona`, `prompt`, `stage.agent`, `stage.worker`,
`stage.sandbox`, `worker.sandbox`) and `[]` / `{}` clears inherited lists/maps
(`branches`, `checks`, `pre`, `skills`, `env`, etc.). Unknown profile
names fail fast while listing every searched path; unknown profile keys fail validation.
Because repo-local profiles are searched before user-global ones, a tracked
`.factory/profiles/<name>.toml` shadows a same-named user-global profile; use
`acp-factory audit --profile <name>` to confirm which profile merged.

```toml
# .factory/profiles/work-copilot.toml
[agent]
name = "copilot"
model = ""
mode = ""
thought_level = ""
read_only = false

[stage_defaults]
agent = "copilot"
model = ""
mode = ""
thought_level = ""
read_only = false

[stages.review]
branches = []
branch_concurrency = 1
checks = ["validate-review"]

[budget]
max_tokens_per_run = 250000
max_turns = 8

[guardrails]
enabled = true
nudges = false

```

The `[guardrails]` section supports `enabled`, `nudges`, `blocked_paths`, and `denied_commands`. Named profiles (`.factory/profiles/<name>.toml`) may override any of these under `[guardrails]`; omitting `nudges` in a profile preserves the base value. `nudges = false` disables the token-economy redirect nudges (`grep_redirect`, `find_redirect`, `lockfile_redirect`) while keeping all security and containment guardrails enforced.

Run `acp-factory audit --profile work-copilot --json` to validate the merged config
with the resolved profile agent(s) at zero tokens (preserving ADR-0002: `read_only =
false` with `[guardrails] enabled = true`, no permission-bypass flags). Fleet target
repos skip user-global `default_profile` and user profile directories so personal
machine profiles never leak into fleet runs.

### CLI Sandbox Overrides (`run`, `issue`, `next`, `review`, `audit`)

Agent-spawning commands accept one-off sandbox flags that overlay the resolved base
config and `--profile` / `FACTORY_PROFILE` / `default_profile` settings. Precedence is
CLI flags > profile overlay > `.factory/config.toml` > built-in defaults:

- `--sandbox <none|bwrap|podman>`: override `sandbox.backend` for this run.
- `--sandbox-image <image>`: override `sandbox.image` (trimmed); does not implicitly
  change `sandbox.backend`. Selecting `--sandbox podman` without a non-blank image from
  config, profile, or this flag exits non-zero.
- `--sandbox-ro <path>` *(repeatable)*: append read-only host mount paths to
  `sandbox.extra_ro_paths` without clobbering configured paths (order preserved,
  exact duplicates removed; `~` and `$ENV_VAR` expanded at sandbox spawn time).
- `--sandbox-rw <path>` *(repeatable)*: append read-write host mount paths to
  `sandbox.extra_rw_paths`.

Empty or whitespace-only `--sandbox-image`, `--sandbox-ro`, or `--sandbox-rw` values
are rejected with an error. See [`docs/sandboxing.md`](sandboxing.md#one-off-cli-overrides-run-issue-next-review-audit)
for examples and backend-specific guidance.

### Composable Config Inheritance (`extends`)

A repository config (`.yaml`, `.yml`, or `.toml`) can inherit shared base configs
with an optional top-level `extends` field accepting a single path or an ordered
list of paths. Formats can be mixed freely across parent and child files, and no
runtime network fetches are performed.

YAML example:

```yaml
# repo/.factory/config.yaml
extends:
  - factories/python-uv.yaml
  - teams/backend.yml

agent:
  model: sonnet
checks:
  test:
    command: uv run --frozen pytest -m 'not slow'
```

TOML example:

```toml
# repo/.factory/config.toml
extends = ["factories/python-uv.toml"]

[agent]
model = "sonnet"

[checks.test]
command = "uv run --frozen pytest -m 'not slow'"
```

Each `extends` entry is resolved offline in deterministic order:

1. An absolute or `~`-expanded path.
2. Relative to the declaring config file's directory.
3. Relative to configured resource directories: `resources_dir` / `resource_dirs`
   declared by the config (and descendants on the load stack), then
   `FACTORY_RESOURCES_DIRS` and `FACTORY_RESOURCES_DIR`.

Remote URI schemes (`https://`, `git://`, `ssh://`, etc.) are rejected. Missing
bases fail fast while listing the declaring config and every searched location.
Inheritance is recursive and cycle-safe: circular `extends` chains raise an error
including the cycle path, while diamond DAGs include each shared ancestor once in
first-seen DFS post-order (`common -> left -> right -> child`).

Bases are merged left-to-right, then the child config is applied on top and
validated once. Map sections (`workers`, `sandboxes`, `stages`, `flows`, `checks`,
`env`, `fleet.repositories`) merge by key with child values winning; setting a map
entry to `null` removes it. Explicit clearing follows profile conventions: `""`
clears nullable strings, `[]` clears lists, `{}` clears maps, and nested singleton
tables (`agent`, `retry`, `budget`, `guardrails`, `sandbox`, `github`, `fleet`)
merge field-by-field. Check aliases normalize before merging (`command` -> `cmd`),
and switching a check between `cmd` and `prompt` drops the opposite key. A child's
non-empty `resource_dirs` is prepended ahead of inherited entries (deduplicated),
while `resource_dirs = []` clears them. Relative `persona`, `prompt`,
`instructions`, `skills`, `resources_dir`, and `resource_dirs` paths declared in a
base config resolve against that declaring file so provenance survives the merge.

Run `acp-factory audit` (or `acp-factory audit --json`) to inspect the resolved
inheritance chain:

```bash
acp-factory audit --json | jq '{config_path, config_chain}'
```

`AuditReport.to_dict()` always includes `"config_chain": [base, ..., leaf]`, and
the terminal header displays `Config chain: base -> ... -> leaf` whenever
inheritance is active (more than one file in the chain).

---

## 2. Top-Level Settings

```toml
version = "1"

# Optional integration/base branch for worktrees, reviews, and PRs.
# When omitted, acp-factory auto-detects the repository default branch (origin/HEAD).
# Set explicitly for GitFlow repos where GitHub's default is `main` but PRs target `develop`.
base_branch = "develop"

# Optional run-artifact directory (FACTORY_RUNS_DIR env var takes precedence).
# Must live outside the repository workspace so sandboxed runs never see or mutate prior transcripts.
# When unset, artifacts are stored under ${XDG_DATA_HOME:-~/.local/share}/acp-factory/runs/<slug>-<hash12>.
# runs_dir = "/tmp/acp-factory-runs"

# Optional external AI resource catalogs (layered before bundled defaults).
# resource_dirs = ["~/org-ai-resources"]

# Explicit instruction files (inlined on Turn 1 up to 16,384 chars each; works without additionalDirectories).
# instructions = ["python-testing.md"]

# Auto-discover workspace/APM skills and instructions (.agents/skills/, .apm/, .github/instructions/) as path-only references.
discover_apm_resources = true

# Review-round circuit breaker before escalating to factory:needs-human.
max_review_rounds = 3

# Forward specific host env vars stripped by default (e.g. API keys or proxy tokens).
# keep_env = ["HTTPS_PROXY", "SSL_CERT_FILE"]
```

---

## 3. Agents & Stages (`[agent]`, `[stages.<name>]`)

Define defaults under `[agent]` and override per stage under `[stages.<name>]` (`triage`, `spec`, `build`, `review`, `retro`, plus `refactor-plan`, `refactor-apply`, `refactor-review` for `flow:refactor`). For agent-specific `~/.acpterm/config.json` and `.factory/config.toml` guides (`opencode`, `copilot`, `agy`, `kiro`), see [`docs/agents/README.md`](agents/README.md).

```toml
[agent]
name = "opencode"
timeout = 600
enable_fs = true
suppress_reads = false

[stages.build]
agent = "opencode"
mode = "build"
model = "deepseek/deepseek-flash"
read_only = false
enable_fs = true
pre = [
    "uv sync --frozen",
    "uv run --frozen ruff format --check",
    "uv run --frozen ruff check",
    "uv run --frozen ty check",
]
persona = "agents/implementer.agent.md"
skills = ["tdd-builder"]
prompt = "prompts/build.md"
checks = ["lint", "typecheck", "test"]
```

Key stage fields:
- `read_only`: `true` for inspection stages (`triage`, `spec`, `review`, `retro`, `refactor-plan`, `refactor-review`); `false` for mutating stages (`build`, `refactor-apply`).
- `enable_fs`: Default `true` under `[agent]`; overridable per stage under `[stages.<name>]` and in named-profile `[agent]`, `[stage_defaults]`, and `[stages.<name>]` overlays. Setting `enable_fs = false` disables the client `fs/read_text_file` and `fs/write_text_file` capabilities advertised at ACP `initialize` time.
- `suppress_reads`: Default `false` under `[agent]`; overridable per stage under `[stages.<name>]`, per branch under `[[stages.<name>.branches]]`, and in named-profile `[agent]`, `[stage_defaults]`, and `[stages.<name>]` overlays. Setting `suppress_reads = true` collapses noisy file-read payloads in live terminal streaming into compact line/size summaries. The `--suppress-reads / --no-suppress-reads` CLI switch on `run`, `issue`, `next`, and `review` overrides configuration when passed. Persisted transcripts (`transcript.md`, `transcript.json`, `transcript.summary.json`) remain unchanged.
- `pre`: Deterministic shell commands executed **before** the agent starts. If any `pre` command fails, the run aborts immediately with zero LLM tokens spent. Keep formatter checks **read-only** (`ruff format --check`, `prettier --check`, `cargo fmt --check`)—mutating formatters in `pre` rewrite tracked files and leave the worktree dirty for subsequent builds.
- `checks`: Ordered list of named checks (`[checks.<name>]`) run after each agent attempt. The first failure loops back into the retry prompt.
- `thought_level`: Optional ACP reasoning level (e.g. `"medium"`, `"high"`) applied via ACP `set_config_option` when supported by the agent.

### Reusable Workers & Named Sandboxes (`workers.<name>`, `sandboxes.<name>`)

Multi-flow configs can factor duplicated stage execution blocks into reusable workers and
reference named OS sandbox definitions without copying full `[sandbox]` tables. Both
`workers.<name>` (`WorkerConfig`) and `sandboxes.<name>` (full `SandboxConfig`) are optional
top-level maps and are first-class in both TOML and YAML.

TOML example:

```toml
[sandboxes.python-ubi10]
backend = "podman"
image = "ubi10-python:latest"

[workers.architect]
agent = "agy"
mode = "plan"
model = "gemini-4-neon"
thought_level = "medium"
read_only = true
persona = "agents/architect.agent.md"

[workers.implementer]
agent = "opencode"
mode = "build"
model = "deepseek/deepseek-flash"
read_only = false
persona = "agents/implementer.agent.md"
sandbox = "python-ubi10"

[stages.spec]
worker = "architect"
skills = ["spec-writer"]
prompt = "prompts/spec.md"
checks = ["validate-spec"]
```

YAML example:

```yaml
sandboxes:
  python-ubi10:
    backend: podman
    image: ubi10-python:latest

workers:
  architect:
    agent: agy
    mode: plan
    model: gemini-4-neon
    thought_level: medium
    read_only: true
    persona: agents/architect.agent.md
  implementer:
    agent: opencode
    mode: build
    model: deepseek/deepseek-flash
    read_only: false
    persona: agents/implementer.agent.md
    sandbox: python-ubi10

stages:
  spec:
    worker: architect
    skills: [spec-writer]
    prompt: prompts/spec.md
    checks: [validate-spec]
```

`WorkerConfig` supports the reusable execution-identity fields `agent`, `command`,
`model`, `mode`, `thought_level`, `read_only`, `enable_fs`, `suppress_reads`,
`discover_apm_resources`, `persona`, `skills`, `instructions`, `timeout`,
`thought_max_chars`, `env`, `strip_env`, `keep_env`, and `sandbox`.

- **Stage references**: `[stages.<name>]` (or a YAML stage mapping) may set `worker = "<name>"`
  and `sandbox = "<name>"`.
- **Branch references**: `[[stages.<name>.branches]]` may set `worker = "<name>"`. The worker
  supplies agent-identity fields (`agent`, `command`, `model`, `mode`, `thought_level`,
  `read_only`, `enable_fs`, `suppress_reads`, `discover_apm_resources`, `persona`, `skills`,
  `instructions`, `timeout`); explicit branch fields override the worker, while sandbox,
  environment, and `thought_max_chars` remain stage-scoped.
- **Precedence**: `[agent]` / `[sandbox]` defaults -> `workers.<name>` (and its named
  `sandboxes.<name>`) -> `stages.<name>` overrides (and its named `sandboxes.<name>`) ->
  `--profile` overlays -> CLI flags (`--agent`, `--model`, `--sandbox*`, etc.). Non-empty
  `skills` replace inherited skills; empty lists inherit. Instructions merge in order
  top-level -> `[agent]` -> worker -> stage. `env` merges top-level -> worker -> stage, and
  `strip_env`/`keep_env` deduplicate-append in the same order.
- **Fail fast**: referencing an unknown `worker` or `sandbox` name on a worker, stage, or
  branch (including via `--profile`) raises a validation error naming the source, the unknown
  reference, and the sorted available names (or `none`).
- **Profile overlays**: `[workers.<name>]` and `[sandboxes.<name>]` overlay or create entries.
  `[stage_defaults]`/`[stages.<name>]` support `worker` and `sandbox` (use `""` to clear the
  stage reference) and explicit clears (`model = ""`, `mode = ""`, `skills = []`, `env = {}`,
  etc.) suppress inherited worker values so profile-wide overrides do not leak worker settings.
  A profile-wide `[sandbox]` overlay also applies to every named `sandboxes.<name>` before
  profile `[sandboxes.<name>]` overrides are applied, so machine-level sandbox settings (for
  example `backend = "bwrap"` or `extra_ro_paths`) beat named sandboxes referenced by
  workers/stages.
- **Audit**: `acp-factory audit --stage <name> --json` resolves stage/branch workers, handshakes
  branch-only worker agents, and probes referenced named sandboxes (findings include the
  `sandboxes.<name>` label); without `--stage`, `audit` probes each referenced named sandbox
  once and probes the default `[sandbox]` when any stage uses it or no stages are defined.

---

### Pre-Injected Repository Context (`context_commands`)

Any stage can declare `context_commands` — plain command strings or structured `[[stages.<name>.context_commands]]` tables (`cmd`/`command`, optional `name` and `description`, optional `max_chars` ≥ 1 to cap that command's injected output body so it cannot starve later commands, and optional `timeout` (≥ 1, ≤ 3600) in seconds to override the 30s per-command default) executed once before Turn 1 whose stdout (strictly bounded to 16,000 chars total, 30s timeout per command by default, best-effort on non-zero exit) is injected into the initial prompt as `# Pre-Injected Repository Context`. If the shared 16,000-character budget runs out before all commands are evaluated, a `WARNING` is logged naming every skipped command (using its `name` when set, otherwise its `cmd`):

```toml
[[stages.review.context_commands]]
name = "Changed Python file outlines"
description = "Compact AST signatures and exact line ranges for modified Python files. Use these line ranges for targeted reads instead of scanning whole files."
cmd = "command -v code-indexer >/dev/null 2>&1 && git diff --name-only \"${FACTORY_BASE_REF:-main}\"...HEAD -- '*.py' | while IFS= read -r f; do [ -f \"$f\" ] && code-indexer outline \"$f\"; done || true"
```

`FACTORY_BASE_BRANCH` and `FACTORY_BASE_REF` are available in the command environment. In branched stages, the context is injected into `prime` (inherited by forked branches without duplication) and into any non-forked/fresh branch sessions.

## 4. Review Stage Patterns (Parallel vs. Sequential vs. Copilot)

### A. Parallel Branched Review (Fork-Capable Agents like `opencode`)

When your agent supports ACP `session/fork`, a short read-only prime turn reads the diff once and forks parallel review branches:

```toml
[stages.review]
agent = "opencode"
mode = "plan"
read_only = true          # Required: branch_concurrency > 1 only allows read-only branches
branch_concurrency = 2    # Set to 1 (or omit) to run branches sequentially with live streaming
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

- Set `branch_concurrency = 1` (the default) if you prefer sequential execution with full live token/tool streaming instead of the compact concurrent status table.

### B. Unbranched Review (Agents Without `session/fork`, e.g. `copilot`)

If your agent does not support `session/fork`, omit `[[stages.review.branches]]` so no prime turn is wasted, and attach `security` as a prompt check instead. Per [ADR-0002](adr/0002-no-userspace-read-only-shell-allowlist.md), use `read_only = false` with `[guardrails] enabled = true` so read-only shell commands (`git diff`, `rg`, `fd`) work while writes and forbidden commands stay blocked:

```toml
[stages.review]
agent = "copilot"
read_only = false
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"
checks = ["validate-review", "security"]

[checks.security]
persona = "agents/security.agent.md"
skills = ["security-auditor"]
prompt = "prompts/security.md"

[guardrails]
enabled = true
nudges = false
```

For Copilot CLI, `nudges = false` is recommended because Copilot aborts the entire turn on `reject_once`; disabling token-economy redirects avoids burning retry attempts while `enabled = true` keeps security and containment guardrails active.

### C. Recommended `~/.acpterm/config.json` Aliases (Isolation Without Permission Bypasses)

Avoid `--allow-tool` / `--allow-all` (Copilot) or `--trust-all-tools` (Kiro) in `~/.acpterm/config.json` — they bypass ACP `session/request_permission` and `factory-guardrails`, and trigger a `FAIL` in `acp-factory audit`. Instead, use isolated aliases with `[guardrails] enabled = true` (see [`docs/agents/copilot.md`](agents/copilot.md), [`docs/agents/kiro.md`](agents/kiro.md), and [`docs/guardrails.md`](guardrails.md)):

```json
{
  "agents": {
    "copilot": "copilot --acp --excluded-tools skill task glob --no-ask-user",
    "kiro": "kiro-cli acp --workspace-trust untrusted"
  }
}
```

---

## 5. Check Recipes (`[checks.<name>]`)

A named check with `command = "..."` runs as a deterministic shell check; one with `prompt = "..."` runs as an agent review check.

### Environment Variables Available to Checks & Agents

| Variable | Available in | Meaning |
| :--- | :--- | :--- |
| `FACTORY_BASE_BRANCH` | Agent sessions & checks | Resolved base branch name (e.g. `main` or `develop`). |
| `FACTORY_BASE_REF` | Agent sessions & checks | Verified git ref in the active checkout (local `<base>` or `origin/<base>`). Always quote it: `"$FACTORY_BASE_REF"`. |
| `FACTORY_RESPONSE_FILE` | Checks | Path to a temp file containing the agent's final response text (for `validate_*.py`). |
| `FACTORY_SKILLS_DIR` | Agent sessions & checks | Resolved skills directory. |
| `FACTORY_STAGE` | Checks | Active stage name (`triage`, `spec`, `build`, `review`, etc.). |
| `FACTORY_RUN_ID` | Checks | Unique identifier for the current run. |

### Recipe 1: Diff-Scoped Lint & Disabling Git Commit Hooks

Avoid running `pre-commit` hooks during factory builds: auto-fixing hooks rewrite files mid-commit, and repo-wide or `always_run` hooks can force the builder into out-of-scope edits that the `review` stage then rejects.

Instead, disable client-side Git hooks for agent commits via `[stages.build.env]` (Git ≥ 2.31, POSIX — leaves `.git/hooks/` untouched for human commits) and run **check-only, diff-scoped** linters in `[checks.*]`:

```toml
[stages.build]
checks = ["lint", "typecheck", "test"]

[stages.build.env]
# Bypass pre-commit / husky / lefthook hooks on agent commits without modifying .git/hooks
GIT_CONFIG_COUNT = "1"
GIT_CONFIG_KEY_0 = "core.hooksPath"
GIT_CONFIG_VALUE_0 = "/dev/null"

[checks.lint]
command = "git diff --name-only --diff-filter=ACMR \"${FACTORY_BASE_REF:-main}\" -- '*.py' | xargs -r uv run --frozen ruff check && git diff --name-only --diff-filter=ACMR \"${FACTORY_BASE_REF:-main}\" -- '*.py' | xargs -r uv run --frozen ruff format --check"

[checks.typecheck]
command = "uv run --frozen ty check"

[checks.test]
command = "uv run --frozen pytest -m 'not slow'"
```

*(If your `pyproject.toml` enables Ruff's `"S"` (`flake8-bandit`) rules, this check already covers most Bandit SAST rules at native speed. Mirror `[stages.build.env]` under `[stages.refactor-apply.env]` if you also use `flow:refactor`.)*

### Recipe 2: Secret Scanning (`detect-secrets` / `gitleaks`) & Dependency Audit (`uv audit`)

Run deterministic security scanners as `[checks.*]` on `[stages.build]` rather than inside LLM skills — they run outside the agent's read-only sandbox, cost 0 tokens, and never mutate `pyproject.toml` or `uv.lock`:

```toml
[stages.build]
checks = ["lint", "secrets", "audit", "test"]

[checks.secrets]
# Diff-scoped detect-secrets (no .secrets.baseline file required)
command = "git diff --name-only --diff-filter=ACMR \"${FACTORY_BASE_REF:-main}\" | xargs -r uvx --from detect-secrets==1.5.0 detect-secrets-hook"
# Or with gitleaks:
# command = "gitleaks git --log-opts=\"${FACTORY_BASE_REF:-main}..HEAD\" --redact"
timeout = 60

[checks.audit]
# Queries PyPA/OSV over HTTPS; remove if running fully offline
command = "uv audit"
timeout = 120
```

*(For offline/air-gapped work environments where `uvx` cannot reach PyPI, add `detect-secrets` to your repo's `dev` dependencies and run `uv run --frozen detect-secrets-hook`.)*

### Recipe 3: Stage Response Validators

```toml
[checks.validate-triage]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/issue-triage/scripts/validate_triage.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-spec]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-review]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/code-reviewer/scripts/validate_review.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-security]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/security-auditor/scripts/validate_security.py\" \"$FACTORY_RESPONSE_FILE\""
```

---

## 6. Retry, Budget & Guardrails

```toml
[retry]
max_attempts = 3
keep_worktree_on_failure = true
rate_limit_max_retries = 1
rate_limit_backoff_seconds = 5.0

[budget]
max_tokens_per_run = 150000
max_cost_usd = 2.00
max_turns = 5

[guardrails]
enabled = true
nudges = true
blocked_paths = ["dist", ".venv"]
denied_commands = []

[sandbox]
backend = "none"                  # "none" | "bwrap" | "podman" (typically set per machine in a profile)
# image = "localhost/acp-dev:ubi10" # Required when backend = "podman"
network = "host"                  # "host" (default, proxy & LLM API friendly) | "none"
use_default_agent_paths = true    # Auto-mount known auth/state dirs for the active agent when present
agent_rw_paths = []               # Extra RW auth/state paths (supports ~ and $ENV_VAR)
extra_ro_paths = []               # Extra RO host paths (e.g. ["/etc/pki/tls/certs"])
extra_rw_paths = []               # Extra RW host paths
mask_env_file = true              # Overlay workspace .env with /dev/null
offline_uv = true                 # Set UV_OFFLINE=1 and /tmp cache dirs inside the sandbox
```

- `nudges` (default `true`): set `false` to allow token-economy redirect nudges (`grep_redirect`, `find_redirect`, `lockfile_redirect`) while keeping security and containment guardrails enforced; overridable per profile.
- `[sandbox]` (default `backend = "none"` for machine-agnostic repo configs; select `bwrap` or `podman` per machine via profile, or run inside an external container—`backend = "none"` emits an `audit` warning and has no userspace containment fallback): wraps spawned ACP agents in kernel-enforced mount/PID isolation (`bwrap` or `podman`) per stage (RO workspace for `triage`/`spec`/`review`/`retro`, RW worktree for `build`), and is verified during `acp-factory audit`. See [`docs/sandboxing.md`](sandboxing.md), [ADR-0004](adr/0004-os-sandbox-backends.md), and [ADR-0006](adr/0006-os-sandbox-assumed-invariant.md).

- `rate_limit_max_retries` (default `1`, `>= 0`): maximum bounded-backoff retries on transient provider rate limits (HTTP 429 / RPM or TPM throttling) before the run defers. `0` defers immediately.
- `rate_limit_backoff_seconds` (default `5.0`, `>= 0`): base exponential backoff delay (`min(base * 2**retry_idx, 60.0)`, or `min(retry_after, 60.0)` when the provider supplies `Retry-After`). Hard quota/credit exhaustion always aborts with `0` retries without mutating issue labels.

See [`docs/token-economy.md`](token-economy.md) and [`docs/guardrails.md`](guardrails.md) for full details.

---

## 7. Complete Example: Work Repo (GitFlow `develop` + `copilot`)

```toml
version = "1"
base_branch = "develop"

[agent]
name = "copilot"
timeout = 600

[retry]
max_attempts = 3
keep_worktree_on_failure = true

[guardrails]
enabled = true
nudges = false

[stages.triage]
agent = "copilot"
read_only = false
persona = "agents/triage.agent.md"
skills = ["issue-triage"]
prompt = "prompts/triage.md"
checks = ["validate-triage"]

[stages.spec]
agent = "copilot"
read_only = false
persona = "agents/architect.agent.md"
skills = ["spec-writer"]
prompt = "prompts/spec.md"
checks = ["validate-spec"]

[stages.build]
agent = "copilot"
read_only = false
pre = ["uv sync --frozen"]
persona = "agents/implementer.agent.md"
skills = ["tdd-builder"]
prompt = "prompts/build.md"
checks = ["lint", "audit", "test"]

[stages.build.env]
GIT_CONFIG_COUNT = "1"
GIT_CONFIG_KEY_0 = "core.hooksPath"
GIT_CONFIG_VALUE_0 = "/dev/null"

[stages.review]
agent = "copilot"
read_only = false
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"
checks = ["validate-review", "security"]

[checks.lint]
command = "git diff --name-only --diff-filter=ACMR \"${FACTORY_BASE_REF:-develop}\" -- '*.py' | xargs -r uv run --frozen ruff check"
timeout = 120

[checks.audit]
command = "uv audit"
timeout = 120

[checks.test]
command = "uv run --frozen pytest -m 'not slow'"

[checks.validate-triage]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/issue-triage/scripts/validate_triage.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-spec]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-review]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/code-reviewer/scripts/validate_review.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.security]
persona = "agents/security.agent.md"
skills = ["security-auditor"]
prompt = "prompts/security.md"
```

---

## 8. Editor Schema Integration

`acp-factory schema` exports JSON Schema Draft 2020-12 directly from the runtime
`FactoryConfig` and `ProfileConfig` Pydantic models, including YAML/TOML input
shorthands such as `extends`, `workers`, `sandboxes`, mapping-form `checks`, and
`stages`. Export a schema once and reference it from your editor for autocomplete
and static validation.

```bash
acp-factory schema                                              # FactoryConfig schema as YAML to stdout
acp-factory schema --target profile                             # ProfileConfig schema as YAML to stdout
acp-factory schema --format json -o schemas/config.json         # JSON schema written to file
acp-factory schema --target profile --format json -o schemas/profile.json
```

Options:

- `--target config|profile` (default: `config`): schema for `.factory/config.{yaml,yml,toml}`
  and named factory manifests, or for `.factory/profiles/<name>.{yaml,yml,toml}` overlays.
- `--format yaml|json` (default: `yaml`): YAML output for `yaml-language-server`, JSON output
  for tools such as Taplo.
- `--output`, `-o <path>`: write UTF-8 schema text to `<path>` instead of stdout (parent
  directories are created automatically).

### `yaml-language-server`

Export a YAML schema and reference it at the top of a YAML config or profile:

```yaml
# yaml-language-server: $schema=../schemas/config.yaml
version: "1"
agent: copilot
```

```yaml
# yaml-language-server: $schema=../schemas/profile.yaml
agent:
  model: gpt-5
```

A JSON schema file exported with `--format json` can be referenced the same way
(`# yaml-language-server: $schema=../schemas/config.json`). Use the exported profile schema
for files under `.factory/profiles/`.

### Taplo (TOML)

Taplo expects a JSON schema file. Export one and point TOML files at it with a
`#:schema` directive or a `.taplo.toml` rule:

```bash
acp-factory schema --format json -o schemas/config.json
acp-factory schema --target profile --format json -o schemas/profile.json
```

```toml
#:schema schemas/config.json
version = "1"

[agent]
name = "copilot"
```

```toml
# .taplo.toml
[[rule]]
include = [".factory/config.toml", ".factory/factories/*.toml"]
schema.uri = "schemas/config.json"

[[rule]]
include = [".factory/profiles/*.toml"]
schema.uri = "schemas/profile.json"
```

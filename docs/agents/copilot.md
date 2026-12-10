# GitHub Copilot CLI (`copilot`)

This guide covers running `acp-factory` with **GitHub Copilot CLI** (`copilot --acp`), including read-only `execute` delegation via `factory-guardrails`, unbranched review configuration, `--sandbox` + guardrails interaction, and known ACP capability differences.

---

## 1. Prerequisites & Authentication

1. Install GitHub Copilot CLI and verify `copilot --acp` is available on `PATH`:
   ```bash
   copilot --version
   ```
2. Authenticate on the host machine (e.g. `copilot login` or `gh auth login` depending on your Copilot CLI setup).

---

## 2. `acpterm` Configuration (`~/.acpterm/config.json`)

Copilot is a **strict ACP agent**: it sends `session/request_permission(kind="execute")` for every shell command. With `acpterm` read-only execute delegation enabled in `.factory/config.toml` (`[guardrails] read_only_delegate_execute = ["copilot"]`), you only need a **single** entry in `~/.acpterm/config.json`:

```json
{
  "default_agent": "copilot",
  "agents": {
    "copilot": "copilot --acp"
  }
}
```

When `read_only_delegate_execute` is enabled for `copilot`:
- `acpterm` keeps `write`/`edit`/`delete` and `fs/write_text_file` **hard-denied** in `read_only = true` stages.
- `kind="execute"` requests are delegated to `factory-guardrails` (`--read-only`), which enforces a fail-closed read-only command allowlist (`git diff/log/status/show/rev-parse/merge-base/ls-files/blame`, `rg`, `fd`, `jq`, `yq` without `-i`/`--inplace`, read-only `gh issue/pr` queries, and basic pipe filters) plus any narrow repo/stage commands in `read_only_allow_commands`.
- `acp-factory` injects the exact active allowlist into the read-only prompt along with fail-early `STATUS: NEEDS_HUMAN` guidance.
- Every shell command stays visible to `factory-guardrails` (no `--allow-tool` bypass), and it works on locked-down hosts where OS `--sandbox` dependencies cannot be installed.

> [!CAUTION]
> **Do NOT add `--allow-tool 'shell'` or `--allow-tool 'write'` to the `copilot` entry.**
>
> Any command matched by `--allow-tool` is auto-approved internally by Copilot **without** sending ACP `session/request_permission`, which bypasses `acp-factory`'s `factory-guardrails` permission hook (`git push`, `rm -rf`, `.env` reads, etc.). Keep `copilot` as plain `copilot --acp` so `factory-guardrails` evaluates every call.

---

## 3. Sandbox Mode & Guardrails

- **Keep `[guardrails] enabled = true` in `.factory/config.toml`.** Even if you enable Copilot's OS-level `--sandbox`, `acp-factory`'s guardrails enforce workflow and token-economy policies that an OS sandbox does not know about (`git push` blocking, run-artifact isolation outside `retro`, lockfile/cache dump blocking, `.env` / env-dump filtering, and `rg`/`fd` redirection).
- **Optional `--sandbox` (defense-in-depth):** Because `acp-factory`'s guardrails operate at the ACP permission layer rather than the OS kernel layer, Copilot's `--sandbox` can be layered on top if your host supports it (e.g. Linux with Bubblewrap/`slirp4netns`). Before enabling it permanently, verify on your host that:
  1. Your Copilot CLI version honours `--sandbox` alongside `--acp`.
  2. Git worktrees work inside the sandbox (`.worktrees/issue-<id>` requires write access to the main repository's `.git/worktrees/`).
  3. External `resource_dirs`, bundled skills, `runs_dir` (for `retro`), and package manager caches (`uv`) remain readable.
- **Alternative without `copilot-ro` (`--sandbox` + `read_only = false`):** If you prefer a single `copilot --acp --sandbox` alias without maintaining `--allow-tool` patterns, you can set `read_only = false` on read-only stages **and** on `[checks.security]`. In this mode:
  - Every shell command still passes through `factory-guardrails` (nothing is bypassed by `--allow-tool`).
  - `acp-factory` keeps report-only prompt framing for non-mutating stages (`triage`, `spec`, `review`, `retro`, `refactor-plan`, `refactor-review`), and `review` still enforces the clean-worktree / `HEAD` SHA integrity check before publication.
  - **Trade-off:** `fs/write_text_file` remains enabled inside the workspace (including your main checkout during `triage`/`spec`/`retro`), and `branch_concurrency > 1` is disallowed when `read_only = false`.

---

## 4. `acp-factory` Configuration (`.factory/config.toml`)

Key adaptations compared to the default `opencode` template:
1. **Enable `[guardrails] read_only_delegate_execute = ["copilot"]`** and use `agent = "copilot"` across all stages (add narrow static read-only commands such as `uv run --frozen ruff check` or `uv run --frozen ty check` via `read_only_allow_commands` globally or under `[stages.review]`). Avoid adding commands that execute repository code (such as `pytest` or `just test-fast`) in read-only stages when reviewing untrusted PRs.
2. **Use unbranched `[stages.review]`:** Copilot CLI does not support ACP `session/fork` (only interactive `/fork`). Omit `[[stages.review.branches]]` and `branch_concurrency` so no prime turn is wasted, and attach `security` as a prompt check (`checks = ["validate-review", "security"]`).
3. **Omit `opencode`/`agy`-specific fields:** Do not set `mode = "plan"`/`"build"` or non-Copilot model IDs.

```toml
version = "1"
# base_branch = "develop"   # Uncomment for GitFlow repos

[agent]
name = "copilot"
timeout = 600

[guardrails]
enabled = true
read_only_delegate_execute = ["copilot"]
# Optional: narrow static read-only commands on top of built-in defaults
# read_only_allow_commands = ["uv run --frozen ruff check", "uv run --frozen ty check"]

[retry]
max_attempts = 3
keep_worktree_on_failure = true

[stages.triage]
agent = "copilot"
read_only = true
persona = "agents/triage.agent.md"
skills = ["issue-triage"]
prompt = "prompts/triage.md"
checks = ["validate-triage"]

[stages.spec]
agent = "copilot"
read_only = true
persona = "agents/architect.agent.md"
skills = ["spec-writer"]
prompt = "prompts/spec.md"
checks = ["validate-spec"]

[stages.build]
agent = "copilot"
read_only = false
pre = ["uv sync --frozen", "uv run --frozen ruff check", "uv run --frozen ty check"]
persona = "agents/implementer.agent.md"
skills = ["tdd-builder"]
prompt = "prompts/build.md"
checks = ["lint", "test"]

[stages.review]
agent = "copilot"
read_only = true
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"
checks = ["validate-review", "security"]
# Optional: allow reviewers to run static read-only linters/typecheckers
# (only add test runners like `pytest` on trusted repos, never on untrusted PRs)
read_only_allow_commands = ["uv run --frozen ruff check", "uv run --frozen ty check"]

[stages.retro]
agent = "copilot"
read_only = true
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
checks = []

[stages.refactor-plan]
agent = "copilot"
read_only = true
revision_brief = true
persona = "agents/architect.agent.md"
skills = ["refactor-planner"]
prompt = "prompts/refactor-plan.md"
checks = ["validate-refactor-plan"]

[stages.refactor-apply]
agent = "copilot"
read_only = false
worktree = true
pre = ["uv sync --frozen", "uv run --frozen ruff check", "uv run --frozen ty check"]
persona = "agents/implementer.agent.md"
skills = ["refactor-builder"]
prompt = "prompts/refactor-apply.md"
checks = ["lint", "test"]

[stages.refactor-review]
agent = "copilot"
read_only = true
worktree = true
require_clean_worktree = true
delta_review = true
inject_prior_notes_from = "refactor-apply"
persona = "agents/reviewer.agent.md"
skills = ["refactor-reviewer"]
prompt = "prompts/refactor-review.md"
checks = ["validate-review"]
read_only_allow_commands = ["uv run --frozen ruff check", "uv run --frozen ty check"]

[checks.validate-triage]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/issue-triage/scripts/validate_triage.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-spec]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/spec-writer/scripts/validate_spec.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-refactor-plan]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/refactor-planner/scripts/validate_refactor_plan.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.validate-review]
command = "uv run --frozen python \"$FACTORY_SKILLS_DIR/code-reviewer/scripts/validate_review.py\" \"$FACTORY_RESPONSE_FILE\""

[checks.lint]
command = "git diff --name-only --diff-filter=ACMR \"${FACTORY_BASE_REF:-main}\" -- '*.py' | xargs -r uv run --frozen ruff check"

[checks.test]
command = "uv run --frozen pytest -m 'not slow'"

[checks.security]
persona = "agents/security.agent.md"
skills = ["security-auditor"]
prompt = "prompts/security.md"

[budget]
max_tokens_per_run = 200000
max_turns = 7
```

---

## 5. Known ACP Capabilities & Limitations

| Capability | Copilot `--acp` Behavior | Workaround / Notes |
| :--- | :--- | :--- |
| **`session/fork`** | Unsupported over ACP | Use unbranched `[stages.review]` + `[checks.security]` (if branches are configured, `acp-factory` falls back to fresh sessions and wastes the prime turn). |
| **`mode` (`session/set_mode`)** | Does not use `opencode`'s `plan`/`build` IDs | Omit `mode`; rely on `read_only = true` + `copilot-ro`. |
| **`thought_level`** | Supported via ACP `category == "thought_level"` | Works with `[stages.*].thought_level` (older CLI builds may need `--effort <level>` in `~/.acpterm/config.json`). |
| **`usage_update` cost** | Token counts reported on recent versions; USD cost is typically `0`/omitted | Rely on `max_tokens_per_run` and `max_turns` rather than `max_cost_usd` alone. |
| **`additionalDirectories`** | Not guaranteed via ACP | If Copilot blocks reading external `resource_dirs` or bundled skills, add `--add-dir <path>` to your `~/.acpterm/config.json` command string. |
| **`session/delete`** | Often absent | Degrades gracefully to a no-op on session shutdown. |

---

## 6. Operational Tips (Proxy, Instructions, Quota & CI)

- **Corporate proxy & TLS:** `acp-factory` preserves `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, and `NODE_EXTRA_CA_CERTS`, but strips `NODE_OPTIONS` by default ([docs/guardrails.md](../guardrails.md#3-subprocess-environment-isolation-envpy)). If Copilot CLI requires `NODE_OPTIONS` (for example `--use-openssl-ca`) behind a corporate proxy, allowlist it in `.factory/config.toml`:
  ```toml
  keep_env = ["NODE_OPTIONS"]
  ```
- **Custom instructions & `apm`:** Copilot CLI auto-loads `.github/copilot-instructions.md`, `.github/instructions/`, and `AGENTS.md`. If you use `apm` to deploy `.github/instructions/`, keep Copilot's default instruction loading enabled or rely on `acp-factory`'s `discover_apm_resources = true` (avoid combining `--no-custom-instructions` with `discover_apm_resources = false`, which would drop `apm`-deployed instructions). If `.github/copilot-instructions.md` contains interactive chat rules that conflict with factory personas, pass `--no-custom-instructions` in `~/.acpterm/config.json` while keeping `discover_apm_resources = true` (and add `instructions = ["AGENTS.md"]` in `.factory/config.toml` if needed).
- **Premium-request quota & `[budget]`:** Copilot bills by premium requests rather than per-token USD, so `usage_update` typically reports `cost_usd = 0` (`max_cost_usd` will not trip). Enforce `[budget]` via `max_turns` and `max_tokens_per_run`, and keep deterministic `[stages.build] pre` checks (`ruff`, `ty`) so broken base branches abort with zero LLM turns.
- **Cross-model review on one Copilot plan:** Assign different model families to `build` and `review` (e.g. a Claude model on `[stages.build]` and a GPT/OpenAI model on `[stages.review]`) to preserve independent critique ([docs/model-selection.md](../model-selection.md#3-the-golden-rule-cross-model-review)).
- **CI / headless hosts:** On headless environments without a desktop keyring where auth comes from environment variables (`COPILOT_GITHUB_TOKEN` / `GH_TOKEN`), add the token name to `keep_env` in `.factory/config.toml` since `acp-factory` strips `TOKEN` variables by default. Also avoid relying on `gh auth token` fallback inside agent subprocesses, as `acp-factory`'s read-only `gh` shim blocks `gh auth`.

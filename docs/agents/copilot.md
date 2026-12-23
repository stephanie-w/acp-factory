# GitHub Copilot CLI (`copilot`)

This guide covers running `acp-factory` with **GitHub Copilot CLI** (`copilot --acp`), including `read_only = false` + `factory-guardrails` configuration, optional `--sandbox` defense-in-depth, unbranched review configuration, and known ACP capability differences.

---

## 1. Prerequisites & Authentication

1. Install GitHub Copilot CLI and verify `copilot --acp` is available on `PATH`:
   ```bash
   copilot --version
   ```
2. Authenticate on the host machine (e.g. `copilot login` or `gh auth login` depending on your Copilot CLI setup).

---

## 2. `acpterm` Configuration (`~/.acpterm/config.json`)

Copilot CLI sends ACP `session/request_permission` for workspace shell commands—including read-only inspection commands such as `git status`, `git diff`, and `rg` (verified on Copilot CLI `1.0.128`), as well as `uv`/`python`/`pytest`, mutating commands (`git push`), and out-of-workspace file reads. Because `acpterm` hard-denies all non-`"read"` permission requests before hooks run when `read_only = true`, Copilot stages that run shell commands need `read_only = false` paired with `[guardrails] enabled = true`.

The **recommended** setup (see [ADR-0002](../adr/0002-no-userspace-read-only-shell-allowlist.md)) is a **single plain alias** in `~/.acpterm/config.json` paired with `[guardrails] enabled = true`:

```json
{
  "default_agent": "copilot",
  "agents": {
    "copilot": "copilot --acp --excluded-tools skill task glob --no-ask-user"
  }
}
```

> [!TIP]
> **Why `--excluded-tools skill task glob --no-ask-user`?** (Verified on Copilot CLI `1.0.128`.)
> - **`skill`**: `acp-factory` already inlines each stage's `SKILL.md` under `# Active Skills`. Leaving Copilot's built-in `skill` tool enabled lets the model try to load skills from Copilot's own directories (failing or loading a stale copy instead of the factory-resolved skill).
> - **`task`**: Copilot's built-in subagents (`explore`, `code-review`, `task`, etc.) run under Copilot's own system prompt and lose `acp-factory`'s stage persona, inlined `# Active Skills`, model pinning, and validator output format.
> - **`glob`**: Copilot's built-in `glob` tool ignores `.gitignore` and traverses hidden directories (`.venv/`, `.pytest_cache/`, `.ruff_cache/`, `node_modules/`), dumping tens of KB of noise on root `*` / `**/*` calls without going through `factory-guardrails`. Excluding it keeps file discovery on `.gitignore`-aware `fd`, `rg --files`, and `git ls-files`.
> - **`--no-ask-user`**: Disables interactive question-form prompts during autonomous factory runs.

> [!CAUTION]
> **Do NOT add `--allow-tool 'shell'` or `--allow-tool 'write'` to the `copilot` entry.**
>
> Any command matched by `--allow-tool` is auto-approved internally by Copilot **without** sending ACP `session/request_permission`, which bypasses `acp-factory`'s `factory-guardrails` permission hook (`git push`, `rm -rf`, `.env` reads, etc.). Keep `copilot` as plain `copilot --acp` so `factory-guardrails` evaluates every permissioned call.

> [!IMPORTANT]
> **Isolate `COPILOT_HOME` if you also use Copilot CLI interactively.**
>
> Interactive `"Yes, and don't ask again"` approvals are saved in `$COPILOT_HOME/permissions-config.json` (default: `~/.copilot/permissions-config.json`). Because `acp-factory` inherits `COPILOT_HOME`, any saved `write` or `commands` approval for a workspace runs inside Copilot **without** sending `session/request_permission`—silently bypassing both `factory-guardrails` and `read_only = true` just like `--allow-tool`.
>
> To keep interactive approvals out of autonomous factory runs, point the `acpterm` alias at a dedicated `COPILOT_HOME`:
> ```json
> {
>   "agents": {
>     "copilot": "env COPILOT_HOME=/home/<user>/.copilot-factory copilot --acp --excluded-tools skill task glob --no-ask-user"
>   }
> }
> ```
> Authenticate that isolated home once (`COPILOT_HOME=~/.copilot-factory copilot login`), or pass `COPILOT_GITHUB_TOKEN` via `keep_env` in `.factory/config.toml` for headless/CI runs. *(Note: `~/.acpterm/config.json` command strings are parsed with `shlex.split`, so use an explicit path rather than `~` in the `env` assignment.)*

*(If you specifically require `read_only = true` without `--sandbox`, a narrow `copilot-ro` `--allow-tool` alias remains a legacy fallback, keeping in mind that `--allow-tool` bypasses `factory-guardrails`.)*

---

## 3. Sandbox Mode & Guardrails

- **Keep `[guardrails] enabled = true` in `.factory/config.toml`.** Even if you enable Copilot's OS-level `--sandbox`, `acp-factory`'s guardrails enforce workflow and token-economy policies that an OS sandbox does not know about (`git push` blocking, run-artifact isolation outside `retro`, lockfile/cache dump blocking, `.env` / env-dump filtering, and `rg`/`fd` redirection).
- **Set `[guardrails] nudges = false` for Copilot CLI.** Copilot aborts the entire turn on `reject_once` (`"Operation canceled by the user"`), and ACP's `RequestPermissionResponse` has no `reason` field to explain a redirect. Disabling `nudges` allows the three token-economy redirects (`grep_redirect`, `find_redirect`, `lockfile_redirect`) so harmless commands like `cat uv.lock` do not burn a retry attempt and premium request, while all security and containment guardrails (`dangerous_command`, `env_secret`, `outside_workspace`, `runs_dir`, `deny_writes`, `blocked_path`, `noisy_dir`, `custom_denied`, `missing_path`) stay enforced. `acp-factory audit --live` warns when abort-on-reject is detected with `nudges = true`.
- **Optional `--sandbox` (defense-in-depth):** Because `acp-factory`'s guardrails operate at the ACP permission layer rather than the OS kernel layer, Copilot's `--sandbox` can be layered on top if your host supports it. Verified on Copilot CLI `1.0.125`: `--sandbox` **is honored alongside `--acp`**, and on Linux Bubblewrap (`bwrap`) requires **`slirp4netns`** (plus `iproute2`, `iptables`, `nf_conntrack`, `/dev/net/tun`, and unprivileged user/network namespaces) for sandbox networking—if `slirp4netns` is missing, sandboxed shell commands fail fast with exit code `1`. Before enabling `--sandbox` permanently, also verify on your host that:
  1. Git worktrees work inside the sandbox (`.worktrees/issue-<id>` requires write access to the main repository's `.git/worktrees/`).
  2. External `resource_dirs`, bundled skills, `runs_dir` (for `retro`), and package manager caches (`uv`) remain readable.
- **Stage `read_only` configuration (see [ADR-0002](../adr/0002-no-userspace-read-only-shell-allowlist.md)):**
  - **`read_only = false` + `[guardrails] enabled = true`** is recommended for all Copilot stages that run shell commands—including `triage`, `spec`, `refactor-plan`, `retro`, `build`, `refactor-apply`, `review`, `refactor-review`, and `[checks.security]`. Verified on Copilot CLI `1.0.128`: `read_only = true` hard-denies `git diff --stat` and `rg` because Copilot requests ACP execute permission for them, whereas `read_only = false` lets `factory-guardrails` evaluate every permissioned call while `review` enforces the clean-worktree / `HEAD` SHA integrity check before publication.
  - **`read_only = true`** only works for stages that rely solely on ACP file reads and never invoke shell commands (`git`, `rg`, `uv`, `pytest`).
  - **Trade-off on `review` (`read_only = false`):** `fs/write_text_file` remains enabled inside the workspace (bounded by `factory-guardrails` containment and `review`'s integrity check), and `branch_concurrency > 1` is disallowed when `read_only = false`.

---

## 4. `acp-factory` Configuration (`.factory/config.toml`)

Key adaptations compared to the default `opencode` template:
1. **Use `agent = "copilot"` with `read_only = false` and `[guardrails] enabled = true`**: set `read_only = false` across Copilot stages (including `triage`, `spec`, `refactor-plan`, `retro`, `review`, and `[checks.security]`) so safe read-only shell commands (`git diff`, `rg`) and verification probes (`pytest`/`python`/`uv`) are evaluated by `factory-guardrails` instead of being hard-denied under `--read-only` or bypassed with `--allow-tool`. Also set `[guardrails] nudges = false` so `reject_once` redirect denials do not abort entire copilot turns.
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
# Copilot aborts the whole turn on reject_once; allow redirect nudges so
# harmless grep/find/lockfile commands do not burn retry attempts.
nudges = false

[retry]
max_attempts = 3
keep_worktree_on_failure = true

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
pre = ["uv sync --frozen", "uv run --frozen ruff check", "uv run --frozen ty check"]
persona = "agents/implementer.agent.md"
skills = ["tdd-builder"]
prompt = "prompts/build.md"
checks = ["lint", "test"]

[stages.review]
agent = "copilot"
read_only = false
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"
checks = ["validate-review", "security"]

[stages.retro]
agent = "copilot"
read_only = false
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
checks = []

[stages.refactor-plan]
agent = "copilot"
read_only = false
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
read_only = false
worktree = true
require_clean_worktree = true
delta_review = true
inject_prior_notes_from = "refactor-apply"
persona = "agents/reviewer.agent.md"
skills = ["refactor-reviewer"]
prompt = "prompts/refactor-review.md"
checks = ["validate-review"]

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
read_only = false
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
| **Permission `reject_once`** | Aborts the entire turn (`"Operation canceled by the user"`) with no ACP reason field | Set `[guardrails] nudges = false` so token-economy redirect nudges (`grep_redirect`, `find_redirect`, `lockfile_redirect`) are allowed while security/containment guardrails remain enforced; `audit --live` warns about `nudges = true` on `abort-on-reject` agents. |
| **`mode` (`session/set_mode`)** | Uses ACP mode URI (`https://agentclientprotocol.com/protocol/session-modes#agent`), not `opencode`'s `plan`/`build` IDs | Omit `mode`; rely on `read_only` + `[guardrails] enabled = true` (plus optional `--sandbox`). |
| **`thought_level`** | Supported via ACP `category == "thought_level"` | Works with `[stages.*].thought_level` (older CLI builds may need `--reasoning-effort <level>` in `~/.acpterm/config.json`). |
| **`usage_update` cost** | Reports full token & context-window counts (`inputTokens`, `outputTokens`, `thoughtTokens`, `cachedReadTokens`, `size`) on `1.0.125+`; USD cost is `0`/omitted | Rely on `max_tokens_per_run` and `max_turns` rather than `max_cost_usd` alone. |
| **`additionalDirectories`** | Unsupported (`acpterm` logs a warning and ignores `--add-dir` paths) | If Copilot blocks reading external `resource_dirs` or bundled skills, add `--add-dir <path>` to your `~/.acpterm/config.json` command string. |
| **`session/close` & `session/list`** | Supported on `1.0.125+` (`session/delete` absent) | Session listing and clean shutdown work via `session/close`. |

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

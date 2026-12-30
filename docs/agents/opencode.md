# OpenCode (`opencode`)

`opencode` is the default reference agent for `acp-factory`. It supports ACP `session/fork` (enabling parallel branched review), `plan`/`build` modes, multi-provider model routing, and works out of the box in read-only stages without a separate alias.

---

## 1. Prerequisites & Authentication

1. Install OpenCode and verify `opencode acp` is available on `PATH`:
   ```bash
   opencode --version
   ```
2. Configure your provider API keys / auth in OpenCode (note: `acp-factory` strips sensitive host env vars by default — if OpenCode reads keys from env vars rather than its own config store, allowlist them via `keep_env` in `.factory/config.toml`; see [docs/guardrails.md](../guardrails.md#allowlisting-with-keep_env)).

---

## 2. `acpterm` Configuration (`~/.acpterm/config.json`)

```json
{
  "default_agent": "opencode",
  "agents": {
    "opencode": "opencode acp"
  }
}
```

No separate read-only alias is required. For OS-level filesystem and write isolation across all stages, enable `[sandbox] backend = "bwrap"` (or `"podman"`) in your machine profile (see [`docs/sandboxing.md`](../sandboxing.md) and [ADR-0004](../adr/0004-os-sandbox-backends.md))—`acp-factory` automatically mounts `~/.local/share/opencode`, `~/.config/opencode`, and `~/.cache/opencode` RW while isolating `$HOME`, `.env`, and read-only stages (`triage`, `spec`, `review`, `retro`) at the kernel level.

> [!TIP]
> **Optional ACP permission routing (`OPENCODE_CONFIG`):** By default, OpenCode auto-allows `bash` and `read` locally without sending ACP `session/request_permission`. Under `[sandbox]`, kernel mounts already handle filesystem and read-only isolation (and you can set `[guardrails] enabled = false` in your sandbox profile). If you still want OpenCode to route commands through `factory-guardrails` (for example for token-economy nudges or `denied_commands`), point your alias at a config with `{"permission": {"*": "ask"}}` via `OPENCODE_CONFIG` and set `read_only = false` on stages that run shell commands (`review` / `refactor-review` keep `require_clean_worktree = true` so `branch_concurrency = 2` stays allowed).

---

## 3. `acp-factory` Configuration (`.factory/config.toml`)

OpenCode supports:
- **`mode = "plan"`** for read-only stages (`triage`, `spec`, `review`, `retro`, `refactor-plan`, `refactor-review`) and **`mode = "build"`** for mutating stages (`build`, `refactor-apply`).
- **Parallel branched review (`[[stages.review.branches]]` + `branch_concurrency = 2`)** via ACP `session/fork`: a short read-only prime turn loads the diff once, then forks `code-reviewer` and `security-auditor` from the warm context.
- **Cross-model review** via `provider/model` IDs (see [docs/model-selection.md](../model-selection.md)).

```toml
version = "1"

[agent]
name = "opencode"
timeout = 600

[retry]
max_attempts = 3
keep_worktree_on_failure = true

[stages.triage]
agent = "opencode"
mode = "plan"
model = "deepseek/deepseek-flash"
read_only = true
persona = "agents/triage.agent.md"
skills = ["issue-triage"]
prompt = "prompts/triage.md"
checks = ["validate-triage"]
thought_max_chars = 100

[stages.spec]
agent = "opencode"
mode = "plan"
model = "deepseek/deepseek-v4-pro"
read_only = true
persona = "agents/architect.agent.md"
skills = ["spec-writer"]
prompt = "prompts/spec.md"
checks = ["validate-spec"]

[stages.build]
agent = "opencode"
mode = "build"
model = "deepseek/deepseek-flash"
read_only = false
pre = ["uv sync --frozen", "uv run --frozen ruff check", "uv run --frozen ty check"]
persona = "agents/implementer.agent.md"
skills = ["tdd-builder"]
prompt = "prompts/build.md"
checks = ["lint", "test"]
thought_max_chars = 100

[stages.review]
agent = "opencode"
mode = "plan"
model = "deepseek/deepseek-v4-pro"
read_only = true
branch_concurrency = 2
persona = "agents/reviewer.agent.md"
prompt = "prompts/review-prime.md"
checks = []
thought_max_chars = 100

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

[stages.retro]
agent = "opencode"
mode = "plan"
model = "deepseek/deepseek-v4-pro"
read_only = true
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
checks = []
thought_max_chars = 100
```

*(Set `branch_concurrency = 1` on `[stages.review]` if you prefer sequential branch execution with full live token/tool streaming instead of the concurrent status table.)*

---

## 4. Known ACP Capabilities & Notes

| Capability | OpenCode Behavior | Notes |
| :--- | :--- | :--- |
| **`session/fork`** | Supported | Enables `[[stages.review.branches]]` with warm prompt caching. |
| **`mode` (`session/set_mode`)** | Supported (`plan`, `build`) | Pair `mode = "plan"` with `read_only = true`. |
| **`model` (`session/set_model`)** | Supported (`provider/model`) | Ideal for cross-model `build` vs. `review`. |
| **`usage_update`** | Supported | Powers live `[budget]` (`max_tokens_per_run`, `max_cost_usd`) and `acp-factory stats`. |
| **`thought_max_chars`** | Supported | Set `thought_max_chars = 100` to keep transcripts compact when using reasoning models. |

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

No separate read-only alias is required: OpenCode runs read-only inspection commands (`git diff`, `git log`, `rg`, `fd`) without tripping `acpterm`'s `read_only = true` shell gate, while `acpterm` still disables `fs/write_text_file` at the ACP handshake.

> [!IMPORTANT]
> **Routing tool permissions through `factory-guardrails`:** When no OpenCode config exists, OpenCode's built-in defaults auto-allow `bash` and `read` locally without sending ACP `session/request_permission`, which bypasses `factory-guardrails`. To enforce ACP permissions **only** for `acp-factory` without affecting your interactive `opencode` CLI sessions, save a dedicated `~/.config/opencode/factory.json`:
> ```json
> {
>   "$schema": "https://opencode.ai/config.json",
>   "permission": {
>     "*": "ask"
>   }
> }
> ```
> and point your `~/.acpterm/config.json` alias at it via `OPENCODE_CONFIG`:
> ```json
> {
>   "agents": {
>     "opencode": "env OPENCODE_CONFIG=/path/to/.config/opencode/factory.json opencode acp"
>   }
> }
> ```
> With `OPENCODE_CONFIG` set to `{"permission": {"*": "ask"}}`, use `read_only = false` + `[guardrails] enabled = true` on stages that run shell commands (`triage`, `review`, `retro`, `refactor-review`) so `factory-guardrails` evaluates every command without maintaining a shell allowlist (ADR-0002). Review stages (`review`, `refactor-review`) default to `require_clean_worktree = true`, which automatically passes `--deny-writes` to `factory-guardrails` and allows `branch_concurrency = 2` (parallel forked review branches).
> *(Or pass `OPENCODE_CONFIG_CONTENT='...'` if you also want it to override any repo-local `./opencode.json`.)* Verify enforcement with `acp-factory audit --agent opencode --live`.

> [!NOTE]
> **Audit coverage for `read_only = true` stages:** Zero-token `acp-factory audit` inspects the `OPENCODE_CONFIG` / `OPENCODE_CONFIG_CONTENT` assignments in the resolved alias command and warns when the OpenCode config asks on `bash` (`"*": "ask"`, `"bash": "ask"`, or `"bash": {"*": "ask"}`) while configured stages target `opencode` with `read_only = true`. `acp-factory audit --live` additionally warns when `git diff --stat` / `rg` are denied under `--read-only` for an agent that still has `read_only = true` stages. Both warnings recommend only the ADR-0002 / [#204](https://github.com/stephanie-w/acp-factory/issues/204) path: `read_only = false` + `[guardrails] enabled = true`, plus `require_clean_worktree = true` for stages with `branch_concurrency > 1`.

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

# Kiro CLI (`kiro`)

This guide covers running `acp-factory` with **Kiro CLI** (`kiro-cli acp`, verified on `kiro-cli 3.10.2` using the default `v3` engine).

---

## 1. Prerequisites & Authentication

1. Install Kiro CLI (`3.10.2+` recommended for the default `v3` ACP engine) and verify it is available on `PATH`:
   ```bash
   kiro-cli --version
   ```
2. Authenticate on the host machine before running factory stages (e.g. `kiro-cli login` or `kiro-cli acp --login`).

---

## 2. `acpterm` Configuration (`~/.acpterm/config.json`)

Plain `kiro-cli acp` selects the `v3` engine automatically on `3.10.2+`. Pass `--workspace-trust untrusted` to keep repository-local `.kiro/` configs isolated from `acp-factory`:

```json
{
  "default_agent": "kiro",
  "agents": {
    "kiro": "kiro-cli acp --workspace-trust untrusted"
  }
}
```

> [!TIP]
> **Why `--workspace-trust untrusted`?** (Verified on Kiro CLI `3.10.2`, `v3` engine.)
> It tells Kiro not to auto-load workspace `.kiro/agents/`, `.kiro/steering/`, workspace hooks, or workspace MCP servers, so repo-local Kiro customizations cannot conflict with `acp-factory`'s personas/skills or run untrusted workspace hooks—while `execute_bash`, `fs/read_text_file`, `fs/write_text_file`, and `session/fork` continue to work normally under `factory-guardrails`.

> [!CAUTION]
> **Do NOT pass `--trust-all-tools` (`-a`) in `~/.acpterm/config.json`.**
>
> Auto-approving tools inside Kiro bypasses ACP `session/request_permission` and prevents `acp-factory`'s `factory-guardrails` hook from evaluating shell commands.

> [!TIP]
> **CI / headless runners without `~/.acpterm/config.json`:** You can specify the command inline in `.factory/config.toml` under `[agent]`:
> ```toml
> [agent]
> name = "kiro"
> command = ["kiro-cli", "acp", "--workspace-trust", "untrusted"]
> ```

---

## 3. `acp-factory` Configuration (`.factory/config.toml`)

Key adaptations verified on **Kiro CLI `3.10.2` (`v3` engine)**:
1. **Use `read_only = false` + `[guardrails] enabled = true` on stages that run shell commands** (`triage`, `spec`, `build`, `review`, `retro`, `refactor-*`): Kiro `3.10.2` uses standard ACP `fs/read_text_file` (so file reads work in `read_only = true`), but prompts `session/request_permission` for every `execute_bash` call—including `git diff` and `rg`—which `acpterm` hard-denies under `read_only = true`. With `read_only = false` + `[guardrails] enabled = true`, `factory-guardrails` evaluates every shell call while `acpterm` enforces workspace path containment on `fs/read_text_file` and `fs/write_text_file`.
2. **Forked `review` is supported (`branch_concurrency = 1`):** Kiro `3.10.2` advertises `session/fork`, so branched `[stages.review]` works without wasting the prime turn. Keep `branch_concurrency = 1` (sequential forked branches) because `branch_concurrency > 1` requires `read_only = true`.
3. **Omit `opencode`-specific `mode` and `thought_level` fields:** Kiro `v3` advertises `vibe`, `spec`, and `quick-spec` (not `plan`/`build`) and does not expose a `thought_level` config option (`--effort` is `v2`-only).
4. **Enforce `[budget]` via `max_turns`:** Kiro `3.10.2` reports context breakdowns via proprietary `_meta.kiro.contextUsage` rather than standard ACP `usage_update`, so `max_tokens_per_run` and `max_cost_usd` will not trip.
5. **Pin an explicit `model` on `[stages.spec]` (avoid `auto`):** When `model` is omitted, Kiro uses its `auto` model router, which can route `spec` to a weaker model (leading to hallucinated module/schema names and noisy exploration that cascade into `build` and `review`). Inspect available model IDs with `acpterm -a kiro models list` and pin a strong reasoning model explicitly on `[stages.spec]` (and `[stages.refactor-plan]` if used).

```toml
version = "1"

[agent]
name = "kiro"
timeout = 600

[guardrails]
enabled = true

[retry]
max_attempts = 3
keep_worktree_on_failure = true

[stages.triage]
agent = "kiro"
read_only = false
persona = "agents/triage.agent.md"
skills = ["issue-triage"]
prompt = "prompts/triage.md"
checks = ["validate-triage"]

[stages.spec]
agent = "kiro"
# model = "<strong-reasoning-model-id>"  # Pin explicitly via `acpterm -a kiro models list`; avoid Kiro's default `auto` router on spec
read_only = false
persona = "agents/architect.agent.md"
skills = ["spec-writer"]
prompt = "prompts/spec.md"
checks = ["validate-spec"]

[stages.build]
agent = "kiro"
read_only = false
pre = ["uv sync --frozen", "uv run --frozen ruff check", "uv run --frozen ty check"]
persona = "agents/implementer.agent.md"
skills = ["tdd-builder"]
prompt = "prompts/build.md"
checks = ["lint", "test"]

[stages.review]
agent = "kiro"
read_only = false
branch_concurrency = 1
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

[stages.retro]
agent = "kiro"
read_only = false
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
checks = []

[budget]
max_turns = 7
```

---

## 4. Known ACP Capabilities & Notes (`kiro-cli 3.10.2`, `v3` Engine)

| Capability | Kiro CLI `3.10.2` Behavior | Notes |
| :--- | :--- | :--- |
| **`session/fork`** | Supported (`sessionCapabilities.fork`) | Branched `[stages.review]` works with `branch_concurrency = 1` (sequential forked branches when `read_only = false`). Older `2.x` builds lack `session/fork` and should use unbranched review. |
| **`session/list` / `close` / `delete`** | Supported | Returns clean short session titles and closes cleanly on shutdown. |
| **File reads (`fs/read_text_file`)** | Uses standard ACP `fs/read_text_file` | Contained to workspace + `additionalDirectories` by `acpterm`; works in both `read_only = true` and `read_only = false`. |
| **Read-only shell checks** | Prompts `session/request_permission` for every `execute_bash` call (`git diff`, `rg`, `uv`, etc.) | Use `read_only = false` + `[guardrails] enabled = true` on stages that need git/search/test shell commands. |
| **`mode`** | Uses `vibe`, `spec`, `quick-spec` (not `plan`/`build`) | Omit `mode` unless explicitly targeting a Kiro mode ID. |
| **`thought_level`** | Not advertised on `v3` (`--effort` is `v2`-only) | Omit `thought_level` on Kiro stages. |
| **`model` (`auto` default)** | Omitting `model` delegates to Kiro's `auto` router | Pin an explicit strong reasoning model on `[stages.spec]` (check IDs with `acpterm -a kiro models list`); do not run `spec` in `auto` mode. |
| **`usage_update` / `[budget]`** | Emits `_meta.kiro.contextUsage` instead of standard ACP `usage_update` | Rely on `max_turns` for `[budget]` enforcement. |
| **`additionalDirectories`** | Unsupported (`acpterm` logs a warning and ignores `--add-dir` paths) | Kiro `v3` auto-discovers `AGENTS.md` and `.agents/skills/*/SKILL.md` inside the workspace. |
| **Built-in tool filtering & isolation** | No `--excluded-tools` / `--available-tools` CLI flag on `kiro-cli acp` (`--agent` is `v2`-only); `--workspace-trust untrusted` blocks workspace `.kiro/` configs/hooks/MCPs | Use `--workspace-trust untrusted` for workspace isolation; Kiro `v3` honors `acp-factory`'s prompt guardrails against `disclose_context`/`invoke_sub_agent` and recovers cleanly from `factory-guardrails` nudges without aborting the turn. |

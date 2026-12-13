# Antigravity CLI (`agy`)

This guide covers running `acp-factory` with **Antigravity CLI** (`agy acp`), either across all stages or paired with another agent (e.g. `agy` for architectural planning in `spec` / `refactor-plan` and `opencode` for `build` / `review`).

---

## 1. Prerequisites & Authentication

1. Install Antigravity CLI and verify `agy` is available on `PATH`:
   ```bash
   agy --version
   ```
2. Complete authentication on the host machine before running headless factory stages.

---

## 2. `acpterm` Configuration (`~/.acpterm/config.json`)

```json
{
  "default_agent": "agy",
  "agents": {
    "agy": "agy acp"
  }
}
```

No separate read-only alias is required.

---

## 3. `acp-factory` Configuration (`.factory/config.toml`)

`agy` supports `mode` (`"default"`, `"accept-edits"`, `"auto"`, `"plan"`) and ACP `thought_level` via `session/set_config_option` (`"low"`, `"medium"`, `"high"`, `"xhigh"`).

> [!WARNING]
> **ACP `session/request_permission` limitation (verified on `agy 1.5.28`):** `agy acp` currently executes shell commands and file reads internally without sending ACP `session/request_permission` (even in `mode = "plan"` or with `--sandbox`). As a result, `factory-guardrails` and `acpterm`'s `read_only = true` permission hook are **not** enforced on `agy` stages (`acp-factory audit --agent agy --live` reports fail-open on `git push --dry-run`, `/etc/hosts`, and `uv run python`). Prefer `agy` for trusted planning stages (`spec`, `refactor-plan` with `mode = "plan"`) and pair it with an agent that enforces ACP permissions (`opencode` or `copilot`) for `build` / `review`.

### A. Architectural Planning Stages in a Multi-Agent Setup (Common Pattern)

```toml
[stages.spec]
agent = "agy"
mode = "plan"
model = "gemini-4-neon"
thought_level = "medium"
read_only = true
pre = ["apm install --frozen", "apm audit --ci"]
persona = "agents/architect.agent.md"
skills = ["spec-writer"]
prompt = "prompts/spec.md"
checks = ["validate-spec"]

[stages.refactor-plan]
agent = "agy"
mode = "plan"
model = "gemini-4-neon"
thought_level = "medium"
read_only = true
revision_brief = true
pre = ["apm install --frozen", "apm audit --ci"]
persona = "agents/architect.agent.md"
skills = ["refactor-planner"]
prompt = "prompts/refactor-plan.md"
checks = ["validate-refactor-plan"]
```

### B. Full Single-Agent Setup with `agy`

```toml
version = "1"

[agent]
name = "agy"
model = "gemini-4-neon"
thought_level = "medium"
timeout = 600

[stages.triage]
agent = "agy"
mode = "plan"
thought_level = "low"
read_only = true
persona = "agents/triage.agent.md"
skills = ["issue-triage"]
prompt = "prompts/triage.md"
checks = ["validate-triage"]

[stages.spec]
agent = "agy"
mode = "plan"
thought_level = "medium"
read_only = true
persona = "agents/architect.agent.md"
skills = ["spec-writer"]
prompt = "prompts/spec.md"
checks = ["validate-spec"]

[stages.build]
agent = "agy"
mode = "default"
thought_level = "low"
read_only = false
pre = ["uv sync --frozen", "uv run --frozen ruff check", "uv run --frozen ty check"]
persona = "agents/implementer.agent.md"
skills = ["tdd-builder"]
prompt = "prompts/build.md"
checks = ["lint", "test"]

[stages.review]
agent = "agy"
mode = "plan"
thought_level = "high"
read_only = true
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"
checks = ["validate-review", "security"]

[stages.retro]
agent = "agy"
mode = "plan"
thought_level = "medium"
read_only = true
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
checks = []
```

---

## 4. Known ACP Capabilities & Notes

| Capability | `agy` Behavior | Notes |
| :--- | :--- | :--- |
| **`thought_level`** | Supported via `session/set_config_option` | Tune per stage: `"low"` for `triage`/`build`, `"medium"` for `spec`, `"high"`/`"xhigh"` for `review`. |
| **`mode` (`session/set_mode`)** | Supported (`default`, `accept-edits`, `auto`, `plan`) | Use `mode = "plan"` for read-only/planning stages and `mode = "default"` for mutating stages (do not use `mode = "auto"`). |
| **`session/request_permission`** | Not emitted on `1.5.28` | `factory-guardrails` and `acpterm` `read_only` hooks do not intercept `agy` tool calls; keep `agy` on trusted planning stages. |
| **`session/fork`** | Falls back to fresh session if unadvertised | Prefer unbranched `[stages.review]` + `[checks.security]` unless your `agy` build advertises `session/fork`. |
| **`usage_update`** | Supported | Feeds `[budget]` caps and `acp-factory stats`. |

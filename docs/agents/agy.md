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

`agy` supports `mode` (`"plan"` / `"build"`) and ACP `thought_level` via `session/set_config_option` (e.g. `"low"`, `"medium"`, `"high"`).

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
mode = "build"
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
| **`thought_level`** | Supported via `session/set_config_option` | Tune per stage: `"low"` for `triage`/`build`, `"medium"` for `spec`, `"high"` for `review`. |
| **`mode` (`session/set_mode`)** | Supported (`plan`, `build`) | Pair `mode = "plan"` with `read_only = true`. |
| **`session/fork`** | Falls back to fresh session if unadvertised | Prefer unbranched `[stages.review]` + `[checks.security]` unless your `agy` build advertises `session/fork`. |
| **`usage_update`** | Supported | Feeds `[budget]` caps and `acp-factory stats`. |

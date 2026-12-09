# Kiro CLI (`kiro`)

This guide covers running `acp-factory` with **Kiro CLI** (`kiro-cli acp`).

---

## 1. Prerequisites & Authentication

1. Install Kiro CLI and verify `kiro-cli` is available on `PATH`:
   ```bash
   kiro-cli --version
   ```
2. Authenticate on the host machine before running factory stages.

---

## 2. `acpterm` Configuration (`~/.acpterm/config.json`)

```json
{
  "default_agent": "kiro",
  "agents": {
    "kiro": "kiro-cli acp"
  }
}
```

> [!TIP]
> **CI / headless runners without `~/.acpterm/config.json`:** You can specify the command inline in `.factory/config.toml` under `[agent]`:
> ```toml
> [agent]
> name = "kiro"
> command = ["kiro-cli", "acp"]
> ```

---

## 3. `acp-factory` Configuration (`.factory/config.toml`)

Omit `opencode`-specific `mode` values unless you have verified the exact mode IDs advertised by your `kiro-cli` build, and use unbranched `[stages.review]` + `[checks.security]` unless your build advertises `session/fork`:

```toml
version = "1"

[agent]
name = "kiro"
timeout = 600

[retry]
max_attempts = 3
keep_worktree_on_failure = true

[stages.triage]
agent = "kiro"
read_only = true
persona = "agents/triage.agent.md"
skills = ["issue-triage"]
prompt = "prompts/triage.md"
checks = ["validate-triage"]

[stages.spec]
agent = "kiro"
read_only = true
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
read_only = true
persona = "agents/reviewer.agent.md"
skills = ["code-reviewer"]
prompt = "prompts/review.md"
checks = ["validate-review", "security"]

[stages.retro]
agent = "kiro"
read_only = true
persona = "agents/architect.agent.md"
skills = ["retro"]
prompt = "prompts/retro.md"
checks = []
```

---

## 4. Known ACP Capabilities & Notes

| Capability | Kiro CLI Behavior | Notes |
| :--- | :--- | :--- |
| **`session/fork`** | Falls back to fresh session if unadvertised | Use unbranched `[stages.review]` + `[checks.security]` to avoid wasted prime turns. |
| **`mode` / `thought_level`** | Agent/version-dependent | Unsupported options warn and continue; omit unless advertised by your `kiro-cli` version. |
| **Read-only shell checks** | Governed by `acpterm` `read_only = true` | If your `kiro-cli` build sends `session/request_permission(kind="execute")` for read-only shell commands like `git diff`, see the read-only alias pattern in [`copilot.md`](copilot.md). |

# ACP Agent Guides

`acp-factory` talks to coding agents through `acpterm` over the **Agent Client Protocol (ACP)**. While any ACP-compliant CLI works, agents differ in read-only shell behavior, `session/fork` support, mode names, and reasoning-effort options.

Each guide below covers both **`~/.acpterm/config.json`** (host-level command registry) and **`.factory/config.toml`** (repository-level stage config).

---

## Capability & Configuration Matrix

| Agent | Guide | `acpterm` Command | Read-Only Alias Needed? | `session/fork` (Parallel Review) | `mode` (`plan`/`build`) | `thought_level` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **OpenCode** | [`opencode.md`](opencode.md) | `opencode acp` | No | Yes | Yes (`plan` / `build`) | Model/provider-dependent |
| **GitHub Copilot** | [`copilot.md`](copilot.md) | `copilot --acp` | **Yes** (`copilot-ro`) | No (use unbranched review) | No (omit `mode`) | Version-dependent (`--effort` fallback) |
| **Antigravity (`agy`)** | [`agy.md`](agy.md) | `agy acp` | No | Fallback to fresh session | Yes (`plan` / `build`) | Yes (`low` / `medium` / `high`) |
| **Kiro CLI** | [`kiro.md`](kiro.md) | `kiro-cli acp` | No | Fallback to fresh session | Agent-defined (omit by default) | Agent-defined |

---

## How `~/.acpterm/config.json` Works

`acpterm` reads `~/.acpterm/config.json` on the host machine. Every entry under `"agents"` maps an alias name to a **command string** (parsed with `shlex.split`, not an object):

```json
{
  "default_agent": "opencode",
  "agents": {
    "opencode": "opencode acp",
    "agy": "agy acp",
    "kiro": "kiro-cli acp",
    "copilot": "copilot --acp",
    "copilot-ro": "copilot --acp --allow-tool 'shell(git diff:*)' --allow-tool 'shell(git log:*)' --allow-tool 'shell(git status:*)' --allow-tool 'shell(git show:*)' --allow-tool 'shell(rg:*)' --allow-tool 'shell(fd:*)' --allow-tool 'shell(jq:*)' --allow-tool 'shell(gh issue list:*)' --allow-tool 'shell(gh issue view:*)' --allow-tool 'shell(gh pr list:*)' --allow-tool 'shell(gh pr view:*)' --allow-tool 'shell(gh pr diff:*)'"
  }
}
```

> [!TIP]
> **CI / ephemeral runners without `~/.acpterm/config.json`:** You can bypass the user-level registry by setting `command = ["opencode", "acp"]` (or `["copilot", "--acp"]`, `["kiro-cli", "acp"]`) directly under `[agent]` or `[stages.<name>]` in `.factory/config.toml`.

---

## Mixing Multiple Agents Across Stages

You can assign a different agent to each stage in `.factory/config.toml` — for example, using `agy` for architectural planning (`spec`, `refactor-plan`) and `opencode` for fast implementation (`build`) and parallel review (`review`):

```toml
[agent]
name = "opencode"
timeout = 600

[stages.spec]
agent = "agy"
mode = "plan"
model = "gemini-4-neon"
thought_level = "medium"
read_only = true

[stages.build]
agent = "opencode"
mode = "build"
model = "deepseek/deepseek-flash"
read_only = false

[stages.review]
agent = "opencode"
mode = "plan"
model = "deepseek/deepseek-v4-pro"
read_only = true
branch_concurrency = 2
```

See also:
- [Configuration Guide (`docs/configuration.md`)](../configuration.md) — full `.factory/config.toml` reference and check recipes.
- [Model Selection Guide (`docs/model-selection.md`)](../model-selection.md) — cognitive postures and cross-model review strategy.
- [Security & Execution Guardrails (`docs/guardrails.md`)](../guardrails.md) — permission hooks, env isolation, and integrity checks.

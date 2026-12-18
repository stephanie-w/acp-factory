# ACP Agent Guides

`acp-factory` talks to coding agents through `acpterm` over the **Agent Client Protocol (ACP)**. While any ACP-compliant CLI works, agents differ in read-only shell behavior, `session/fork` support, mode names, and reasoning-effort options.

Each guide below covers both **`~/.acpterm/config.json`** (host-level command registry) and **`.factory/config.toml`** (repository-level stage config).

---

## Capability & Configuration Matrix

| Agent | Guide | `acpterm` Command | Read-Only Alias Needed? | `session/fork` (Parallel Review) | `mode` (`plan`/`build`) | `thought_level` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **OpenCode** | [`opencode.md`](opencode.md) | `opencode acp` | No | Yes | Yes (`plan` / `build`) | Model/provider-dependent |
| **GitHub Copilot** | [`copilot.md`](copilot.md) | `copilot --acp` | No (use `read_only = false` + guardrails for shell/inspection stages) | No (use unbranched review) | No (omit `mode`) | Yes (via `category`) |
| **Antigravity (`agy`)** | [`agy.md`](agy.md) | `agy acp` | No | Fallback to fresh session | Yes (`plan` / `build`) | Yes (`low` / `medium` / `high`) |
| **Kiro CLI** | [`kiro.md`](kiro.md) | `kiro-cli acp` | No (use `read_only = false` + guardrails for shell stages) | Yes (`3.10.2+`, `branch_concurrency = 1`) | No (`vibe` / `spec`; omit `mode`) | No (`v3`; `--effort` is `v2`-only) |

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
    "copilot": "copilot --acp"
  }
}
```

> [!TIP]
> **CI / ephemeral runners without `~/.acpterm/config.json`:** You can bypass the user-level registry by setting `command = ["opencode", "acp"]` (or `["copilot", "--acp"]`, `["kiro-cli", "acp"]`) directly under `[agent]` or `[stages.<name>]` in `.factory/config.toml`.

---

## Scaffolding Agent-Aware Configs with `acp-factory init`

`acp-factory init` can generate a `.factory/config.toml` tailored to a single agent or a multi-agent setup:

```bash
# Single agent (built-in profiles: opencode, copilot, agy, kiro; or a custom name)
acp-factory init --agent copilot

# Mix agents across stages (repeatable --stage-agent <stage>=<agent>)
acp-factory init --agent opencode --stage-agent spec=agy --stage-agent review=copilot
```

`--agent` applies that agent's profile defaults (review branching, `mode`, `thought_level`, and `read_only = false` + guardrails). `--stage-agent` overrides individual stages from `triage`, `spec`, `build`, `review`, `retro`, `refactor-plan`, `refactor-apply`, and `refactor-review`; unknown custom agent names fall back to safe minimal defaults (no `mode`, no `thought_level`, unbranched review). After writing the config, `init` inspects `~/.acpterm/config.json` read-only and prints a copy-pasteable `"agents"` JSON snippet for any referenced agent that is not configured yet.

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
- [New Agent Onboarding & Audit Checklist (`docs/agents/onboarding-audit.md`)](onboarding-audit.md) — quota-conscious protocol, permission, and guardrail verification playbook for onboarding new ACP agents.
- [Configuration Guide (`docs/configuration.md`)](../configuration.md) — full `.factory/config.toml` reference and check recipes.
- [Model Selection Guide (`docs/model-selection.md`)](../model-selection.md) — cognitive postures and cross-model review strategy.
- [Security & Execution Guardrails (`docs/guardrails.md`)](../guardrails.md) — permission hooks, env isolation, and integrity checks.

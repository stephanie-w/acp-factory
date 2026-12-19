# Roadmap & Strategic Proposals

High-leverage engineering proposals to evolve `acp-factory` from a single-operator orchestrator into a portable, sandboxed, self-benchmarking autonomous software factory.

Proposals here are directional; empirical hypotheses live in [`docs/experimentations.md`](experimentations.md), and settled architectural decisions are recorded in [`docs/adr/`](adr/README.md).

---

## Summary & Suggested Order

| Priority | Proposal | Status | Primary Payoff | Related |
| :--- | :--- | :--- | :--- | :--- |
| **P1** | [1. Agent & Environment Profiles + Harness Audit Rules](#1-agent--environment-profiles--harness-audit-rules) | `In Progress` *(profiles, agent-aware `init`, and Copilot `permissions-config.json` audit shipped; [#234](https://github.com/stephanie-w/acp-factory/issues/234) closes P1)* | Eliminates multi-environment config drift (`opencode` / `copilot` / `kiro` / `agy`) | [`docs/agents/`](agents/README.md), [`docs/configuration.md`](configuration.md) |
| **P2** | [2. Low-Latency Guardrails & OS-Level Sandboxing](#2-low-latency-guardrails--os-level-sandboxing) | `Planned` | Cuts ~1.4s/call hook tax and enforces kernel-level `read_only` isolation | [ADR-0002](adr/0002-no-userspace-read-only-shell-allowlist.md), [`docs/guardrails.md`](guardrails.md) |
| **P3** | [3. Codebase Navigation & Cross-Stage Handoff](#3-codebase-navigation--cross-stage-handoff) | `In Progress` *(`context_commands` shipped)* | Reduces exploration token burn on large repositories | [`docs/token-economy.md`](token-economy.md) |
| **P4** | [4. Optional Per-Stage MCP Servers](#4-optional-per-stage-mcp-servers) | `Proposed` | Enables reliable ad-hoc mid-turn tool use (e.g., `code-indexer server`, Context7) in unconstrained environments | [`docs/acp-schema.json`](acp-schema.json), [EXP-002](experimentations.md#exp-002-cli-code-indexer-skill-for-token-efficient-exploration) |
| **P5** | [5. Unattended Fleet Resilience](#5-unattended-fleet-resilience) | `Planned` | Enables reliable overnight/unattended runs with resume & quota fallback | [`docs/fleet-orchestration.md`](fleet-orchestration.md), [`docs/scheduling.md`](scheduling.md) |
| **P6** | [6. Lightweight A/B Stats Comparison Helper](#6-lightweight-ab-stats-comparison-helper) | `Low Priority` | Optional standalone script to diff `acp-factory stats --json` across `--profile` runs without adding core framework code | [`docs/experimentations.md`](experimentations.md), [`docs/transcript-inspection.md`](transcript-inspection.md) |

---

## 1. Agent & Environment Profiles + Harness Audit Rules

### Problem
Moving between environments (e.g., personal `opencode`/`agy`, work `copilot`/`kiro`, and headless CI) currently requires maintaining separate `.factory/config.toml` copies and manually remembering per-agent `~/.acpterm/config.json` flags (`--excluded-tools`, `--workspace-trust`, isolated `COPILOT_HOME`, `read_only`, `branch_concurrency`, `mode`).

### Proposed Direction
- **Named config overlays / profiles (`Shipped` — [#231](https://github.com/stephanie-w/acp-factory/issues/231) / [#233](https://github.com/stephanie-w/acp-factory/pull/233)):** Thin agent/environment overlays (`--profile <name>`, `FACTORY_PROFILE`, `default_profile`) merging `[agent]`, `[stage_defaults]`, `[stages.*]`, `[budget]`, `[retry]`, and `[guardrails]` on top of an agent-agnostic `.factory/config.toml`, paired with agent-aware `acp-factory init --agent` / `--stage-agent` ([#232](https://github.com/stephanie-w/acp-factory/pull/232)).
- **Proactive harness checks in `acp-factory audit`:** Extend zero-token `audit` to warn on known harness footguns before any LLM tokens are spent:
  - [x] Saved interactive Copilot `write`/`commands` approvals in `$COPILOT_HOME/permissions-config.json` that silently bypass `factory-guardrails` ([#227](https://github.com/stephanie-w/acp-factory/pull/227)).
  - [ ] Copilot alias missing `--excluded-tools skill task glob --no-ask-user` ([`docs/agents/copilot.md`](agents/copilot.md), [#234](https://github.com/stephanie-w/acp-factory/issues/234)).
  - [ ] Kiro `v3` alias missing `--workspace-trust untrusted` ([`docs/agents/kiro.md`](agents/kiro.md), [#234](https://github.com/stephanie-w/acp-factory/issues/234)).

---

## 2. Low-Latency Guardrails & OS-Level Sandboxing

### Problem
1. **Per-call hook latency:** `factory-guardrails` currently spawns a fresh Python process (`python -m acp_factory.runner.guardrails`) on every permissioned shell call (~1.4s/call on Copilot/Kiro, adding ~15–25s per turn).
2. **Userspace-only enforcement gaps:** Agents that skip ACP `session/request_permission` (such as `agy` or workspace-local built-in tools like Copilot's `glob`) cannot be contained by userspace permission hooks alone, and `branch_concurrency > 1` remains constrained when `read_only = false`.

### Proposed Direction
- **In-process / persistent guardrail evaluation:** Evaluate `evaluate_permission_request` in-process (when `acpterm` supports callable permission hooks) or via a single long-lived helper process per run to eliminate Python startup overhead on every tool call.
- **First-class OS sandbox wrapper:** Support wrapping spawned ACP agents in a kernel-level sandbox (`bwrap` on Linux, container/Seatbelt, or native Copilot `--sandbox` / Kiro `3.11.1+` ACP sandbox settings) with:
  - Read-only workspace mounts for `triage`, `spec`, `review`, `refactor-plan`, and `refactor-review`,
  - Workspace-only read-write mounts for `build` and `refactor-apply`,
  - Unmounted/inaccessible `.env` and `runs_dir` outside `retro`.

---

## 3. Codebase Navigation & Cross-Stage Handoff

### Problem
On large work repositories, a disproportionate share of tokens is spent re-exploring the same files across `triage`, `spec`, `build`, and `review`—especially when agents read 1,000+ line modules just to locate relevant classes or entrypoints.

### Proposed Direction
- **Deterministic Turn-0 pre-injection (`Shipped` — [#230](https://github.com/stephanie-w/acp-factory/issues/230), [EXP-003](experimentations.md#exp-003-deterministic-turn-1-outline-pre-injection-context_commands)):** Stage `context_commands` (including diff-touched `code-indexer outline` skeletons in review stages) inject bounded repository context before Turn 1 with zero MCP/daemon overhead.
- **Structured cross-stage context handoff (`Planned`):** Carry stable symbol anchors (`path/to/file` + `Class.method` / `function_name`, avoiding brittle line numbers that drift across parallel PRs), touched-symbol maps, and key invariants from `triage` → `spec` → `build` → `review` so downstream stages jump directly to the relevant symbols instead of re-scanning whole modules.

---

## 4. Optional Per-Stage MCP Servers

### Problem
`context_commands` ([#230](https://github.com/stephanie-w/acp-factory/issues/230)) solves deterministic Turn-0 injection for *known* files (such as diff-touched outlines in `review`), but [EXP-002](experimentations.md#exp-002-cli-code-indexer-skill-for-token-efficient-exploration) showed that passive CLI skills cannot reliably steer frontier models away from native `read`/`grep`/`glob` for *ad-hoc* mid-turn lookups (`search`, `get_source`, `find-imports`, external docs).

### Proposed Direction
- **Opt-in ACP `mcpServers` wiring:** Allow stages (or profiles) in unconstrained/home environments to declare optional `mcp_servers` passed through ACP `NewSessionRequest.mcpServers` (`McpServerStdio`, `McpServerHttp`, `McpServerSse`), while keeping locked-down work profiles 100% MCP-free.
- **Zero-token capability probing:** Extend `acp-factory audit` to report `McpCapabilities` per agent and warn when a configured transport is unsupported by the target ACP agent.
- **Guardrail & token discipline:** Keep MCP strictly per-stage opt-in (to avoid paying tool-schema token tax on every stage), require read-only MCP servers on inspection stages (`spec`, `review`) since MCP tool calls bypass shell-command guardrails, and A/B benchmark net token ROI before adopting by default.

---

## 5. Unattended Fleet Resilience

### Problem
Interrupted, rate-limited, or timed-out runs currently require manual intervention or full stage restarts. (Persisting partial artifacts on `KeyboardInterrupt`/`CancelledError` via `#228` gives visibility, but does not yet recover progress.)

### Proposed Direction
- **Quota & rate-limit aware fallback:** Detect provider throttling or quota exhaustion and either back off cleanly or fall back to a configured secondary model/agent instead of burning retry attempts.
- **Worktree & session resume:** Allow resuming an interrupted or timed-out `build` / `refactor-apply` stage from its preserved `.worktrees/issue-<id>` state (and ACP `session/load` when supported) rather than discarding partial edits.
- **Fleet daily budget caps:** Add aggregate per-day / per-fleet token and cost ceilings for unattended scheduled runs ([`docs/scheduling.md`](scheduling.md)).

---

## 6. Lightweight A/B Stats Comparison Helper

### Problem
When running occasional experiments ([`docs/experimentations.md`](experimentations.md)) across `--profile`s, model swaps, or CLI upgrades (`copilot 1.0.x`, `kiro 3.11.x`), aggregating `acp-factory stats <run-id> --json` into a Markdown table is currently manual. However, a full benchmark framework or synthetic fixture suite inside `src/acp_factory/` is unnecessary overhead given that `--profile`, `FACTORY_RUNS_DIR`, and `stats --json` already exist and real tickets give better signal.

### Proposed Direction
- **Standalone stats-diff script (outside core `src/acp_factory/`):** If manual aggregation becomes tedious, add a small (~50-line) helper script (e.g. `scripts/ab_report.py`) that takes baseline vs. variant `run_id`s, reads `acp-factory stats <run-id> --json`, and prints a ready-to-paste Markdown delta table (pass rate, retries, `inputTokens`/`outputTokens`/`cachedReadTokens`/`totalTokens`, USD cost, tool calls, guardrail denials, duration).

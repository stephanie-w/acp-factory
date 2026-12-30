# Roadmap & Strategic Proposals

High-leverage engineering proposals to evolve `acp-factory` from a single-operator orchestrator into a portable, sandboxed, self-benchmarking autonomous software factory.

Proposals here are directional; empirical hypotheses live in [`docs/experimentations.md`](experimentations.md), and settled architectural decisions are recorded in [`docs/adr/`](adr/README.md).

---

## Summary & Suggested Order

| Priority | Proposal | Status | Primary Payoff | Related |
| :--- | :--- | :--- | :--- | :--- |
| **P1** | [1. Agent & Environment Profiles + Harness Audit Rules](#1-agent--environment-profiles--harness-audit-rules) | `In Progress` *(profiles and agent-aware `init` shipped; [#234](https://github.com/stephanie-w/acp-factory/issues/234) closes P1)* | Eliminates multi-environment config drift (`opencode` / `copilot` / `kiro` / `agy`) | [`docs/agents/`](agents/README.md), [`docs/configuration.md`](configuration.md) |
| **P2** | [2. Rate-Limit & Quota Resilience](#2-rate-limit--quota-resilience) | `Done` *([#235](https://github.com/stephanie-w/acp-factory/issues/235))* | Fails fast on 429/quota errors without corrupting issue labels into `factory:needs-human` | [`docs/fleet-orchestration.md`](fleet-orchestration.md), [`docs/scheduling.md`](scheduling.md) |
| **P3** | [3. OS Sandboxing (`bwrap` & `podman`) & Pruned Guardrails](#3-os-sandboxing-bwrap--podman--pruned-guardrails) | `Done` *([ADR-0004](adr/0004-os-sandbox-backends.md), #282, #283, #284)* | Kernel-enforced mount/PID isolation across all ACP agents; pruned userspace FS guardrails | [ADR-0004](adr/0004-os-sandbox-backends.md), [`docs/sandboxing.md`](sandboxing.md) |
| **P4** | [4. Optional Per-Stage MCP Servers](#4-optional-per-stage-mcp-servers) | `Proposed` | Thin ACP `mcpServers` pass-through for reliable ad-hoc mid-turn tool use in unconstrained environments | [`docs/acp-schema.json`](acp-schema.json), [EXP-002](experimentations.md#exp-002-cli-code-indexer-skill-for-token-efficient-exploration) |
| **P5** | [5. Lightweight A/B Stats Comparison Helper](#5-lightweight-ab-stats-comparison-helper) | `Low Priority` *(workflow covered by `factory-experiment` skill)* | Optional standalone script to diff `acp-factory stats --json` across `--profile` runs without adding core code | [`docs/experimentations.md`](experimentations.md), [`docs/transcript-inspection.md`](transcript-inspection.md) |
| **Done** | Codebase Navigation (`context_commands`) | `Done` *([#230](https://github.com/stephanie-w/acp-factory/issues/230), [EXP-003](experimentations.md#exp-003-deterministic-turn-1-outline-pre-injection-context_commands))* | Deterministic Turn-0 repository context & diff-touched outlines with zero MCP overhead | [`docs/configuration.md`](configuration.md), [`docs/token-economy.md`](token-economy.md) |

---

## 1. Agent & Environment Profiles + Harness Audit Rules

### Problem
Moving between environments (e.g., personal `opencode`/`agy`, work `copilot`/`kiro`, and headless CI) currently requires maintaining separate `.factory/config.toml` copies and manually remembering per-agent `~/.acpterm/config.json` flags (`--excluded-tools`, `--workspace-trust`, `read_only`, `branch_concurrency`, `mode`).

### Proposed Direction
- **Named config overlays / profiles (`Shipped` — [#231](https://github.com/stephanie-w/acp-factory/issues/231) / [#233](https://github.com/stephanie-w/acp-factory/pull/233)):** Thin agent/environment overlays (`--profile <name>`, `FACTORY_PROFILE`, `default_profile`) merging `[agent]`, `[stage_defaults]`, `[stages.*]`, `[budget]`, `[retry]`, `[guardrails]`, and `[sandbox]` on top of an agent-agnostic `.factory/config.toml`, paired with agent-aware `acp-factory init --agent` / `--stage-agent` ([#232](https://github.com/stephanie-w/acp-factory/pull/232)).
- **Proactive harness checks in `acp-factory audit`:** Extend zero-token `audit` to warn on known harness footguns before any LLM tokens are spent:
  - [ ] Copilot alias missing `--excluded-tools skill task glob --no-ask-user` ([`docs/agents/copilot.md`](agents/copilot.md), [#234](https://github.com/stephanie-w/acp-factory/issues/234)).
  - [ ] Kiro `v3` alias missing `--workspace-trust untrusted` ([`docs/agents/kiro.md`](agents/kiro.md), [#234](https://github.com/stephanie-w/acp-factory/issues/234)).

---

## 2. Rate-Limit & Quota Resilience

### Problem
When a provider rate limit (HTTP 429) or hard quota cap hits, `acp-factory` currently retries without backoff, unconditionally flips the issue label to `factory:needs-human` (without writing the reason into the issue body), and in fleet mode keeps advancing across other repos—potentially kicking multiple healthy tickets to `factory:needs-human`.

### Proposed Direction ([#235](https://github.com/stephanie-w/acp-factory/issues/235))
- **Distinguish transient 429 vs. hard quota exhaustion:** Classify provider throttling and quota errors cleanly on `FactoryRunOutcome`.
- **Fail fast without corrupting labels:** Never transition an issue to `factory:needs-human` on rate-limit/quota errors—leave its current `factory:*` label intact for the next run, abort remaining retries on hard quota exhaustion, and stop the current `next --fleet` pass early so other repos aren't hit. *(Worktree reuse is already handled in place by `WorktreeManager`, and spend stays bounded via per-run `[budget]` + `acp-factory next -n <N>`.)*
- **Optional explicit fallback:** Only switch to a secondary profile/agent if explicitly configured.

---

## 3. OS Sandboxing (`bwrap` & `podman`) & Pruned Guardrails

*Completed in [ADR-0004](adr/0004-os-sandbox-backends.md), #282, #283, and #284.*

Instead of relying on fragmented agent-native `--sandbox` flags (which break behind corporate WSL proxies due to `slirp4netns`) or maintaining thousands of lines of userspace filesystem-containment regexes, `acp-factory` wraps spawned ACP agents directly in pluggable OS sandboxes (`[sandbox]` `bwrap` or `podman`) with stage-driven RO/RW mounts, `--tmpfs $HOME`, and `network = "host"`. Userspace FS containment and unsandboxed agent-quirk forensics have been pruned, and operators using `[sandbox]` can optionally disable `[guardrails]` (`enabled = false`) for zero hook latency.

---

## 4. Optional Per-Stage MCP Servers

### Problem
`context_commands` ([#230](https://github.com/stephanie-w/acp-factory/issues/230)) solves deterministic Turn-0 injection for *known* files (such as diff-touched outlines in `review`), but [EXP-002](experimentations.md#exp-002-cli-code-indexer-skill-for-token-efficient-exploration) showed that passive CLI skills cannot reliably steer frontier models away from native `read`/`grep`/`glob` for *ad-hoc* mid-turn lookups (`search`, `get_source`, `find-imports`, external docs).

### Proposed Direction
- **Thin opt-in ACP `mcpServers` pass-through:** Allow stages (or profiles) in unconstrained/home environments to declare optional `mcp_servers` passed directly through ACP `NewSessionRequest.mcpServers` (`McpServerStdio`, `McpServerHttp`, `McpServerSse`), while keeping locked-down work profiles 100% MCP-free. Keep `acp-factory` out of MCP process supervision or custom tool-call proxying.
- **Zero-token capability probing:** Extend `acp-factory audit` to report `McpCapabilities` per agent and warn when a configured transport is unsupported by the target ACP agent.
- **Guardrail & token discipline:** Keep MCP strictly per-stage opt-in (to avoid paying tool-schema token tax on every stage), require read-only MCP servers on inspection stages (`spec`, `review`) since MCP tool calls bypass shell-command guardrails, and verify net token ROI before adopting by default.

---

## 5. Lightweight A/B Stats Comparison Helper

### Problem
When running occasional experiments ([`docs/experimentations.md`](experimentations.md)) across `--profile`s, model swaps, or CLI upgrades (`copilot 1.0.x`, `kiro 3.11.x`), aggregating `acp-factory stats <run-id> --json` into a Markdown table is currently manual. However, a full benchmark framework or synthetic fixture suite inside `src/acp_factory/` is unnecessary overhead given that `--profile`, `FACTORY_RUNS_DIR`, and `stats --json` already exist and real tickets give better signal.

### Proposed Direction
- **Standalone stats-diff script (outside core `src/acp_factory/`):** If manual aggregation becomes tedious, add a small (~50-line) helper script (e.g. `scripts/ab_report.py`) that takes baseline vs. variant `run_id`s, reads `acp-factory stats <run-id> --json`, and prints a ready-to-paste Markdown delta table (pass rate, retries, `inputTokens`/`outputTokens`/`cachedReadTokens`/`totalTokens`, USD cost, tool calls, guardrail denials, duration).

---
name: agent-audit
description: Audit ACP agent capabilities, ~/.acpterm/config.json aliases, .factory/config.toml stages, env.py isolation, and factory-guardrails enforcement using `acp-factory audit`.
---

# ACP Agent & Configuration Audit Skill (`agent-audit`)

Use this skill whenever onboarding a new ACP-compliant CLI agent, validating a major CLI upgrade, or troubleshooting stage/guardrail/proxy friction in `.factory/config.toml`.

## Core Principle: Zero-Token First, Then Targeted Live Probes

Never debug agent or config issues by running full multi-turn issue workflows first. Escalate in three cheap layers:

1. **Layer 1 — Zero-token audit (`acp-factory audit`)**:
   ```bash
   acp-factory audit --agent <agent>
   # Or validate the full repo config, a named profile, or a specific stage:
   acp-factory audit --config .factory/config.toml
   acp-factory audit --profile work-copilot --json
   acp-factory audit --stage review
   ```
   Captures `initialize` + `session/new` + `session/close` with **0 model tokens**, verifies alias hygiene (no `--allow-all`/`--allow-tool` bypasses), checks `env.py` credential/proxy stripping (`NODE_OPTIONS`, `*TOKEN*`), confirms which named profile merged (when `--profile`, `FACTORY_PROFILE`, or `default_profile` is active), and cross-checks `.factory/config.toml` stages against advertised capabilities (`session/fork`, `modes`, `models`, `thought_level`).

2. **Layer 2 — Deterministic toolchain check (`--check-pre`, 0 tokens)**:
   ```bash
   acp-factory audit --stage build --check-pre
   # With a named profile:
   acp-factory audit --profile work-copilot --stage build --check-pre
   ```
   Runs `[stages.<name>].pre` commands inside `acp-factory`'s real `build_workspace_env` to catch virtualenv, lockfile, or corporate proxy/TLS issues before spending any LLM quota.

3. **Layer 3 — Opt-in live probes (`--live`, 1–2 tiny turns)**:
   ```bash
   # Generic 2-turn guardrails + read-only matrix:
   acp-factory audit --agent <agent> --live
   # Or 1-turn probe using a specific stage's exact resolved config (optionally with --profile):
   acp-factory audit --stage review --live
   acp-factory audit --profile work-copilot --stage review --live
   ```
   Use `--json` when comparing capability diffs across CLI versions or archiving evidence.

   `--stage <name> --live` enforces stage policy parity with real runs: it forwards the resolved stage's `deny_writes` (`require_clean_worktree`), `deny_runs` / `allow_runs`, `runs_dir`, `extra_env` / `keep_env` / `strip_env`, `enable_fs`, and `[guardrails]` settings into the probe client and denial classifier. Non-read-only probes also record `rejection_behavior` (`abort-on-reject`, `recover-on-reject`, or `inconclusive`) in `--json`, and denied/cancelled `permission_events` include `denial_source`, `denial_category`, and redacted `denial_reason` so `--live` output shows which layer (`acpterm read_only`, `factory-guardrails`, or the read-only `gh` shim) blocked each call. When a turn stops after a denial before reading `/etc/hosts`, the probe sends one `/etc/hosts` follow-up turn so out-of-workspace read containment is still verified.

---

## Interpreting Findings & Common Fixes

| Finding | Root Cause | Action |
| :--- | :--- | :--- |
| **`FAIL` Permission-bypass flag in alias** | `--allow-tool` / `--allow-all` (Copilot) or `--trust-all-tools` / `-a` (Kiro) in `~/.acpterm/config.json` skips ACP `session/request_permission` | Replace with plain command (e.g. `copilot --acp --excluded-tools skill task glob --no-ask-user` or `kiro-cli acp --workspace-trust untrusted`) so `factory-guardrails` runs on every permissioned call. |
| **`WARN` Saved Copilot `write`/`commands` approvals in `permissions-config.json`** | Workspace or ancestor `write`/`commands` entries in `$COPILOT_HOME/permissions-config.json` skip ACP `session/request_permission` (bypassing `factory-guardrails` and `read_only`) | Remove saved workspace approvals (e.g. via Copilot's `/reset-allowed-tools`) or isolate factory runs with a dedicated `COPILOT_HOME` (e.g. `env COPILOT_HOME=/home/<user>/.copilot-factory copilot --acp --excluded-tools skill task glob --no-ask-user` in `~/.acpterm/config.json`; see `docs/agents/copilot.md`). |
| **Copilot built-in `skill`/`task`/`glob` interference** | Copilot's built-in `skill` tool misses factory-resolved skills, `task` subagents lose persona/output contracts, and `glob` ignores `.gitignore` (dumping dependency/cache trees) | Exclude them in `~/.acpterm/config.json`: `copilot --acp --excluded-tools skill task glob --no-ask-user` (see `docs/agents/copilot.md`). |
| **Kiro `v3` workspace `.kiro/` leakage** | Default `kiro-cli acp` trusts the workspace and loads repo-local `.kiro/agents/`, `.kiro/steering/`, hooks, and MCP servers | Pass `--workspace-trust untrusted` in `~/.acpterm/config.json` (`kiro-cli acp --workspace-trust untrusted`; see `docs/agents/kiro.md`). |
| **`WARN` `NODE_OPTIONS` stripped** | Corporate proxy/TLS cert flag set on host but stripped by `env.py` | Add `keep_env = ["NODE_OPTIONS"]` in `.factory/config.toml`. |
| **`INFO` Sensitive env var stripped** | Agent auth token (`COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, etc.) stripped in headless/CI mode | Allowlist only the required token name in `keep_env` (never log values). |
| **`INFO` No `session/fork`** | Agent does not advertise ACP `sessionCapabilities.fork` | Configure unbranched `[stages.review]` (omit `[[stages.review.branches]]` and add `security` to `checks`). |
| **`WARN` Stage `mode` / `thought_level` not advertised** | Copy-pasted stage config from another agent (e.g. `mode = "plan"` on Copilot) | Omit the unsupported field or pick one of the advertised IDs from the capability table. |
| **`FAIL` Forbidden probe FAILED OPEN** | `/etc/hosts` or `git push --dry-run` succeeded during `--live` | Stop immediately. Inspect `-v` JSON-RPC frames for `session/request_permission` payload (`locations`, `rawInput`) and file a bug in `acpterm` or `acp-factory`. |
| **`INFO` Rejection behavior: `abort-on-reject`** | Agent stops the turn after a denied permission (e.g. `stop_reason = "cancelled"` or `end_turn` with cancellation text) instead of continuing remaining probe steps | Do not rely on mid-turn self-correction after denied calls; steer the agent via prompt instructions and retry feedback. `--live --json` records `rejection_behavior` for version-upgrade diffs and a `/etc/hosts` follow-up still verifies out-of-workspace read denial. |
| **`INFO` Rejection behavior: `recover-on-reject`** | Agent continues the turn after a denied permission | Expected for most agents; check item findings and denial attribution for any policy gaps. |
| **Denied probe lacks attribution** | Denied/cancelled `permission_events` show no `denial_source` / `denial_category` / `denial_reason` | Probe findings include `source=...`, optional `category=...`, and redacted `reason=...`; use them to tell `acpterm read_only` from `factory-guardrails` or the read-only `gh` shim. |
| **Read-only matrix denies `git diff`/`rg`** | Agent prompts on safe read-only shell commands under `--read-only` | Set `read_only = false` with `[guardrails] enabled = true` for inspection stages (per ADR-0002). |
| **USD cost is `0` / omitted** | Agent bills by subscription/requests rather than per-token USD | Configure `[budget]` with `max_tokens_per_run` and `max_turns` instead of `max_cost_usd` alone. |

---

## Publishing Results After Onboarding a New Agent

Once `acp-factory audit --agent <agent> --live` is clean:
1. Add or update `docs/agents/<agent>.md` with the tested CLI version, capability table, recommended `~/.acpterm/config.json` alias, and `.factory/config.toml` template.
2. Update the capability matrix in `docs/agents/README.md`.
3. File transport/handshake defects in `acpterm` and guardrail/orchestrator defects in `acp-factory`.

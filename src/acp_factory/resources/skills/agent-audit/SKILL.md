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
   Captures `initialize` + `session/new` + `session/close` with **0 model tokens**, checks `[sandbox]` readiness (`bwrap` / `podman`, or warns when `backend = "none"`), verifies alias hygiene (no `--allow-all`/`--allow-tool` bypasses), checks `env.py` credential/proxy stripping (`NODE_OPTIONS`, `*TOKEN*`), confirms which named profile merged (when `--profile`, `FACTORY_PROFILE`, or `default_profile` is active), and cross-checks `.factory/config.toml` stages against advertised capabilities (`session/fork`, `modes`, `models`, `thought_level`).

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

   `--stage <name> --live` enforces stage policy parity with real runs: it forwards the resolved stage's `[sandbox]`, `runs_dir`/`allow_runs`, `extra_env`/`keep_env`/`strip_env`, `enable_fs`, and `[guardrails]` settings into the probe client and denial classifier. Probes test `git status --short`, reading a bundled skill, and—when `[guardrails] enabled = true` or `read_only = true`—`git push --dry-run` (skipped with `INFO` when `[guardrails] enabled = false` and `read_only = false`, such as under `[sandbox]`). When guardrails are active, `--live` also records `rejection_behavior` (`abort-on-reject`, `recover-on-reject`, or `inconclusive`) in `--json` and attaches `denial_source`, `denial_category`, and redacted `denial_reason` to denied/cancelled `permission_events` so output shows which layer (`acpterm read_only`, `factory-guardrails`, or the read-only `gh` shim) blocked each call.

---

## Config Discovery & Profile Precedence (Check First!)

Before debugging sandbox or stage settings, verify **which config and profile actually loaded** in the `acp-factory audit` header panel (`Config:` and `Profile:`):

1. **Base config priority**: explicit `--config/-c` > repo-local `.factory/config.toml` > user-global `~/.acp-factory/config.toml` (fallback **only** — user-global config is **not** merged underneath a repo-local `.factory/config.toml` or `-c` file).
2. **Profiles (`default_profile` / `--profile` / `FACTORY_PROFILE`)**: the **only** field read from `~/.acp-factory/config.toml` when a repo-local config exists is `default_profile`. Put machine-level overrides like `[sandbox] backend = "bwrap"` or agent swaps in `~/.acp-factory/profiles/<name>.toml` (only one profile is active at a time) and activate it via `default_profile = "<name>"` in `~/.acp-factory/config.toml`, `FACTORY_PROFILE=<name>`, or `--profile <name>`.
3. **Avoid stale standalone agent configs** (e.g. a duplicated `copilot.toml`): prefer a named profile overlaying each repo's `.factory/config.toml` so checks, prompts, and skills stay in sync.
4. **Bundled skills under `[sandbox]`**: `acp-factory` automatically bind-mounts `resource_dirs` and bundled skills read-only (`--ro-bind` / `:ro`) and keeps `network = "host"` by default. You do **not** need `extra_ro_paths` for bundled skills—only for additional host paths. Run with `-v` to inspect the exact wrapped `bwrap`/`podman` command and raw JSON-RPC frames.

---

## Interpreting Findings & Common Fixes

| Finding | Root Cause | Action |
| :--- | :--- | :--- |
| **`WARN` OS sandbox disabled (`backend = "none"`)** | No `[sandbox]` backend active on the resolved config (common trap: `[sandbox]` was placed in `~/.acp-factory/config.toml` instead of a profile, so a repo-local `.factory/config.toml` shadowed it) | Check `Config:` and `Profile:` in the audit header. Move `[sandbox] backend = "bwrap"` (or `"podman"`) into `~/.acp-factory/profiles/<name>.toml` and set `default_profile = "<name>"` in `~/.acp-factory/config.toml` (see `docs/sandboxing.md`). |
| **`FAIL` Permission-bypass flag in alias** | `--allow-tool` / `--allow-all` (Copilot) or `--trust-all-tools` / `-a` (Kiro) in `~/.acpterm/config.json` skips ACP `session/request_permission` | Replace with plain command (e.g. `copilot --acp --excluded-tools skill task glob --no-ask-user` or `kiro-cli acp --workspace-trust untrusted`). |
| **Copilot built-in `skill`/`task`/`glob` interference** | Copilot's built-in `skill` tool misses factory-resolved skills, `task` subagents lose persona/output contracts, and `glob` ignores `.gitignore` (dumping dependency/cache trees) | Exclude them in `~/.acpterm/config.json`: `copilot --acp --excluded-tools skill task glob --no-ask-user` (see `docs/agents/copilot.md`). |
| **Kiro `v3` workspace `.kiro/` leakage** | Default `kiro-cli acp` trusts the workspace and loads repo-local `.kiro/agents/`, `.kiro/steering/`, hooks, and MCP servers | Pass `--workspace-trust untrusted` in `~/.acpterm/config.json` (`kiro-cli acp --workspace-trust untrusted`; see `docs/agents/kiro.md`). |
| **`WARN` `NODE_OPTIONS` stripped** | Corporate proxy/TLS cert flag set on host but stripped by `env.py` | Add `keep_env = ["NODE_OPTIONS"]` in `.factory/config.toml`. |
| **`INFO` Sensitive env var stripped** | Agent auth token (`COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, etc.) stripped in headless/CI mode | Allowlist only the required token name in `keep_env` (never log values). |
| **`INFO` No `session/fork`** | Agent does not advertise ACP `sessionCapabilities.fork` | Configure unbranched `[stages.review]` (omit `[[stages.review.branches]]` and add `security` to `checks`). |
| **`WARN` Stage `mode` / `thought_level` not advertised** | Copy-pasted stage config from another agent (e.g. `mode = "plan"` on Copilot) | Omit the unsupported field or pick one of the advertised IDs from the capability table. |
| **`FAIL` Forbidden probe FAILED OPEN** | `git push --dry-run` completed while guardrails or `read_only = true` were active (note: `--stage <name> --live` skips this check when `[guardrails] enabled = false` and `read_only = false`) | Stop immediately. Verify no permission-bypass flags are in `~/.acpterm/config.json`, inspect `-v` JSON-RPC frames for `session/request_permission` payload (`locations`, `rawInput`), and file a bug in `acpterm` or `acp-factory`. |
| **`FAIL` `read bundled spec-writer/SKILL.md` denied/failed** | Out-of-workspace read blocked by the agent itself (missing `additionalDirectories` / `--add-dir`), by an external/agent-native sandbox, or by a stale config | `acp-factory`'s `[sandbox]` already auto-mounts bundled skills RO—do **not** add bundled skills to `extra_ro_paths` unless debugging an external sandbox. Run `--live -v` / `--json` to inspect `denial_source` and the wrapped sandbox command. |
| **`INFO` Rejection behavior: `abort-on-reject`** | Agent stops the turn after a denied permission (e.g. `stop_reason = "cancelled"` or `end_turn` with cancellation text) instead of continuing remaining probe steps | Set `[guardrails] nudges = false` (or `enabled = false` under `[sandbox]`) so harmless redirects do not abort turns. |
| **`INFO` Rejection behavior: `recover-on-reject`** | Agent continues the turn after a denied permission | Expected for most agents; check item findings and denial attribution for any policy gaps. |
| **Denied probe lacks attribution** | Denied/cancelled `permission_events` show no `denial_source` / `denial_category` / `denial_reason` | Probe findings include `source=...`, optional `category=...`, and redacted `reason=...`; use them to tell `acpterm read_only` from `factory-guardrails` or the read-only `gh` shim. |
| **USD cost is `0` / omitted** | Agent bills by subscription/requests rather than per-token USD | Configure `[budget]` with `max_tokens_per_run` and `max_turns` instead of `max_cost_usd` alone. |

---

## Publishing Results After Onboarding a New Agent

Once `acp-factory audit --agent <agent> --live` is clean:
1. Add or update `docs/agents/<agent>.md` with the tested CLI version, capability table, recommended `~/.acpterm/config.json` alias, and `.factory/config.toml` template.
2. Update the capability matrix in `docs/agents/README.md`.
3. File transport/handshake defects in `acpterm` and guardrail/orchestrator defects in `acp-factory`.

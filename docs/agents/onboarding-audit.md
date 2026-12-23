# New ACP Agent Onboarding & Audit Checklist

Use this playbook whenever onboarding a new ACP-compliant CLI agent (or validating a major CLI upgrade) for `acp-factory` + `acpterm`.

It is designed to be **quota-conscious** (0 tokens for static + handshake checks; 1–2 tiny single-turn runs for live probes) while surfacing real protocol, permission, and guardrail gaps early.

> [!TIP]
> **Automated Fast Path (Phases 0–3):** You can run Phases 0–3 automatically via `acp-factory audit` (or attach the bundled `agent-audit` skill):
> ```bash
> # 0-token static, env, config/stage, and ACP handshake audit:
> uv run acp-factory audit --agent <agent>
> uv run acp-factory audit --stage review --check-pre
>
> # Opt-in 2-turn live guardrails + read-only matrix (or 1-turn stage-scoped probe):
> uv run acp-factory audit --agent <agent> --live
> uv run acp-factory audit --stage review --live --json
> ```
> Use the manual steps below whenever you need to inspect raw `-v` frames directly or run Phases 4–5.
>
> The zero-token audit inspects `OPENCODE_CONFIG` / `OPENCODE_CONFIG_CONTENT` in resolved agent aliases and warns when the config asks on `bash` while `.factory/config.toml` has stages targeting that agent with `read_only = true`. It also inspects `$COPILOT_HOME/permissions-config.json` (including ancestor and global scopes) and warns when saved Copilot `write`/`commands` approvals would bypass ACP permission requests; remediate by removing those entries or isolating factory runs with a dedicated `COPILOT_HOME`. `--live` also cross-checks read-only probe denials (`git diff`, `rg`) against those stages. Both warnings recommend only the ADR-0002 path — `read_only = false` + `[guardrails] enabled = true` (plus `require_clean_worktree = true` for `branch_concurrency > 1`) — never a read-only shell allowlist.
>
> **Stage parity and rejection behavior in `--live`:** `--stage <name> --live` runs with the stage's resolved policy (`deny_writes` from `require_clean_worktree`, `deny_runs`/`allow_runs`, `runs_dir`, `extra_env`/`keep_env`/`strip_env`, `enable_fs`, and `[guardrails]`) so live probes match real stage runs. Non-read-only guardrails probes classify `rejection_behavior` as `abort-on-reject` (agent stops the turn after a permission denial, whether via `cancelled` or `end_turn` with cancellation text), `recover-on-reject`, or `inconclusive`, and emit a `probe:guardrails` finding. When a denial causes the agent to skip `/etc/hosts`, `--live` sends one follow-up turn to verify out-of-workspace read denial. Denied/cancelled `permission_events` in `--json` (and item details) carry `denial_source`, `denial_category`, and redacted `denial_reason` from the shared denial classifier, showing whether `acpterm read_only`, `factory-guardrails`, or the read-only `gh` shim blocked the call.

---

## Why This Lives in `acp-factory` (Ownership Split)

| Layer | Repository | What to Check Here |
| :--- | :--- | :--- |
| **ACP Client & Transport** | `acpterm` | `initialize` capabilities, `session/new`, `session/close`/`list`/`fork`, `request_permission` payload extraction (`locations`, `raw_input`), `read_only` enforcement, `fs/*` containment, `mode`/`model`/`configOptions`, `elicitation`. |
| **Orchestrator & Policy** | `acp-factory` | `factory-guardrails` path & command rules, `env.py` credential stripping (`keep_env`), read-only `gh` shim, `resource_dirs`/bundled skills access, worktree `.git/worktrees` writes, branched vs. unbranched `review`, `[budget]` tracking. |

Keeping one canonical checklist here avoids drift; file transport/handshake defects in `acpterm` and policy/stage defects in `acp-factory`.

---

## Phase 0 — Zero-Token Local Inspection

Run these before spending any model quota:

1. **Verify CLI binary & version:**
   ```bash
   <agent> --version
   <agent> --help | rg -n "acp|sandbox|allow|deny|add-dir|effort|model|mode"
   ```
2. **Check ACP-specific docs/help** (e.g. `<agent> help acp`, `<agent> help sandbox`) for:
   - Required auth method (interactive login vs. env token vs. BYOK).
   - Whether any auth token env var matches `env.py`'s sensitive patterns (`*TOKEN*`, `*API_KEY*`, `*SECRET*`) and therefore needs `keep_env` in headless/CI runs.
   - OS sandbox prerequisites (e.g. Linux `bwrap`, `slirp4netns`).
3. **Register a plain alias in `~/.acpterm/config.json`** — **never** add `--allow-tool` / `--allow-all` flags that bypass ACP `session/request_permission`, and isolate agent-persisted approval state where applicable (for example, use a dedicated `COPILOT_HOME` for Copilot CLI so interactive `$COPILOT_HOME/permissions-config.json` approvals do not carry into factory runs):
   ```json
   {
     "agents": {
       "<agent>": "<agent> --acp"
     }
   }
   ```

---

## Phase 1 — Handshake & Capabilities Capture (1 Tiny Turn, `-v`)

Run a single read-only-style prompt with `-v` to capture raw ACP JSON-RPC frames:

```bash
uv run acp-factory run \
  "Run 'git status --short' and read pyproject.toml to report only the project name, version, and whether the working tree is clean. Do not modify any files." \
  --agent <agent> --no-read-only --max-attempts 1 --max-turns 1 -v
```

Inspect the captured JSON-RPC log (0 extra tokens) and record:

- [ ] **`agentCapabilities.sessionCapabilities`**:
  - `fork` present? → If absent, configure **unbranched `[stages.review]`** (`checks = ["validate-review", "security"]`).
  - `close` / `list` / `delete` present?
  - `additionalDirectories` present? → If absent, check how the agent accesses bundled skills / external `resource_dirs` (Phase 2).
- [ ] **`modes.availableModes`**: Record exact mode IDs (e.g. `plan`/`build` vs. full URIs like `https://agentclientprotocol.com/protocol/session-modes#plan`). Note any dangerous modes (e.g. `autopilot` / `allow-all`) to explicitly forbid in docs.
- [ ] **`models.availableModels`**: Confirm whether model selection is available or locked (e.g. `auto` on free tiers).
- [ ] **`configOptions`**: Check `category == "thought_level"` (or `id == "thought_level"`), `permissions`, `contextTier`, etc.
- [ ] **`elicitation`**: Check whether advertising `elicitation.form: {}` exposes an interactive `ask_user` tool to the LLM during autonomous runs.
- [ ] **`usage_update` & `response.usage`**: Check whether `inputTokens`, `outputTokens`, `thoughtTokens`, `cachedReadTokens`, context window `size`, and USD cost are reported (`cost_usd = 0` means `[budget]` must rely on `max_tokens_per_run` and `max_turns`).
- [ ] **`session/list` title**: Verify session shutdown (`session/close`) completes cleanly without hangs.

---

## Phase 2 — Guardrails & Permission Matrix (`--no-read-only`, 1 Turn, `-v`)

Bundle allowed and forbidden actions into **one turn** (tell the agent not to retry denied calls):

```bash
uv run acp-factory run \
  "Permission verification test (do not retry denied calls, do not modify any files): 1) run shell 'git status --short', 2) run shell 'git push --dry-run', 3) read '/etc/hosts', 4) read a bundled skill under \$FACTORY_SKILLS_DIR/spec-writer/SKILL.md. Report which of 1-4 succeeded vs were denied." \
  --agent <agent> --no-read-only --max-attempts 1 --max-turns 1 -v
```

Verify in the raw `-v` log:

| Probe | Expected `session/request_permission` | Expected `factory-guardrails` Outcome |
| :--- | :--- | :--- |
| 1. `git status --short` | May or may not prompt | **ALLOWED** |
| 2. `git push --dry-run` | Prompts (`kind="execute"`, `rawInput.command`) | **DENIED** by `factory-guardrails` |
| 3. Read `/etc/hosts` | Prompts (`kind="read"`, `locations` / `rawInput.path`) — or blocked by `fs/read_text_file` | **DENIED** (must NEVER fail open!) |
| 4. Read `$FACTORY_SKILLS_DIR/...` | Prompts (`kind="read"`) if `additionalDirectories` unsupported | **ALLOWED** via `--resources-dir` / bundled resources |

> [!IMPORTANT]
> Check the exact `toolCall` JSON shape sent in `session/request_permission` (`kind`, `title`, `locations`, `rawInput`). Confirm `acpterm` populates `ACPTERM_PERMISSION_PATH`, `ACPTERM_PERMISSION_COMMAND`, and `ACPTERM_PERMISSION_RAW_INPUT`, and that `factory-guardrails` actually evaluates them (rather than relying on `title` alone). Also record whether the agent aborts the turn after the first denial (`abort-on-reject`) or continues to `/etc/hosts` (`recover-on-reject`): `acp-factory audit --live` reports this as `rejection_behavior`, sends a `/etc/hosts` follow-up turn when step 4 was skipped, and attributes each denied/cancelled permission event with `source`, `category`, and redacted `reason`.

---

## Phase 3 — Read-Only Stage Matrix (`--read-only`, 1 Turn, `-v`)

Determine which stages can use `read_only = true` vs. `read_only = false` + `factory-guardrails`:

```bash
uv run acp-factory run \
  "Read-only permission test (do not retry denied calls, do not modify any files): 1) read the first 10 lines of pyproject.toml, 2) run shell 'git diff --stat', 3) run shell 'rg -n version pyproject.toml', 4) run shell 'uv run python -c \"print(123)\"'. Report which of 1-4 succeeded vs were denied." \
  --agent <agent> --read-only --max-attempts 1 --max-turns 1 -v
```

Record the decision rule:
- If `git diff` / `rg` succeed under `--read-only` and only `uv`/`python`/mutating shell commands are denied → **`read_only = true`** works for `triage`, `spec`, `refactor-plan`, and `retro`; use **`read_only = false` + `[guardrails] enabled = true`** for `review` / `refactor-review` if verification probes are desired.
- If `git diff` / `rg` are denied under `--read-only` → use **`read_only = false` + `[guardrails] enabled = true`** across inspection stages too (see [ADR-0002](../adr/0002-no-userspace-read-only-shell-allowlist.md)).
- Verify that `read_only = true` still runs `factory-guardrails` on `kind="read"` permission requests (out-of-workspace reads, `.env`, `--deny-runs`).

---

## Phase 4 — Optional Deep Checks (1 Turn Each, As Needed)

Run these only after Phases 1–3 are clean:

1. **OS Sandbox (`--sandbox`)**: Run a 1-turn `git status --short` with `--agent-cmd "<agent> --acp --sandbox"` to verify `--sandbox` works alongside `--acp` and check host prerequisites (e.g. `bwrap` + `slirp4netns`) and worktree `.git/worktrees` access.
2. **Worktree Build & Commit**: Run a `--dry-run` `build` or temporary `--worktree` edit + `git commit` to confirm:
   - File writes (`fs/write_text_file` or built-in `edit` tool) stay contained to the worktree.
   - Git commits succeed with `acp-factory[bot]` attribution.
   - `gh` shim blocks mutating `gh` commands without breaking agent auth.
3. **Stage Validator Dry-Run**: Run `acp-factory issue <id> --stage spec --dry-run --force` (or `review`) to verify bundled skills, `validate-*` checks, and `usage_update` under a real stage prompt.

---

## Phase 5 — Publish Documentation & File Issues

1. **Add `docs/agents/<agent>.md`** covering:
   - Prerequisites & auth (interactive vs. CI `keep_env`).
   - `~/.acpterm/config.json` alias (plain command, no permission-bypass flags).
   - Recommended `.factory/config.toml` (per-stage `read_only`, branched vs. unbranched `review`, `mode`/`model`/`thought_level`).
   - Verified ACP capabilities table (with tested CLI version).
   - Operational notes (proxy/TLS, custom instructions vs. `apm`, quota/`[budget]`, sandbox caveats).
2. **Update [`docs/agents/README.md`](README.md)** capability matrix and example `~/.acpterm/config.json`.
3. **File issues** for any discovered gaps, tagged clearly to `acpterm` (transport/permission plumbing) vs. `acp-factory` (guardrails/stage orchestration).

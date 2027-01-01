# Experimentations

Living log of testable engineering hypotheses for `acp-factory` — covering agent toolsets, prompt/skill delivery, sandboxing, and token economy.

Each experiment follows the reproducible A/B measurement workflow in [`docs/transcript-inspection.md`](transcript-inspection.md) (`acp-factory history`, `acp-factory stats --json`, and `acp-factory inspect`). Validated findings should be promoted into an [ADR](adr/README.md) or default configuration; rejected hypotheses stay recorded here so we do not revisit dead ends.

---

## Index

| ID | Experiment | Status | Target Stage(s) | Outcome / Link |
| :--- | :--- | :--- | :--- | :--- |
| [EXP-001](#exp-001-sandboxed-single-tool-bash-only-agent-execution) | Sandboxed Single-Tool (`bash`-Only) Agent Execution | `Proposed` | `spec`, `review`, `build` | — |
| [EXP-002](#exp-002-cli-code-indexer-skill-for-token-efficient-exploration) | CLI Code-Indexer Skill (`code-indexer-cli`) for Exploration | `Concluded (Pivot)` | `spec` | Passive skill adoption too inconsistent; pivot to deterministic pre-injection |
| [EXP-003](#exp-003-deterministic-turn-1-outline-pre-injection-context_commands) | Deterministic Turn-1 Outline Pre-Injection (`context_commands`) | `Validated` | `spec`, `review` | Shipped via [#230](https://github.com/stephanie-w/acp-factory/issues/230) (`spec` -25% tokens/-38% time; `review` -6.2% tokens/-7.5% cost) |
| [EXP-004](#exp-004-behavioral-anomaly-guardrail--external-diagnostician-session-reset) | Behavioral Anomaly Guardrail & External Diagnostician Session Reset | `Proposed` | `triage`, `spec`, `build`, `review` | Offline Layer-1 probe ([`demos/anomaly_probe.py`](../demos/anomaly_probe.py)) validated on 423 historical attempts; Phase 1 tracked in [#279](https://github.com/stephanie-w/acp-factory/issues/279) |

---

## Measurement Baseline (A/B Protocol)

For every experiment, compare **Baseline (A)** vs. **Variant (B)** on the same set of 3–5 representative tickets/commits (same model, same `base_ref`) and record:

- **Token consumption**: `inputTokens`, `outputTokens`, `cachedReadTokens`, `totalTokens` (`acp-factory stats <run-id> --json`).
- **Round-trips & latency**: turn count, tool-call count, and wall-clock duration.
- **Quality & reliability**: deterministic validator pass rate, retry count, review findings quality, and failure modes (e.g., quoting/edit errors, truncated dumps, guardrail denials).

---

## EXP-001: Sandboxed Single-Tool (`bash`-Only) Agent Execution

- **Status**: `Proposed`
- **Date**: 2026-12-16
- **Related**: [ADR-0002](adr/0002-no-userspace-read-only-shell-allowlist.md), [`docs/token-economy.md`](token-economy.md), [`docs/guardrails.md`](guardrails.md)

### Hypothesis
Restricting an agent to a **single `bash` tool inside a real OS/container sandbox** (`bwrap`, Docker/Podman, Seatbelt) may outperform standard multi-tool agent harnesses (`read`, `edit`, `glob`, `grep`, `list`, etc.) on token efficiency, latency, and security isolation:

1. **Lower per-turn schema overhead**: Removing 10–15 built-in tool definitions reduces input token tax on every tool-call round-trip.
2. **Fewer round-trips via Unix composability**: Frontier models are strong at Unix pipelines (`rg -n ... | head -n 40`, `git diff --stat && git log -n 5`, windowed `sed -n`, `jq`), letting one compound shell call replace 3–5 discrete tool calls.
3. **Stronger security boundary**: Enforcing read-only mounts, workspace-only bind mounts, no network, and excluded secret/artifact paths at the kernel/container layer aligns with ADR-0002 and reduces reliance on brittle userspace command parsing.

### Risks & Trade-offs
- **File editing in `build` (`bash`-only vs. `bash` + `edit`)**: Dedicated `edit_file` / `apply_patch` tools validate exact target matches and fail cleanly on stale context. Shell-based editing (`sed -i`, `cat <<'EOF'`, inline Python) risks quoting bugs, silent partial edits, or full-file rewrites that burn output tokens.
- **Coarser observability**: Every action becomes `kind = "execute"`, reducing granularity in `acp-factory inspect --kind` and making userspace path/command guardrails harder to distinguish without mount-level isolation.
- **ACP harness ownership**: Built-in tool lists are controlled by the ACP agent CLI (`opencode`, `copilot`, `kiro`, `agy`), not `acp-factory` itself. Testing requires either an agent that supports disabling/allowlisting built-in tools (e.g., `opencode` tool configuration or Copilot CLI's `--available-tools` / `--excluded-tools` flags) or a minimal experimental ACP agent in `demos/`.
- **Per-call hook latency vs. native reads**: Observed on Copilot CLI `1.0.128`, native `view` reads take ~0.02s whereas each `bash` call pays ~1.4s for the `factory-guardrails` permission-hook subprocess; a minimal 2–3 tool allowlist (`bash` + `view`, plus `edit`/`apply_patch` on `build`) should therefore be benchmarked alongside pure `bash`-only.

### Phased Experiment Plan

#### Phase 1 — Read-Only Stages (`spec` and `review`)
*Cleanest test of the thesis because no file editing is required.*
1. Configure a sandboxed `bash`-only profile (e.g., via `opencode` tool restrictions or a minimal `demos/` ACP agent running in a read-only workspace sandbox with no network and `runs_dir`/`.env` unmounted).
2. Run 3–5 identical tickets through **Baseline (full toolset)** and **Variant (`bash`-only)**.
3. Compare via `acp-factory stats --json`: total tokens, tool calls, wall-clock time, validator pass rate, and spec/review quality.

#### Phase 2 — Write Stage (`build`) *(only if Phase 1 shows a clear win)*
Compare three variants on 3–5 identical implementation tickets:
- **A**: Full default toolset
- **B**: `bash`-only in a read-write workspace sandbox
- **C**: Two-tool setup (`bash` + dedicated `edit_file` / `apply_patch`) in a read-write workspace sandbox

### Success Criteria
- Meaningful reduction (`>= 15%`) in total tokens or wall-clock time **without** regressing validator pass rate, review quality, or retry rate.
- Clean failure modes (no spike in quoting errors, oversized stdout dumps, or corrupted edits).

### Results
*Formal A/B benchmark pending.*

#### Preliminary Signal (2026-12-17, Copilot CLI `1.0.128`, `demos/pagination_api`)
- Excluding just 4 built-in Copilot tools (`--excluded-tools skill task glob --no-ask-user`) eliminated `skill` lookup misfires, subagent delegation, and `.gitignore`-blind root `glob("*")` dumps (`19,921` chars / 678 `.venv` paths → `388` chars via `git ls-files`).
- On the same 2-file review + security run, `security-auditor` dropped from `114,219` tokens to `16,223` tokens (`62,475` total across `review` + `security`), with 0 denials and Attempt 1/1 pass.

#### Preliminary Signal (2026-12-18, OpenCode `2.3.2`, `deepseek/deepseek-v4-pro`, `#184` `spec`)
- Denying `grep`, `glob`, `list`, `task`, and `skill` via `OPENCODE_CONFIG` (`"permission": {"*": "ask", "grep": "deny", "glob": "deny", "list": "deny", "task": "deny", "skill": "deny"}`) cleanly shifted all 19 search/discovery calls to `shell` (`rg`, `fd`, `git`, `sed`) with 0 errors and 0 guardrail denials (`8e29e5`: 33 calls, 165s, 63,184 tokens, $0.0697), compared to all-tools baselines (`a06a34`: 22 calls, 135s, 56,943 tokens, $0.0637; `7395a4`: 33 calls, 202s, 82,860 tokens, $0.0979).
- Because OpenCode's native `grep`/`glob` already respect `.gitignore`, disabling them was roughly token-neutral (within normal run-to-run variance) — confirming the highest ROI for tool exclusion is on harnesses whose built-ins misbehave (like Copilot's `.gitignore`-blind `glob`).
- Next step for Phase 1/2: benchmark Copilot's `--available-tools` allowlist (`bash`-only vs. `bash` + `view` [+ `edit`/`apply_patch`]) across 3–5 real tickets per the A/B protocol above.

---

## EXP-002: CLI Code-Indexer Skill (`code-indexer-cli`) for Exploration

- **Status**: `Concluded (Pivot)`
- **Date**: 2026-12-18
- **Related**: [`docs/roadmap.md`](roadmap.md) (Proposal 5), [`docs/token-economy.md`](token-economy.md), [#229](https://github.com/stephanie-w/acp-factory/issues/229)

### Hypothesis
Attaching a lightweight, non-MCP AST CLI (`code-indexer outline` / `search` / `get_source` / `find-imports`) via an inlined `code-indexer-cli` skill (`resource_dirs = ["~/DEV/code-indexer"]`) should reduce exploration tool calls and token usage on large Python modules (`cli.py`, `config.py`, `audit.py`) compared to raw `rg` + `sed` + `read`.

### Setup
- **Target**: Issue `#184` (`spec` stage, `--dry-run`, `opencode 2.3.2`, `mode = "plan"`, `read_only = false`, `[guardrails] enabled = true`).
- **Baseline (A)**: `skills = ["spec-writer"]`.
- **Treatment (B)**: `resource_dirs = ["/home/stephanie/DEV/code-indexer"]`, `skills = ["spec-writer", "code-indexer-cli"]` with an explicit top-level rule directing the model to prefer `code-indexer` over `rg` / full-file `read`.

### Results

#### `deepseek/deepseek-flash`
| Run | Variant | `code-indexer` calls | Total calls | Wall time | Tokens | Cost |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| `4fc647` | Baseline A | 0 | 12 | 30s | 25,954 | $0.0058 |
| `6fac8f` | Treatment B1 *(pre-`Annotated` fix)* | **1** (`outline`) | **8** | **28s** | 30,846 | $0.0066 |
| `61ceb3` | Treatment B2 *(post-`Annotated` fix)* | **0** | 15 | 41s | 23,317 | $0.0054 |

#### `deepseek/deepseek-v4-pro`
| Run | Variant | `execute` / `code-indexer` calls | Built-in `read`/`grep`/`glob` | Wall time | Tokens | Cost |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| `a06a34` | Baseline A | 0 / 0 | 22 | 135s | 56,943 | $0.0637 |
| `7395a4` | Treatment B | **0 / 0** | 33 | 202s | 82,860 | $0.0979 |

*(Note: both `v4-pro` runs also caught a real ADR-0002 contradiction in `#184`'s `copilot-ro` acceptance hint and correctly escalated to `STATUS: NEEDS_HUMAN`, whereas `deepseek-flash` missed it.)*

### Conclusions & Pivot
1. **Passive CLI skills do not reliably override native exploration tools**:
   - `deepseek-flash` invoked `code-indexer outline` on only 1 of 2 treatment runs (where it did cut tool calls by 33%, 12 → 8).
   - `deepseek-v4-pro` made **0 `shell` calls** across 55 total tool calls in `mode = "plan"`, staying 100% inside OpenCode's native `read`/`grep`/`glob` tools.
2. **Concrete engineering wins shipped from running EXP-002**:
   - Fixed [#229](https://github.com/stephanie-w/acp-factory/issues/229) (`resource_dirs` overlays previously broke bundled `$FACTORY_SKILLS_DIR/.../validate_*.py` checks at runtime while `acp-factory audit` reported `PASS`).
   - Fixed `code-indexer outline` signature bloat on `Annotated[T, typer.Option(...)]` by unwrapping `Annotated[T, ...]` → `T` (`cli.py` outline dropped **77%**, from 19,521 chars to 4,448 chars).
3. **Pivot**: Do not rely on passive skills to steer agents toward CLI code-indexers when native `read`/`grep`/`glob` are enabled. Future token-economy work should instead use **deterministic orchestrator pre-injection** (e.g., auto-injecting compact `code-indexer outline` skeletons of diff-touched files into `review-prime`) or pair CLI tools with `EXP-001` (`bash`-only / reduced native toolsets).

---

## EXP-003: Deterministic Turn-1 Outline Pre-Injection (`context_commands`)

- **Status**: `Validated`
- **Date**: 2026-12-18
- **Related**: [EXP-002](#exp-002-cli-code-indexer-skill-for-token-efficient-exploration), [#230](https://github.com/stephanie-w/acp-factory/issues/230), [`docs/roadmap.md`](roadmap.md) (Proposal 5)

### Hypothesis
Running bounded, operator-configured `context_commands` (such as `code-indexer outline` on target or diff-touched files) before Turn 1 and injecting their stdout as `# Pre-Injected Repository Context` eliminates passive-skill adoption failures and reduces tokens, cost, and wall-clock time on both `spec` and `review`.

### Results (`opencode 2.3.2`, `deepseek/deepseek-v4-pro`, `--dry-run`)

#### `spec` (`#184`, `cli.py` + `config.py` outlines ≈ 10 KB)
| Run | Variant | Wall time | Tokens | Cost | Delta vs Baseline |
| :--- | :--- | ---: | ---: | ---: | :--- |
| `a06a34` | Baseline (all tools) | 135s | 56,943 | $0.0637 | — |
| `8e45a8` | **`context_commands` pre-injection** | **84s** | **42,785** | **$0.0470** | **-25% tokens, -38% time, -26% cost** |

#### `review` (`exp/outline-preinjection` vs `main`, 4 diff-touched `.py` files ≈ 11.7 KB, branched `prime` + `code-reviewer` + `security-auditor`)
| Run | Variant | `prime` tokens | `code-reviewer` tokens | Total tokens | Total cost | Delta vs Baseline |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| `5f0751` | Baseline | 13,855 | 29,262 | 57,411 | $0.0741 | — |
| `dd9714` | **`context_commands` pre-injection** | **11,279** (-18.6%) | **27,612** (-5.6%) | **53,843** | **$0.0686** | **-6.2% tokens, -7.5% cost** |

### Outcome
Validated and shipped as generic, language-agnostic `StageConfig.context_commands` / `FactoryConfig.context_commands` in [#230](https://github.com/stephanie-w/acp-factory/issues/230) (strictly capped at 16,000 chars total, 30s timeout per command, injected into unbranched, `prime`, and non-forked branch sessions).

---

## EXP-004: Behavioral Anomaly Guardrail & External Diagnostician Session Reset

- **Status**: `Proposed` *(Layer-1 offline probe completed; Phase 1 tracked in [#279](https://github.com/stephanie-w/acp-factory/issues/279))*
- **Date**: 2026-12-30
- **Related**: [ADR-0004](adr/0004-os-sandbox-backends.md), [#278](https://github.com/stephanie-w/acp-factory/issues/278), [#279](https://github.com/stephanie-w/acp-factory/issues/279), [`docs/token-economy.md`](token-economy.md), [`demos/anomaly_probe.py`](../demos/anomaly_probe.py)

### Hypothesis
Even after OS sandboxing (`bwrap`/`podman`) and auto-approval eliminate permission-denial loops, agents can still enter **non-permission deaf loops and dead ends** (hallucinating non-existent libraries and scanning `.venv`/`.cache/uv`, repeating broken regex/shell queries, or oscillating on fixes while anchored to polluted earlier context).

A two-layer mechanism can detect and recover from these pathologies with **$0 overhead on healthy runs**:

1. **Layer 1 — Deterministic Behavioral Anomaly Guardrail (Zero-Token Tripwire)**:
   Score tool-call trajectories (both offline in `stats`/`retro` and incrementally mid-turn via `stream_observer`) using **agent-, model-, and config-invariant pathology features** rather than raw token or tool counts alone.
2. **Layer 2 — External "Fresh-Eyes" Diagnostician + Clean-Slate Session Reset**:
   Triggered *only* on Layer-1 anomaly or failed attempt `>= 2`. A cheap, read-only, 1-shot subagent (zero repo tools) inspects `transcript.summary.json` + the triggered anomaly metrics + `git diff --stat` + failing check output, decides `continue | reset | stop`, and emits a short 5–10 line external diagnosis. On `reset`, the orchestrator drops the poisoned ACP session and resumes in a **fresh ACP session** seeded with `task + git diff --stat + failing check + diagnosis`.

### Critical Caveat: Cross-Agent, Cross-Model & Cross-Config Domain Shift
Training or tuning an outlier detector across heterogeneous `acp-factory` deployments faces severe **covariate shift**:
- **Different ACP agents** use completely different tool shapes (`kiro` routes reads/searches through `execute` shell calls, whereas `opencode` and `agy` use native `read`/`search`/`edit`; `kiro` also reports `usage.tokens == 0`).
- **Different models & thinking effort** (`deepseek-flash` vs. `deepseek-v4-pro` vs. `gemini-4-neon` at `low`/`medium`/`high`) produce wildly different durations, token counts, and call counts.
- **Different factory configurations** (`context_commands` enabled/disabled, sandbox backend, repo size, stage checks) shift raw baseline volumes.
- **`succeeded == true` is not a clean label**: Runs can pass final validators while still exhibiting severe hallucination/scanning loops.

#### Mitigation: Separate Invariant Pathologies from Config-Sensitive Volume
Any heuristic or trainable model (e.g., sliding-window Isolation Forest / Logistic Regression / LightGBM over windows of `W = 8–10` tool calls) MUST train primarily on **self-normalized, domain-invariant pathology features** that are unhealthy under *any* agent, model, thinking effort, or config:
- **Dependency/cache escape ratio**: calls touching `.venv`, `site-packages`, `.cache/uv`, `node_modules`, `dist-packages` (`venv_escape_calls`, `venv_escape_ratio`).
- **Overlapping re-read thrash**: repeated reads of overlapping line spans on the *same* file without an intervening edit (distinct non-overlapping windowed reads are *not* penalized).
- **Command/search loop streak**: consecutive `execute`/`search` calls with high token Jaccard similarity (normalized to strip `cd <ws> &&`).
- **Consecutive failure / empty-search streaks**: repeated non-zero exits, tool errors, or empty search results.
- **Exact duplicate call ratio** (computed from full structured `raw_input`, never generic tool titles like `"read"`).

Config-sensitive volume features (`tool_calls`, `tokens`, `duration`) should only be evaluated against a local per-`(repo, stage, agent)` Median/MAD baseline (or hard budget caps), never baked into a global cross-config model.

### Preliminary Signal (2026-12-30, Offline Layer-1 Probe across 423 Historical Attempts)
Running `uv run python demos/anomaly_probe.py --top 8` across all historical runs in `~/.local/share/acp-factory/runs/` (`acpterm`, `code-indexer`, `factory`; `opencode`, `agy`, `kiro`, `copilot`):

| Stage | Attempts (`n`) | `calls` p50 / p95 | `score` p50 / p95 | #1 Flagged Run | Score | Triggered Signals |
| :--- | ---: | :---: | :---: | :--- | ---: | :--- |
| `triage` | 91 | 24 / 46 | 1.54 / 5.82 | `20261228-172418-b2dd4a` (`kiro`, `acpterm#114`) | **10.23** | `venv_escape=4 (9%)`, `loop_streak=3`, `failed=3 (streak=2)`, `reread_overlap=15 (74%)` |
| `spec` | 109 | 21 / 40 | 0.00 / 3.75 | `20261228-173025-ef06cd` (`kiro`, `acpterm#114`) | **13.82** | `venv_escape=25 (39%)`, `failed=4`, `reread_overlap=10 (71%)`, `calls=64 (z=4.8)` |
| `build` | 152 | 44 / 108 | 1.97 / 6.63 | `20261212-181600-2e6a1b` (`opencode`) | **9.60** | `venv_escape=12 (25%)`, `reread_overlap=7 (40%)` |
| `review` | 33 | 21 / 38 | 0.94 / 7.28 | `20261129-112126-ff245c` (`opencode`) | **8.03** | `loop_streak=5`, `reread_overlap=6 (23%)`, `calls=38 (z=2.9)` |

**Key findings from the offline probe:**
1. Both known-bad Kiro runs (`acpterm#114` `triage` with broken BRE `rg` loops and `spec` hallucinating `acp_sdk.models` and scanning `.venv`/`.cache/uv`) ranked **#1 out of 91 and #1 out of 109 runs respectively**—despite `tokens == 0` and `succeeded == true`. On `spec`, Kiro scored **13.82** vs. median **0.00** and #2 **5.25**.
2. **Cross-agent false-positive trap caught early**: An initial version fell back to `tool_call.title` for non-`execute` calls and counted file reads by path only—incorrectly flagging healthy `agy` windowed reads (`StartLine`/`EndLine`) and `opencode` `"read"` calls. Parsing full structured `raw_input`, checking overlapping line spans, and resetting seen spans on file `edit` dropped `spec` median score from `2.64` → `0.00` without losing sensitivity to real loops.

### Phased Experiment Plan

#### Phase 1 — Layer-1 Shadow Telemetry (Zero-Impact Observation — [#279](https://github.com/stephanie-w/acp-factory/issues/279))
- Surface the Layer-1 language-agnostic, invariant pathology metrics (`outside_workspace_calls`, `ignored_tree_calls`, `reread_overlap`, `max_loop_streak`, failure/empty-search streaks, `duplicate_call_ratio`) in `run.json`, `acp-factory stats`, and `retro` (warn-only, no auto-cancel yet) to verify false-positive rates across real runs and collect active-learning labels (`healthy` / `deaf-loop` / `venv-hallucination` / `oscillation`).

#### Phase 2 — Online Tripwire & Layer-2 Clean-Slate Reset A/B Benchmark
Compare three variants on multi-attempt / anomalous tickets:
- **A (Baseline)**: Persistent-session retry (current behavior).
- **B1**: Layer-1 tripwire + **plain fresh-session reset** (no subagent—`task + git diff + failing check`).
- **B2**: Layer-1 tripwire + **fresh-session reset + 1-shot external diagnostician subagent**.

#### Phase 3 — Optional Trainable Sliding-Window Detector *(only if heuristics saturate)*
- Train a lightweight sliding-window classifier (Isolation Forest → Logistic Regression / GBDT on `W = 8–10` calls) strictly on the domain-invariant pathology features (never raw tokens or agent-specific tool ratios), validating leave-one-agent-out generalization (train on `opencode` + `agy`, test on `kiro` / `copilot`).

### Success Criteria
- Layer-1 surfaces real loop/hallucination runs in the top 5% with low false positives across `opencode`, `agy`, `kiro`, and `copilot` (including agents with `tokens == 0`).
- In Phase 2, **B1** or **B2** measurably reduces total tokens or improves recovery rate on failed/anomalous attempts compared to **A**, and **B2** is only promoted over **B1** if the external diagnostician beats a plain reset.

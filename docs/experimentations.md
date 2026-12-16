# Experimentations

Living log of testable engineering hypotheses for `acp-factory` — covering agent toolsets, prompt/skill delivery, sandboxing, and token economy.

Each experiment follows the reproducible A/B measurement workflow in [`docs/transcript-inspection.md`](transcript-inspection.md) (`acp-factory history`, `acp-factory stats --json`, and `acp-factory inspect`). Validated findings should be promoted into an [ADR](adr/README.md) or default configuration; rejected hypotheses stay recorded here so we do not revisit dead ends.

---

## Index

| ID | Experiment | Status | Target Stage(s) | Outcome / Link |
| :--- | :--- | :--- | :--- | :--- |
| [EXP-001](#exp-001-sandboxed-single-tool-bash-only-agent-execution) | Sandboxed Single-Tool (`bash`-Only) Agent Execution | `Proposed` | `spec`, `review`, `build` | — |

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
- **ACP harness ownership**: Built-in tool lists are controlled by the ACP agent CLI (`opencode`, `copilot`, `kiro`, `agy`), not `acp-factory` itself. Testing requires either an agent that supports disabling built-in tools (e.g., `opencode` tool configuration) or a minimal experimental ACP agent in `demos/`.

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
*Pending.*

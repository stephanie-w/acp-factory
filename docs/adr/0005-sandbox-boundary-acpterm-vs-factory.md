# ADR-0005: Split OS Sandbox Responsibility Between `acpterm` (Mechanism) and `acp-factory` (Policy)

- **Status:** Accepted
- **Date:** 2027-01-01

## Context

[ADR-0004](0004-os-sandbox-backends.md) introduced pluggable Linux OS sandboxing (`bwrap` and `podman`) inside `acp-factory` (`src/acp_factory/acp/sandbox.py` and `src/acp_factory/acp/spawn.py`) and noted that the generic command builder could later be extracted into `acpterm`.

With `bwrap` and `podman` working across Linux workstations and corporate WSL2 / UBI 10 hosts, a cross-repo ownership question arose: should OS sandboxing stay exclusively in `acp-factory`, move completely into `acpterm`, or be split across both?

Inspecting the actual code boundary between the two repositories highlighted three concrete architectural drivers:

1. **Most of `sandbox.py` is generic to any ACP client:** Backend wrappers (`bwrap` and `podman --userns=keep-id --network=host`), `--tmpfs $HOME` + Podman `--tmpfs <dir>:U` intermediate-parent ownership handling, WSL2/`systemd-resolved` `/etc/resolv.conf` symlink mounting, corporate TLS CA bundle mounting, linked git worktree `.git` common-dir mounting, host `$HOME` binary discovery, mode-`0600` `--env-file` cleanup, and `probe_sandbox` do not depend on `acp-factory` concepts.
2. **Spawn & host-FS coupling lives in `acpterm`:** `acp-factory` currently monkey-patches `acpterm.acp_agent.resolve_agent_spawn` and `spawn_stdio_transport` in `src/acp_factory/acp/spawn.py` because `ACPAgent` has no injection seam for command/env/sandbox. Furthermore, because `acpterm` runs on the host outside the sandbox namespace, `AgentClient.read_text_file` (when `enable_fs=True`) reads directly from the host filesystem and does not enforce `sandbox.mask_env_file`, creating a host-side consistency gap for `.env` masking.
3. **Stage policy and workflow ergonomics are `acp-factory`-specific:** Stage-driven RO/RW selection (`triage`/`spec`/`review`/`retro` vs `build`), `runs_dir`/`spill_dir`/`resource_dirs` visibility, `/tmp` `gh` and `ripgrep` shims, `UV_OFFLINE=1` + `/tmp` tool-cache defaults (which assume `pre` ran `uv sync --frozen` outside the sandbox), named repo-vs-machine profiles, and `acp-factory audit` checks do not belong in a general-purpose interactive CLI like `acpterm`.

## Options Considered

1. **Option A — Keep OS sandboxing permanently and exclusively in `acp-factory`**
   - *Pros:* Zero cross-repo coordination; fastest iteration on mount-table fixes.
   - *Cons:* Standalone/interactive `acpterm` users get no kernel isolation (`--read-only` stays soft/client-side); `acp-factory` keeps monkey-patching `acpterm` internals in `spawn.py`; host-side `AgentClient.read_text_file` remains unaware of sandboxed `.env` masking.
2. **Option B — Move all sandbox logic and defaults into `acpterm`**
   - *Pros:* Single codebase owns all sandboxing.
   - *Cons:* Pollutes `acpterm` with factory-only concepts (stages, `runs_dir`, `spill_dir`, shims, forced `UV_OFFLINE=1`); `acpterm`'s single global `~/.acpterm/config.json` cannot replace `acp-factory`'s layered repo/machine profiles.
3. **Option C — Split mechanism in `acpterm`, policy in `acp-factory`, phased via parallel stabilization (Chosen)**
   - *Pros:* Standalone `acpterm` gets `--sandbox bwrap|podman` and kernel-enforced `--read-only`; `ACPAgent` gains a first-class command/env/sandbox injection seam (retiring `spawn.py` monkey-patching); `AgentClient.read_text_file`/`write_text_file` enforces the same `masked_paths` (`.env`) boundary as the OS mount table; `acp-factory` retains full control over stage policy, profiles, shims, offline `uv` defaults, and `audit`.
   - *Cons:* Temporary duplication while `acpterm`'s sandbox implementation is built and stabilized; requires a follow-up migration PR in `acp-factory` once `acpterm` ships the feature.

## Decision

1. **Keep `acp-factory`'s sandbox implementation intact as-is for now** (`src/acp_factory/acp/sandbox.py` and `src/acp_factory/acp/spawn.py`) so existing runs, profiles, and corporate WSL2/UBI 10 workflows continue uninterrupted while `acpterm` builds its native support.
2. **Build the generic sandbox mechanism in `acpterm`** (tracked in [stephanie-w/acpterm#164](https://github.com/stephanie-w/acpterm/issues/164)), modeled on `acp-factory`'s proven implementation:
   - `SandboxConfig` / `SandboxSpec` with `none`, `bwrap`, and `podman` backends and `probe_sandbox`.
   - Proven Linux/WSL2/corporate host handling (`resolv.conf` symlinks, TLS CA bundles, linked git worktrees, Podman `:U` intermediate tmpfs parents, host `$HOME` binary dir mounting, `additional_directories` RO mounts).
   - Per-agent `sandbox_rw_paths` on `AgentDefinition` in `~/.acpterm/config.json` (plus safe built-in defaults).
   - Host-side `masked_paths` (`.env`) enforcement in `AgentClient.read_text_file` and `write_text_file` when `enable_fs=True`.
   - First-class `command`, `env`, and `sandbox` injection on `ACPAgent` / `ACPAgent.start()`, plus opt-in CLI `--sandbox*` flags.
3. **Keep factory-specific policy in `acp-factory`:**
   - Stage-to-mount mapping (`triage`/`spec`/`review`/`retro` RO, `build` RW, `retro`-only `runs_dir`).
   - `resource_dirs`, `spill_dir`, `/tmp/acp-factory-gh-shim`, `/tmp/acp-factory-ripgrep`, `env.py` secret scrubbing, and `offline_uv` (`UV_OFFLINE=1` + `/tmp` caches).
   - Layered repo/machine `[sandbox]` profiles and `acp-factory audit` diagnostics.
4. **Migrate `acp-factory` in a follow-up step** once `acpterm`'s sandbox lands and stabilizes: delegate command wrapping to `acpterm`'s sandbox API, pass factory policy via `SandboxSpec` (`extra_ro_paths`, `extra_rw_paths`, `env`), and retire the `spawn.py` monkey-patching seam.

## Consequences

### Positive
- Clear, durable separation of concerns: `acpterm` owns OS process isolation and host-FS parity; `acp-factory` owns multi-stage orchestration policy and profiles.
- Unblocks interactive `--sandbox` support in `acpterm` without destabilizing `acp-factory` runs today.
- Establishes a concrete plan to eliminate `acp-factory`'s monkey-patching of `acpterm` internals and close the host-side `fs/read_text_file` `.env` masking gap.

### Negative / Trade-offs
- Sandbox wrapper code will briefly exist in both repositories during the transition window until `acp-factory` pins the new `acpterm` revision and removes its local wrapper.
- Changes to low-level mount-table quirks during the transition may need to be mirrored to `stephanie-w/acpterm#164` until migration completes.

## Related

- Issues: [stephanie-w/acpterm#164](https://github.com/stephanie-w/acpterm/issues/164)
- ADRs: [ADR-0004](0004-os-sandbox-backends.md)
- Docs: [docs/sandboxing.md](../sandboxing.md)

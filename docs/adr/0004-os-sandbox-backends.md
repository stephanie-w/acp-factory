# ADR-0004: Pluggable OS Sandbox Backends (`bwrap` & `podman`) Over Userspace Filesystem Guardrails

- **Status:** Accepted
- **Date:** 2026-12-30

## Context

[ADR-0002](0002-no-userspace-read-only-shell-allowlist.md) established that maintaining a userspace bash allowlist in `factory-guardrails` is a losing game against arbitrary shell commands and `python -c` probes. Real-world runs with strict ACP agents (such as Kiro CLI `3.10.2` and Copilot CLI under `read_only = false`) exposed the same fundamental limitation for **filesystem containment**:

1. **Userspace shell-path checks are trivially bypassed:** When `acpterm`'s `fs/read_text_file` correctly rejects an out-of-workspace path (e.g. host `~/.cache/uv/...`), an agent with `execute_bash` can still run `find /`, `sed`, `grep`, or `python3 -c "open(...)"` against any file readable by the host user.
2. **Host-environment heterogeneity:** Developers run `acp-factory` across both standard Linux workstations (with `bubblewrap` / `bwrap` available natively) and locked-down corporate WSL2 / UBI 10 environments that have Podman, corporate HTTP/HTTPS proxies with TLS inspection, and restricted package repositories (BaseOS/AppStream only, without `slirp4netns` or `bubblewrap` RPMs).
3. **Agent-native `--sandbox` is fragmented and proxy-fragile:** Not all ACP agents ship a native OS sandbox (`kiro-cli` and `opencode` do not; `agy` is fail-open on ACP permissions), and `slirp4netns`-based `--unshare-net` sandboxes frequently break behind corporate WSL proxies (`127.0.0.1` loopback mismatch, double-proxy/allowlist clashes, corporate DNS, and missing `slirp4netns`/netfilter modules).

## Options Considered

1. **Option A — Expand `factory-guardrails` (`guardrails.py`) with shell path-containment rules**
   - *Pros:* No OS dependencies; works identically on every platform.
   - *Cons:* Repeats the ADR-0002 anti-pattern; `guardrails.py` is already ~1,750 lines and still cannot stop `python3 -c "open(...)"` or arbitrary binaries; cannot provide kernel-enforced read-only workspaces when `read_only = false`.
2. **Option B — Rely on agent-native `--sandbox` flags**
   - *Pros:* Agent manages its own auth outside the tool sandbox.
   - *Cons:* Unavailable on `kiro` and `opencode`; relies on `slirp4netns` + `--unshare-net` on Linux, which breaks on UBI 10 and corporate WSL proxies.
3. **Option C — Pluggable OS sandbox wrapper in `acp-factory` (`acp/spawn.py`) with `bwrap` and `podman` backends (Chosen)**
   - *Pros:* Kernel-enforced mount & PID isolation across **all** ACP agents (`kiro`, `opencode`, `copilot`, `agy`); turns `triage`/`spec`/`review` into kernel-enforced read-only workspaces (`--ro-bind` / `:ro`) even when `read_only = false`; hides `$HOME` (`--tmpfs $HOME`) so `~/.ssh`, `~/.aws`, `~/.cache/uv`, `runs_dir`, and sibling repos do not exist inside the sandbox; keeps host networking (no `--unshare-net` / `--network=host`) so LLM APIs and corporate WSL proxies work transparently; `podman` provides a fallback on hosts where `bwrap` cannot be installed or `userns` is restricted; keeps `~/.acpterm/config.json` plain and machine-agnostic via named `acp-factory` profiles.
   - *Cons:* Requires a small per-agent allowlist of auth/state directories to bind-mount (`~/.kiro`, `~/.local/share/opencode`, `~/.copilot`, etc.); `podman` backend requires maintaining a base dev/agent image; does not block outbound network exfiltration (mitigated by hiding secrets/credentials from the mount namespace + `env.py` env scrubbing + read-only `gh` shim + `git push` guardrails).

## Decision

1. **Wrap the spawned ACP agent command dynamically in `src/acp_factory/acp/spawn.py`** (keeping `~/.acpterm/config.json` aliases plain and static):
   - Support a pluggable `[sandbox]` configuration (selectable per machine via named `acp-factory` profiles) with backends:
     - `backend = "none"` (opt-out / bring-your-own-container mode; `acp-factory audit` emits a `WARN` because host filesystem isolation is not enforced),
     - `backend = "bwrap"` (primary Linux/WSL2 backend: ~5 ms startup, zero container images, read-only host `/usr`/`/bin`/`/lib*`/`/etc`, `--tmpfs /tmp`, `--tmpfs $HOME`, `--unshare-pid`, `--die-with-parent`, host network shared),
     - `backend = "podman"` (fallback/container backend: `podman run --rm -i --network=host --userns=keep-id` with 1:1 host-path volume mirroring and `--env-file` for scrubbed env vars).
2. **Drive mount policy automatically from the `acp-factory` stage:**
   - `triage`, `spec`, `review`: workspace (or linked worktree + main `.git`) mounted **read-only**; `runs_dir` unmounted.
   - `build`: linked worktree + main `.git` mounted **read-write**; main working tree and `runs_dir` unmounted.
   - `retro`: workspace mounted **read-only** + `runs_dir` mounted **read-only**.
   - Workspace `.env` masked via `/dev/null` on all stages; `$RESOURCES_DIR`, check `spill_dir`, `~/.local/bin`, `~/.local/share/uv`, and custom `uv`/`.venv` Python installs mounted read-only (with `UV_OFFLINE=1` and `/tmp` cache dirs) while `~/.cache/uv` stays unmounted.
3. **Keep git worktrees orthogonal to sandboxing:** Worktrees isolate git branches and concurrent runs; sandboxes isolate the host OS filesystem and processes.
4. **Sandbox-first security boundary & pruned guardrails (completed in #282, #283, #284):** OS sandboxing (`[sandbox]`, or an external container) is the sole filesystem and write-isolation boundary. Userspace filesystem containment (`outside_workspace`, `SENSITIVE_HOST_PATHS`, `.env` path regexes, `runs_dir` checks, `env_dump`, `deny_writes`) has been pruned from `guardrails.py`, and unsandboxed per-agent forensics (`COPILOT_HOME`/`permissions-config.json`, `OPENCODE_CONFIG`, Linux `--sandbox` `slirp4netns` probes) have been pruned from `audit.py`. `guardrails.py` retains only optional token-economy nudges (`uv.lock`, `find .`, `grep -r .`, `blocked_paths`, noisy dirs) and destructive-git/remote seatbelts (`git push`, `gh auth`, `rm -rf`), alongside `env.py` secret scrubbing and the read-only `gh` shim; operators running inside `[sandbox]` may also set `[guardrails] enabled = false` for zero-overhead runs.
5. **Future extraction to `acpterm`:** Start in `acp-factory`'s `spawn.py` for zero cross-repo coupling; once proven, the sandbox command builder can be extracted into `acpterm` (`--sandbox`) so interactive `acpterm` sessions share the same isolation.

## Consequences

### Positive
- Eliminates an entire class of userspace guardrail bypasses (`find /`, `sed`, `python3 -c`) with kernel-enforced VFS isolation.
- Solves the Kiro/Copilot `read_only = false` write-safety trade-off on `triage`, `spec`, and `review` via kernel read-only mounts (`EROFS`).
- Preserves corporate WSL proxy, DNS, and TLS CA compatibility without `slirp4netns`.
- Sets a clear path to shrink `guardrails.py` back to a small, maintainable nudge + git-seatbelt layer.

### Negative / Trade-offs
- Per-agent auth/state paths must be explicitly configured (e.g. `agent_rw_paths` in profiles) when `$HOME` is masked.
- Outbound network remains shared with the host so agents can reach their LLM APIs; security relies on ensuring secrets and unrelated host files are never mounted or exposed in the environment.
- `bwrap` requires unprivileged user namespaces (`unshare --user --mount --map-root-user`) and may need a one-time local build on minimal UBI 10 images where the RPM is absent.

## Related

- ADRs: [ADR-0001](0001-read-only-execute-hook-delegation.md), [ADR-0002](0002-no-userspace-read-only-shell-allowlist.md)
- Docs: [docs/sandboxing.md](../sandboxing.md), [docs/agents/kiro.md](../agents/kiro.md), [docs/agents/copilot.md](../agents/copilot.md)

# ADR-0006: Assume OS Sandboxing Across All Environments and Prune Userspace Fallbacks

- **Status:** Accepted
- **Date:** 2027-01-02

## Context

[ADR-0004](0004-os-sandbox-backends.md) introduced pluggable OS sandbox backends (`bwrap` and `podman`) and pruned userspace filesystem containment from `guardrails.py`, while [ADR-0005](0005-sandbox-boundary-acpterm-vs-factory.md) separated sandbox mechanism (`acpterm`) from stage policy (`acp-factory`).

Even after `#282`–`#284`, substantial unsandboxed-era complexity remained in the codebase to defend `backend = "none"` runs:

1. **Shell-parsing and wrapper-unwrapping heuristics (`runner/guardrails.py`)**: tokenization, `bash -c`/`xargs`/`env -S`/`eval` unwrapping, duplicate file-dump / `blocked_paths` shell scanning, and broad host/system `DANGEROUS_COMMAND_PATTERNS` that duplicate kernel VFS/PID isolation.
2. **Local `acpterm` read-only classifier fallback (`acp/permissions.py`)**: ~210 lines of mirrored fallback logic maintained only for environments without a pinned `acpterm` classifier.
3. **Deprecated config compatibility shims (`config/models.py`, `config/profiles.py`)**: `guardrails.allowed_paths` retained as a no-op.
4. **Permissive auto-mount heuristics (`acp/sandbox.py`)**: `_PYTHON_TOOLCHAIN_ROOT_RE` matched arbitrary host directory names when following workspace-controlled `.venv/bin/python` symlinks.

Every new feature or review risked re-introducing userspace fallback logic under the assumption that `acp-factory` must still defend unsandboxed hosts.

## Options Considered

1. **Option A — Continue maintaining userspace fallbacks alongside `[sandbox]`**
   - *Pros:* Provides best-effort heuristics when `backend = "none"` is used outside a container.
   - *Cons:* Keeps ~1,000+ lines of brittle regex/shell-parsing code, causes recurring false positives and security-audit churn, and still cannot enforce real containment against arbitrary scripts or binaries.
2. **Option B — Change `SandboxConfig.backend` default to `"bwrap"`**
   - *Pros:* Sandboxing is active out of the box on standard Linux workstations without a profile.
   - *Cons:* Breaks repo-level config portability on Podman-only corporate WSL/UBI hosts, macOS, and CI containers where `bwrap` is unavailable unless every host explicitly overrides `backend`.
3. **Option C — Keep `backend = "none"` as the portable schema default, but establish OS sandboxing as an assumed invariant and prune userspace fallbacks (Chosen)**
   - *Pros:* Keeps repository `.factory/config.yaml` files machine-agnostic (each host selects `bwrap` or `podman` via per-machine profiles, or runs inside an external container), preserves `acp-factory audit`'s `WARN` on `backend = "none"`, and lets `acp-factory` delete userspace containment heuristics without breaking multi-host setups.
   - *Cons:* Running with `backend = "none"` outside an external container has no userspace filesystem/system-command protection beyond minimal git/GitHub seatbelts and `env.py` credential scrubbing.

## Decision

1. **OS sandboxing is an assumed invariant across all environments:** `acp-factory` assumes every production/autonomous run executes inside `[sandbox]` (`bwrap` or `podman`) or an operator-managed external container. Future specs and PRs **must not** add userspace filesystem containment, shell-wrapper unwrapping, host/system command regexes, or `acpterm` classifier fallbacks to compensate for `backend = "none"`.
2. **Keep `SandboxConfig.backend = "none"` as the machine-agnostic schema default:**
   - Repository configs stay portable across `bwrap` workstations, `podman` corporate hosts, and containerized CI.
   - Operators enable `bwrap` or `podman` via per-machine profiles (`~/.acp-factory/profiles/`) or CLI `--sandbox`, and `acp-factory audit` continues to emit a `WARN` whenever `backend = "none"` is active.
   - `backend = "none"` explicitly means *opt-out / bring-your-own-container*—not *"enable userspace fallback containment."*
3. **Scope of remaining layers (completed in `#307` / `#318`–`#321` / `3facef8`):**
   - **`runner/guardrails.py`**: Strictly limited to optional token-economy redirect nudges (`rg`, `fd`, generated lockfiles, noisy dirs, `blocked_paths` on direct file access) and minimal destructive/remote git/GitHub seatbelts (`git push`, `git reset --hard`, `git clean -f`, `gh auth`, plus user-configured `denied_commands`).
   - **`acp/permissions.py`**: Delegates directly to the pinned `acpterm` read-only classifier with no local fallback copy.
   - **`config/models.py` & `config/profiles.py`**: Deprecated `guardrails.allowed_paths` no-op removed.
   - **`acp/sandbox.py`**: `.venv/bin/python` auto-mounting is restricted to explicit known toolchain roots (`~/.local/share/uv`, `$UV_PYTHON_INSTALL_DIR`, pyenv/mise/asdf/conda roots) with no directory-name regex fallback; custom host locations use `sandbox.extra_ro_paths`.

## Consequences

### Positive
- Smaller, cleaner, easier-to-audit security surface across `guardrails.py`, `permissions.py`, `sandbox.py`, and config models.
- Clear boundary for future specs and reviewers: kernel isolation (`[sandbox]`) + `env.py` secret scrubbing + read-only `gh` shim own containment; `guardrails.py` owns only optional nudges and minimal remote/git seatbelts.
- Preserves portable repo configs across heterogeneous Linux/WSL/Podman/CI environments.

### Negative / Trade-offs
- Unsandboxed `backend = "none"` runs outside a container rely solely on the operator's environment and minimal git/GitHub seatbelts; operators who still want extra userspace command blocks must add them explicitly via `[guardrails].denied_commands`.
- Non-standard Python install locations outside known toolchain roots require `UV_PYTHON_INSTALL_DIR` or `sandbox.extra_ro_paths`.

## Related

- Issues & PRs: `#307`, `#308` (`#318`), `#309` (`#319`), `#310` (`#320`), `#311` (`#321`), `#312`
- ADRs: [ADR-0002](0002-no-userspace-read-only-shell-allowlist.md), [ADR-0004](0004-os-sandbox-backends.md), [ADR-0005](0005-sandbox-boundary-acpterm-vs-factory.md)
- Docs: [docs/sandboxing.md](../sandboxing.md), [docs/guardrails.md](../guardrails.md), [docs/configuration.md](../configuration.md)

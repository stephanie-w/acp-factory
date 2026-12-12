# ADR-0001: Opt-in Read-Only `execute` Hook Delegation Over OS-Sandbox Reliance

- **Status:** Superseded by [ADR-0002](0002-no-userspace-read-only-shell-allowlist.md)
- **Date:** 2026-12-10

## Context

Strict ACP agents such as GitHub Copilot CLI (`copilot --acp`) send `session/request_permission(kind="execute")` for every shell command, including read-only inspection commands required by `triage`, `spec`, `review`, `retro`, and `refactor-*` stages (`git diff`, `git log`, `git status`, `git show`, `rg`, `fd`, `jq`, and read-only `gh` queries).

Today, `acpterm`'s `read_only=True` mode auto-approves only `kind="read"` and hard-denies all other kinds before `permission_hooks` run. Meanwhile, modern coding agents increasingly ship OS-level sandboxes (Bubblewrap/`slirp4netns`, Seatbelt, containers, Copilot `--sandbox`), which might appear to offer an alternative to strict ACP-level read-only enforcement.

However, relying on OS-level sandboxes alone does not work for all environments:

1. **Host availability:** Locked-down developer and corporate machines frequently lack the extra kernel/userland packages required for OS sandboxes (e.g. Bubblewrap or network-namespace helpers).
2. **Policy gap:** OS sandboxes do not enforce `acp-factory`'s workflow and safety guardrails (blocking `git push`, `.env` / environment-variable dumps, `runs_dir` access outside `retro`, and token-waste redirects).
3. **Current workaround risks:** Pre-approving commands via Copilot's `--allow-tool` CLI flags in a separate `copilot-ro` alias auto-approves commands *inside* Copilot before ACP `session/request_permission` is ever sent — bypassing `factory-guardrails` and creating an alias list that drifts from stage prompts/skills.

## Options Considered

1. **Keep `read_only=True` as an absolute no-execution boundary; rely on `--allow-tool` or `read_only=False` + OS `--sandbox`**
   - *Pros:* `acpterm`'s `read_only=True` contract stays trivially simple ("never execute").
   - *Cons:* Fails on hosts where OS sandboxing cannot be installed; `read_only=False` unlocks `fs/write_text_file` and disables concurrent read-only branches (`branch_concurrency > 1`); `--allow-tool` bypasses `factory-guardrails`.
2. **Introduce a separate non-`read_only` mode in `acpterm`**
   - *Pros:* Preserves the literal name `read_only` as zero-execution.
   - *Cons:* Adds a parallel mode and API surface across `acpterm` and `acp-factory` for no extra safety over a default-off opt-in flag.
3. **Opt-in `read_only_delegate_execute: bool = False` in `acpterm` + fail-closed read-only execute allowlist in `acp-factory` (Chosen)**
   - *Pros:* Default `read_only=True` remains 100% fail-closed and unchanged; `write`/`edit`/`delete` and `fs/write_text_file` stay hard-denied regardless of hooks; every shell command stays visible to `factory-guardrails` (no `--allow-tool` bypass); works on hosts without OS sandboxes; OS sandboxes still layer cleanly on top when available; configurable per agent in `acp-factory`.
   - *Cons:* Enabling the opt-in shifts shell-command read-only safety onto the caller's `permission_hooks` (a misconfigured allowlist could permit mutating shell commands), so `factory-guardrails` must enforce a strict fail-closed allowlist and reject shell chaining/redirection bypasses.

## Decision

Adopt **layered defense-in-depth with explicit opt-in**:

1. **`acpterm` (`read_only_delegate_execute: bool = False`):**
   - Keep `read_only=True` fail-closed by default (no `execute` allowed).
   - Keep all mutating kinds (`write`, `edit`, `delete`, etc.) and `fs/write_text_file` hard-denied in `read_only=True` mode regardless of hooks.
   - When `read_only=True` and `read_only_delegate_execute=True`, delegate `kind="execute"` requests to `permission_hooks`. Only an explicit hook allow approves the call; hook fallback (`exit 2`), deny/error, missing hooks, or `False` opt-in all deny (via `reject_once` per `acpterm#86`) and never fall through to `--yes`, silent auto-approval, or interactive prompts.
2. **`acp-factory` (`factory-guardrails` read-only execute allowlist):**
   - Evaluate `kind="execute"` in `read_only=True` stages against a strict, fail-closed read-only command allowlist in `factory-guardrails`, in addition to all existing guardrails.
   - Support per-agent configuration in `.factory/config.toml` so strict ACP agents (e.g. `copilot`) can opt in and customize allowed read-only patterns without loosening behavior for other agents.
3. **OS sandboxes remain optional defense-in-depth:**
   - Hosts that support `--sandbox` (or container sandboxing) can layer it on top of `factory-guardrails`, while hosts without sandbox libraries remain fully supported with a single `copilot --acp` alias.

## Consequences

### Positive
- Eliminates the brittle `copilot-ro` `--allow-tool` workaround and restores full `factory-guardrails` visibility over read-only shell commands.
- Works identically on locked-down/work machines where OS sandbox dependencies cannot be installed.
- Keeps `fs/write_text_file` disabled and `read_only=True` invariants (including concurrent read-only branches) intact.

### Negative / Trade-offs
- `acpterm` documentation must clearly state that `read_only_delegate_execute=True` delegates shell-command safety to the caller's `permission_hooks`.
- `acp-factory` must maintain and test a strict fail-closed read-only command parser/allowlist in `factory-guardrails` against shell-chaining and redirection bypasses.

## Related

- `stephanie-w/acpterm#86` — return `reject_once` instead of `cancelled` on read-only permission denial (merged)
- `stephanie-w/acpterm#87` — `read_only_delegate_execute: bool = False` opt-in in `acpterm`
- `stephanie-w/acp-factory#186` — fail-closed read-only execute allowlist in `factory-guardrails` with per-agent config
- [docs/agents/copilot.md](../agents/copilot.md) & [docs/guardrails.md](../guardrails.md)

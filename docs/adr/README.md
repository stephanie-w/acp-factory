# Architecture Decision Records

This directory records significant architectural, protocol, and security-boundary decisions for `acp-factory`.

## Index

| ADR | Title | Status | Date |
| :--- | :--- | :--- | :--- |
| [0001](0001-read-only-execute-hook-delegation.md) | Opt-in Read-Only `execute` Hook Delegation Over OS-Sandbox Reliance | Superseded | 2026-12-10 |
| [0002](0002-no-userspace-read-only-shell-allowlist.md) | Drop Userspace Read-Only Shell Allowlist in `factory-guardrails` | Accepted | 2026-12-12 |
| [0003](0003-test-quality-pbt-and-review-signals.md) | Property-Based Testing & Zero-Write Review Quality Signals | Accepted | 2026-12-27 |
| [0004](0004-os-sandbox-backends.md) | Pluggable OS Sandbox Backends (`bwrap` & `podman`) Over Userspace Filesystem Guardrails | Accepted | 2026-12-30 |
| [0005](0005-sandbox-boundary-acpterm-vs-factory.md) | Split OS Sandbox Responsibility Between `acpterm` (Mechanism) and `acp-factory` (Policy) | Accepted | 2027-01-01 |
| [0006](0006-os-sandbox-assumed-invariant.md) | Assume OS Sandboxing Across All Environments and Prune Userspace Fallbacks | Accepted | 2027-01-02 |

## Adding an ADR

1. Create `docs/adr/NNNN-short-kebab-title.md` using the next 4-digit number.
2. Include `Status`, `Date`, `Context`, `Options Considered`, `Decision`, `Consequences`, and `Related`.
3. Update the index table above in the same commit/PR.
4. Never rewrite an `Accepted` decision in place — supersede it with a new ADR and update the old ADR's `Status` line.

# ADR-0002: Drop Userspace Read-Only Shell Allowlist in `factory-guardrails`

- **Status:** Accepted (supersedes [ADR-0001](0001-read-only-execute-hook-delegation.md))
- **Date:** 2026-12-12

## Context

[ADR-0001](0001-read-only-execute-hook-delegation.md) introduced a fail-closed userspace shell-command allowlist (`--read-only` / `is_read_only_command_allowed`) in `factory-guardrails` together with `read_only_delegate_execute` and `read_only_allow_commands` so strict ACP agents like GitHub Copilot CLI (`copilot --acp`) could run read-only shell commands without `--allow-tool` CLI bypasses.

In practice, implementing and reviewing that userspace allowlist revealed two fundamental problems:

1. **High complexity and endless bypass surface:** Maintaining a shell-level read-only allowlist in Python required ~460 lines of tokenizer/flag/prefix policy and multiple security review rounds to catch edge cases (`sort --compress-program`, `sort -oFILE`, `git log --output`, `./git` basename spoofing, bare `uv run`, `gh --repo`, `just --list`, etc.).
2. **Mismatch with real review workflows:** Inspection of real `review` / `security-auditor` transcripts showed that reviewers routinely run ad-hoc `python -c` probes and targeted `pytest` commands to verify findings empirically. A strict userspace read-only allowlist blocks those workflows anyway, pushing Copilot users to `read_only = false` on trusted repos.

## Options Considered

1. **Keep and harden the userspace shell allowlist (e.g., migrate to `tree-sitter-bash`)**
   - *Pros:* Preserves `read_only = true` with delegated `execute` on hosts without OS sandboxes.
   - *Cons:* Adds a parser dependency and ongoing per-tool flag maintenance for a feature that still blocks legitimate empirical `python`/`pytest` review probes.
2. **Revert the userspace read-only allowlist; use `read_only = false` + `factory-guardrails` (+ optional OS `--sandbox`) for strict ACP agents (Chosen)**
   - *Pros:* Removes ~800 lines of security-sensitive code and config surface; keeps plain `copilot --acp` (no `--allow-tool` bypasses) so `factory-guardrails` evaluates every path and command; keeps `review`'s post-run clean-worktree + `HEAD` SHA integrity check; preserves `read_only = true` unchanged for `opencode`/`agy`.
   - *Cons:* For Copilot stages with `read_only = false`, `fs/write_text_file` is enabled inside the workspace (bounded by `factory-guardrails` workspace containment and `review`'s pre-publish integrity check) and `branch_concurrency > 1` is disallowed.

## Decision

1. Revert `read_only_delegate_execute`, `read_only_allow_commands`, and `is_read_only_command_allowed` from `acp-factory` (preserved on branch `archive/read-only-execute-allowlist` for future reference).
2. Keep `acpterm#86` (`reject_once` instead of `cancelled` on permission denial) and `acpterm`'s default-off `read_only_delegate_execute` API intact.
3. For GitHub Copilot CLI (`copilot --acp`), recommend:
   - Single plain `"copilot": "copilot --acp"` alias in `~/.acpterm/config.json` (no `--allow-tool` bypasses).
   - `[guardrails] enabled = true` + `read_only = false` on Copilot stages (and `[checks.security]` when run by Copilot), layering Copilot's OS `--sandbox` when host dependencies are available.

## Consequences

### Positive
- Eliminates ~800 lines of brittle userspace shell allowlist code and config surface.
- Reviewers running on Copilot can run `python`, `pytest`, `just`, and `uv` verification commands just like `opencode`.
- `factory-guardrails` (path containment, `git push`/`rm -rf`/`.env`/env-dump blocking) and `review` integrity checks remain fully active.

### Negative / Trade-offs
- Copilot stages running with `read_only = false` rely on `factory-guardrails` + `review`'s clean-worktree / `HEAD` SHA check (and optional OS `--sandbox`) rather than protocol-level `fs/write_text_file` disabling.

## Related

- Supersedes [ADR-0001](0001-read-only-execute-hook-delegation.md)
- Archive branch: `archive/read-only-execute-allowlist`
- `stephanie-w/acpterm#86`, `stephanie-w/acpterm#87`, `stephanie-w/acp-factory#186`, `stephanie-w/acp-factory#187`

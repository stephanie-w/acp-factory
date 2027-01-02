# Security & Execution Guardrails

`acp-factory` uses a **sandbox-first** security model ([ADR-0004](adr/0004-os-sandbox-backends.md)):

- **OS sandbox (`[sandbox]` — `bwrap` / `podman`):** Enforces kernel-level filesystem isolation (`--tmpfs $HOME`, read-only workspaces on `triage`/`spec`/`review`/`retro`, `/dev/null` over `.env`, `runs_dir` hidden outside `retro`, and isolated PID namespaces). See [`docs/sandboxing.md`](sandboxing.md).
- **Subprocess environment isolation & read-only `gh` shim (`env.py`):** Scrubs host credentials and blocks mutating `gh` commands.
- **Optional ACP permission hook (`acp_factory.runner.guardrails`):** Lightweight token-economy nudges (`rg`/`fd`/lockfiles/noisy dirs/`blocked_paths`) and destructive-command seatbelts (`git push`, `rm -rf`, `gh auth`, `denied_commands`).

All enforcement lives in the orchestrator—agents cannot disable or bypass these controls.

---

## 1. ACP Permission Hook (`acp_factory.runner.guardrails`)

When `guardrails.enabled` is `true` (default), [`FactoryACPClient.start()`](../src/acp_factory/acp/client.py) registers `python -m acp_factory.runner.guardrails` as an `acpterm` `permission` hook. When running inside `[sandbox]` (`bwrap` or `podman`), you may also set `[guardrails] enabled = false` in your sandbox profile to skip the hook entirely and rely on kernel isolation + `env.py`.

### Redirect Nudges vs. Seatbelt Rules

Three denial categories are **redirect nudges** for token economy, not security boundaries: `grep_redirect` (use `rg`), `find_redirect` (use `fd`), and `lockfile_redirect` (read the manifest instead of the lockfile). They are controlled by `[guardrails] nudges` (default `true`), `--no-nudges`, and `FACTORY_GUARDRAILS_NUDGES` (`0`/`false`/`no`/`off` disables nudges; `--no-nudges` takes precedence).

When `nudges = false`, the three nudge checks are skipped in place so non-nudge rules stay enforced: `dangerous_command`, `blocked_path`, `noisy_dir`, and `custom_denied`. Disable nudges (or disable `[guardrails]` under `[sandbox]`) for abort-on-reject agents such as GitHub Copilot CLI, which terminate the entire turn on `reject_once`. Note that with `nudges = false`, broad recursive `grep -r` / `find` (which ignore `.gitignore`) are permitted even when `rg`/`fd` are installed—without `[sandbox]` masking `.env` files, a workspace-wide `grep -r` can traverse and print `.env` contents.

### Target Path Filtering (Nudges & `blocked_paths`)
For file-read requests (`read` / `view`), target paths collected from `ACPTERM_PERMISSION_PATH`, `locations`, and raw-input path fields are checked against:
- **Generated lockfiles (redirect nudge):** Reads of `uv.lock`, `poetry.lock`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, and `Cargo.lock` are denied with a pointer to the corresponding manifest (`pyproject.toml`, `package.json`, or `Cargo.toml`) when `nudges = true`.
- **Noisy cache/vendor directories (`noisy_dir`):** Reads inside `node_modules`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.ty_cache`, `.tox`, `.nox`, and `.git/objects` are denied (checked via workspace-relative path components). `.venv` stays readable by default unless added to `blocked_paths`.
- **Custom blocked paths (`blocked_path`):** Workspace-relative or absolute paths listed in `[guardrails].blocked_paths` (`--block-path` / `FACTORY_GUARDRAILS_BLOCKED_PATHS`) are denied for direct access and file-dump commands.

*(Host filesystem containment, `.env` masking, `runs_dir` isolation, and read-only stage enforcement are handled by `[sandbox]`, not by `guardrails.py`. `[guardrails].allowed_paths` is retained only as a deprecated no-op for backwards config compatibility.)*

### Command Filtering (`is_command_safe`)
For `execute` / `command` / `bash` and untyped requests, every non-empty candidate from `ACPTERM_PERMISSION_COMMAND`, raw-input `command` / `cmd`, `ACPTERM_PERMISSION_PATH` (command kinds only), and `ACPTERM_PERMISSION_TITLE` is checked against:

- **Built-in dangerous command patterns (`DANGEROUS_COMMAND_PATTERNS`):**
  - Privilege escalation: `sudo`, `su`, `doas`
  - Recursive deletion: `rm -rf`, `rm -r`, `rmdir -r`, `unlink -r`
  - Remote script piping: `curl ... | sh`, `wget ... | bash` (and `zsh`/`dash`/`ash`)
  - Disk/filesystem formatting: `mkfs*`, `newfs_*`, `wipefs`, `parted`, `fdisk`, `gdisk`, `sgdisk`, `cryptsetup`
  - Raw device writes: `dd ... of=/dev/...`
  - Destructive or unauthorized git/GitHub operations: `git push`, `git reset --hard`, `git clean -f` / `--force`, `gh auth`
  - System power commands: `shutdown`, `reboot`, `poweroff`, `init 0`
  - Output redirection (`>` / `>>`) into system/credential paths (`/dev/sd*`, `/dev/nvme*`, `/etc/`, `/boot/`, `/root/`, `~/.ssh/`, `~/.aws/`, `~/.gnupg/`, `~/.config/gh/`, `~/.config/gcloud/`)
- **Lockfile & cache dumps:** File-dump commands (`cat`, `head`, `tail`, `less`, `more`) targeting generated lockfiles (when `nudges = true`), noisy cache/vendor directories, or configured `blocked_paths` are denied, including wrapped forms (`bash -c`, `xargs`, `env -S`, `eval`).
- **Broad recursive `grep` redirection (redirect nudge):** When `rg` is on `PATH` and `nudges = true`, workspace-wide recursive `grep`/`egrep`/`fgrep` forms targeting `.`, `./`, `$PWD`, `${PWD}`, or the workspace root are denied in favour of `rg`. Targeted subdirectory scans remain permitted.
- **Broad `find` redirection (redirect nudge):** When `fd` (or `fdfind`) is on `PATH` and `nudges = true`, workspace-wide `find` invocations without `-maxdepth` (or `-maxdepth > 1`) are denied in favour of `fd`. Shallow or subdirectory scans remain permitted.
- **Custom denied patterns (`custom_denied`):** Case-insensitive substring matches from `[guardrails].denied_commands` (`--deny-cmd` / `FACTORY_GUARDRAILS_DENIED_COMMANDS`).

---

## 2. Read-Only `gh` CLI Shim (`env.py`)

[`build_workspace_env()`](../src/acp_factory/env.py) prepends a generated `gh` wrapper (`_GH_READONLY_SHIM_SCRIPT`) to `PATH` for ACP agents and check subprocesses:

- **Allowed:** Read-only queries (`gh issue view`, `gh pr view`, `gh pr diff`, `gh api` reads, etc.) are forwarded to the real `gh` binary.
- **Blocked (exit 1):** Mutating subcommands—`edit`, `create`, `comment`, `close`, `reopen`, `delete`, `merge`, `lock`, `unlock`, `transfer`, `pin`, `unpin`, `ready`, `review`—are rejected.
- All GitHub state transitions (labels, issue body updates, PR creation) are performed exclusively by the `acp-factory` runner after checks pass.

---

## 3. Subprocess Environment Isolation (`env.py`)

To prevent the orchestrator's own virtualenv, runtime, or host credentials from leaking into target repositories, `build_workspace_env()` strips `DEFAULT_HOST_ENV_STRIP` variables and any host variable whose name matches `DEFAULT_SENSITIVE_ENV_PATTERNS` before spawning setup commands, checks, or ACP agents:

- **Python / Conda:** `VIRTUAL_ENV`, `VIRTUAL_ENV_PROMPT`, `PYTHONPATH`, `PYTHONHOME`, `CONDA_PREFIX`, `CONDA_DEFAULT_ENV`, `CONDA_PROMPT_MODIFIER`
- **Node / npm:** `NODE_PATH`, `NODE_OPTIONS`, `INIT_CWD`, `npm_config_prefix`
- **Ruby / Bundler:** `BUNDLE_GEMFILE`, `BUNDLE_BIN_PATH`, `GEM_HOME`, `GEM_PATH`, `RUBYOPT`
- **Sensitive credential patterns (case-insensitive):** `TOKEN`, `API_?KEY`, `SECRET`, `PASS(?:WORD|WD)`, `CREDENTIAL`, `^AWS_`, `PRIVATE_?KEY`, `ACCESS_?KEY`

### Automatic Secret Redaction

Even with environment isolation, agents or checks can print credentials that would otherwise persist in plaintext. `runner/redact.py` masks values of sensitive environment variables (same `DEFAULT_SENSITIVE_ENV_PATTERNS`, excluding non-secret `AWS_REGION`, `AWS_DEFAULT_REGION`, and `AWS_PROFILE`, with stripped values of at least 8 characters) and known token formats—GitHub (`ghp_`, `github_pat_`, `gho_`), OpenAI/Anthropic `sk-` keys, AWS access key IDs, Slack and Google API tokens, `Bearer` credentials, and PEM private keys—replacing them with `[REDACTED]`.

Redaction runs at the persistence boundary, so `transcript.md`, `transcript.json`, `transcript.summary.json`, `check-<n>-<slug>.log`, prompt-check `check-<n>-<slug>/transcript.md`, `check-<n>-<slug>/transcript.json`, `check-<n>-<slug>/transcript.summary.json`, `setup.log`, `report.md`, `implementation-notes.md`, and `--export-transcript` output never contain the raw values. In-memory verdict and check evaluation still uses the original text. Note that JSON dictionary keys are intentionally preserved to keep persisted schemas intact, and arbitrary plaintext secrets that neither match a sensitive environment variable nor a known token format are not masked.

### Allowlisting with `keep_env`

Sensitive-pattern and `DEFAULT_HOST_ENV_STRIP` variables are stripped unless their exact name is listed in `keep_env` (global or per-stage, merged in insertion order). `strip_env` always takes precedence over `keep_env`, and explicit `env` / `extra_env` values are applied after filtering.

```toml
keep_env = ["OPENAI_API_KEY", "AWS_DEFAULT_REGION"]

[stages.build]
keep_env = ["CUSTOM_TEST_TOKEN"]
```

Host `GH_TOKEN` is stripped by default. When `FACTORY_GH_TOKEN` is set it is promoted to `GH_TOKEN` for `gh` subprocesses and the internal `FACTORY_GH_TOKEN` variable is not exposed; use `keep_env = ["GH_TOKEN"]` only to intentionally forward a personal token.

Because a fleet target repository's own `.factory/config.toml` can add `keep_env` entries, treat fleet target repositories as fully trusted: they already control arbitrary `pre`/`checks` commands and can read the host environment directly. Central governance should only dispatch fleet runs to repositories whose configuration is trusted to re-inherit host credentials deliberately.

---

## 4. Stage, Worktree & Publish Integrity Guards (`runner/worktree.py`, `runner/loop.py`)

- **Read-only stages (`read_only = true`):** `triage`, `spec`, `review`, and `retro` run with `read_only=True` passed to `ACPAgent`.
- **Isolated issue worktrees:** `build` and `review` execute in `.worktrees/issue-<id>` on branch `factory/issue-<id>` rather than mutating the main checkout.
- **Pre-publish integrity check:** Before `review` publishes or pushes a PR, `run_issue_stage()` verifies that `HEAD` SHA is unchanged (`post_review_sha == pre_review_sha`) and the worktree is clean (`is_worktree_clean`). Any unexpected modification aborts publication and escalates the issue to `factory:needs-human`.
- **Baseline pre-checks (`[stages.build] pre`):** Running `uv run --frozen ruff check` and `uv run --frozen ty check` in `pre` aborts a `build` run with zero agent turns if the base branch is already broken.
- **Post-build diff blast-radius guardrail (`max_changed_files`, `max_diff_lines`, `diff_ignore_patterns`):** After configured `[checks.*]` and the `clean-worktree` gate pass, worktree build stages (`build`, `refactor-apply`) can enforce optional thresholds on `git diff --numstat <base_ref>...HEAD`. A breach emits a retrying `diff-blast-radius` check listing breached limits and offending files/line counts so the builder reverts unrelated edits in-session before `review` spends tokens. Generated lockfiles (`GENERATED_LOCKFILE_MANIFESTS`: `uv.lock`, `poetry.lock`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `Cargo.lock`) are excluded by default, and `diff_ignore_patterns` excludes additional globs (matched against the full path or basename). Thresholds default to unset (`None`) so unconfigured stages incur zero subprocess overhead; read-only/clean-worktree review stages skip the check. Retry exhaustion transitions the issue to `factory:needs-human` with a `## Diff Blast-Radius Escalation` banner in the issue's factory block.

```toml
[stages.build]
max_changed_files = 25
max_diff_lines = 1000
diff_ignore_patterns = ["*.snap", "docs/generated/*"]
```

### Strict ACP Agents in Read-Only Stages (e.g. GitHub Copilot)

ACP does not define a protocol-wide read-only shell mode. When `read_only = true`, `acpterm` disables `fs/write_text_file` at handshake and hard-denies every `session/request_permission` call whose kind is not `"read"` (including `kind = "execute"`) before permission hooks run.

- Agents like `opencode` run read-only shell commands (`git diff`, `git log`, `rg`) internally without sending `session/request_permission`, so they work out of the box.
- Stricter agents like `copilot` send `session/request_permission(kind="execute")` for every shell command, so `git diff` is denied in `review`, `spec`, `triage`, or `retro`.

**Recommended setup for Copilot / Kiro (see [ADR-0002](adr/0002-no-userspace-read-only-shell-allowlist.md), [ADR-0004](adr/0004-os-sandbox-backends.md), and [`docs/agents/copilot.md`](agents/copilot.md)):** keep a plain alias in `~/.acpterm/config.json` (no `--allow-tool` flags), set `read_only = false` on stages that run shell commands, and enable `[sandbox] backend = "bwrap"` (or `"podman"`) in your machine profile:

```toml
[sandbox]
backend = "bwrap"

[stages.review]
agent = "copilot"
read_only = false
require_clean_worktree = true
```

In this mode, the OS sandbox mounts the workspace read-only on `triage`/`spec`/`review`/`retro` (and masks `.env`, `$HOME`, and `runs_dir`), `review` enforces its pre-publish clean-worktree and `HEAD` SHA integrity check, and reviewers can run `pytest`/`python` verification probes safely.

---

## 5. Budget & Retry Caps (`config.py`, `runner/loop.py`)

- **Budget caps (`[budget]`):** `max_tokens_per_run`, `max_cost_usd`, and `max_turns` are enforced per run. `max_turns` is checked before dispatching a turn; token and cost caps are also evaluated on every streamed `usage_update`, so a runaway turn is cancelled in flight (ACP `session/cancel`, falling back to `$/cancel_request` after a grace window) instead of spending until it finishes naturally. Breaching a cap stops the run and escalates the issue to `factory:needs-human`.
- **Retry & timeout limits:** `[retry].max_attempts`, `max_review_rounds`, and `[agent].timeout` bound self-healing loops and stuck turns. A turn timeout sends the same ACP `session/cancel` (with `$/cancel_request` fallback) and preserves the partial transcript before the agent subprocess is stopped.

---

## 6. Configuration (`.factory/config.toml`)

```toml
[guardrails]
enabled = true
nudges = true
blocked_paths = []
denied_commands = []

[budget]
max_tokens_per_run = 100000
max_cost_usd = 2.00
max_turns = 3

[stages.build]
max_changed_files = 25
max_diff_lines = 1000
diff_ignore_patterns = ["*.snap", "docs/generated/*"]
```

`nudges` defaults to `true` and can be overridden per named profile under `[guardrails]` in `.factory/profiles/<name>.toml`; omitting it in a profile preserves the base value. Set `nudges = false` (or `enabled = false` when `[sandbox]` is active) for abort-on-reject agents such as GitHub Copilot CLI.

`blocked_paths` entries may be workspace-relative (e.g. `dist`, `.venv`, `vendor/generated`) or absolute directories. They apply to both direct file access and file-dump commands, even when `nudges = false`.

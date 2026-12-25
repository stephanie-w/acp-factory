# Security & Execution Guardrails

`acp-factory` enforces defense-in-depth guardrails around ACP agent sessions, shell checks, GitHub mutations, and worktree state. All enforcement lives in the orchestrator—agents cannot disable or bypass these controls.

---

## 1. ACP Permission Hook (`acp_factory.runner.guardrails`)

When `guardrails.enabled` is `true` (default), [`FactoryACPClient.start()`](../src/acp_factory/acp/client.py) registers `python -m acp_factory.runner.guardrails` as an `acpterm` `permission` hook. Every file access or command permission request is checked before execution. When `guardrails.nudges` is `false`, the hook is registered with `--no-nudges` so token-economy redirect nudges are allowed while security and containment guardrails remain enforced.

### Redirect Nudges vs. Security Guardrails

Three denial categories are **redirect nudges** for token economy, not security boundaries: `grep_redirect` (use `rg`), `find_redirect` (use `fd`), and `lockfile_redirect` (read the manifest instead of the lockfile). They are controlled by `[guardrails] nudges` (default `true`), the hook CLI flag `--no-nudges`, and `FACTORY_GUARDRAILS_NUDGES` (`0`/`false`/`no`/`off` disables nudges; `--no-nudges` takes precedence over the environment variable).

When `nudges = false`, the three nudge checks are skipped in place rather than filtered out after denial, so non-nudge rules are never shadowed: `dangerous_command`, `env_secret`, `outside_workspace`, `runs_dir`, `deny_writes`, `blocked_path`, `noisy_dir`, `custom_denied`, and `missing_path` remain strictly enforced. For example, a lockfile explicitly listed in `blocked_paths` is still denied as `blocked_path`, and a chained command such as `grep -r foo . && cat node_modules/foo` is still denied as `noisy_dir`. Disable nudges for abort-on-reject agents such as GitHub Copilot CLI, which abort the entire turn on `reject_once` and waste a retry attempt on a harmless redirect.

### Workspace Path Containment (`is_path_contained`)
- **Workspace boundary:** Relative and symlinked paths are resolved against `ACPTERM_CWD`. Any path outside the active workspace (or worktree) is denied.
- **Permission payload sources:** The hook reads `ACPTERM_PERMISSION_KIND`, `ACPTERM_PERMISSION_TITLE`, `ACPTERM_PERMISSION_PATH`, `ACPTERM_PERMISSION_COMMAND`, and `ACPTERM_PERMISSION_RAW_INPUT`. For file operations (`read`, `view`, `edit`, `write`, `delete`, `move`), target paths are collected from `ACPTERM_PERMISSION_PATH` plus raw-input fields (`path`, `file_path`, `filePath`, `target_path`, `targetPath`, `source_path`, `sourcePath`, `destination_path`, `destinationPath`, `old_path`, `new_path`, `oldPath`, `newPath`) and from `paths`, `files`, and `locations` list entries. Every extracted path is containment-checked.
- **Fail closed on missing file targets:** A file operation with no resolvable target path—empty or missing path fields, invalid raw-input JSON, or a non-object payload—is denied with exit code `1` instead of being approved.
- **Generated lockfiles (redirect nudge):** Reads of `uv.lock`, `poetry.lock`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, and `Cargo.lock` are denied with a pointer to the corresponding manifest (`pyproject.toml`, `package.json`, or `Cargo.toml`) when `nudges = true` (default). Package managers may still create or update lockfiles. When `nudges = false`, lockfile reads/dumps are allowed unless matched by `noisy_dir` or `blocked_paths`.
- **Noisy cache/vendor directories:** Reads inside `node_modules`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.ty_cache`, `.tox`, `.nox`, and `.git/objects` are denied. Detection uses workspace-relative path components, so a workspace whose parent directory happens to be named `node_modules` is not affected.
- **`.venv` stays readable by default:** Agents may inspect `.venv/pyvenv.cfg` and installed sources under `.venv/lib/.../site-packages`. Add `.venv` to `blocked_paths` to opt into blocking it.
- **External & bundled resources catalogs (read-only):** When `kind` is `read` or `view`, reading from configured `resource_dirs` / `resources_dir` (`--resources-dir` / `FACTORY_RESOURCES_DIRS` / `FACTORY_RESOURCES_DIR`) and `acp-factory`'s package-bundled resources is permitted.
- **Explicit allowlist:** Paths listed in `[guardrails].allowed_paths` (`--allow-path` / `FACTORY_GUARDRAILS_ALLOWED_PATHS`) are permitted.
- **Custom blocked paths:** Paths or directories listed in `[guardrails].blocked_paths` (`--block-path` / `FACTORY_GUARDRAILS_BLOCKED_PATHS`) are denied for direct access and file-dump commands.
- **Run artifact isolation (`--deny-runs` + `--runs-dir`):** In all stages except `retro`, access to the resolved run artifacts directory (`FACTORY_RUNS_DIR` / `runs_dir` / repo-scoped XDG bucket) is denied, even when it lives outside the workspace, inside the workspace, behind a symlink, or under an allowed path. Legacy `.factory/runs/`, `.factory/latest-report.md`, and `.factory/latest-build-notes.md` remain blocked as well.
- **Read-only run artifact access for `retro` (`--allow-runs --runs-dir`):** The `retro` stage may read transcripts and artifacts inside the resolved `runs_dir`, while writes to an external `runs_dir` stay denied (a workspace-internal custom `runs_dir` is governed by normal workspace containment and `retro`'s `read_only` stage mode). The `runs_dir` is not added to `allowed_paths`, so it never grants external write access.

### Command & Sensitive Path Filtering (`is_command_safe`)
For `execute` / `command` / `bash` and untyped (`""` / `unknown`) requests, every non-empty candidate from `ACPTERM_PERMISSION_COMMAND`, raw-input `command` / `cmd` (a string or an argv string list joined with `shlex.join`), `ACPTERM_PERMISSION_PATH` (command kinds only), and `ACPTERM_PERMISSION_TITLE` is checked, so a benign title or path cannot mask a dangerous command. Commands are checked against:

- **Built-in dangerous command patterns (`DANGEROUS_COMMAND_PATTERNS`):**
  - Privilege escalation: `sudo`, `su`, `doas`
  - Recursive deletion: `rm -rf`, `rm -r`, `rmdir -r`, `unlink -r`
  - Remote script piping: `curl ... | sh`, `wget ... | bash` (and `zsh`/`dash`/`ash`)
  - Disk/filesystem formatting: `mkfs*`, `newfs_*`, `wipefs`, `parted`, `fdisk`, `gdisk`, `sgdisk`, `cryptsetup`
  - Raw device writes: `dd ... of=/dev/...`
  - Destructive or unauthorized git operations: `git push`, `git reset --hard`, `git clean -f` / `--force`
  - System power commands: `shutdown`, `reboot`, `poweroff`, `init 0`
  - Output redirection (`>` / `>>`) into `/dev/sd*`, `/dev/nvme*`, `/etc/`, `/boot/`, `/root/`, `~/.ssh/`, `~/.aws/`, `~/.gnupg/`, `~/.config/gh/`, `~/.config/gcloud/`
- **Sensitive host paths (`SENSITIVE_HOST_PATHS`):**
  - `/etc/shadow`, `/etc/passwd`, `/etc/sudoers`
  - `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.docker/config.json`, `~/.config/gh`, `~/.config/gcloud`
- **Dotenv secret files:** `.env` and `.env.*` (e.g., `.env.local`, `.env.production`) are blocked for both path access and shell commands, while safe templates (`.env.example`, `.env.sample`, `.env.template`) remain allowed.
- **Lockfile & cache dumps:** File-dump commands (`cat`, `head`, `tail`, `less`, `more`) targeting generated lockfiles (a redirect nudge, honored only when `nudges = true`), noisy cache/vendor directories, or configured `blocked_paths` are denied. Wrapper invocations such as `bash -c 'cat uv.lock'`, `xargs cat uv.lock`, and `eval 'head package-lock.json'` are inspected. Non-dump commands such as `ls .venv/bin` and reads of `.venv` sources remain permitted.
- **Broad recursive `grep` redirection (redirect nudge):** When `rg` (ripgrep) is available on `PATH` and `nudges = true`, workspace-wide recursive `grep`/`egrep`/`fgrep` forms (`-r`, `-R`, `-rn`, `--recursive`, `--dereference-recursive`) targeting an omitted path, `.`, `./`, `$PWD`, `${PWD}`, or the workspace root are denied with a message pointing to `rg`, which respects `.gitignore` and skips `.venv`/cache directories automatically. Targeted subdirectory or file scans (e.g. `grep -rn foo src/`) remain permitted, mirroring broad `find`. If `rg` is unavailable or `nudges = false`, recursive `grep` is permitted.
- **Broad `find` redirection (redirect nudge):** When `fd` (or `fdfind`) is available on `PATH` and `nudges = true`, workspace-wide `find` invocations (`find`, `find .`, `find ./`, `find $PWD`) without `-maxdepth` or with `-maxdepth` greater than 1 are denied in favour of `fd`. Shallow bounded scans (`find . -maxdepth 1`) and targeted subdirectory scans (`find src -name '*.py'`) remain permitted. When `nudges = false`, broad `find` is permitted.
- **Environment-dumping commands:** Bare `env` / `/usr/bin/env` (no target command), bare `printenv` / `/usr/bin/printenv` (no specific variable names), `export` / `export -p`, and inline Python `-c` probes that dump `os.environ` / `os.environb` are blocked. Inline Python is also checked through module aliases (`import os as o`) and imported names (`from os import environ` / `from os import environ as e`). The check also descends through shell prefixes and wrappers (`eval`, `command`, `builtin`, `time`, `exec`, `nice`, `nohup`, `xargs`, `busybox env`), including shells whose `-c` is bundled into a short-flag cluster (`bash -lc 'env'`), and process substitution (`cat <(env)`), so one-word prefixes cannot bypass it. Launcher forms such as `env FOO=bar pytest`, specific-variable queries such as `printenv USER`, assignments such as `export FOO=bar`, single-variable Python reads such as `os.environ.get("USER")`, and repository searches such as `rg os.environ` remain allowed.
- **Custom denied patterns:** Case-insensitive substring matches from `[guardrails].denied_commands` (`--deny-cmd` / `FACTORY_GUARDRAILS_DENIED_COMMANDS`).
- **Run artifact commands (`--deny-runs`):** Shell commands referencing `.factory/runs`, `.factory/latest-report.md`, `.factory/latest-build-notes.md`, `$FACTORY_RUNS_DIR`, the default `acp-factory/runs` bucket, or the resolved `runs_dir` (including its `~` form under `$HOME`) are blocked outside `retro`. Boundary-checked matching keeps sibling directories such as `<runs_dir>-other` readable.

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

**Recommended setup for Copilot (see [ADR-0002](adr/0002-no-userspace-read-only-shell-allowlist.md) and [`docs/agents/copilot.md`](agents/copilot.md)):** keep a single plain `"copilot": "copilot --acp"` alias in `~/.acpterm/config.json` (no `--allow-tool` flags) and set `read_only = false` with `[guardrails] enabled = true` on Copilot stages (including `[checks.security]`):

```toml
[guardrails]
enabled = true

[stages.review]
agent = "copilot"
read_only = false
```

In this mode, every path and shell command passes through `factory-guardrails` (blocking `git push`, `rm -rf`, `.env`, env dumps, and out-of-workspace writes), `review` still enforces its pre-publish clean-worktree and `HEAD` SHA integrity check, and reviewers can run `pytest`/`python` verification probes. Layer Copilot's OS-level `--sandbox` on top when supported by the host. If you also use Copilot CLI interactively on the same machine, isolate factory sessions with a dedicated `COPILOT_HOME` (see [`docs/agents/copilot.md`](agents/copilot.md#2-acpterm-configuration-acptermconfigjson)) so saved interactive approvals in `$COPILOT_HOME/permissions-config.json` do not silently bypass `factory-guardrails`. *(If you specifically require `read_only = true` with Copilot without `--sandbox`, a narrow `copilot-ro` `--allow-tool` alias remains a legacy fallback, keeping in mind that `--allow-tool` bypasses `factory-guardrails`.)*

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
allowed_paths = []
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

`nudges` defaults to `true` and can be overridden per named profile under `[guardrails]` in `.factory/profiles/<name>.toml`; omitting it in a profile preserves the base value. Set `nudges = false` for abort-on-reject agents (such as GitHub Copilot CLI) that terminate the whole turn on `reject_once`; security and containment guardrails stay active.

`blocked_paths` entries may be workspace-relative (e.g. `dist`, `.venv`, `vendor/generated`) or absolute directories. They apply to both direct file access and file-dump commands, even when `nudges = false`.

# OS Sandboxing Guide (`bwrap` & `podman`)

This guide explains how Linux OS sandboxes work for `acp-factory`, why they replace userspace filesystem guardrails, and how to test `bwrap` or `podman` across Linux workstations and corporate WSL2 / UBI 10 environments.

For the architectural decisions and trade-offs, see [ADR-0004](adr/0004-os-sandbox-backends.md) and [ADR-0006](adr/0006-os-sandbox-assumed-invariant.md).

---

## 1. How a Linux Sandbox Works (`bwrap`)

**Bubblewrap (`bwrap`)** — maintained under [github.com/containers/bubblewrap](https://github.com/containers/bubblewrap) (the same Red Hat / `containers` organization behind Podman) — is a tiny, unprivileged Linux sandboxing binary. It is **not** a VM or container daemon; it creates **Linux kernel namespaces** around a single process tree and exits when that process exits.

Because enforcement happens in the **Linux kernel** on every `open()`, `write()`, `stat()`, and `execve()` syscall, it has near-zero overhead (~5 ms startup) and cannot be bypassed by `find /`, `sed`, `python3 -c "open(...)"`, or compiled binaries.

### The Mount-Namespace Mental Model

`bwrap` starts the agent with an empty `/` filesystem and layers bind mounts in order:

```text
1. --ro-bind /usr /usr (+ /bin, /lib*, /etc)  → Run host binaries/libs read-only
2. --tmpfs /tmp                               → Fresh ephemeral scratch space
3. --tmpfs $HOME                              → Empty RAM disk hiding ~/.ssh, ~/.aws,
                                                ~/.cache/uv, runs_dir, and sibling repos
4. --ro-bind $WORKSPACE $WORKSPACE            → triage / spec / review (kernel EROFS on writes)
   (or --bind $WORKSPACE $WORKSPACE)          → build (writable inside this tree only)
5. --ro-bind /dev/null $WORKSPACE/.env        → Kernel-blocks reads of .env (PermissionError)
```

Additional flags:
- `--unshare-pid`: Gives the agent an isolated PID table (cannot inspect or `kill` host processes).
- `--die-with-parent`: Immediately terminates the entire sandboxed process tree if the parent exits.
- **No `--unshare-net`**: Intentionally omitted so the agent keeps access to its LLM API and corporate WSL proxies.

### Why `--unshare-net` + `slirp4netns` Breaks Corporate WSL Proxies

Agent-native `--sandbox` modes that force `--unshare-net` + `slirp4netns` frequently break behind corporate WSL proxies because:
1. **`127.0.0.1` loopback mismatch**: Inside `--unshare-net`, `127.0.0.1` is the sandbox's own isolated loopback, not the WSL host proxy forwarder (`Connection refused`).
2. **Double-proxy & allowlist clashes**: Inner domain-filtering proxies often fail to chain to `HTTPS_PROXY`, reject the corporate proxy's own IP, or miss corporate TLS inspection CA bundles.
3. **Corporate/WSL DNS**: `slirp4netns` replaces WSL's virtual DNS forwarder with `10.0.2.3`, breaking internal hostnames and proxy FQDNs.
4. **Missing packages/kernel modules**: `slirp4netns` is absent from minimal UBI 10 repos (BaseOS/AppStream), and netfilter/`/dev/net/tun` may be restricted on WSL2.

Omitting `--unshare-net` (or using `podman --network=host`) avoids all four issues while preserving 100% kernel-enforced filesystem and PID isolation.

---

## 2. The 4 Coding-Agent Gotchas

| Gotcha | Why It Happens | Solution |
| :--- | :--- | :--- |
| **1. Agent auth & session state** | `--tmpfs $HOME` hides login tokens, session DBs, and `/run/user/$UID` (desktop keyring/D-Bus) | By default (`use_default_agent_paths = true`), `acp-factory` bind-mounts only the active agent's state dir (`~/.kiro` + `~/.local/share/kiro-cli`, `~/.local/share/opencode`, `~/.copilot`). For Copilot CLI, keyring-backed interactive logins cannot reach D-Bus inside `bwrap`/`podman`: authenticate via `COPILOT_GITHUB_TOKEN` (in `keep_env`) with `use_default_agent_paths = false` so `--tmpfs $HOME` gives every run an ephemeral clean `~/.copilot` (no separate `COPILOT_HOME` needed), or mount file-backed auth state. For AWS SSO, mount only `~/.aws/sso/cache` — never `~/.aws/credentials`. |
| **2. `uv`, `.venv`, and caches** | `.venv/bin/python` symlinks into `~/.local/share/uv/python/` (or custom `UV_PYTHON_INSTALL_DIR`); `uv`/`rg`/`fd` live in `~/.local/bin` | Run `uv sync --frozen` in `pre` (outside sandbox). `acp-factory` automatically mounts `--ro-bind ~/.local/bin`, `--ro-bind ~/.local/share/uv`, `UV_PYTHON_INSTALL_DIR` / resolved `.venv/bin/python` targets under known toolchain roots (`~/.local/share/uv`, `$UV_PYTHON_INSTALL_DIR`, pyenv/mise/asdf/conda), and check `spill_dir`, **leaves `~/.cache/uv` unmounted**, and sets `UV_OFFLINE=1`, `UV_CACHE_DIR=/tmp/uv-cache`, `PYTEST_ADDOPTS="-o cache_dir=/tmp/pytest-cache"`, and `RUFF_CACHE_DIR=/tmp/ruff-cache`. |
| **3. Git worktrees** | `.worktrees/issue-<id>/.git` is a file pointing to `<main-repo>/.git/worktrees/issue-<id>` | Mount the worktree (`--ro-bind` for `review`, `--bind` for `build`) **and** mount only `<main-repo>/.git` with the same RO/RW mode — keeping the main working tree invisible. |
| **4. Corporate proxies, TLS & `gh`** | Custom CA bundles or `gh` auth may live under `$HOME` | `--ro-bind /etc /etc` covers `/etc/pki/tls/certs` and `/etc/ssl/certs`; also `--ro-bind` any custom `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE`. Keep `gh` wrapped by `acp-factory`'s read-only shim and only mount `gh` auth on stages that need it. |

> [!NOTE]
> **No dedicated `COPILOT_HOME` needed under `[sandbox]`; Git Worktrees remain orthogonal.**
> - Under `[sandbox]`, `--tmpfs $HOME` already isolates `$HOME` and kernel mounts enforce read-only stages and `.env`/`runs_dir` hiding regardless of Copilot's `permissions-config.json`. Keep `~/.acpterm/config.json` plain (`"copilot": "copilot --acp --excluded-tools skill task glob --no-ask-user"`). If you do keep an existing `env COPILOT_HOME=...` or `--config-dir` alias, `sandbox.py` detects and bind-mounts that path automatically rather than falling back to `~/.copilot`.
> - **Sandboxes** isolate the host filesystem/processes; **git worktrees** isolate git branches and concurrent runs so `build` never disturbs your main checkout.

---

## 3. `bwrap` vs `podman` vs Agent `--sandbox`

Both `bwrap` and `podman` use the exact same Linux kernel namespaces; the difference is where `/` comes from:

| Dimension | `bwrap` | `podman` (`--network=host`) | Agent `--sandbox` |
| :--- | :--- | :--- | :--- |
| **Root filesystem** | Host `/usr`, `/bin`, `/etc` (RO) | OCI container image | Host `/usr` + `bwrap` + `slirp4netns` |
| **Startup** | ~5 ms | ~200–500 ms | ~20 ms per shell call |
| **Image maintenance** | None | Must maintain dev/agent image | None |
| **Works for all ACP agents** | Yes (`kiro`, `opencode`, `copilot`, `agy`) | Yes | No (`kiro`/`opencode` lack it) |
| **Corporate WSL proxy** | Works out of the box | Works (`--network=host`) | Often breaks (`slirp4netns`) |

### Key `podman` Rules for ACP

1. **1:1 path mirroring (`-v "$WS:$WS"`, not `-v "$WS:/workspace"`)**: ACP exchanges absolute paths (`cwd`, `fs/read_text_file`, `$FACTORY_SKILLS_DIR`), so matching host paths avoids any path translation.
2. **`--userns=keep-id --network=host`**: Preserves host file ownership during `build` and keeps WSL host proxies working.
3. **Ephemeral user-owned `$HOME` (`--tmpfs <dir>:U`)**: `acp-factory` mounts `$HOME` and unmounted intermediate bind-mount parents (e.g. `$HOME/.local`) as `--tmpfs <dir>:U` so agents creating XDG state/cache dirs (such as `opencode` creating `~/.local/state`) do not hit `EACCES` on `root:root` auto-created mount parents.
4. **`--env-file`**: Pass `build_workspace_env()` via a temporary env file so scrubbed variables (`HTTP_PROXY`, `FACTORY_SKILLS_DIR`, `UV_OFFLINE=1`) enter the container without exposing values in `ps aux`.
5. **One shared base image**: Because `acp-factory` auto-mounts host agent binaries (`~/.local/bin`, `~/.opencode/bin`, etc.) read-only, a single lean base image serves mixed-agent pipelines (`opencode`, `agy`, `kiro`, `copilot`) without baking agent binaries into separate per-agent images.

---

## 4. How `acp-factory` and `acpterm` Fit Together

`acp-factory` imports `acpterm` as a Python library and resolves the agent command in [src/acp_factory/acp/spawn.py](../src/acp_factory/acp/spawn.py):

```text
acp-factory  (knows stage: triage / spec / build / review / retro)
   │  reads plain alias from ~/.acpterm/config.json
   │  wraps command dynamically per stage via [sandbox] profile
   ▼
acpterm spawns one stdio JSON-RPC subprocess:
   bwrap [stage mounts] -- kiro-cli acp --workspace-trust untrusted
      └── kiro-cli acp
            ├── bash / rg      (inherits the same jail)
            └── pytest/python  (inherits the same jail)
```

- **Keep `~/.acpterm/config.json` plain**: Do not hardcode `bwrap` or `podman` in static aliases, since aliases do not know the stage (RO vs RW), worktree path, or `$RESOURCES_DIR`.
- **Use named `acp-factory` profiles for per-machine backends**: Keep `.factory/config.toml` portable while `~/.acp-factory/profiles/<machine>.toml` selects `bwrap` on Linux workstations or `podman` on UBI 10 WSL hosts.
- **Testing interactive `acpterm` manually**: You can test standalone `acpterm` before `--sandbox` exists by running `bwrap ... -- acpterm ...` — just remember to also mount `~/.acpterm` when `acpterm` itself runs inside the jail.

---

## 5. Testing on Your Host (Linux & UBI 10 / WSL2)

### Step 1: Check if unprivileged user namespaces work

```bash
unshare --user --mount --map-root-user echo "userns works!"
```

- If this prints `userns works!`, a user-local `~/.local/bin/bwrap` (no `sudo`, no setuid) will work.
- If it fails with `Operation not permitted`, use the `podman` backend instead.

### Step 2: Install or build `bwrap`

- **Ubuntu / Debian / WSL2**: `sudo apt install bubblewrap`
- **Fedora / RHEL (with AppStream/EPEL)**: `sudo dnf install bubblewrap`
- **UBI 10 (BaseOS + AppStream only, no `meson` RPM)**: `meson` and `ninja` are pure PyPI packages and run via `uvx` (only `gcc` and `libcap-devel` are needed from UBI 10):
  ```bash
  git clone --depth 1 https://github.com/containers/bubblewrap.git /tmp/bubblewrap
  cd /tmp/bubblewrap
  uvx --from meson --with ninja meson setup build \
    --prefix="$HOME/.local" --buildtype=release -Dselinux=disabled -Dman=disabled
  uvx --from meson --with ninja meson compile -C build
  uvx --from meson --with ninja meson install -C build
  ```
- **Smoke test**:
  ```bash
  bwrap --ro-bind / / --dev /dev --proc /proc --unshare-pid -- echo "bwrap works!"
  ```

### Step 3: Build a shared Podman base image (when using `backend = "podman"`)

A single shared UBI 10 base image works across all host-mounted ACP agents (`opencode`, `agy`, `kiro`, `copilot`) because `acp-factory` automatically bind-mounts host agent binary directories and host `uv` Python toolchains (`~/.local/share/uv`, `UV_PYTHON_INSTALL_DIR`) read-only:

```dockerfile
FROM registry.access.redhat.com/ubi10/ubi:latest

# Core dev tools + jq; nodejs is only required for Copilot CLI.
# ripgrep / fd-find install automatically when present in subscribed AppStream/EPEL.
RUN dnf install -y \
    git jq tar gzip unzip ca-certificates which procps-ng nodejs \
    && (dnf install -y ripgrep fd-find || true) \
    && dnf clean all

# Optional fallback uv binary (host ~/.local/bin and ~/.local/share/uv Python
# installs are already bind-mounted read-only by acp-factory; do not run
# `uv python install` as root into /root, which is inaccessible under --userns=keep-id).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

ENV UV_LINK_MODE=copy \
    PATH="/usr/local/bin:$PATH"

CMD ["/bin/bash"]
```

*(On Arch/Fedora/Debian workstations, you can swap the base image and package manager to match your host OS for glibc parity and native `ripgrep`/`fd` packages.)*

Build with an empty build context (no repo files sent to the builder):

```bash
mkdir -p /tmp/empty-ctx
podman build -f Containerfile.sandbox -t localhost/factory-sandbox:ubi10 /tmp/empty-ctx
```

Configure a profile (e.g. `~/.acp-factory/profiles/podman.toml`):

```toml
[sandbox]
backend = "podman"
image = "localhost/factory-sandbox:ubi10"

[guardrails]
enabled = false
```

Then verify each agent with a zero-token ACP handshake audit:

```bash
acp-factory audit --profile podman
acp-factory audit --profile podman --agent opencode
acp-factory audit --profile podman --agent agy
acp-factory audit --profile podman --agent kiro
acp-factory audit --profile podman --agent copilot
```

### One-off CLI overrides (`run`, `issue`, `next`, `review`, `audit`)

All five agent-spawning commands accept portable, backend-agnostic sandbox overrides
that work identically for `bwrap` and `podman`:

- `--sandbox <none|bwrap|podman>`: override `sandbox.backend` for this invocation
  without editing `.factory/config.toml` or switching profiles.
- `--sandbox-image <image>`: override `sandbox.image` (trimmed) without implicitly
  changing `sandbox.backend`. Required when selecting `--sandbox podman` unless the
  base config or active profile already supplies an image.
- `--sandbox-ro <path>` *(repeatable)*: append read-only host mounts to
  `sandbox.extra_ro_paths`. Supports `~` and `$ENV_VAR` (expanded by `sandbox.py`
  uniformly for `bwrap` and `podman`).
- `--sandbox-rw <path>` *(repeatable)*: append read-write host mounts to
  `sandbox.extra_rw_paths`.

CLI overrides have higher precedence than the active `--profile`, `FACTORY_PROFILE`,
or `default_profile`, which in turn overlay `.factory/config.toml` and built-in
defaults. `--sandbox-ro` and `--sandbox-rw` **append** to (never replace) configured
mount paths while preserving order and deduplicating exact duplicates. Empty or
whitespace-only image/path values fail fast, and selecting `--sandbox podman`
without an image exits non-zero before spawning agents.

```bash
# Test a Rust toolchain with bwrap, appending mounts to existing config paths
acp-factory audit --sandbox bwrap \
  --sandbox-ro ~/.rustup --sandbox-ro ~/.cargo/bin

# Override a podman profile with a new local image and extra writable cache
acp-factory run --profile podman \
  --sandbox-image localhost/rust-sandbox:arch \
  --sandbox-rw /var/tmp/rust-cache "Run the Rust build"

# Disable sandboxing for one diagnostic run
acp-factory audit --sandbox none --json
```

---

## 6. Relationship with `factory-guardrails`

OS sandboxing (`[sandbox]`, or running inside an external container with `backend = "none"`) is the **sole filesystem and write-isolation boundary** for `acp-factory`:

- **Removed from `guardrails.py`:** Userspace host path containment (`outside_workspace`, `SENSITIVE_HOST_PATHS`), `.env` read regexes, `env_dump` inspection, `runs_dir` path checks, and `deny_writes` file-kind blocking are all gone—enforced at the kernel level by the sandbox mount table and `env.py`.
- **Remaining in `guardrails.py` (optional):** Lightweight token-economy nudges (`uv.lock`, `node_modules`, broad `find .` / `grep -r .`, `blocked_paths`) and minimal destructive-git / remote seatbelts (`git push`, `git reset --hard`, `git clean -f`, `gh auth`).
- **Opting out under `[sandbox]`:** Because `bwrap`/`podman` hides `~/.ssh`, `~/.git-credentials`, and `~/.config/gh` under `--tmpfs $HOME` and `env.py` already scrubs secrets, sets `RIPGREP_CONFIG_PATH`, and wraps `gh` read-only, you can cleanly set `[guardrails] enabled = false` in your sandbox profile (`~/.acp-factory/profiles/bwrap.toml`) to eliminate hook latency and regex false positives.
- **Unsandboxed warning:** When `sandbox.backend = "none"`, `acp-factory audit` emits a `WARN` noting that host filesystem isolation is not enforced by `acp-factory`.

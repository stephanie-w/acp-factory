# Unattended Scheduling (cron / systemd)

`acp-factory` is designed to be run as a **one-shot command** on a schedule, not as a long-running daemon. See [`docs/fleet-orchestration.md`](fleet-orchestration.md) for the rationale: all orchestration state lives in GitHub labels, the issue body, and git worktrees, so every invocation is stateless and idempotent.

## The Command to Schedule

`acp-factory next` is the poll loop. It finds open issues with actionable `factory:*` labels, advances each one by a single stage, and exits.

- Single repo (run from inside the checkout, or pass `--workspace`):

  ```bash
  acp-factory next
  ```

- Fleet / multi-repo (uses `~/.acp-factory/fleet.toml`):

  ```bash
  acp-factory next --fleet
  ```

Runs stop automatically at the two human gates (`factory:spec-ready`, `factory:pr-ready`), so an unattended scheduler cannot run away or merge PRs.

## Environment Requirements

A cron or systemd environment is minimal and differs from an interactive shell. The runner needs:

1. **`gh` on `PATH` and authenticated.** `gh` is spawned as a subprocess. Authenticate once as the target user (`gh auth login`) or export `GH_TOKEN` / `GITHUB_TOKEN`. `gh` reads its own credentials from `~/.config/gh/hosts.yml`, so `HOME` must resolve to the same user that runs `acp-factory` interactively.
2. **`uv` and the agent binaries (`opencode`, `agy`, ...) on `PATH`.** The agent subprocesses are launched by name and resolve their own auth from the user's config files (via `~/.acpterm/config.json`), so they also depend on a correct `HOME`.
3. **`HOME` set correctly.** `~` paths in `~/.acp-factory/fleet.toml`, personas, and skills are expanded with `Path.expanduser()`, which uses `HOME`. Run the schedule as the same user who can run `acp-factory next` interactively.
4. **A writable `PATH`-adjacent working directory.** For single-repo mode, the runner must execute inside (or point `--workspace` at) the repo checkout. Fleet mode reads `[repositories]` from `~/.acp-factory/fleet.toml`, so no fixed cwd is required there, but the user must have write access to those checkouts and their `.worktrees/` directory.

## Overlap Protection

A single stage can run for many minutes (agent turns with retries). If the scheduler fires again while a run is still active, a second process could read the same labels and advance the same issue twice. Prevent overlap with one of:

- **cron**: wrap the command in `flock -n` (a file lock; a second invocation exits immediately if the lock is held).
- **systemd**: use `OnUnitActiveSec` on the timer, which does not re-fire until the unit finishes.

## Recipe 1 — cron + flock

### Recommended: Wrapper Script (`scripts/run-factory.sh`)

Because `cron` runs with a minimal `PATH` (typically `/usr/bin:/bin`), user-installed binaries (`~/.local/bin/acp-factory`, `~/.local/bin/uv`, `~/.local/bin/agy`, `~/.opencode/bin/opencode`) are not found unless `PATH` is configured explicitly.

Copy [`scripts/run-factory.sh`](../scripts/run-factory.sh) to `~/.acp-factory/run-factory.sh` and make it executable:

```bash
mkdir -p ~/.acp-factory
cp scripts/run-factory.sh ~/.acp-factory/run-factory.sh
chmod +x ~/.acp-factory/run-factory.sh
```

Then add a `crontab -e` entry (replace `<your-user>` — cron does not always expand `~` in commands):

```cron
# Run a fleet pass every 15 minutes; skip if the previous run is still active.
*/15 * * * * /home/<your-user>/.acp-factory/run-factory.sh >> /home/<your-user>/.acp-factory/cron.log 2>&1
```

Single-repo variant:

```cron
*/15 * * * * ACP_FACTORY_WORKSPACE=/home/<your-user>/DEV/core-lib /home/<your-user>/.acp-factory/run-factory.sh >> /home/<your-user>/.acp-factory/cron.log 2>&1
```

What the wrapper handles automatically:

- **Overlap protection**: acquires a non-blocking `flock -n` lock on `/tmp/acp-factory-<uid>.lock` (override with `ACP_FACTORY_LOCK_FILE`).
- **`HOME` and `PATH`**: prepends `~/.local/bin`, `~/.opencode/bin`, and `/usr/local/bin` (plus any colon-separated paths in `ACP_FACTORY_EXTRA_PATH`).
- **Optional secrets file**: if `~/.config/acp-factory/scheduler.env` exists (mode `600`, override with `ACP_FACTORY_ENV_FILE`), exports its variables before running.
- **Mode & pass-through flags**: defaults to `acp-factory next --fleet` (or `--no-fleet --workspace "$ACP_FACTORY_WORKSPACE"` when `ACP_FACTORY_WORKSPACE` is set) and forwards extra arguments (e.g. `~/.acp-factory/run-factory.sh --dry-run`).

### Minimal One-Liner (when `PATH` is already set in crontab)

Works on any Linux/macOS with `flock` (Linux) or `shlock` (BSD/macOS). Add to `crontab -e`:

```cron
# Run a fleet pass every 15 minutes; skip if the previous run is still active.
*/15 * * * * flock -n /tmp/acp-factory.lock acp-factory next --fleet >> ~/.acp-factory/cron.log 2>&1
```

Single-repo variant (adjust the working directory):

```cron
*/15 * * * * cd ~/DEV/core-lib && flock -n /tmp/acp-factory.lock acp-factory next >> ~/.acp-factory/cron.log 2>&1
```

Notes:

- `/tmp/acp-factory.lock` is an empty marker file; no data is stored in it.
- `flock -n` exits immediately (non-blocking) if the lock is held, so the next cron fire waits for the following interval instead of queueing.
- Redirect output to a log file, since cron mails stdout/stderr by default. Once your setup is verified, you can discard output with `>/dev/null 2>&1` (or `>/dev/null` to keep only stderr) — per-run artifacts (`run.json`, transcripts, check logs) are still saved under the resolved runs directory.
- cron does not reload `~/.bashrc`/`~/.zshrc`. Put any non-default `PATH` or token exports directly in the crontab line or use the wrapper script above.

## Recipe 2 — systemd service + timer

Recommended when you want journald logging, `OnFailure` notifications, and overlap protection without `flock`.

`/etc/systemd/system/acp-factory.service`:

```ini
[Unit]
Description=acp-factory unattended fleet pass
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=<your-user>
EnvironmentFile=-/home/<your-user>/.config/acp-factory/scheduler.env
ExecStart=/home/<your-user>/.local/bin/acp-factory next --fleet
TimeoutStartSec=45min

# Optional: notify on failure (requires a working mail or notify setup)
# OnFailure=notify-failure@%i.service
```

`/etc/systemd/system/acp-factory.timer`:

```ini
[Unit]
Description=Run acp-factory fleet pass every 15 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
Unit=acp-factory.service

[Install]
WantedBy=timers.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now acp-factory.timer
```

Notes:

- `Type=oneshot` + `OnUnitActiveSec=15min` means the timer fires 15 minutes **after the previous run finishes**, never while it is still running.
- `EnvironmentFile=-` tolerates a missing file (the leading `-`). Create `~/.config/acp-factory/scheduler.env` (mode `600`) for any secrets the agent or `gh` need:

  ```sh
  # GH_TOKEN=...
  # OPENAI_API_KEY=...
  ```

- Single-repo variant: set `WorkingDirectory=/home/<your-user>/DEV/<repo>` and `ExecStart=/home/<your-user>/.local/bin/acp-factory next`.
- Replace `<your-user>` and the absolute `ExecStart` path with your own before enabling (systemd does not expand `~`).
- Inspect logs with `journalctl -u acp-factory.service` and `systemctl list-timers acp-factory.timer`.

## Recipe 3 — WSL (Windows Task Scheduler + `run-factory.sh`)

On WSL without `systemd`, copy [`scripts/run-factory.sh`](../scripts/run-factory.sh) to `~/.acp-factory/run-factory.sh` (`chmod +x`) inside WSL, then schedule it from Windows so no Linux background daemon is required.

### Option A — Windows Task Scheduler (`wsl.exe`, no admin required)

Runs under your own Windows user account ("Run only when user is logged on"), wakes WSL automatically even when no terminal is open, and uses `flock` inside `run-factory.sh` plus Task Scheduler's `IgnoreNew` setting to prevent overlap.

From PowerShell (omit `-d <DistroName>` to target your default distro; check distro names with `wsl -l -q`):

```powershell
$action   = New-ScheduledTaskAction -Execute "wsl.exe" -Argument '-- bash -c "/home/<your-user>/.acp-factory/run-factory.sh >> /home/<your-user>/.acp-factory/cron.log 2>&1"'
$trigger  = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable
Register-ScheduledTask -TaskName "acp-factory" -Action $action -Trigger $trigger -Settings $settings
```

If PowerShell script execution is restricted, use `schtasks` from `cmd.exe`:

```cmd
schtasks /create /sc minute /mo 15 /tn "acp-factory" /tr "wsl.exe -- bash -c \"/home/<your-user>/.acp-factory/run-factory.sh >> /home/<your-user>/.acp-factory/cron.log 2>&1\""
```

### Option B — `cron` inside WSL (without `systemd`)

Add the crontab line from Recipe 1, and start `cron` on WSL boot in `/etc/wsl.conf` (requires WSL `sudo`, not Windows admin):

```ini
[boot]
command = service cron start
```

Note: WSL shuts down when idle with no open shells, so WSL-side `cron` only fires while the WSL instance is running.

### Option C — `tmux` loop (zero privileges, active sessions only)

```bash
while true; do ~/.acp-factory/run-factory.sh; sleep 900; done
```

## Verifying Before Going Live

1. Run the exact command manually once and confirm it completes without errors.
2. Do a dry-run pass to confirm issue selection is correct without mutating GitHub:

   ```bash
   acp-factory next --fleet --dry-run
   ```

3. For systemd, test the unit directly before relying on the timer:

   ```bash
   sudo systemctl start acp-factory.service
   systemctl status acp-factory.service --no-pager
   ```

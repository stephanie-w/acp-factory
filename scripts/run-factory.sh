#!/usr/bin/env bash
# Wrapper for unattended scheduled `acp-factory next` runs with `flock` overlap protection.
#
# Copy to ~/.acp-factory/run-factory.sh (chmod +x) and invoke from cron, e.g.:
#   */15 * * * * /home/<user>/.acp-factory/run-factory.sh >> /home/<user>/.acp-factory/cron.log 2>&1
#
# Optional environment overrides (set in crontab or in $ACP_FACTORY_ENV_FILE):
#   ACP_FACTORY_ENV_FILE    Path to env file to source (default: ~/.config/acp-factory/scheduler.env)
#   ACP_FACTORY_LOCK_FILE   Path to flock lockfile (default: /tmp/acp-factory-<uid>.lock)
#   ACP_FACTORY_WORKSPACE   If set, run single-repo mode (--no-fleet --workspace <dir>) instead of --fleet
#   ACP_FACTORY_EXTRA_PATH  Colon-separated extra directories to prepend to PATH
#
# Any extra CLI arguments are forwarded to `acp-factory next` (e.g. `--dry-run`, `-n 1`).

set -euo pipefail

if [[ -z "${HOME:-}" ]]; then
  HOME="$(getent passwd "$(id -un)" | cut -d: -f6)"
fi
export HOME

ENV_FILE="${ACP_FACTORY_ENV_FILE:-$HOME/.config/acp-factory/scheduler.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$ENV_FILE"
  set +a
fi

PATH_PREFIX="$HOME/.local/bin:$HOME/.opencode/bin:/usr/local/bin"
if [[ -n "${ACP_FACTORY_EXTRA_PATH:-}" ]]; then
  PATH_PREFIX="$ACP_FACTORY_EXTRA_PATH:$PATH_PREFIX"
fi
export PATH="$PATH_PREFIX:${PATH:-/usr/bin:/bin}"

if ! command -v flock >/dev/null 2>&1; then
  printf '[%s] ERROR: flock not found on PATH (%s)\n' "$(date -Is)" "$PATH" >&2
  exit 127
fi

if ! command -v acp-factory >/dev/null 2>&1; then
  printf '[%s] ERROR: acp-factory not found on PATH (%s)\n' "$(date -Is)" "$PATH" >&2
  exit 127
fi

LOCK_FILE="${ACP_FACTORY_LOCK_FILE:-/tmp/acp-factory-$(id -u).lock}"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  printf '[%s] acp-factory already running (lock: %s); skipping.\n' "$(date -Is)" "$LOCK_FILE"
  exit 0
fi

args=()
if [[ -n "${ACP_FACTORY_WORKSPACE:-}" ]]; then
  args+=(--no-fleet --workspace "$ACP_FACTORY_WORKSPACE")
else
  args+=(--fleet)
fi

printf '[%s] Starting acp-factory next %s\n' "$(date -Is)" "${args[*]}${*:+" $*"}"
status=0
acp-factory next "${args[@]}" "$@" || status=$?
printf '[%s] Finished acp-factory pass (exit=%d)\n' "$(date -Is)" "$status"
exit "$status"

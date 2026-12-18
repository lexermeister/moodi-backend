#!/usr/bin/env bash
set -euo pipefail

: "${WORKSPACE_ORIGIN:?Set the public workspace origin}"
: "${RAILWAY_VOLUME_MOUNT_PATH:?Attach the existing workspace volume}"
: "${PRIVATE_API_UPSTREAM:?Set the private API upstream}"
test -d "$RAILWAY_VOLUME_MOUNT_PATH"
export RECORDINGS_DIR="$RAILWAY_VOLUME_MOUNT_PATH"

uvicorn app.main:app --host 127.0.0.1 --port 8001 --no-access-log &
guest_pid=$!
caddy run --config /etc/caddy/Caddyfile --adapter caddyfile &
proxy_pid=$!

shutdown() {
  kill "$guest_pid" "$proxy_pid" 2>/dev/null || true
  wait "$guest_pid" "$proxy_pid" 2>/dev/null || true
}
trap shutdown EXIT
trap 'exit 0' TERM INT

# Both processes are required. Railway can restart the container if either exits.
wait -n "$guest_pid" "$proxy_pid" || true
exit 1

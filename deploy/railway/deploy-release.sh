#!/usr/bin/env bash
set -euo pipefail
release="$1"
backend_sha="$2"
mobile_sha="$3"
run_id="${GITHUB_RUN_ID:?GitHub run ID required}.${GITHUB_RUN_ATTEMPT:?Run attempt required}"
: "${RAILWAY_TOKEN:?Set the production project token in Actions secrets}"
[[ "$backend_sha" =~ ^[a-f0-9]{40}$ && "$mobile_sha" =~ ^[a-f0-9]{40}$ ]]
project=8379ce6c-0987-444c-be83-4f1677edf192
environment=ec91eca4-8fb5-416c-afcf-9ebd836f1e2d
private=ddf28b79-0d31-4ad8-ad82-9eeac46535f2
public=e182c779-6c5f-46b0-88f8-f24b60ca1d8a
base=https://moodi-workspaces-production.up.railway.app
export RAILWAY_CALLER=skill:use-railway@1.3.5
export RAILWAY_AGENT_SESSION="moodi-ci-$run_id"
list() {
  railway deployment list --project "$project" --environment "$environment" \
    --service "$1" --limit 20 --json
}
deploy_and_wait() {
  local service="$1" dir="$2" message="$3" current status deployment_id
  railway up "$dir" --path-as-root --detach --project "$project" --environment "$environment" \
    --service "$service" --message "$message"
  for ((i=0; i<120; i++)); do
    current="$(list "$service" | jq -c --arg msg "$message" \
      '[.[] | select(.meta.cliMessage == $msg)][0] // {}')"
    status="$(jq -r '.status // "WAITING_FOR_UPLOAD"' <<< "$current")"
    deployment_id="$(jq -r '.id // ""' <<< "$current")"
    printf '%s %s %s\n' "$service" "$deployment_id" "$status"
    case "$status" in
      SUCCESS)
        # An overlapping manual upload could supersede this run. Fail closed.
        test "$(list "$service" | jq -r '.[0].id')" = "$deployment_id"
        return 0 ;;
      WAITING_FOR_UPLOAD|WAITING|QUEUED|INITIALIZING|BUILDING|DEPLOYING) ;;
      *) echo "Deployment did not succeed: $status" >&2; return 1 ;;
    esac
    sleep 10
  done
  echo "Timed out waiting for $service" >&2
  return 1
}

# Every run snapshots both main branches. If a mobile push supersedes a queued
# backend push, this still deploys that newer backend to private before workspaces.
latest="$(list "$private" | jq -c '.[0] // {}')"
prefix="Moodi CI backend=$backend_sha "
if jq -e --arg prefix "$prefix" '.status == "SUCCESS" and ((.meta.cliMessage // "") | startswith($prefix))' \
  <<< "$latest" >/dev/null; then
  echo "Private already has backend $backend_sha"
else
  deploy_and_wait "$private" "$release/private" "${prefix}run=$run_id"
fi
deploy_and_wait "$public" "$release/public" "${prefix}mobile=$mobile_sha run=$run_id"

# Verify the exact public web entry and fail closed for unauthenticated private access.
entry="$(cat "$release/web-entry.txt")"
[[ "$entry" =~ ^_expo/static/js/web/entry-[a-f0-9]+\.js$ ]]
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl --fail --silent --show-error --retry 5 --max-time 20 "$base/health" \
  | jq -e '.status == "ok"' >/dev/null
test "$(curl --silent --show-error --max-time 20 --output /dev/null --write-out '%{http_code}' \
  "$base/private-api/session")" = 401
curl --fail --silent --show-error --retry 5 --max-time 30 "$base/" > "$tmp/index.html"
grep -Fq "$entry" "$tmp/index.html"
mkdir -p "$tmp/$(dirname "$entry")"
curl --fail --silent --show-error --retry 5 --max-time 60 "$base/$entry" > "$tmp/$entry"
(cd "$tmp"; sha256sum --check "$release/web-entry.sha256")
printf 'Verified web release backend=%s mobile=%s\n' "$backend_sha" "$mobile_sha"

#!/usr/bin/env bash
set -euo pipefail
repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
dist="$(cd "$1" && pwd)"
release="$2"
test -f "$dist/index.html"
test ! -e "$release"
mkdir -p "$release/private" "$release/public"
sha="$(git -C "$repo" rev-parse HEAD)"
for target in private public; do
  git -C "$repo" archive "$sha" app examples/dev-transcript.json pyproject.toml uv.lock \
    | tar -x -C "$release/$target"
done
git -C "$repo" show "$sha:deploy/railway/private.railway.toml" > "$release/private/railway.toml"
git -C "$repo" show "$sha:deploy/railway/Dockerfile.private" > "$release/private/Dockerfile"
git -C "$repo" show "$sha:deploy/railway/start-private.sh" > "$release/private/start-private.sh"
git -C "$repo" show "$sha:deploy/railway/workspaces.railway.toml" > "$release/public/railway.toml"
git -C "$repo" show "$sha:deploy/railway/Dockerfile.workspaces" > "$release/public/Dockerfile"
git -C "$repo" show "$sha:deploy/railway/Caddyfile" > "$release/public/Caddyfile"
git -C "$repo" show "$sha:deploy/railway/start-workspaces.sh" > "$release/public/start-workspaces.sh"
tar -czf "$release/public/workspace-web.tar.gz" -C "$dist" .
# Store only the public entry asset fingerprint for the post-deploy smoke test.
shopt -s nullglob
entries=("$dist"/_expo/static/js/web/entry-*.js)
test "${#entries[@]}" -eq 1
entry="${entries[0]#"$dist/"}"
printf '%s\n' "$entry" > "$release/web-entry.txt"
(cd "$dist"; sha256sum "$entry") > "$release/web-entry.sha256"

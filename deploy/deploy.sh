#!/usr/bin/env bash
# Installed root-owned at /usr/local/sbin/thecozycrumb-deploy.sh. It is the only command the CI key
# can run, so changes to it are installed by hand, not by CI.
set -euo pipefail

APP_DIR=/srv/thecozycrumb
IMAGE_REPO=ghcr.io/clates/thecozycrumb
RAW_BASE=https://raw.githubusercontent.com/clates/thecozycrumb

SHA="${SSH_ORIGINAL_COMMAND:-${1:-}}"
if [[ ! "$SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "refusing: argument must be a 40-character commit SHA" >&2
  exit 2
fi

cd "$APP_DIR"
exec 9>.deploy.lock
flock -n 9 || { echo "another deploy is running" >&2; exit 3; }
PREV="$(cat current_sha 2>/dev/null || true)"

compose() { docker compose --env-file .deploy.env "$@"; }

# Steps are joined with && because `set -e` is ignored inside an `if`.
start() {
  curl -fsSL "$RAW_BASE/$1/deploy/docker-compose.yml" -o docker-compose.yml.new &&
    mv docker-compose.yml.new docker-compose.yml &&
    printf 'IMAGE=%s:%s\n' "$IMAGE_REPO" "$1" > .deploy.env &&
    compose pull --quiet &&
    compose up -d --remove-orphans --wait --wait-timeout 120
}

if start "$SHA"; then
  echo "$SHA" > current_sha
  # Keep this image and the previous one.
  docker images --format '{{.Repository}}:{{.Tag}}' \
    | grep -F "$IMAGE_REPO:" \
    | grep -v -F -e "$IMAGE_REPO:$SHA" ${PREV:+-e "$IMAGE_REPO:$PREV"} \
    | xargs -r docker rmi >/dev/null 2>&1 || true
  echo "deploy ok: $SHA"
  exit 0
fi

echo "deploy failed: $SHA" >&2
compose logs --tail 50 web >&2 || true
if [[ -n "$PREV" ]]; then
  echo "rolling back to $PREV" >&2
  start "$PREV" || echo "rollback failed too" >&2
fi
exit 1

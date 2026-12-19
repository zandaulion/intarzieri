#!/usr/bin/env bash
# Deploy the train tracker: publish the PWA, optionally rebuild the API image.
#   ./deploy.sh          -> web only
#   ./deploy.sh --api    -> also rebuild the container image and restart the unit
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Fail before publishing assets or rebuilding when admin access would be lost.
# Read the env-file as data: never execute its contents or print the credential.
if [[ "${1:-}" == "--api" ]]; then
  ADMIN_ENV_FILE="$HOME/.config/train-api/admin.env"
  if [[ ! -r "$ADMIN_ENV_FILE" ]] || ! awk '
    /^[[:space:]]*ADMIN_TOKEN=/ {
      token = substr($0, index($0, "=") + 1)
    }
    END {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", token)
      exit (token == "")
    }
  ' "$ADMIN_ENV_FILE"; then
    echo "API deployment requires a readable $ADMIN_ENV_FILE with a nonempty ADMIN_TOKEN matching the tailnet proxy." >&2
    exit 1
  fi
fi

# Site-specific values live outside the repo. See site.env.example.
if [[ -f "$ROOT/site.env" ]]; then
  set -a; . "$ROOT/site.env"; set +a
else
  echo "site.env missing -- copy site.env.example and fill it in" >&2
  exit 1
fi
DEST="${DEST:-/var/www/trains}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

VERSION="$(find "$ROOT/web" -type f -exec sha256sum {} + | sort -k2 | sha256sum | cut -c1-12)"

sudo mkdir -p "$DEST"
sudo chown "$(id -un):$(id -gn)" "$DEST"
rsync -a --delete "$ROOT/web"/ "$DEST"/
# Stamp every reference, not just the service worker: index.html cache-busts
# app.css and app.js with the same hash.
grep -rl __BUILD_VERSION__ "$DEST" | xargs -r sed -i "s/__BUILD_VERSION__/${VERSION}/g"
sudo restorecon -R "$DEST" 2>/dev/null || true
echo "web deployed ${VERSION} -> ${DEST}"


if [[ "${1:-}" == "--api" ]]; then
  podman build -t localhost/train-api:latest -f "$ROOT/backend/Containerfile" "$ROOT/backend"
  sed -e "s|@PUBLIC_BASE_URL@|${PUBLIC_BASE_URL}|g" \
      -e "s|@VAPID_SUBJECT@|${VAPID_SUBJECT}|g" \
      -e "s|@NTFY_TOPIC@|${NTFY_TOPIC:-}|g" \
      -e "s|@RELAY_URL@|${RELAY_URL:-}|g" \
      "$ROOT/quadlet/train-api.container" \
      > "$HOME/.config/containers/systemd/train-api.container"
  # The unit loads this file; it must exist even when no relay is used.
  RELAY_ENV_FILE="$HOME/.config/train-api/relay.env"
  [[ -f "$RELAY_ENV_FILE" ]] || ( umask 077; : > "$RELAY_ENV_FILE" )
  systemctl --user daemon-reload
  systemctl --user restart train-api.service
  echo "api rebuilt and restarted"
fi

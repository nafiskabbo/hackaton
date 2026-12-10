#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

: "${VPS_HOST:?Set VPS_HOST to the server address}"
: "${NIGHTWATCH_HOST:?Set NIGHTWATCH_HOST to the public hostname}"
: "${SSH_PASSWORD_FILE:?Set SSH_PASSWORD_FILE to the SSH password file}"

VPS_USER="${VPS_USER:-ubuntu}"
REMOTE_DIR="${REMOTE_DIR:-/etc/komodo/stacks/nightwatch-backend}"
LOCAL_PORT="${LOCAL_PORT:-8020}"

command -v sshpass >/dev/null 2>&1 || { echo "sshpass is required" >&2; exit 1; }
command -v rsync >/dev/null 2>&1 || { echo "rsync is required" >&2; exit 1; }
[[ -r "$SSH_PASSWORD_FILE" ]] || { echo "cannot read SSH_PASSWORD_FILE" >&2; exit 1; }
[[ "$NIGHTWATCH_HOST" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "NIGHTWATCH_HOST must be a bare hostname" >&2; exit 1; }

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -o ServerAliveInterval=15)
ssh_run() {
  sshpass -f "$SSH_PASSWORD_FILE" ssh "${SSH_OPTS[@]}" "$VPS_USER@$VPS_HOST" "$@"
}

echo "==> preparing $REMOTE_DIR"
ssh_run "sudo mkdir -p '$REMOTE_DIR' && sudo chown -R '$VPS_USER:$VPS_USER' '$REMOTE_DIR'"

echo "==> syncing backend and deploy files"
RSYNC_SSH="sshpass -f '$SSH_PASSWORD_FILE' ssh ${SSH_OPTS[*]}"
rsync -az --delete --exclude '.env' --exclude '__pycache__' --exclude '.venv' \
  -e "$RSYNC_SSH" "$ROOT/backend/" "$VPS_USER@$VPS_HOST:$REMOTE_DIR/backend/"
rsync -az --delete --exclude '.env' \
  -e "$RSYNC_SSH" "$ROOT/deploy/" "$VPS_USER@$VPS_HOST:$REMOTE_DIR/deploy/"

echo "==> building and starting the isolated compose project"
ssh_run "cd '$REMOTE_DIR' && sudo docker compose -p nightwatch-backend -f deploy/compose.yaml up -d --build --remove-orphans"

echo "==> waiting for the container health endpoint"
ready=0
for _ in $(seq 1 30); do
  if ssh_run "curl -fsS --max-time 3 http://127.0.0.1:$LOCAL_PORT/health >/dev/null"; then
    ready=1
    break
  fi
  sleep 2
done
if [[ "$ready" != 1 ]]; then
  ssh_run "sudo docker compose -p nightwatch-backend -f '$REMOTE_DIR/deploy/compose.yaml' logs --tail=80" || true
  echo "service did not become healthy" >&2
  exit 1
fi

echo "==> updating the marker wrapped Caddy block"
snippet="$(mktemp)"
trap 'rm -f "$snippet"' EXIT
sed "s/__NIGHTWATCH_HOST__/$NIGHTWATCH_HOST/g" "$ROOT/deploy/Caddyfile.snippet" > "$snippet"
ssh_run "cat > /tmp/nightwatch.caddy" < "$snippet"
ssh_run "sudo cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.nightwatch.bak"
ssh_run "sudo python3 - /etc/caddy/Caddyfile /tmp/nightwatch.caddy" < "$ROOT/deploy/update_caddy.py"

if ! ssh_run "sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile"; then
  ssh_run "sudo cp /etc/caddy/Caddyfile.nightwatch.bak /etc/caddy/Caddyfile"
  echo "caddy validation failed; previous Caddyfile restored" >&2
  exit 1
fi

ssh_run "sudo systemctl reload caddy"

echo "==> waiting for https://$NIGHTWATCH_HOST/health"
public_ready=0
for _ in $(seq 1 45); do
  if curl -fsS --max-time 5 "https://$NIGHTWATCH_HOST/health"; then
    public_ready=1
    echo
    break
  fi
  sleep 2
done
if [[ "$public_ready" != 1 ]]; then
  ssh_run "sudo journalctl -u caddy -n 60 --no-pager" || true
  echo "public health check failed" >&2
  exit 1
fi

echo "==> deployed"
echo "health: https://$NIGHTWATCH_HOST/health"

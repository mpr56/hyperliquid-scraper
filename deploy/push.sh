#!/usr/bin/env bash
# Deploy from your laptop to the server in one command (first install and every update):
#   deploy/push.sh ubuntu@<server-ip> [path/to/key.pem]
# Copies the code (and your local .env, if you have one) and runs deploy/install.sh there.
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "usage: deploy/push.sh ubuntu@<server-ip> [path/to/key.pem]"; exit 1
fi
HOST="$1"
KEY="${2:-}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

SSH_OPTS=(-o StrictHostKeyChecking=accept-new)
if [ -n "$KEY" ]; then
  chmod 600 "$KEY"
  SSH_OPTS+=(-i "$KEY")
fi

echo "==> copying code to $HOST"
rsync -az --delete -e "ssh ${SSH_OPTS[*]}" \
  --exclude .git --exclude .venv --exclude '*.db' --exclude .env --exclude KILL \
  --exclude .superpowers --exclude .pytest_cache --exclude __pycache__ \
  "$ROOT"/ "$HOST":hl-copybot-src/
if [ -f "$ROOT/.env" ]; then
  echo "==> copying .env (secrets)"
  # umask makes the file 600 from creation; macOS's openrsync has no --chmod
  ssh "${SSH_OPTS[@]}" "$HOST" 'umask 077 && cat > "$HOME/hl-copybot-src/.env"' < "$ROOT/.env"
fi

echo "==> installing"
ssh "${SSH_OPTS[@]}" "$HOST" 'sudo bash "$HOME/hl-copybot-src/deploy/install.sh" "$HOME/hl-copybot-src"'

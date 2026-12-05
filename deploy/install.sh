#!/usr/bin/env bash
# Install or update the bot ON THE SERVER (Ubuntu 24.04). Safe to re-run.
#   sudo bash install.sh /path/to/copied/source
# Normally run for you by deploy/push.sh from your laptop.
set -euo pipefail

SRC="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
APP=/opt/hl-copybot

if [ "$(id -u)" -ne 0 ]; then echo "run as root (sudo)"; exit 1; fi

echo "==> packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv rsync >/dev/null
python3 -c 'import sys; assert sys.version_info >= (3, 12), sys.version' \
  || { echo "need Python 3.12+ (use Ubuntu 24.04)"; exit 1; }

echo "==> user + code in $APP"
id copybot >/dev/null 2>&1 || useradd --system --create-home --home-dir "$APP" --shell /usr/sbin/nologin copybot
mkdir -p "$APP"
# excluded paths are also protected from --delete, so the server's database, .env and KILL file survive updates
rsync -a --delete \
  --exclude .git --exclude .venv --exclude '*.db' --exclude .env --exclude KILL \
  --exclude .superpowers --exclude .pytest_cache --exclude __pycache__ \
  "$SRC"/ "$APP"/
if [ -f "$SRC/.env" ]; then
  install -m 600 "$SRC/.env" "$APP/.env"
  rm -f "$SRC/.env"
elif [ ! -f "$APP/.env" ]; then
  install -m 600 "$APP/.env.example" "$APP/.env"
fi
chown -R copybot:copybot "$APP"
chmod 600 "$APP/.env"

echo "==> python env"
runuser -u copybot -- python3 -m venv "$APP/.venv"
runuser -u copybot -- "$APP/.venv/bin/pip" install -q --upgrade pip
runuser -u copybot -- "$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

echo "==> tests"
(cd "$APP" && runuser -u copybot -- .venv/bin/python -m pytest -q -p no:cacheprovider | tail -1)

if [ -n "${SKIP_SYSTEMD:-}" ]; then
  echo "==> SKIP_SYSTEMD set: not installing the service"
  exit 0
fi

echo "==> service"
install -m 644 "$APP/deploy/copybot.service" /etc/systemd/system/copybot.service
systemctl daemon-reload
systemctl enable copybot >/dev/null 2>&1
systemctl restart copybot
sleep 5
systemctl --no-pager --lines=0 status copybot || true
echo
echo "Done. Logs: sudo journalctl -u copybot -f"
echo "Secrets:   sudo -u copybot nano $APP/.env   then   sudo systemctl restart copybot"

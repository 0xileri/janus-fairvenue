#!/bin/bash
# Installs or updates JANUS on a VPS prepared by vps-bootstrap.sh. Run it in WSL (or any Linux)
# from this checkout:
#   deploy/vps-install.sh HOST [ssh_key]          (default key ~/.ssh/janus_tokyo)
#   JANUS_ADMIN=ubuntu deploy/vps-install.sh HOST (AWS: the admin login is ubuntu, not root)
# It copies the committed HEAD as a git bundle (the server needs no GitHub login) and the local,
# gitignored config.toml to /home/janus/janus, runs the offline tests on the server, writes the
# paths-only env file if missing, and installs the systemd unit and the health timer if missing.
# A new unit starts in OBSERVE mode: public reads only, no key, no orders. It refuses to run while
# JANUS is running: upgrade a running server with deploy/vps-upgrade.sh instead.
set -euo pipefail
HOST="${1:?usage: vps-install.sh HOST [ssh_key]}"
KEY="${2:-$HOME/.ssh/janus_tokyo}"
ADMIN="${JANUS_ADMIN:-root}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
SSH_OPTS=(-i "$KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)
cd "$DIR"

if [ -n "$(git status --porcelain -- janus tests pyproject.toml)" ]; then
  echo "Uncommitted changes in janus/, tests/ or pyproject.toml. The server gets HEAD only: commit first."
  exit 1
fi
[ -f config.toml ] || { echo "config.toml missing (copy config.example.toml and review it)."; exit 1; }
SHA=$(git rev-parse HEAD)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
git bundle create -q "$TMP/janus.bundle" HEAD
if ssh "${SSH_OPTS[@]}" "janus@$HOST" 'systemctl is-active -q janus'; then
  echo "JANUS is running on $HOST: nothing was copied. Use deploy/vps-upgrade.sh to upgrade it."
  exit 1
fi
echo "== copying JANUS $(git log -1 --format='%h %s')"
ssh "${SSH_OPTS[@]}" "janus@$HOST" 'umask 077 && mkdir -p ~/deploy-in'
scp -q "${SSH_OPTS[@]}" "$TMP/janus.bundle" config.toml "janus@$HOST:deploy-in/"

ssh "${SSH_OPTS[@]}" "janus@$HOST" SHA="$SHA" bash -euo pipefail -s <<'EOF'
umask 077
[ -d ~/janus/.git ] || git init -q ~/janus
cd ~/janus
git fetch -q ~/deploy-in/janus.bundle HEAD
git checkout -q -f --detach "$SHA"
test "$(git rev-parse HEAD)" = "$SHA"
install -m 600 ~/deploy-in/config.toml ~/janus/config.toml
rm -rf ~/deploy-in
echo "== tests on the server"
~/venv/bin/python -B -m unittest discover -s tests -t . </dev/null 2>&1 | tail -5
mkdir -p ~/.janus/keys ~/.janus/custody ~/.janus/logs
chmod 700 ~/.janus ~/.janus/keys ~/.janus/custody ~/.janus/logs
if [ ! -e ~/.janus/janus.env ]; then
  cat >~/.janus/janus.env <<ENV
# Paths only. Never put key contents here.
FAIRVENUE_BOT_KEY_PATH=$HOME/.janus/keys/bot-key.json
FAIRVENUE_BOT_KEY_INCOMING_PATH=$HOME/.janus/keys/incoming.json
FAIRVENUE_INSTALLATION_PATH=$HOME/.janus/installation.json
FAIRVENUE_CUSTODY_DIR=$HOME/.janus/custody
JANUS_DB_PATH=$HOME/.janus/janus.sqlite
ENV
  chmod 600 ~/.janus/janus.env
  echo "wrote ~/.janus/janus.env (paths only)"
fi
EOF

echo "== systemd unit"
ssh "${SSH_OPTS[@]}" "$ADMIN@$HOST" sudo -n bash -euo pipefail -s <<'EOF'
if [ -e /etc/systemd/system/janus.service ]; then
  echo "janus.service exists and was left as is ($(systemctl is-active janus))."
  grep '^ExecStart=' /etc/systemd/system/janus.service
  echo "After an update, restart it yourself: sudo systemctl restart janus"
else
  install -m 644 /home/janus/janus/deploy/janus.service.example /etc/systemd/system/janus.service
  install -m 644 /home/janus/janus/deploy/janus-health.service /etc/systemd/system/janus-health.service
  install -m 644 /home/janus/janus/deploy/janus-health.timer /etc/systemd/system/janus-health.timer
  systemctl daemon-reload
  systemctl enable --now janus
  systemctl enable --now janus-health.timer
  sleep 5
  echo "janus.service installed in OBSERVE mode: $(systemctl is-active janus)"
fi
EOF
echo "== done: JANUS $SHA on $HOST"

#!/bin/bash
# Keeps JANUS live inside WSL and restarts it after a crash (for a Windows PC; on a VPS
# use the systemd unit instead). Usage: run-janus-wsl.sh [live|observe]
# Stop: touch ~/.janus/STOP   (JANUS cancels its orders and exits; this loop then ends)
set -u
MODE="${1:-live}"
J="$HOME/.janus"
PY="${JANUS_PYTHON:-$HOME/fairvenue/agent-kit/.native-venv/bin/python}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$J/logs" && chmod 700 "$J" "$J/logs"
exec 9>"$J/supervisor.lock"
if ! flock -n 9; then
  echo "Another JANUS supervisor is already running." >&2
  exit 1
fi
set -a; . "$J/janus.env"; set +a
cd "$DIR"
ARGS=(observe --config config.toml)
[ "$MODE" = "live" ] && ARGS=(live --confirm-testnet --config config.toml)
while [ ! -e "$J/STOP" ]; do
  echo "$(date -u +%FT%TZ) starting janus ${ARGS[0]}" >>"$J/logs/supervisor.log"
  "$PY" -B -m janus "${ARGS[@]}" >/dev/null 2>>"$J/logs/supervisor.log"
  code=$?
  [ -e "$J/STOP" ] && break
  echo "$(date -u +%FT%TZ) janus exited with $code, restarting in 30 s" >>"$J/logs/supervisor.log"
  sleep 30
done
echo "$(date -u +%FT%TZ) supervisor stopped (STOP file present)" >>"$J/logs/supervisor.log"

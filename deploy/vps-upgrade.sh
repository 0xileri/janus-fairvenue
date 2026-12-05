#!/bin/bash
# Upgrades a running JANUS on a VPS to the committed HEAD with one short restart (about 30 s).
# Run it in WSL (or any Linux) from this checkout, only when the operator approved the restart:
#   JANUS_ADMIN=ubuntu deploy/vps-upgrade.sh HOST [--key ssh_key] [--any-minute]
# 1. Copies HEAD (git bundle) and the local config.toml to the server and runs the offline
#    tests there in a separate folder (~/janus-next). Nothing running is touched until they
#    pass and the config loads with the new code.
# 2. Refuses minutes 50-09 of every hour (hourly flatten, the stamp at hh:00-05) and 23:30-00:10
#    UTC (pre-midnight flatten, day open) unless --any-minute.
# 3. As the admin (sudo): stops janus (graceful: kill-all, final snapshot), checks out the new
#    commit, installs config.toml, writes the new janus.service with the SAME ExecStart (live
#    stays live, observe stays observe), installs the health timer, starts janus, and waits for
#    READY and a fresh heartbeat. Old unit and config are kept as .bak-<time> files.
# 4. If the new version does not come up, it restores the old unit, config and commit, starts
#    that again, and exits 1.
set -euo pipefail
HOST="${1:?usage: vps-upgrade.sh HOST [--key ssh_key] [--any-minute]}"; shift
KEY="$HOME/.ssh/janus_tokyo"; ANY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --key) KEY="$2"; shift ;;
    --any-minute) ANY=1 ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
  shift
done
ADMIN="${JANUS_ADMIN:-root}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
SSH_OPTS=(-i "$KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)
cd "$DIR"

if [ -n "$(git status --porcelain -- janus tests deploy pyproject.toml)" ]; then
  echo "Uncommitted changes in janus/, tests/, deploy/ or pyproject.toml. The server gets HEAD only: commit first."
  exit 1
fi
[ -f config.toml ] || { echo "config.toml missing."; exit 1; }

window_ok() {
  local h m
  h=$((10#$(date -u +%H))); m=$((10#$(date -u +%M)))
  if [ "$m" -ge 50 ] || [ "$m" -lt 10 ]; then return 1; fi
  if [ "$h" -eq 23 ] && [ "$m" -ge 30 ]; then return 1; fi
  return 0
}
if [ "$ANY" = 0 ] && ! window_ok; then
  echo "It is $(date -u +%H:%M) UTC: too close to an hour or day boundary. Run it between hh:10 and hh:49"
  echo "(not after 23:30 UTC), or pass --any-minute."
  exit 1
fi

SHA=$(git rev-parse HEAD)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
git bundle create -q "$TMP/janus.bundle" HEAD
echo "== staging JANUS $(git log -1 --format='%h %s') on $HOST"
ssh "${SSH_OPTS[@]}" "janus@$HOST" 'umask 077 && mkdir -p ~/deploy-in'
scp -q "${SSH_OPTS[@]}" "$TMP/janus.bundle" config.toml "janus@$HOST:deploy-in/"
ssh "${SSH_OPTS[@]}" "janus@$HOST" SHA="$SHA" bash -euo pipefail -s <<'EOF'
umask 077
cd ~/janus
git fetch -q ~/deploy-in/janus.bundle HEAD
git cat-file -e "$SHA^{commit}"
rm -rf ~/janus-next && mkdir -p ~/janus-next
git archive "$SHA" | tar -x -C ~/janus-next
install -m 600 ~/deploy-in/config.toml ~/janus-next/config.toml
rm -rf ~/deploy-in
cd ~/janus-next
if ! ~/venv/bin/python -B -m unittest discover -s tests -t . </dev/null >~/janus-next/tests.log 2>&1; then
  tail -30 ~/janus-next/tests.log; echo "TESTS FAILED on the server: nothing was changed."; exit 1
fi
grep -E '^(Ran|OK)' ~/janus-next/tests.log | tr '\n' ' '; echo
~/venv/bin/python -B -c "from janus.config import load; load('config.toml')" \
  || { echo "config.toml does not load with the new code: nothing was changed."; exit 1; }
echo "staged and tested in ~/janus-next"
EOF

if [ "$ANY" = 0 ] && ! window_ok; then
  echo "Staging took us to $(date -u +%H:%M) UTC, inside a boundary window. Nothing was restarted: run it again later."
  exit 1
fi

echo "== restart on $SHA"
ssh "${SSH_OPTS[@]}" "$ADMIN@$HOST" sudo -n env SHA="$SHA" bash -euo pipefail -s <<'EOF'
J=/home/janus
UNIT=/etc/systemd/system/janus.service
NEXT=$J/janus-next
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
as_janus() { sudo -u janus -H bash -euo pipefail -c "$1"; }
OLD_SHA=$(as_janus "git -C $J/janus rev-parse HEAD")
OLD_EXEC=$(grep '^ExecStart=' "$UNIT")
WORK=$(mktemp -d)
sed -e 's|^ExecStart=\(.* janus observe .*\)$|# ExecStart=\1|' \
    -e 's|^# ExecStart=\(.* janus live .*\)$|ExecStart=\1|' "$NEXT/deploy/janus.service.example" >"$WORK/live"
cp "$NEXT/deploy/janus.service.example" "$WORK/observe"
NEW=""
for candidate in "$WORK/live" "$WORK/observe"; do
  if [ "$(grep -c '^ExecStart=' "$candidate")" = 1 ] && [ "$(grep '^ExecStart=' "$candidate")" = "$OLD_EXEC" ]; then
    NEW=$candidate
  fi
done
if [ -z "$NEW" ]; then
  echo "The current ExecStart is not one of the template's lines, so the mode cannot be kept safely:"
  echo "  $OLD_EXEC"
  echo "Nothing was changed. Edit the unit by hand."; exit 1
fi
mkdir -p "$WORK/check" && cp "$NEW" "$WORK/check/janus.service"
if systemd-analyze verify "$WORK/check/janus.service" 2>&1 | grep -E 'Unknown (key|section)|[Ii]nvalid'; then
  echo "systemd rejects a line in the new unit: nothing was changed."; exit 1
fi
echo "mode kept: $(grep -oE 'janus (live|observe)' <<<"$OLD_EXEC")"

rollback() {
  echo "== ROLLBACK to $OLD_SHA"
  systemctl stop janus || true
  cp -a "$UNIT.bak-$STAMP" "$UNIT"
  as_janus "cd $J/janus && git checkout -q -f --detach $OLD_SHA && install -m 600 config.toml.bak-$STAMP config.toml"
  systemctl disable --now janus-health.timer 2>/dev/null || true
  systemctl daemon-reload
  systemctl start janus || true
  sleep 10
  echo "after rollback: $(systemctl is-active janus), $(as_janus "git -C $J/janus rev-parse --short HEAD")"
  exit 1
}

echo "== stopping janus (graceful: kill-all, final snapshot)"
T0=$(date +%s)
systemctl stop janus
cp -a "$UNIT" "$UNIT.bak-$STAMP"
as_janus "cd $J/janus && cp -p config.toml config.toml.bak-$STAMP && git checkout -q -f --detach $SHA && test \"\$(git rev-parse HEAD)\" = $SHA && install -m 600 $NEXT/config.toml config.toml"
install -m 644 "$NEW" "$UNIT"
install -m 644 "$NEXT/deploy/janus-health.service" /etc/systemd/system/janus-health.service
install -m 644 "$NEXT/deploy/janus-health.timer" /etc/systemd/system/janus-health.timer
systemctl daemon-reload
echo "== starting"
systemctl start janus || rollback
STARTED=$(date +%s)
PID=$(systemctl show janus -p MainPID --value)
ok=0
for _ in $(seq 1 30); do
  sleep 3
  if [ "$(systemctl is-active janus)" != active ]; then break; fi
  BEAT=$J/.janus/heartbeat.json
  if [ -f "$BEAT" ] && [ "$(stat -c %Y "$BEAT")" -ge "$STARTED" ] \
     && grep -q "\"pid\": $PID[,}]" "$BEAT"; then ok=1; break; fi
done
[ "$ok" = 1 ] || rollback
systemctl enable --now janus-health.timer >/dev/null 2>&1
systemctl start janus-health.service || true
echo "janus: $(systemctl is-active janus), pid $PID, down for about $((STARTED - T0)) s"
systemctl show janus -p Type -p Restart -p WatchdogUSec -p NRestarts | tr '\n' ' '; echo
echo "health timer: $(systemctl is-active janus-health.timer)"
cat $J/.janus/health.txt 2>/dev/null || true
rm -rf "$WORK"
EOF
echo "== done: JANUS $SHA on $HOST. Check it with deploy/remote-status.sh $HOST"

#!/bin/bash
# Read-only status of a JANUS on a VPS. Run it in WSL (or any Linux) on the PC:
#   deploy/remote-status.sh HOST [--report YYYY-MM-DD] [--log N] [--key ssh_key]
# Prints the service state and mode, the clock, the current key's expiry and time left (from
# the log, never from the key file), whether a renewed key is waiting, and `janus status`.
#   --report DAY  also writes and prints `janus report` for that UTC day
#   --log N       also prints the last N lines of janus.log and the service's warnings (7 days)
# It changes nothing on the server except writing the requested report file.
set -uo pipefail
HOST="${1:?usage: remote-status.sh HOST [--report YYYY-MM-DD] [--log N] [--key ssh_key]}"; shift
KEY="$HOME/.ssh/janus_tokyo"; DAY=""; LOGN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --report) DAY="$2"; shift ;;
    --log) LOGN="$2"; shift ;;
    --key) KEY="$2"; shift ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
  shift
done
[ -z "$DAY" ] || [[ "$DAY" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "--report needs YYYY-MM-DD"; exit 1; }
[[ "$LOGN" =~ ^[0-9]+$ ]] || { echo "--log needs a number"; exit 1; }
ssh -i "$KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 \
  "janus@$HOST" "DAY=$DAY LOGN=$LOGN bash -s" <<'R'
mode=$(systemctl show janus -p ExecStart --value | grep -oE 'janus (live|observe|dry-run)' | head -1)
echo "service: $(systemctl is-active janus) (${mode:-unknown}), since $(systemctl show janus -p ActiveEnterTimestamp --value)"
echo "unit: $(systemctl show janus -p Type -p Restart -p WatchdogUSec -p NRestarts | tr '\n' ' ')"
echo "health timer: $(systemctl is-active janus-health.timer 2>/dev/null || true)"
[ -f ~/.janus/health.txt ] && echo "health: $(cat ~/.janus/health.txt)"
echo "clock: $(date -u +%FT%TZ), NTP synchronized: $(timedatectl show -p NTPSynchronized --value)"
~/venv/bin/python -B - <<'PY'
import datetime as dt, json, os
# The last key line in janus.log: key (start), key_rotated, key_expiring or key_expired.
event = None
try:
    with open(os.path.expanduser("~/.janus/logs/janus.log"), encoding="utf-8") as f:
        for text in f:
            if '"event": "key' in text and "{" in text:
                try:
                    found = json.loads(text[text.index("{"):])
                except ValueError:
                    continue
                if found.get("event") == "key_expired" or found.get("expires_utc"):
                    event = found
except OSError:
    pass
if event is None:
    print("key: no key event in janus.log")
elif event.get("event") == "key_expired":
    print("key: EXPIRED, JANUS signs nothing until a renewed key arrives")
else:
    expires = dt.datetime.fromisoformat(event["expires_utc"])
    hours = (expires - dt.datetime.now(dt.timezone.utc)).total_seconds() / 3600
    print(f"key: agent {str(event.get('agent', '?'))[:8]}..., expires {expires:%Y-%m-%d %H:%M} UTC,",
          f"{hours:.1f} h left" if hours > 0 else "EXPIRED")
print("renewed key waiting:", "yes" if os.path.exists(os.path.expanduser("~/.janus/keys/incoming.json")) else "no")
PY
cd ~/janus && set -a && . ~/.janus/janus.env && set +a
~/venv/bin/python -B -m janus status --config config.toml 2>&1 | head -25
if [ -n "$DAY" ]; then
  echo "== report $DAY"
  ~/venv/bin/python -B -m janus report --config config.toml --day "$DAY" >/dev/null 2>&1 \
    && cat ~/.janus/reports/janus-report-"$DAY".md || echo "report failed"
fi
if [ "$LOGN" -gt 0 ]; then
  echo "== last $LOGN lines of janus.log"; tail -n "$LOGN" ~/.janus/logs/janus.log
  echo "== service warnings, 7 days"; journalctl -u janus --since -7d -p warning --no-pager -q | tail -n 50
fi
R

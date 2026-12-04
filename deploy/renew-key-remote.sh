#!/bin/bash
# Gives a JANUS on a VPS a new key (TS2 keys last 24 hours). Run it in WSL on the computer whose
# browser downloads the key. It waits for a NEW download of "Create API key & download JSON",
# streams it over SSH into the server owner-only, checks the size arrived intact, then deletes
# the download. The key is never opened or printed. A running JANUS swaps to it by itself.
#
# Usage: renew-key-remote.sh HOST [downloads_dir] [--first] [--key ssh_key]
#   downloads_dir  default /mnt/c/Users/$USER_WIN/Downloads if it exists, else ~/Downloads
#   --first        store the server's first key at keys/bot-key.json instead of keys/incoming.json
# Don't run it while renew-key.sh or the MCP connect_account also waits for a key download.
set -euo pipefail
HOST="${1:?usage: renew-key-remote.sh HOST [downloads_dir] [--first] [--key ssh_key]}"; shift
DL=""; TARGET=incoming.json; KEY="$HOME/.ssh/janus_tokyo"
while [ $# -gt 0 ]; do
  case "$1" in
    --first) TARGET=bot-key.json ;;
    --key) KEY="$2"; shift ;;
    *) DL="$1" ;;
  esac
  shift
done
if [ -z "$DL" ]; then
  WIN_USER=$(cmd.exe /c 'echo %USERNAME%' 2>/dev/null | tr -d '\r' || true)
  DL="/mnt/c/Users/${WIN_USER:-none}/Downloads"
  [ -d "$DL" ] || DL="$HOME/Downloads"
fi
SSH=(ssh -i "$KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "janus@$HOST")
PAGE="https://app.fairvenue.xyz/?setup=api-key#native-agent-key"

set +e; "${SSH[@]}" "test -e ~/.janus/keys/$TARGET"; rc=$?; set -e
case $rc in
  0) echo "The server already has keys/$TARGET. Nothing to do."; exit 0 ;;
  1) ;;
  *) echo "Cannot reach janus@$HOST over SSH (exit $rc)."; exit 1 ;;
esac
if find "$DL" -maxdepth 1 -type f -name 'fairvenue*.json' | grep -q .; then
  echo "A fairvenue*.json is already in $DL. Move it away first, then run again."; exit 1
fi
for opener in "$HOME/.fairvenue-bin/xdg-open" wslview xdg-open; do
  if command -v "$opener" >/dev/null 2>&1 && "$opener" "$PAGE" >/dev/null 2>&1; then break; fi
done
echo "Opened (or open) $PAGE, then click Create API key & download JSON. Waiting up to 15 minutes in $DL ..."
for _ in $(seq 1 900); do
  f=$(find "$DL" -maxdepth 1 -type f -name 'fairvenue*.json' | head -1)
  if [ -n "$f" ]; then
    sleep 2
    size=$(stat -c %s "$f")
    got=$("${SSH[@]}" "set -e; umask 077; mkdir -p ~/.janus/keys; chmod 700 ~/.janus ~/.janus/keys
      t=~/.janus/keys/.upload.\$\$; cat >\"\$t\"; chmod 600 \"\$t\"
      if [ -e ~/.janus/keys/$TARGET ]; then rm -f \"\$t\"; echo exists; exit 0; fi
      mv \"\$t\" ~/.janus/keys/$TARGET; stat -c %s ~/.janus/keys/$TARGET" <"$f")
    if [ "$got" = "$size" ]; then
      rm -f "$f"
      echo "Key stored owner-only on $HOST as keys/$TARGET, download deleted."
      [ "$TARGET" = incoming.json ] && echo "JANUS switches to it within a few seconds."
      exit 0
    fi
    echo "Upload not confirmed (server said: $got). The download was kept in $DL."; exit 2
  fi
  sleep 1
done
echo "No key download arrived."; exit 2

#!/bin/bash
# Renews JANUS's key (TS2 keys last 24 hours). Waits for a NEW download of
# "Create API key & download JSON", moves it owner-only to the incoming path and
# deletes the download. Running JANUS swaps to it by itself. The key is never opened.
#
# Usage: renew-key.sh [downloads_dir]   (default ~/Downloads)
# Don't run it while another tool (for example the MCP connect_account) also waits for a key.
set -euo pipefail
DL="${1:-$HOME/Downloads}"
INCOMING="${FAIRVENUE_BOT_KEY_INCOMING_PATH:-$HOME/.janus/keys/incoming.json}"
PAGE="https://app.fairvenue.xyz/?setup=api-key#native-agent-key"
mkdir -p "$(dirname "$INCOMING")" && chmod 700 "$(dirname "$INCOMING")"
if [ -e "$INCOMING" ]; then echo "A renewed key is already waiting."; exit 0; fi
if find "$DL" -maxdepth 1 -type f -name 'fairvenue*.json' | grep -q .; then
  echo "A fairvenue*.json is already in $DL. Move it away first, then run again."; exit 1
fi
for opener in "$HOME/.fairvenue-bin/xdg-open" wslview xdg-open; do
  if command -v "$opener" >/dev/null 2>&1 && "$opener" "$PAGE" >/dev/null 2>&1; then break; fi
done
echo "Opened (or open) $PAGE, then click Create API key & download JSON. Waiting up to 15 minutes..."
for _ in $(seq 1 900); do
  f=$(find "$DL" -maxdepth 1 -type f -name 'fairvenue*.json' | head -1)
  if [ -n "$f" ]; then
    sleep 2
    install -m 600 "$f" "$INCOMING"
    rm -f "$f"
    echo "Renewed key stored owner-only. JANUS switches to it within a few seconds."
    exit 0
  fi
  sleep 1
done
echo "No key download arrived."; exit 2

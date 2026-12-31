#!/usr/bin/env bash
# Zet de Pi-app naar de Raspberry Pi (code uit deze repo; geen dubbele kopieën).
#   bash deploy-pi.sh            # naar ssh-alias 'pi' (pieter@192.168.68.116)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TARGET="${1:-pi}"
DEST="~/solar-pi/"

rsync -a --exclude 'var/' --exclude '__pycache__/' "$HERE/pi/" "$TARGET:$DEST"
rsync -a "$HERE/cascade_client.py" "$TARGET:$DEST"
rsync -a --exclude '__pycache__/' "$HERE/vendor/" "$TARGET:${DEST}vendor/"
ssh "$TARGET" 'mkdir -p ~/solar-pi/var && chmod 700 ~/solar-pi/var && ls ~/solar-pi'
echo "klaar; op de Pi: python3 ~/solar-pi/daemon.py --once"

#!/usr/bin/env bash
# Zet de Pi-app naar de Raspberry Pi (code uit deze repo; geen dubbele kopieën)
# en herstart daar solar-pi.service.
#   bash deploy-pi.sh            # naar ssh-alias 'pi'
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TARGET="${1:-pi}"
DEST="~/solar-pi/"

# Git-gate: alleen gecommitte en gepushte code gaat live.
if [ -n "$(git -C "$HERE" status --porcelain)" ]; then
    echo "Ongecommitte wijzigingen — eerst committen."; exit 1
fi
if git -C "$HERE" rev-parse -q --verify origin/main >/dev/null \
   && [ -n "$(git -C "$HERE" log --oneline origin/main..HEAD)" ]; then
    echo "Niet-gepushte commits — eerst pushen."; exit 1
fi

rsync -a --exclude 'var/' --exclude '__pycache__/' "$HERE/pi/" "$TARGET:$DEST"
rsync -a "$HERE/cascade_client.py" "$TARGET:$DEST"
rsync -a --exclude '__pycache__/' "$HERE/vendor/" "$TARGET:${DEST}vendor/"
ssh "$TARGET" 'set -e
  mkdir -p ~/solar-pi/var ~/.config/systemd/user && chmod 700 ~/solar-pi/var
  install -m 644 ~/solar-pi/solar-pi.service ~/.config/systemd/user/solar-pi.service
  systemctl --user daemon-reload
  systemctl --user enable -q solar-pi.service
  systemctl --user restart solar-pi.service
  systemctl --user is-active solar-pi.service'
echo "klaar; log op de Pi: tail -f ~/solar-pi/var/daemon.log"

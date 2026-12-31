#!/usr/bin/env bash
# Zet de solar.hodc.nl-vhost en zijn geheimen (link + cookie) live.
# Root nodig:  sudo bash /home/pieter/hodc/solar-monitor/deploy-vhost.sh
set -euo pipefail

REPO=/home/pieter/hodc/solar-monitor
SRC=$REPO/solar.hodc.nl.conf
DST=/etc/apache2/sites-available/solar.hodc.nl.conf
SECRETS_SRC=$REPO/solar-secrets.conf        # buiten git
SECRETS_DST=/etc/apache2/solar-secrets.conf

# Git-gate: alleen gecommitte en gepushte code gaat live.
g() { sudo -u pieter git -C "$REPO" "$@"; }
if [ -n "$(g status --porcelain)" ]; then
    echo "Ongecommitte wijzigingen — eerst committen."; exit 1
fi
if g rev-parse -q --verify origin/main >/dev/null \
   && [ -n "$(g log --oneline origin/main..HEAD)" ]; then
    echo "Niet-gepushte commits — eerst pushen."; exit 1
fi
[ -f "$SECRETS_SRC" ] || { echo "$SECRETS_SRC ontbreekt (zie solar-secrets.conf.example)"; exit 1; }

BAK="${DST}.bak.$(date +%Y%m%d%H%M%S)"
cp -a "$DST" "$BAK"
install -m 600 -o root -g root "$SECRETS_SRC" "$SECRETS_DST"
install -m 644 -o root -g root "$SRC" "$DST"

if ! apache2ctl configtest; then
    echo "configtest faalde — oude vhost terugzetten"
    cp -a "$BAK" "$DST"
    exit 1
fi

systemctl reload apache2
echo "Apache herladen. Test:"
echo "  curl -sS -o /dev/null -w '%{http_code}\\n' -X POST https://solar.hodc.nl/ingest"

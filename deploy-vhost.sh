#!/usr/bin/env bash
# Zet de bijgewerkte solar.hodc.nl-vhost (met /enroll en /ingest) live.
# Root nodig:  sudo bash /home/pieter/hodc/solar-monitor/deploy-vhost.sh
set -euo pipefail

SRC=/home/pieter/hodc/solar-monitor/solar.hodc.nl.conf
DST=/etc/apache2/sites-available/solar.hodc.nl.conf
BAK="${DST}.bak.$(date +%Y%m%d%H%M%S)"

cp -a "$DST" "$BAK"
install -m 644 -o root -g root "$SRC" "$DST"

if ! apache2ctl configtest; then
    echo "configtest faalde — oude vhost terugzetten"
    cp -a "$BAK" "$DST"
    exit 1
fi

systemctl reload apache2
echo "Apache herladen. Test:"
echo "  curl -sS -o /dev/null -w '%{http_code}\\n' -X POST https://solar.hodc.nl/ingest"

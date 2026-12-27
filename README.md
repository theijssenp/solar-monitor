# solar.hodc.nl — Solar of Things lokaal dashboard

Alleen-lezen monitor van de DatouBoss 11 kW omvormer via de **Solar of Things / Siseli-cloud**
(API: `https://solar.siseli.com/apis`). De server pollt de cloud, cachet states in
`state.json`/`history/*.csv` en serveert een eigen dashboard op poort 8080
(Apache `solar.hodc.nl` proxyt ernaartoe).

## Bestanden
| bestand | rol | git |
|---|---|---|
| `main.py` | alles: login, poller, SoC-schatting, HTTP-server + dashboard | ✅ |
| `solar.hodc.nl.conf` | Apache-vhost (reverse-proxy naar :8080) | ✅ |
| `config.json` | account, device-id, tokens — **secret** | ❌ git-ignored |
| `state.json`, `soc.json` | laatste cloud-state + SoC-integratie | ❌ git-ignored |
| `history/` | dag-CSV's (102 kolommen) | ❌ git-ignored |

## Omgevingsvariabelen
| variabele | default | betekenis |
|---|---|---|
| `SOT_APP_SECRET` | *(geen — verplicht)* | portal app secret; **alleen via environment**, nooit in code |
| `SOT_DIR` | map van `main.py` | waar config/state/history staan |
| `SOT_CONFIG`/`SOT_STATE`/`SOT_HIST`/`SOT_SOC` | onder `SOT_DIR` | losse paden |
| `SOT_PORT` | `8080` | luisterpoort |
| `SOT_POLL` | `30` | poll-interval in s |
| `SOT_BASE_URL` | `https://solar.siseli.com/apis` | cloud-endpoint |
| `SOT_APP_ID` | `rBrTRfAPXz` | publieke portal-id |

## Draaien
```bash
export SOT_APP_SECRET='***'
python3 main.py once     # één cloud-poll, writes state.json
python3 main.py serve    # dashboard op :8080 (poller als thread)
python3 main.py login    # interactief inloggen (schrijft config.json, 0600)
```

## Secrets-regel
`config.json` (tokens, md5-wachtwoordhash) en `SOT_APP_SECRET` horen **nooit** in git.
De `.gitignore` houdt `config.json`/`state.json`/`soc.json`/`history/` buiten.

## Apache
`/etc/apache2/sites-available/solar.hodc.nl.conf` = reverse-proxy + cookie-poort.
Deze repo-map bevat een referentie-copy; de actieve vhost staat in `/etc/apache2`.

## Herkomst
Overgezet uit `/home/claude/sot-monitor` (dec 2026) naar `~/hodc/solar-monitor`,
zodat het onder git en eigen beheer valt.

# Solar Monitor

Een kleine, **alleen-lezen** monitor voor hybride omvormers die aangesloten zijn op
het **Solar of Things / Siseli**-cloudplatform. De tool logt zelf in op de cloud met
jouw account, haalt periodiek de telemetrie op, bewaart een lokale historie en toont
alles op een compacte webpagina met grafieken.

- Puur **Python standaardbibliotheek** — geen externe pakketten nodig.
- Leest alleen uit; verandert **nooit** een instelling van de omvormer.
- Dashboard met tegels, een vermogensgrafiek (PV / verbruik / aggregaat) en een
  accugrafiek (laad-/ontlaadstroom als één lijn door nul, plus een geschat accu-%).

![Dashboard](docs/screenshot.png)

## Snelstart

```bash
# 1. Vul je Solar of Things-inloggegevens in (interactief, zie hieronder)
python3 main.py login

# 2. Start de monitor (poller + webserver)
python3 main.py serve
# open daarna http://localhost:8080
```

## Inloggegevens van Solar of Things invullen

Je logt één keer interactief in; je wachtwoord wordt **niet** als platte tekst
opgeslagen (alleen een MD5-hash, zoals de app zelf ook doet).

```bash
python3 main.py login
```

Je wordt gevraagd om:

1. **Account** — het e-mailadres of de gebruikersnaam van je Solar of Things-account
   (hetzelfde waarmee je in de app inlogt).
2. **Wachtwoord** — wordt direct omgezet naar een hash en daarna weggegooid.

Daarna zoekt de tool de apparaten onder je account op; kies het juiste apparaat.
Alles wordt bewaard in `config.json` in je gegevensmap (zie `SOT_DIR`):

| sleutel         | inhoud                                             |
|-----------------|----------------------------------------------------|
| `account`       | je account (e-mail/gebruikersnaam)                 |
| `password_hash` | MD5-hash van je wachtwoord (geen platte tekst)     |
| `device_id`     | gekozen apparaat                                   |
| `token` / `refresh_token` | sessietokens, automatisch vernieuwd      |

> `config.json` bevat je persoonlijke login — **niet** committen (staat in
> `.gitignore`).

### Portal-identiteit (app-secret)

Het platform ondertekent verzoeken met een vaste **portal-app-identiteit** (niet je
persoonlijke wachtwoord). Geef die mee via de omgeving, zodat ze niet in de code staan:

```bash
export SOT_APP_ID=...        # app-id van het Solar of Things-portaal
export SOT_APP_SECRET=...    # bijbehorende app-secret
```

## Configuratie (omgevingsvariabelen)

| variabele        | standaard            | betekenis                                        |
|------------------|----------------------|--------------------------------------------------|
| `SOT_DIR`        | `/opt/sot-monitor`   | map voor `config.json`, `state.json`, `soc.json`, `history/` |
| `SOT_PORT`       | `8080`               | poort van de webpagina                           |
| `SOT_POLL`       | `30`                 | ophaalinterval in seconden (de cloud ververst ~elke 5 min; ~120 is netjes) |
| `SOT_APP_ID`     | ingebouwd            | portal-app-id                                    |
| `SOT_APP_SECRET` | ingebouwd            | portal-app-secret                                |

Een voorbeeldbestand staat in [`sample.env`](sample.env).

## Commando's

| commando            | wat het doet                                              |
|---------------------|-----------------------------------------------------------|
| `main.py login`     | interactief inloggen en het apparaat kiezen               |
| `main.py serve`     | de cloud pollen, historie loggen en de webpagina serveren |
| `main.py once`      | één meting ophalen en tonen (handig om te testen)         |

## Als service (systemd, voorbeeld)

```ini
[Unit]
Description=Solar Monitor
After=network-online.target

[Service]
EnvironmentFile=%h/.config/solar-monitor.env
ExecStart=/usr/bin/python3 /pad/naar/main.py serve
Restart=always

[Install]
WantedBy=default.target
```

## Binnenkort: lokale uitlezing via twee USB-aansluitingen

Er komt een versie aan die **niet van de cloud afhankelijk** is, maar lokaal uitleest
via **twee USB-aansluitingen**:

1. **Omvormer** — via een USB‑naar‑RS232-kabel (Voltronic/Axpert-protocol) rechtstreeks
   uit de omvormer.
2. **Accu (BMS)** — via de **Pylontech-console** (USB), voor de echte SOC, pak‑spanning,
   laad-/ontlaadstroom, per-cel-spanningen en temperaturen.

Zo kan de monitor ook draaien zonder internet/clouddongle, met nauwkeuriger accugegevens.

## Let op

- Alleen-lezen; er wordt niets naar de omvormer geschreven.
- De data gaat alleen naar jouw eigen machine en naar het Solar of Things-platform
  (waar je apparaat toch al mee praat).

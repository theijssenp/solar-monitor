# Plan: lokale uitlezing via USB + SSD voor de Raspberry Pi

Doel: de omvormer en de accu's **lokaal** uitlezen met de Pi (zonder afhankelijk te
zijn van de cloud/dongle), terwijl de **data en de website op herm** blijven draaien.
Dit document beschrijft wat er moet gebeuren zodra de kabels en de SSD binnen zijn.

## Huidige situatie (uitgangspunt)

- **Pi:** Raspberry Pi 4, hostname `SC01RSP`, Debian 12 (64-bit). Nu **wifi-only** op
  `192.168.68.116` (netwerk *speedweb*). Draait nu niets productioneels.
- **Omvormer:** Datouboss 11kW (DT4811B). Communicatie via **RS232 (RJ45)**, 2400 8N1.
  De wifi-dongle (Solar Plug-RWB1-06R) zit nu in die ene RS232/COM-poort en voedt de
  cloud (Solar of Things).
- **Accu's:** 4× Pylontech US5000C Plus (48V, 4.8kWh elk ≈ 19.2 kWh). BMS-link met de
  omvormer werkt niet; omvormer staat in handmatige modus. Elke pack beschermt z'n
  eigen cellen.
- **Site/data:** draait op **herm** (`/home/pieter/hodc/solar-monitor`), leest nu via de
  cloud. Geschat accu-% via coulomb-telling.

> ⚠️ **Netwerk-knelpunt (eerst oplossen):** de Pi zit op `192.168.68.x` en herm op
> `192.168.0.x`; die netwerken routeren **niet** naar elkaar. Voordat de Pi data naar
> herm kan sturen, moet dit opgelost worden — zie "Openstaande beslissingen".

---

## Besteld / gekozen hardware

| onderdeel | keuze |
|---|---|
| SSD | Lexar NS100 256GB 2.5" SATA |
| SSD-behuizing | UGREEN 2.5" USB 3.0 → SATA (ASMedia-chip) |
| Omvormer-kabel | USB → RS232 voor Voltronic/Axpert (2400 8N1) |
| Accu-kabel | Pylontech console (USB → RS232-RJ45, 115200) |

---

## A. SSD in gebruik nemen (als de SSD binnen is)

De Pi 4 kan rechtstreeks van USB booten. Gebruik de **blauwe USB 3.0-poorten** en de
officiële 3A-voeding.

1. Behuizing + SSD aansluiten, chip controleren:
   ```bash
   lsusb              # ASMedia = goed; JMicron (152d) = vermijden
   lsblk -o NAME,SIZE,TRAN,MODEL
   ```
2. Bootloader bijwerken en bootvolgorde op USB-eerst:
   ```bash
   sudo rpi-eeprom-update -a        # daarna reboot
   vcgencmd bootloader_version
   rpi-eeprom-config                # BOOT_ORDER bekijken
   # USB vóór SD: BOOT_ORDER=0xf14  (zetten via: sudo rpi-eeprom-config --edit)
   ```
3. Systeem van SD → SSD klonen (bijv. met `rpi-clone` of `dd`), of een verse Raspberry
   Pi OS op de SSD flashen.
4. Testen dat hij **van de SSD** boot (SD eruit), daarna SD weglaten.
5. Mocht USAP haperen (zeldzaam bij ASMedia): `usb-storage.quirks=…:u` in
   `/boot/firmware/cmdline.txt` als noodoplossing.

---

## B. Omvormer uitlezen (USB-RS232-kabel)

1. Kabel in de Pi; apparaat verschijnt als `/dev/ttyUSB0` (controleer met `dmesg | tail`
   en `ls /dev/ttyUSB*`).
2. **Instellingen: 2400 baud, 8N1** (Voltronic-protocol, QPIGS/QPIRI).
3. De al geïnstalleerde monitor op de Pi (`/opt/invertermon`) **herconfigureren**: de
   huidige udev-regel (`/etc/udev/rules.d/99-invertermon.rules`) gaat nog uit van een
   **USB-HID** omvormer (`0665:5161` = de oude). Ompunten naar het seriële apparaat
   (`/dev/ttyUSB0`, 2400 baud) — udev-regel op de nieuwe USB-serial-adapter, en
   `appsettings` DeviceAddress + baudrate aanpassen.
4. ⚠️ **Meet eerst met een multimeter**: op deze RS232-poorten staat soms spanning op een
   pin (sibling Anenji mat ~13V op pin 4). Niet blind insteken.
5. ⚠️ **Poort-conflict:** de wifi-dongle en de kabel delen dezelfde ene RS232-poort. Met
   de kabel erin **stopt de clouddongle** (en dus de huidige cloud-uitlezing). Keuze:
   kabel = lokaal uitlezen, of dongle = cloud. Niet beide tegelijk.

---

## C. Accu's uitlezen (Pylontech console-kabel)

1. Kabel op de **master-pack** (die met Link Port 0 leeg, meestal de bovenste) in de
   **console-poort** (RJ45) — niet de CAN/RS485/link-poort.
   - Pinout console: pin 3 = TX, pin 6 = RX, pin 8 = GND. **115200 baud.**
2. **Geen DIP-wijziging nodig** voor alleen monitoren (de DIP-master-stand is alleen
   nodig als de omvormer de BMS gebruikt).
3. Via het `pwr`-commando komen alle gekoppelde packs terug. Controleer dat **alle 4**
   packs verschijnen.
4. **Nieuwe reader schrijven** (Python op de Pi) die uitleest:
   - SOC (%), pack-spanning (V), laad-/ontlaadstroom (A),
   - per-cel-spanningen (mV), temperaturen,
   - per pack + totaal.
5. Deze **echte SOC** vervangt straks de geschatte (coulomb-telling) SOC op het dashboard.

---

## D. Software / integratie

- De Pi leest lokaal (omvormer en/of accu's) en **pusht de data naar herm**; de
  opslag + website blijven op herm. Transportkeuze is gemaakt: **push**, zie D.2.
- Dashboard uitbreiden: echte BMS-waarden (per-cel, temps, echte SOC) als eigen
  tegels/grafiek; de geschatte SOC wordt dan fallback.
- De publieke repo (`github.com/theijssenp/solar-monitor`) krijgt de **lokale-uitlees-
  versie** ("coming soon: two USB connections" in de README waarmaken).

### D.2 Transportspecificatie: push (Pi → herm)

**Waarom push, niet pull.** De Pi kan over het netwerk hoppen: wifi wisselt, DHCP
geeft een ander adres, of hij staat op een heel ander net dan herm. Een pull vanaf
herm werkt alleen zolang herm de Pi *kan vinden* — één netwerkwijziging en de
uitlezing valt stil zonder dat iemand het merkt. Push draait dat om: de Pi initieert
uitgaand HTTPS naar poort 443, dus NAT, DHCP-wissels en netwerkhoppen doen niet
meer mee. herm hoeft nooit te weten waar de Pi staat.

**Endpoint.** `POST https://ingest.solar.hodc.nl/ingest` (eigen vhost, alleen dit pad,
zonder Basic Auth van het dashboard — de Pi kan geen browser-login doen). Authenticatie
gaat **niet** met een token in de header, maar met een ondertekende request na een
eenmalige koppel-handshake — zie **D.3**. Let op Cloudflare: Bot Fight Mode/WAF kan
POST's blokkeren — bypass-regel voor het ingest-pad instellen.

**Payload.** Zelfde vorm als de cloud-state, zodat `append_history()` ongewijzigd
herbruikbaar is: één sample = `{"time": "<ISO-UTC>", "fields": {key: {"value": n,
"unit": "..", "name": ".."}}}`. Een batch is een lijst samples (oud→nieuw), zodat de
Pi een achterstand in één keer kan inlopen:

```json
{
  "device": "DatouBoss 11kW",
  "samples": [
    {"time": "2026-12-28T14:30:00Z", "fields": {"pvPower": {"value": 0.432, "unit": "kW"},
                                               "batteryVoltage": {"value": 49.3, "unit": "V"}}},
    {"time": "2026-12-28T14:30:05Z", "fields": {"...": "..."}}
  ]
}
```

**Serverkant (main.py).**
- `do_POST` toevoegen; token check → 401 bij fout.
- Validatie: `len(samples) <= 500`, `time` parseerbaar met `_parse_cloud_time`, epoch
  niet meer dan 5 min in de toekomst, onbekende keys negeren (geen schema-drift).
- Per sample: dedupe op **epoch tegen de hele dag-CSV** (niet alleen de laatste regel —
  backfill komt out-of-order binnen), sorteren op epoch, schrijven in het bestaande
  schema (primary keys uit `LOG_KEYS`, rest gesorteerd). Zelfde formaat als nu:
  `time_local,epoch,<keys>` met CRLF.
- `state.json` bijwerken met de nieuwste sample + `last_push` (epoch + bron).
- Antwoord: `{"ok": true, "accepted": n, "skipped": m}`.

**Bronkeuze op het dashboard.** Lokale push is leidend voor de omvormervelden zodra
`last_push` < 10 min oud is; anders valt het dashboard terug op de Solar of Things
poller. Eén waarheid, twee bronnen — de cloud-poller blijft dus staan als fallback.

**Pi-kant.**
- Reader-thread pollt de inverter (2400 8N1, niet vaker dan 5 s; QPIRI/QPIWS niet in
  de tight loop vanwege EEPROM-slop) en de accu's (115200, console-poort), en schrijft
  elke sample naar een **lokale SQLite-queue** — niet direct het net op.
- Pusher-thread stuurt batches elke ~30 s. Mislukt de push (wifi weg, Pi uit): queue
  loopt op en bij herstel wordt de achterstand alsnog gepusht. Onze dedupe op epoch
  maakt dat gratis.
- Token in een env-file op de Pi (zoals `SOT_APP_SECRET`), nooit in code.
- NTP aan op de Pi: de epoch-kolom is de sleutel van de hele merge.

**Bonus: dead-man's-switch.** `last_push` geeft gratis de heartbeat die in het plan
ontbrak: geen push in 15 min = Pi, kabel of wifi is stuk. Dat is de stilste
faalmodus (risico 3 in de risicolijst) en die vangen we hiermee als eerste.

### D.3 Handshake: koppelen en sleutels uitwisselen

Een ingest mag pas starten na een geldige sleutel. Die sleutel komt er niet in door
hem meesturen, maar door een **eenmalige koppel-handshake** waarna elke push
*ondertekend* is. Waarom niet gewoon een token in de header: de request gaat door
Cloudflare, en Cloudflare termineert TLS — een bearer-token in een header is daar
zichtbaar. Een HMAC-handtekening verraadt de sleutel nooit; de sleutel gaat na de
handshake het net niet meer op.

**Stap 1 — koppelcode (out-of-band, eenmalig).**
- Op herm: `python3 main.py enroll` → genereert een code van 8 tekens (of 6 cijfers),
  geldig 10 minuten, eenmalig te gebruiken. Staat los van de Basic Auth van het
  dashboard (het is een CLI-commando, geen webpagina — geen extra aanvalsoppervlak).
- Op de Pi: `solar-enroll <code>` → genereert daar een random 256-bits device-key,
  slaat hem op in `/etc/solar-ingest.key` (0600, owner root), en stuurt:

```json
POST /enroll
{"code": "K7M2QX9P", "device": "SC01RSP", "device_pub": "<base64 X25519 pub>"}
```

- herm controleert de code (eenmalig, niet verlopen), slaat een record op
  `devices.json` (git-ignored): `{device_id, key_hash = sha256(device_key),
  device_pub, created, last_seen, revoked: false}`, en antwoordt met
  `{"device_id": "...", "server_pub": "<base64 X25519 pub>"}` — de Pi pint die
  `server_pub` lokaal. Vanaf nu kent elke kant de publieke sleutel van de ander.
- Zonder geldige code geen record, en dus geen ingest. Een verlopen of hergebruikte
  code geeft 403 en een regel in het log.

**Stap 2 — elke push ondertekenen (geen sleutel over de lijn).**
Headers: `X-Device-Id`, `X-Timestamp` (unix), `X-Nonce` (random 16 bytes, base64),
`X-Signature` = `HMAC-SHA256(device_key, device_id|timestamp|nonce|sha256(body))`.

Server (main.py `do_POST`, alles met `hmac.compare_digest`):
- onbekend of `revoked` device_id → 401; sleutel gezocht op `key_hash`.
- timestamp meer dan 300 s van nu → 401 (replay-venster).
- nonce al gezien voor dit device (set per dag, opgeruimd na 24 u) → 401 (replay).
- handtekening klopt niet → 401, met rate-limit per device_id (bijv. 10 fout/5 min)
  zodat een scanner geen code of sleutel kan uitproberen.
- `last_seen` bijwerken; dat is meteen de dead-man's-switch uit D.2.

**Stap 3 — payload vertrouwelijk houden: Pieters CASCADE-mechanisme.**
In plaats van X25519 (mijn eerdere voorstel) gebruiken we het eigen ontwerp uit
`~/hodc/cascade/` (DESIGN.md, okt 2026): **ML-KEM-1024 encapsulatie + AES-256-GCM**,
met een optionele OTP-slice als derde laag. Zie **D.4** voor wat daarvan hier
bruikbaar is en wat niet.

**Sleutelrotatie.** `main.py rotate` op herm → oude sleutel blijft 24 u geldig (grace),
nieuwe sleutel wordt door de Pi aangemaakt en **ondertekend met de oude** ingediend
(proof of possession), daarna oude sleutel intrekken. Noodgeval: `main.py revoke
<device_id>` → device wordt 401, opnieuw koppelen met een verse code.

**Wat de Pi moet hebben** (geen zware deps): `hmac`, `hashlib`, `secrets`, `json` —
allemaal stdlib. Voor de KEM-laag komt daar `kyber-py` bij (pure Python, zie D.4).

### D.4 Sleutellaag: CASCADE (ML-KEM-1024 + AES-256-GCM)

Bron: `~/hodc/cascade/DESIGN.md` (okt 2026) — drie lagen op drie vertrouwensbases:
OTP-slice (XOR), AES-256-GCM, ML-KEM-1024 encapsulatie. Wat daarvan hier werkt en
wat niet:

| CASCADE-onderdeel | Bruikbaar voor ingest? |
|---|---|
| ML-KEM-1024 encaps per bericht | **Ja** — dit is de sleuteluitwisseling zelf: per push een verse `K_kem`, ct meesturen |
| AES-256-GCM met aad | **Ja** — body versleutelen; aad bindt context (magic + fingerprint + timestamp + nonce) |
| Fingerprint-ritueel (SHA-256 van pubkey, tweede kanaal) | **Ja** — bij `enroll` toont herm de fingerprint; Pieter bevestigt op de Pi, die pint de ek |
| OTP-slice als derde laag | **Nee** — key ≥ berichtlengte, eenmalig, via ander kanaal. Onmogelijk voor een 30s-stroom; dat is ontworpen voor losse berichten |
| Afzender-authenticatie | **Nee** — DESIGN.md §5 zegt zelf: v1 bewijst alleen geheimhouding. Daarom blijft de HMAC uit D.3 erbij (ML-DSA is CASCADE-v2-werk) |

**Envelope `CASCADEINGEST1:`** (CASCADE v1 zonder OTP-velden — expliciet, niet als
leeg veld, zodat niemand denkt dat laag 1 meedoet):

```
CASCADEINGEST1:<base64(payload)>
payload =
  magic   "CSI1\x07"                 4 B
  keyId   uint16 BE-len + SHA-256(ek_herm)   32 B vingerafdruk
  kemCt   1568 B                     ML-KEM-1024 encapsulatie → K_kem (32 B)
  nonce   12 B                       random per push
  gcmBody AES-256-GCM(K_kem, nonce, aad, msg) → msg + 16 B tag
aad = magic | keyId | X-Timestamp | X-Nonce
```

- `aad` bevat timestamp en nonce, zodat een onderschepte envelope niet met een
  nieuwe header opnieuw ingediend kan worden (replay). De nonce-hygiëne uit D.3
  blijft daarnaast staan.
- Geen forward secrecy: `sk_herm` is langdurig, dus compromis van de sleutel +
  archief maakt oude pushes leesbaar. Dat is dezelfde eerlijke beperking die
  DESIGN.md §5 al noemt — nu genoemd, niet weggemoffeld.
- Eén envelope per batch (msg = het JSON-blok uit D.2), niet per sample: minder
  overhead, GCM doet het prima voor enkele KB's.

**Sleutelbeheer.** herm genereert eenmalig een ML-KEM-1024 keypair →
`solar-mlkem.key` (0600, git-ignored). `main.py enroll` print de fingerprint; de Pi
pint `ek` + fingerprint. Rotatie: nieuw keypair, fingerprint opnieuw bevestigen
(het ritueel is hier de MITM-stop, precies zoals in CASCADE §4).

**Implementatie.** `kyber-py` (pure Python, `pip install kyber-py`, geen C-compiler
nodig — dus ook op de Pi ARM). Op deze machine gemeten met
`kyber_py.ml_kem.ML_KEM_1024`: keygen 3 ms, encaps 3 ms, decaps 4 ms; formaten
**ek 1568 B, dk 3168 B, ct 1568 B, ss 32 B**. Let op: DESIGN.md noemt "PK ~1184 B" —
dat is de ML-KEM-768-maat; voor 1024 is de ek 1568 B. Documentatie corrigeren.

`main.py` blijft verder stdlib-only: de KEM-import in een aparte module met een
graceful fallback (import mislukt → ingest-endpoint uit, dashboard ongemoeid).




---

## Openstaande beslissingen / knelpunten

1. **Netwerk Pi ↔ herm.** ~~Knelpunt~~ Afgehandeld door de transportkeuze: **push**
   (D.2). De Pi initieert zelf een uitgaande HTTPS-verbinding naar
   ingest.solar.hodc.nl, dus van subnetten, DHCP-leases of netwerkhoppen hoeft herm
   niets te weten. Wat rest is geen netwerkvraag meer, maar configuratie op de Pi
   (token, NTP, queue) en de Cloudflare-bypass voor het ingest-pad.
   - *Fallback:* zolang de Pi nog geen push kan doen en wél in het 192.168.68-net
     hangt, is een pull vanaf herm mogelijk (herm heeft 192.168.68.121 én
     192.168.0.218). Niet inzetten als ontwerp — alleen als testpad.
2. **Omvormer: dongle óf kabel** (één RS232-poort). Wil je de cloud houden én lokaal
   lezen, dan is alleen de **accu-kabel** (aparte poort op de pack) tegelijk mogelijk;
   de omvormer-kabel sluit de dongle uit.
3. **Spanning op RS232-pin** eerst nameten vóór aansluiten.
4. **Boot-chip SSD** controleren (ASMedia ok) vóór je op USB-boot overgaat.

---

## Volgorde van aanpak (voorstel)

1. SSD: Pi robuust maken (A) — kan los van de kabels.
2. Netwerk Pi ↔ herm oplossen (knelpunt 1).
3. Accu-kabel (C): laagdrempelig, geen conflict met de dongle, levert meteen de echte SOC.
4. Omvormer-kabel (B): bewust kiezen i.v.m. het dongle-conflict.
5. Dashboard + repo bijwerken met de lokale data (D).

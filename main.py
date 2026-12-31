#!/usr/bin/env python3
"""Solar of Things (Siseli) local monitor.

Reads your inverter's telemetry from the Solar of Things cloud with your own
account, keeps a local history and shows it on a small web page with charts.
Read-only: it never changes any inverter setting. Standard library only.

Commands:
  main.py login    interactively store your account + discover the device
  main.py serve    poll the cloud, log history and serve the web page (service)
  main.py once     fetch and print one sample (for testing)
"""
from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

# Lokale Pi-ingest (HMAC + CASCADE). Optioneel: zonder vendor/kyber_py of
# cryptography blijft het dashboard werken en staan /enroll en /ingest uit.
try:
    import ingest
except Exception as _ingest_err:  # noqa: BLE001
    ingest = None
    print(f"[solar] ingest uit: {_ingest_err}", file=sys.stderr)

# --- Portal identity (publiek; uit de webportal). SECRET alleen via omgeving. ----
APP_ID = os.environ.get("SOT_APP_ID", "rBrTRfAPXz")
APP_SECRET = os.environ.get("SOT_APP_SECRET", "").encode("ascii")  # NOOIT in de code
if not APP_SECRET:
    raise SystemExit("SOT_APP_SECRET ontbreekt — zet de portal-appsecret in je omgeving (environment), nooit in de code.")
BASE_URL = os.environ.get("SOT_BASE_URL", "https://solar.siseli.com/apis")
LOGIN_PATH = "/login/account"
REFRESH_PATH = "/login/refresh/access/token"
STATION_LIST_PATH = "/station/list"
DEVICE_LIST_PATH = "/device/list"
STATE_PATH = "/deviceState/simple/state/latest/v1"
TZ = ZoneInfo("Europe/Amsterdam")

BASE_DIR = os.environ.get("SOT_DIR", os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.environ.get("SOT_CONFIG", os.path.join(BASE_DIR, "config.json"))
STATE_FILE = os.environ.get("SOT_STATE", os.path.join(BASE_DIR, "state.json"))
GEN_FILE = os.environ.get("SOT_GEN", os.path.join(BASE_DIR, "generator.json"))
HIST_DIR = os.environ.get("SOT_HIST", os.path.join(BASE_DIR, "history"))
SOC_FILE = os.environ.get("SOT_SOC", os.path.join(BASE_DIR, "soc.json"))
PORT = int(os.environ.get("SOT_PORT", "8080"))
POLL_SECONDS = int(os.environ.get("SOT_POLL", "30"))
HTTP_TIMEOUT = 25

# Battery SOC estimator (coulomb counting). The inverter's own % is unreliable
# here (broken BMS link, manual mode), so we estimate from charge/discharge
# current. Defaults are overridable per key in config.json.
# 4x Pylontech US5000C Plus = 19.2 kWh / ~51.2 V nominal ~= 375 Ah.
SOC_CAPACITY_AH = 375.0   # usable amp-hours of the whole bank
SOC_CHARGE_EFF = 0.97     # coulombic efficiency while charging
SOC_FULL_V = 53.0         # pack voltage that (with low current) means "full"
SOC_TAIL_A = 6.0          # charge current at/below which, when full_v reached, = 100%
SOC_MAX_GAP = 6 * 3600    # ignore integration across gaps longer than this (s)

# Cards shown on the dashboard: (key, label).
KNOWN = [
    ("generationPower", "PV-opbrengst nu"),
    ("outputActivePower", "Belasting"),
    ("outputLoadPercent", "Belasting %"),
    ("mainsPower", "Netvermogen"),
    ("socEstimate", "Accu % (geschat)"),
    ("acInputVoltage", "Netspanning"),
    ("outputVoltage", "Uitgangsspanning"),
    ("inverterTemperature", "Temp. omvormer"),
    ("pvGeneratedEnergyOfDay", "PV vandaag"),
    ("pvVoltage", "PV1-spanning"),
    ("pv2Power", "PV2-vermogen"),
    # Accu-BMS (Pylontech console, lokaal op de Pi gelezen)
    ("bmsSoc", "Accu % (BMS)"),
    ("bmsVoltage", "Accuspanning (BMS)"),
    ("bmsCurrent", "Accustroom (BMS)"),
    ("bmsTempMax", "Accu temp. max (BMS)"),
    ("bmsCellVMin", "Accu cel min (BMS)"),
    ("bmsCellVMax", "Accu cel max (BMS)"),
]

# Fields written to the daily history CSV, with friendly names for charts.
LOG_KEYS = [
    ("generationPower", "PV totaal (kW)"),
    ("pvPower", "PV1 (kW)"),
    ("pv2Power", "PV2 (kW)"),
    ("outputActivePower", "Belasting (kW)"),
    ("mainsPower", "Net (kW)"),
    ("batteryVoltage", "Accuspanning (V)"),
    ("batteryCapacity", "Accu (%)"),
    ("batteryChargingCurrent", "Laadstroom (A)"),
    ("batteryDischargeCurrent", "Ontlaadstroom (A)"),
    ("pvVoltage", "PV1-spanning (V)"),
    ("pv2Voltage", "PV2-spanning (V)"),
    ("acInputVoltage", "Netspanning (V)"),
    ("outputVoltage", "Uitgang (V)"),
    ("outputLoadPercent", "Belasting (%)"),
    ("inverterTemperature", "Temp. omvormer (°C)"),
    ("busVoltage", "Busspanning (V)"),
    ("pvGeneratedEnergyOfDay", "PV vandaag (kWh)"),
    # Accu-BMS, lokaal op de Pi gelezen (Pylontech console)
    ("bmsSoc", "Accu BMS (%)"),
    ("bmsSoh", "Accu SOH (%)"),
    ("bmsVoltage", "Accusp. BMS (V)"),
    ("bmsCurrent", "Accustroom BMS (A)"),
    ("bmsPower", "Accuvermogen BMS (kW)"),
    ("bmsTempMax", "Accu temp max (C)"),
    ("bmsTempMin", "Accu temp min (C)"),
    ("bmsCellVMin", "Cel min (V)"),
    ("bmsCellVMax", "Cel max (V)"),
    ("bmsPacks", "Accu packs"),
]
# Dezelfde BMS-waarden per accu (bmsP1Soc ... bmsP4Alarm).
PACKS = 4
PACK_KWH = 4.8   # Pylontech US5000C: nominale inhoud per accu
LOG_KEYS += [(f"bmsP{n}{k}", f"Accu {n} {label}")
             for n in range(1, PACKS + 1)
             for k, label in (("Soc", "(%)"), ("Voltage", "spanning (V)"),
                              ("Current", "stroom (A)"), ("Temp", "temp (C)"),
                              ("CellVMin", "cel min (V)"), ("CellVMax", "cel max (V)"),
                              ("Alarm", "afwijkende statussen"))]
LOG_KEY_NAMES = dict(LOG_KEYS)
# Power keys (kW) that can be integrated into energy (kWh).
POWER_KEYS = {"generationPower": "PV", "outputActivePower": "Verbruik",
              "mainsPower": "Net"}

# --- Aggregaat-uurteller ------------------------------------------------------
# De cloud meldt geen expliciete aggregaatstatus, dus we detecteren draaien
# via mainsPower (AC-in > 0,5 kW, precies de balk "Binnen via net/aggregaat").
# BESLUIT (Pieter, 31 dec 2026): het huis loopt altijd op het aggregaat voor
# externe energie — er is geen apart netsignaal. AC-in = aggregaat, dus er
# wordt NIET op mainsFrequency gefilterd; alle AC-in-tijd telt mee.
# De telling staat in generator.json: {"per_day": {"YYYY-MM-DD": sec}}.
# Totaal = som van alle dagen. Handmatige correctie: `main.py gen-uur <uren>`
# (telt één keer mee via de dag "_correctie").
GEN_OFF_SEC = 180          # geen meting langer dan 3 min: sessie sluiten
GEN_GAP_SEC = 900          # gat langer dan 15 min telt niet meer mee


def _fval(fields, key):
    f = fields.get(key)
    try:
        return float(f["value"]) if isinstance(f, dict) else None
    except (TypeError, ValueError, KeyError):
        return None


def generator_running(fields):
    """True wanneer het aggregaat (waarschijnlijk) draait.

    Detectie loopt via mainsPower: AC-in (net of aggregaat) met meer dan
    0,5 kW is hetzelfde signaal als de balk "Binnen via net/aggregaat" op
    het dashboard die dan groen/geel loopt. Bij stilstand staat mainsPower
    op 0 en telt de teller niet mee.
    """
    mp = _fval(fields, "mainsPower")
    return mp is not None and mp > 0.5


def _clean_gen(g):
    """generator.json valideren en opschonen."""
    if not isinstance(g, dict):
        return {}
    per_day = {d: int(s) for d, s in (g.get("per_day") or {}).items()
               if isinstance(d, str) and isinstance(s, (int, float))}
    return {"last_seen": int(g.get("last_seen") or 0),
            "in_session": bool(g.get("in_session")),
            "manual_correctie_sec": int(g.get("manual_correctie_sec") or 0),
            "per_day": per_day}


def _read_gen():
    try:
        with open(GEN_FILE) as f:
            return _clean_gen(json.load(f))
    except Exception:
        return {}


def _write_gen(g):
    tmp = GEN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(g, f, separators=(",", ":"))
    os.replace(tmp, GEN_FILE)


def gen_update(fields, epoch=None, dry_run=False):
    """Aggregaat-duur updaten op basis van één meting; geeft de teller-status.

    per_day["YYYY-MM-DD"] is de enige hold: elke meting voegt de verstreken
    tijd sinds de vorige meting toe (max GEN_GAP_SEC, zodat een lang gat niet
    meetelt). "Totaal" is de som van alle dagen. Handmatige correcties komen
    in manual_correctie_sec en tellen één keer mee in het totaal.
    """
    epoch = int(epoch or time.time())
    running = generator_running(fields)
    g = _read_gen()
    if not g:
        g = {"last_seen": 0, "in_session": False,
             "manual_correctie_sec": 0, "per_day": {}}
    changed = False
    # Handmatige correctie (main.py gen-uur) één keer verrekenen.
    mc = g.get("manual_correctie_sec") or 0
    if mc:
        g["per_day"]["_correctie"] = g["per_day"].get("_correctie", 0) + mc
        g["manual_correctie_sec"] = 0
        changed = True
    if running:
        last = g.get("last_seen") or 0
        day = datetime.fromtimestamp(epoch, TZ).strftime("%Y-%m-%d")
        last_day = (datetime.fromtimestamp(last, TZ).strftime("%Y-%m-%d")
                    if last else None)
        if last and last_day == day:
            # alleen binnen dezelfde dag optellen; een dagovergang is een verse start
            dt = min(max(epoch - last, 0), GEN_GAP_SEC)
            if dt and not dry_run:
                pd = g.setdefault("per_day", {})
                pd[day] = pd.get(day, 0) + dt
                changed = True
        g["in_session"] = True
        g["last_seen"] = epoch
        changed = True          # last_seen/in_session altijd vastleggen
    elif g.get("in_session") and epoch - (g.get("last_seen") or 0) > GEN_OFF_SEC:
        g["in_session"] = False   # sessie stilgevallen; teller staat al op pen
        changed = True
    if changed and not dry_run:
        _write_gen(g)
    return g


def gen_day_seconds(day):
    """Aggregaat-seconde teller-per-dag."""
    return int((_read_gen().get("per_day") or {}).get(day, 0))


def gen_total_seconds():
    """Som van alle dagen incl. handmatige correctie (_correctie)."""
    pd = _read_gen().get("per_day") or {}
    return sum(int(s) for s in pd.values() if isinstance(s, (int, float)))


def gen_hhmm(sec):
    """seconden -> 'X u Y m' (of 'Y m' onder een uur)."""
    sec = int(round(sec))
    h, m = divmod(sec // 60, 60)
    if h:
        return f"{h} u {m:02d} m"
    return f"{m} m"


def cmd_gen_uur(args):
    """main.py gen-uur 12.5  →  correctie van 12,5 uur verwerken."""
    if len(args) != 1:
        raise SystemExit("Gebruik: main.py gen-uur <uren>  (bijv. 12.5)")
    try:
        uren = float(args[0].replace(",", "."))
    except ValueError:
        raise SystemExit("Gebruik: main.py gen-uur <uren>  (bijv. 12.5)")
    g = _read_gen() or {"per_day": {}, "last_seen": 0,
                        "in_session": False, "manual_correctie_sec": 0}
    g["manual_correctie_sec"] = int(round(uren * 3600))
    _write_gen(g)
    print(f"Correctie van {uren:g} u genoteerd — wordt verrekend bij de volgende meting.")


# ---------------------------------------------------------------- signing ----
def _signed_headers(body: bytes, token: str = "") -> dict:
    h = {
        "IOT-Open-AppID": APP_ID,
        "IOT-Open-Body-Hash": hashlib.sha256(body).hexdigest(),
        "IOT-Open-Nonce": secrets.token_hex(16),
    }
    msg = base64.b64encode("&".join(f"{k}={h[k]}" for k in sorted(h)).encode())
    h["IOT-Open-Sign"] = hashlib.md5(
        hmac.new(APP_SECRET, msg, hashlib.sha256).digest()
    ).hexdigest()
    h["Content-Type"] = "application/json"
    if token:
        h["IOT-Token"] = token
    return h


# -------------------------------------------------------------- transport ----
def _request(method, path, *, headers, body=None, params=None):
    url = BASE_URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}


def _data_headers(token):
    return {"IOT-Token": token, "Content-Type": "application/json",
            "Accept-Language": "nl"}


# -------------------------------------------------------------------- auth ----
class AuthError(Exception):
    pass


def login(account, password_hash):
    body = json.dumps({"account": account, "password": password_hash},
                      separators=(",", ":")).encode()
    status, payload = _request("POST", LOGIN_PATH, headers=_signed_headers(body),
                               body=body)
    code = payload.get("code")
    if code in (7, 20101) or status in (401, 403):
        raise AuthError("Account of wachtwoord geweigerd door de cloud.")
    if status != 200 or code != 0:
        raise AuthError(f"Inloggen mislukt (status {status}, code {code}).")
    d = payload.get("data") or {}
    return {"account": account, "token": d.get("accessToken"),
            "refresh_token": d.get("refreshToken"),
            "access_expires": d.get("accessTokenWillExpiredAt")}


def refresh(cfg):
    body = json.dumps({"accessToken": cfg.get("token"),
                       "refreshToken": cfg.get("refresh_token")},
                      separators=(",", ":")).encode()
    status, payload = _request("POST", REFRESH_PATH,
                               headers=_signed_headers(body, cfg.get("token", "")),
                               body=body)
    if status in (401, 403) or payload.get("code") == 9:
        raise AuthError("Sessie verlopen.")
    if status != 200 or payload.get("code") != 0:
        raise AuthError(f"Vernieuwen sessie mislukt (status {status}).")
    d = payload.get("data") or {}
    cfg["token"] = d.get("accessToken") or cfg["token"]
    if d.get("refreshToken"):
        cfg["refresh_token"] = d["refreshToken"]
    cfg["access_expires"] = d.get("accessTokenWillExpiredAt") or cfg.get("access_expires")
    return cfg


def valid_token(cfg):
    try:
        return refresh(cfg)["token"] if cfg.get("refresh_token") else cfg["token"]
    except AuthError:
        if cfg.get("account") and cfg.get("password_hash"):
            cfg.update(login(cfg["account"], cfg["password_hash"]))
            save_config(cfg)
            return cfg["token"]
        raise


# ------------------------------------------------------------- discovery ----
def discover_devices(token):
    _, sp = _request("POST", STATION_LIST_PATH, headers=_data_headers(token),
                     body=json.dumps({"page": 1, "count": 50}).encode())
    out = []
    for st in ((sp.get("data") or {}).get("list")) or []:
        sid = st.get("id")
        _, dp = _request("POST", DEVICE_LIST_PATH, headers=_data_headers(token),
                         body=json.dumps({"page": 1, "count": 50,
                                          "stationId": sid}).encode())
        for dev in ((dp.get("data") or {}).get("list")) or []:
            out.append({"device_id": str(dev.get("id")),
                        "name": dev.get("name") or dev.get("alias") or str(dev.get("id")),
                        "station": st.get("name") or str(sid)})
    return out


def fetch_state(token, device_id):
    status, payload = _request("GET", STATE_PATH, headers=_data_headers(token),
                               params={"deviceId": device_id})
    if status in (401, 403) or payload.get("code") in (8, 9):
        raise AuthError("Token geweigerd.")
    if payload.get("code") == 71000:
        return {"offline": True, "time": None, "fields": {}}
    data = payload.get("data") or {}
    vals = {}
    for k, f in (data.get("fields") or {}).items():
        if isinstance(f, dict) and not f.get("isHidden"):
            v = f.get("value")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals[k] = {"value": float(v), "unit": f.get("unit") or "",
                           "name": f.get("name") or k}
    return {"offline": False, "time": data.get("time"), "fields": vals}


# ------------------------------------------------------------------ config ----
def load_config():
    with open(CONFIG) as f:
        return json.load(f)


def save_config(cfg):
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)


def write_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def read_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _read_soc():
    try:
        with open(SOC_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _write_soc(d):
    tmp = SOC_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, SOC_FILE)


def estimate_soc(fields, sample_epoch, cfg):
    """Estimate battery charge % by coulomb counting the net current.

    Integrates (charge - discharge) current over time into amp-hours, applies a
    charge efficiency, and re-anchors to 100% when the pack is full (high
    voltage + near-zero charge current). State (ah, epoch) persists in SOC_FILE
    so it carries across polls and reboots. Returns percent, or None.
    """
    if sample_epoch is None:
        return None
    cap = float(cfg.get("soc_capacity_ah", SOC_CAPACITY_AH))
    eff = float(cfg.get("soc_charge_eff", SOC_CHARGE_EFF))
    full_v = float(cfg.get("soc_full_voltage", SOC_FULL_V))
    tail = float(cfg.get("soc_tail_current", SOC_TAIL_A))
    chg = fields.get("batteryChargingCurrent", {}).get("value")
    dis = fields.get("batteryDischargeCurrent", {}).get("value")
    volt = fields.get("batteryVoltage", {}).get("value")
    st = _read_soc()
    ah = st.get("ah")
    prev_t = st.get("epoch")
    if ah is None or prev_t is None:  # seed from the cloud %, else 50%
        seed = fields.get("batteryCapacity", {}).get("value")
        seed = 50.0 if seed is None else seed
        ah = max(0.0, min(cap, seed / 100.0 * cap))
        prev_t = sample_epoch
    dt = sample_epoch - prev_t
    if 0 < dt <= SOC_MAX_GAP and chg is not None and dis is not None:
        net = chg - dis
        dah = net * dt / 3600.0
        if net > 0:
            dah *= eff
        ah += dah
    if (volt is not None and volt >= full_v
            and (chg or 0) <= tail and (dis or 0) <= tail):
        ah = cap  # re-anchor: battery is full
    ah = max(0.0, min(cap, ah))
    _write_soc({"ah": ah, "epoch": sample_epoch})
    return ah / cap * 100.0 if cap else None


# ----------------------------------------------------------------- history ----
def _parse_cloud_time(s):
    """Cloud time (UTC ISO, trailing Z) -> aware datetime, or None."""
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def hist_path(day):  # day: "YYYY-MM-DD" (local)
    return os.path.join(HIST_DIR, f"{day}.csv")


def _history_columns(sample_fields):
    """Column order: the charted keys first, then every other field, sorted."""
    primary = [k for k, _ in LOG_KEYS]
    rest = sorted(k for k in sample_fields if k not in primary)
    return primary + rest


def append_history(st):
    """Append one row to today's CSV, keyed on the cloud sample time.

    Logs every numeric field the cloud returns. The column set is fixed when a
    day's file is created (from that sample's keys); on later appends we reuse
    the file's own header so the CSV stays consistent across restarts. Skips a
    sample whose cloud timestamp equals the last one already logged, so
    unchanged polls do not inflate the file or the energy integral.
    """
    dt = _parse_cloud_time(st.get("time"))
    if dt is None or st.get("offline"):
        return
    local = dt.astimezone(TZ)
    day = local.strftime("%Y-%m-%d")
    path = hist_path(day)
    os.makedirs(HIST_DIR, exist_ok=True)
    fields = st.get("fields", {})
    exists = os.path.exists(path)
    if exists:
        try:
            with open(path, "rb") as f:  # last cloud time already logged?
                f.seek(max(-4096, -os.path.getsize(path)), 2)
                last = f.read().decode(errors="ignore").strip().splitlines()[-1]
            if last and last.split(",")[1] == str(int(dt.timestamp())):
                return
        except Exception:
            pass
        with open(path, newline="") as f:
            data_keys = (f.readline().strip().split(",") or [])[2:]
    else:
        data_keys = _history_columns(fields)
    header = ["time_local", "epoch"] + data_keys
    row = [local.strftime("%H:%M:%S"), str(int(dt.timestamp()))]
    for k in data_keys:
        v = fields.get(k)
        row.append(f"{v['value']:g}" if v else "")
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(header)
        w.writerow(row)


HIST_LOCK = threading.Lock()   # cloud-poller en ingest schrijven dezelfde dag-CSV
LOCAL_FRESH_SECONDS = 600      # lokale push is leidend zolang hij < 10 min oud is


def ingest_samples(samples):
    """Voeg lokaal gepushte samples toe aan de dag-CSV's; epoch is de sleutel.

    Anders dan append_history (die alleen de laatste regel vergelijkt) dedupe't
    dit tegen de HELE dag, want backfill komt out-of-order binnen. Rijen worden
    op epoch gesorteerd weggeschreven en alleen keys uit LOG_KEYS worden
    bewaard: een nieuwere Pi-versie kan het kolomschema niet oprekken.
    Geeft (accepted, skipped).
    """
    now = time.time()
    per_day = {}
    skipped = 0
    for s in samples:
        if not isinstance(s, dict):
            skipped += 1
            continue
        dt = _parse_cloud_time(s.get("time"))
        if dt is None:
            skipped += 1
            continue
        epoch = int(dt.timestamp())
        if epoch > now + 300:          # toekomst: klok van de Pi staat fout
            skipped += 1
            continue
        vals = {}
        for k, v in (s.get("fields") or {}).items():
            if k not in LOG_KEY_NAMES:
                continue
            raw = v.get("value") if isinstance(v, dict) else v
            try:
                vals[k] = float(raw)
            except (TypeError, ValueError):
                continue
        if not vals:
            skipped += 1
            continue
        per_day.setdefault(dt.astimezone(TZ).strftime("%Y-%m-%d"), {})[epoch] = vals

    accepted = 0
    with HIST_LOCK:
        os.makedirs(HIST_DIR, exist_ok=True)
        for day, new in per_day.items():
            path = hist_path(day)
            head, rows = [], {}
            if os.path.exists(path):
                with open(path, newline="") as f:
                    r = list(csv.reader(f))
                if r:
                    head = r[0]
                    for row in r[1:]:
                        try:
                            rows[int(row[1])] = row
                        except (ValueError, IndexError):
                            continue
            if not head:
                # Zelfde kop als append_history: na middernacht is de Pi vaak eerst.
                head = ["time_local", "epoch"] + _history_columns(
                    read_state().get("fields") or {})
            for vals in new.values():
                for k in vals:
                    if k not in head:
                        head.append(k)
            idx = {k: i for i, k in enumerate(head)}
            for epoch, vals in new.items():
                if epoch in rows:
                    skipped += 1
                    continue
                row = [""] * len(head)
                row[0] = datetime.fromtimestamp(epoch, TZ).strftime("%H:%M:%S")
                row[1] = str(epoch)
                for k, v in vals.items():
                    row[idx[k]] = f"{v:g}"
                rows[epoch] = row
                accepted += 1
            tmp = path + ".tmp"
            with open(tmp, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(head)
                for epoch in sorted(rows):
                    old = rows[epoch]
                    w.writerow(old + [""] * (len(head) - len(old)))
            os.replace(tmp, path)
    return accepted, skipped


def apply_local_state(samples):
    """Werk state.json bij met de nieuwste lokale sample (bron: lokaal).

    `last_push` is meteen de dead-man's-switch: geen push in 15 min = Pi, kabel
    of wifi stuk. `local_keys` onthoudt welke velden lokaal zijn, zodat de
    cloud-poller ze niet overschrijft zolang de push vers is.
    """
    samples_ok = []
    for s in samples:
        if not isinstance(s, dict):
            continue
        dt = _parse_cloud_time(s.get("time"))
        if dt is not None:
            samples_ok.append((int(dt.timestamp()), s))
    if not samples_ok:
        return None
    samples_ok.sort(key=lambda x: x[0])
    st = read_state()
    fields = dict(st.get("fields") or {})
    local_keys = set()
    for epoch, s in samples_ok:
        for k, v in (s.get("fields") or {}).items():
            if k not in LOG_KEY_NAMES or not isinstance(v, dict):
                continue
            try:
                val = float(v.get("value"))
            except (TypeError, ValueError):
                continue
            fields[k] = {"value": val, "unit": v.get("unit", ""),
                         "name": v.get("name") or LOG_KEY_NAMES.get(k, k)}
            local_keys.add(k)
        best_epoch = epoch
    st["fields"] = fields
    # Een echte BMS-SOC verdringt de schatting (zie poller()).
    if any((fields.get(k) or {}).get("value") is not None
           for k in ("bmsSoc", "batteryCapacity")):
        fields.pop("socEstimate", None)
    st["local_keys"] = sorted(local_keys)
    st["last_push"] = best_epoch
    st["last_push_at"] = datetime.now(timezone.utc).isoformat()
    # "local" alleen als er echt niets van de cloud bij zit; meestal vult de
    # cloud-poller de omvormervelden aan en is het local+cloud.
    other = [k for k in fields if k not in local_keys]
    st["source"] = "local+cloud" if other else "local"
    write_state(st)
    return best_epoch


def read_history(day):
    """Return (rows, colindex) for a day, rows as lists of strings."""
    path = hist_path(day)
    if not os.path.exists(path):
        return [], {}
    with open(path, newline="") as f:
        r = list(csv.reader(f))
    if not r:
        return [], {}
    head = r[0]
    return r[1:], {name: i for i, name in enumerate(head)}


def counter_day_total(day, key):
    """Daily total from a cloud day-counter (kWh), treated as a resettable
    meter: the sum of step-to-step increases. A mid-day reset to 0 is
    compensated — energy booked before the reset is still counted — instead of
    just reading the latest value, which would drop everything before a reset.
    """
    rows, idx = read_history(day)
    if key not in idx:
        return None
    total = 0.0
    prev = None
    seen = False
    for row in rows:
        try:
            v = float(row[idx[key]])
        except (ValueError, IndexError):
            continue
        if prev is not None and v >= prev:
            total += v - prev
        prev = v
        seen = True
    return total if seen else None


def energy_estimates(day):
    """Integrate power columns (kW) over a day's samples -> kWh per key."""
    rows, idx = read_history(day)
    out = {}
    if "epoch" not in idx:
        return out, 0
    for key in POWER_KEYS:
        if key not in idx:
            continue
        kwh = 0.0
        prev_t = prev_v = None
        for row in rows:
            try:
                t = int(row[idx["epoch"]]); v = float(row[idx[key]])
            except (ValueError, IndexError):
                continue
            if prev_t is not None:
                dt = t - prev_t
                if 0 < dt <= 1800:  # ignore gaps > 30 min
                    kwh += (prev_v + v) / 2 * dt / 3600.0
            prev_t, prev_v = t, v
        out[key] = kwh
    return out, len(rows)


def available_days():
    try:
        return sorted(f[:-4] for f in os.listdir(HIST_DIR) if f.endswith(".csv"))
    except FileNotFoundError:
        return []


# ------------------------------------------------------------------ login ----
def cmd_login():
    import getpass
    print("Solar of Things — inloggegevens (worden alleen op deze machine bewaard).")
    account = input("Account (e-mail of gebruikersnaam): ").strip()
    pw = getpass.getpass("Wachtwoord: ")
    pw_hash = hashlib.md5(pw.encode()).hexdigest()
    del pw
    print("Inloggen...")
    cfg = login(account, pw_hash)
    cfg["password_hash"] = pw_hash
    print("Gelukt. Apparaten zoeken...")
    devices = discover_devices(cfg["token"])
    if not devices:
        print("Geen apparaten gevonden onder dit account."); sys.exit(1)
    for i, d in enumerate(devices):
        print(f"  [{i}] {d['name']}  (station: {d['station']}, id {d['device_id']})")
    idx = 0
    if len(devices) > 1:
        idx = int(input(f"Welk apparaat? [0-{len(devices)-1}]: ").strip() or "0")
    cfg["device_id"] = devices[idx]["device_id"]
    cfg["device_name"] = devices[idx]["name"]
    save_config(cfg)
    print(f"Opgeslagen: {cfg['device_name']}. Start nu de service.")


def cmd_once():
    cfg = load_config()
    st = fetch_state(valid_token(cfg), cfg["device_id"])
    print(json.dumps(st, indent=2, ensure_ascii=False))


# --------------------------------------------------------- koppelen (device) ---
def _need_ingest():
    if ingest is None:
        raise SystemExit("ingest-module niet geladen (vendor/kyber_py + cryptography nodig)")


def cmd_enroll():
    """Eenmalige koppelcode + fingerprint van de server-sleutel."""
    _need_ingest()
    code = ingest.create_code()
    ek, _dk = ingest.kem_keypair()
    print(f"Koppelcode: {code}    (10 minuten geldig, eenmalig)")
    print(f"Server fingerprint ({ingest.KEM_NAME}, SHA-256 van ek):")
    print(f"  {ingest.fingerprint_pretty(ek)}")
    print("Op de Pi:  solar-enroll <code>  — vergelijk de fingerprint die de Pi toont.")


def cmd_devices():
    _need_ingest()
    ingest.print_devices()


def cmd_revoke():
    _need_ingest()
    if len(sys.argv) < 3:
        raise SystemExit("gebruik: main.py revoke <device_id>")
    dev_id = sys.argv[2]
    devs = ingest.load_devices()
    rec = devs.get(dev_id)
    if not rec:
        raise SystemExit(f"onbekend device: {dev_id}")
    rec["revoked"] = True
    rec["revoked_at"] = datetime.now(timezone.utc).isoformat()
    ingest.save_devices(devs)
    print(f"Ingetrokken: {dev_id}. Opnieuw koppelen kan met een verse code.")


# ------------------------------------------------------------------- serve ----
def poller():
    while True:
        try:
            cfg = load_config()
            st = fetch_state(valid_token(cfg), cfg["device_id"])
            st["fetched_at"] = datetime.now(timezone.utc).isoformat()
            st["device_name"] = cfg.get("device_name", "")
            sdt = _parse_cloud_time(st.get("time"))
            if not st.get("offline") and sdt is not None:
                pct = estimate_soc(st.get("fields", {}), int(sdt.timestamp()), cfg)
                if pct is not None:
                    st.setdefault("fields", {})["socEstimate"] = {
                        "value": round(pct, 1), "unit": "%",
                        "name": "Accu % (geschat)"}
            # Lokale push leidend zolang hij vers is; cloud vult de rest aan.
            prev = read_state()
            lp = prev.get("last_push")
            if lp and time.time() - lp < LOCAL_FRESH_SECONDS:
                lf = prev.get("fields") or {}
                for k in prev.get("local_keys") or []:
                    if k in lf:
                        st.setdefault("fields", {})[k] = lf[k]
                st["last_push"] = lp
                st["local_keys"] = prev["local_keys"]
                st["source"] = "local+cloud"
            # Een échte BMS-SOC (of die van de omvormer) wint van de schatting:
            # de integratie loopt na een herstart of gat tientallen procenten mis
            # (70% BMS tegen 45% schatting), en dan is de schatting alleen ruis.
            fl = st.get("fields") or {}
            if any((fl.get(k) or {}).get("value") is not None
                   for k in ("bmsSoc", "batteryCapacity")):
                fl.pop("socEstimate", None)
            gen_update(fl, int(time.time()))
            write_state(st)
            append_history(st)
        except Exception as e:
            prev = read_state()
            prev["error"] = str(e)
            prev["fetched_at"] = datetime.now(timezone.utc).isoformat()
            write_state(prev)
        time.sleep(POLL_SECONDS)


HOUSE_SVG = '<div class="pv-house"><svg width="100%" height="220" viewBox="0 0 400 220" role="img" aria-label="Huis met energiestromen"><rect width="400" height="220" fill="#0b1220"/><circle cx="340" cy="50" r="22" fill="#fbbf24"/><polygon points="120,140 200,90 280,140" fill="#1e293b" stroke="#334155"/><rect x="130" y="140" width="140" height="60" fill="#1e293b" stroke="#334155"/><rect x="150" y="155" width="25" height="20" fill="#fbbf24" opacity="0.8"/><rect x="225" y="155" width="25" height="20" fill="#fbbf24" opacity="0.8"/><path d="M200 90 L200 40" stroke="#fbbf24" stroke-width="3" stroke-dasharray="6 4"><animate attributeName="stroke-dashoffset" from="0" to="20" dur="1s" repeatCount="indefinite"/></path><path d="M200 200 L200 215" stroke="#22c55e" stroke-width="3" stroke-dasharray="6 4"><animate attributeName="stroke-dashoffset" from="0" to="20" dur="1.4s" repeatCount="indefinite"/></path><text x="200" y="16" text-anchor="middle" fill="#fbbf24" font-size="11">PV → huis → accu</text></svg></div>'

CSS = """
 body{font-family:system-ui,sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
 header{padding:16px 20px;background:#1e293b;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
 h1{font-size:18px;margin:0} .sub{color:#94a3b8;font-size:13px;margin-top:4px}
 a{color:#7dd3fc} nav a{margin-left:16px}
 .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px;padding:20px}
 .card{background:#1e293b;border-radius:12px;padding:14px}
 .card.hl{background:#164e63}
 .k{color:#94a3b8;font-size:13px} .v{font-size:24px;font-weight:600;margin-top:6px}
 .ico{margin-right:6px;font-size:15px} .ico svg.pvico{vertical-align:-3px}
 .panel{display:flex;gap:2px;background:#0c4a6e;border:1px solid #38bdf8;border-radius:5px;padding:3px;margin-top:6px}
 .panel i{flex:1;height:14px;border-radius:1.5px;background:#1e293b}
 .panel .cell-half{background:linear-gradient(90deg,#fbbf24 50%,#1e293b 50%)}
 .panel .cell-on{background:#fbbf24;box-shadow:0 0 6px #fbbf2466} .ico svg.dsel{vertical-align:-4px}
 @keyframes dselv{0%,100%{transform:translateY(0)}50%{transform:translateY(1.2px)}}
 .ico svg.dsel{animation:dselv 1.1s ease-in-out infinite}
 .u{font-size:14px;color:#94a3b8;font-weight:400}
 .warn{background:#7f1d1d;color:#fecaca;padding:10px 20px;font-size:14px}
 footer{color:#64748b;font-size:12px;padding:0 20px 24px}
 details{padding:0 20px 20px} summary{color:#94a3b8;cursor:pointer}
 table{border-collapse:collapse;margin-top:8px;font-size:13px} td{padding:2px 12px 2px 0;color:#cbd5e1}
 select,input{background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:6px 10px;font-size:14px}
 canvas{background:#1e293b;border-radius:12px;display:block;margin:12px 20px;max-width:calc(100% - 40px);cursor:crosshair}
 #tip{position:fixed;pointer-events:none;display:none;z-index:20;background:#0b1220ee;border:1px solid #334155;border-radius:8px;padding:6px 9px;font-size:12px;color:#e2e8f0;white-space:nowrap;box-shadow:0 4px 14px #0008}
 #tip b{color:#94a3b8;font-weight:600;display:block;margin-bottom:2px}
 h2{font-size:15px;color:#cbd5e1;margin:24px 20px 0;font-weight:600}
 .ctl{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:10px 20px}
 .ctl button{background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:6px 12px;font-size:16px;cursor:pointer}
 .ctl button:disabled{opacity:.4;cursor:default}
 .bat{margin:20px 20px 0;background:#1e293b;border-radius:12px;padding:14px}
 .bat .top{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:10px}
 .bat .pct{font-size:24px;font-weight:600}
 .bat .body{display:flex;align-items:center}
 .bat .shell{position:relative;flex:1;height:34px;border:2px solid #64748b;border-radius:8px;padding:3px;background:#0f172a}
 .bat .fill{height:100%;border-radius:4px}
 .bat .cap{width:6px;height:16px;background:#64748b;border-radius:0 4px 4px 0}
 .bat .tick{position:absolute;top:0;bottom:0;width:1px;background:#94a3b880}
 .packs{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;padding:12px 20px 0}
 .pack{background:#1e293b;border-radius:12px;padding:14px;font-size:14px}
 .pack .bat{margin:0 0 12px;padding:0}
 .pack .row{display:flex;justify-content:space-between;padding:2px 0}
 .pack .row span{color:#94a3b8}
 .legend{display:flex;gap:16px;flex-wrap:wrap;padding:0 20px;font-size:14px}
 .legend label{display:inline-flex;align-items:center;gap:6px;cursor:pointer;user-select:none}
 .legend i{width:14px;height:3px;border-radius:2px;display:inline-block}
 .legend input{padding:0}
"""


GREEN, YELLOW, RED, BLUE = "#22c55e", "#facc15", "#ef4444", "#3b82f6"
PV_MAX_W = 5000      # volle schaal per balk
LOAD_MAX_W = 11000
GRID_MAX_W = 5000
DAY_MAX_KWH = 40     # PV en verbruik per dag op dezelfde schaal, dus vergelijkbaar
ORANGE = "#fb923c"


def battery_color(soc):
    """Groen vanaf 60%, geel tussen 30 en 60%, rood op 30% en lager."""
    return GREEN if soc >= 60 else YELLOW if soc > 30 else RED


def usage_color(value, green_to, yellow_to):
    """Omgekeerd aan de accu: laag is groen, hoog is rood (grenzen inclusief)."""
    return GREEN if value <= green_to else YELLOW if value <= yellow_to else RED


def bar(name, label, text, pct, col, ticks=(), cap=False, icon="", panel=False):
    """Eén horizontale balk; pct (0-100) is de vulling, ticks zijn grenzen in %.

    `icon` is een optioneel pictogram (emoji) vóór de label-tekst.
    """
    pct = max(0.0, min(100.0, pct))
    icon_html = f'<span class="ico">{icon}</span>' if icon else ""
    if panel:
        # Zonnepaneel: kader met celraster; cellen lichten op tot pct%.
        n_cells = 10
        lit = int(round(pct / 100 * n_cells))
        partial = (pct / 100 * n_cells) - lit
        cells = ""
        for c in range(n_cells):
            cls = "cell-on" if c < lit else ("cell-half" if c == lit and partial > 0.35 else "cell-off")
            cells += f'<i class="{cls}"></i>'
        return (f'<div class="bat"><div class="top"><span class="k">{icon_html}{label}</span>'
                f'<span class="pct" style="color:{col}">{text}</span></div>'
                f'<div class="panel" role="meter" aria-label="{name}" '
                f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{pct:.4g}" '
                f'aria-valuetext="{text}">{cells}</div></div>')
    marks = "".join(f'<i class="tick" style="left:{t:g}%"></i>' for t in ticks)
    return (f'<div class="bat"><div class="top"><span class="k">{icon_html}{label}</span>'
            f'<span class="pct" style="color:{col}">{text}</span></div>'
            f'<div class="body"><div class="shell" role="meter" aria-label="{name}" '
            f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{pct:.4g}" '
            f'aria-valuetext="{text}">'
            f'<div class="fill" style="width:{pct:.4g}%;background:{col}"></div>{marks}</div>'
            + ('<div class="cap"></div>' if cap else "") + '</div></div>')


def _watt(fields, key):
    kw = (fields.get(key) or {}).get("value")
    return None if kw is None else max(0, round(float(kw) * 1000))


def battery_bar(fields):
    """Accubalk op basis van de BMS-SOC; leeg als de Pi geen verse data levert."""
    soc = (fields.get("bmsSoc") or {}).get("value")
    if soc is None:
        return ""
    soc = max(0.0, min(100.0, float(soc)))
    cur = (fields.get("bmsCurrent") or {}).get("value")
    state = ""
    if cur is not None:
        state = " · laden" if cur > 0.05 else " · ontladen" if cur < -0.05 else " · rust"
    # Resterende energie uit lading x nominale inhoud van de aanwezige accu's.
    total = ((fields.get("bmsPacks") or {}).get("value") or PACKS) * PACK_KWH
    label = f"Accu{state} · nog {soc / 100 * total:.1f} van {total:.1f} kWh"
    return bar("Accu", label, f"{soc:g}%", soc, battery_color(soc), (30, 60), cap=True, icon="\U0001f50b")


def pv_bar(fields):
    """Blauwe balk met het huidige PV-vermogen."""
    w = _watt(fields, "generationPower")
    if w is None:
        return ""
    return bar("PV-vermogen", f"PV nu · schaal tot {PV_MAX_W} W", f"{w} W",
               w / PV_MAX_W * 100, BLUE, icon='<svg width="26" height="18" viewBox="0 0 26 18" class="pvico" role="img" aria-label="Zon"><rect x="1" y="2" width="24" height="14" rx="1" fill="#0c4a6e" stroke="#38bdf8" stroke-width="1"/><line x1="9" y1="2" x2="9" y2="16" stroke="#38bdf8" stroke-width="0.7"/><line x1="17" y1="2" x2="17" y2="16" stroke="#38bdf8" stroke-width="0.7"/><line x1="1" y1="9" x2="25" y2="9" stroke="#38bdf8" stroke-width="0.7"/><circle cx="13" cy="9" r="3.4" fill="#fbbf24"/></svg>', panel=True)


def load_bar(fields):
    """Belasting (huisverbruik) als % van 11 kW: groen t/m 30%, geel t/m 75%, dan rood."""
    w = _watt(fields, "outputActivePower")
    if w is None:
        return ""
    pct = w / LOAD_MAX_W * 100
    return bar("Belasting", f"Belasting · {pct:.0f}% van {LOAD_MAX_W} W", f"{w} W",
               pct, usage_color(pct, 30, 75), (30, 75), icon="\U0001f3e0")


def grid_bar(fields):
    """Vermogen via net/aggregaat (huis + accu's laden): groen t/m 2500 W, geel t/m 4200 W, dan rood."""
    w = _watt(fields, "mainsPower")
    if w is None:
        return ""
    return bar("Van het net", f"Binnen via net/aggregaat · schaal tot {GRID_MAX_W} W", f"{w} W",
               w / GRID_MAX_W * 100, RED,
               (2500 / GRID_MAX_W * 100, 4200 / GRID_MAX_W * 100),
                                             icon='<svg width="44" height="28" viewBox="0 0 44 28" class="dsel" role="img" aria-label="Aggregaat"><rect x="6" y="7" width="28" height="13" rx="1.5" fill="#ef4444" stroke="#7f1d1d" stroke-width="1"/><rect x="8" y="10" width="11" height="7" rx="0.8" fill="#0f172a" opacity="0.45"/><line x1="10.5" y1="10" x2="10.5" y2="17" stroke="#334155" stroke-width="0.6"/><line x1="13" y1="10" x2="13" y2="17" stroke="#334155" stroke-width="0.6"/><line x1="15.5" y1="10" x2="15.5" y2="17" stroke="#334155" stroke-width="0.6"/><line x1="18" y1="10" x2="18" y2="17" stroke="#334155" stroke-width="0.6"/><rect x="21" y="9.5" width="10" height="9" rx="0.8" fill="#1e293b" stroke="#0f172a" stroke-width="0.6"/><rect x="22.5" y="11" width="7" height="1.2" rx="0.5" fill="#ef4444"/><rect x="22.5" y="13.2" width="7" height="1.2" rx="0.5" fill="#ef4444" opacity="0.85"/><rect x="22.5" y="15.4" width="7" height="1.2" rx="0.5" fill="#ef4444" opacity="0.7"/><rect x="16" y="3.5" width="5" height="3.5" rx="1" fill="#facc15" stroke="#7f1d1d" stroke-width="0.8"/><circle cx="10" cy="22.5" r="2.5" fill="#334155" stroke="#0f172a"/><circle cx="30" cy="22.5" r="2.5" fill="#334155" stroke="#0f172a"/><rect x="1.5" y="11" width="4.5" height="2.4" rx="1.2" fill="#94a3b8"/><circle cx="1.5" cy="12.2" r="1.4" fill="#64748b"/><rect x="22" y="20.5" width="4.5" height="4" rx="1" fill="#3b82f6" stroke="#1e3a8a" stroke-width="0.6"/><path d="M22 22.5 h-8" stroke="#0f172a" stroke-width="1.8" stroke-linecap="round" fill="none"/></svg>')


def consumption_avg_7d(today):
    """Gemiddeld dagverbruik (kWh) over de afgelopen 7 dagen (incl. vandaag).

    Alleen dagen met een complete meting tellen mee (>= 20 rijen), zodat
    halve/lege dagen het gemiddelde niet vertekenen.
    """
    from datetime import timedelta
    days = []
    d0 = datetime.strptime(today, "%Y-%m-%d")
    for i in range(7):
        d = (d0 - timedelta(days=i)).strftime("%Y-%m-%d")
        en, n = energy_estimates(d)
        if n >= 20 and en.get("outputActivePower") is not None:
            days.append(en["outputActivePower"])
    if not days:
        return None, 0
    return sum(days) / len(days), len(days)


def day_bar(name, kwh, col, icon="", panel=False):
    """Dagtotaal in kWh."""
    if kwh is None:
        return ""
    return bar(name, f"{name} · schaal tot {DAY_MAX_KWH} kWh", f"{kwh:.1f} kWh",
               kwh / DAY_MAX_KWH * 100, col, icon=icon, panel=panel)


def pack_cards(st):
    """De losse accu's, direct onder de balken; leeg zonder verse Pi-data.

    Alleen velden uit de laatste push (local_keys) tellen mee, zodat een accu
    die wegvalt niet met zijn oude waarden blijft staan.
    """
    fields = st.get("fields") or {}
    fresh = set(st.get("local_keys") or [])

    def val(n, key):
        k = f"bmsP{n}{key}"
        return (fields.get(k) or {}).get("value") if k in fresh else None

    if all(val(n, "Soc") is None for n in range(1, PACKS + 1)):
        return ""
    cards = []
    for n in range(1, PACKS + 1):
        soc = val(n, "Soc")
        if soc is None:
            cards.append(f'<div class="pack"><b>Accu {n}</b>'
                         f'<div style="color:{RED};margin-top:8px">Geen gegevens</div></div>')
            continue
        rows = []

        def row(label, text, col=""):
            style = f' style="color:{col}"' if col else ""
            rows.append(f'<div class="row"><span>{label}</span><b{style}>{text}</b></div>')

        volt, cur, temp = val(n, "Voltage"), val(n, "Current"), val(n, "Temp")
        lo, hi, alarm = val(n, "CellVMin"), val(n, "CellVMax"), val(n, "Alarm")
        if volt is not None:
            row("Spanning", f"{volt:.2f} V")
        if cur is not None:
            row("Stroom", f"{cur:+.1f} A")
        if temp is not None:
            row("Temperatuur", f"{temp:.1f} °C")
        if lo is not None and hi is not None:
            row("Cel min / max", f"{lo:.3f} / {hi:.3f} V")
        if alarm is not None:
            row("Status", "Afwijkend" if alarm else "Normaal", RED if alarm else GREEN)
        cards.append('<div class="pack">'
                     + bar(f"Accu {n}", f"Accu {n} · nog {soc / 100 * PACK_KWH:.1f} van {PACK_KWH:g} kWh",
                           f"{soc:g}%", soc, battery_color(soc),
                           (30, 60), cap=True)
                     + "".join(rows) + '</div>')
    return f'<h2>Accu\'s apart</h2><div class="packs">{"".join(cards)}</div>'


def preview_week_strip(today):
    """7-daagse strip: zelfvoorzieningsgraad per dag als gekleurd blokje."""
    from datetime import timedelta
    d0 = datetime.strptime(today, "%Y-%m-%d")
    blocks = ""
    for i in range(7):
        d = (d0 - timedelta(days=i)).strftime("%Y-%m-%d")
        en, n = energy_estimates(d)
        if n < 20:
            blocks += '<i class="wk" style="background:#1e293b" title="' + d + '"></i>'
            continue
        load = en.get("outputActivePower", 0) or 0
        gen = counter_day_total(d, "pvGeneratedEnergyOfDay") or 0
        ratio = gen / load if load > 0 else 1
        col = "#22c55e" if ratio >= 1 else "#facc15" if ratio >= 0.5 else "#ef4444"
        blocks += '<i class="wk" style="background:' + col + '" title="' + d + '"></i>'
    return ('<div class="pv-week"><div class="k">Zelfvoorziening 7 dgn</div>'
            '<div class="wkrow">' + blocks + '</div></div>')


def preview_panel():
    """Cumulatieve opbrengst + aggregaat-uren + milestone."""
    tot = gen_total_seconds()
    cum_pv = 0.0
    for d in available_days():
        cum_pv += counter_day_total(d, "pvGeneratedEnergyOfDay") or 0
    return ('<div class="pv-panel"><div class="k">Sinds installatie</div>'
            '<div class="pv-big">' + f"{cum_pv:.0f} kWh zon</div>"
            '<div class="pv-sub">' + gen_hhmm(tot) + ' aggregaat</div></div>')


def preview_dashboard(st):
    """Preview-pagina met nieuwe ideeën, naast het dashboard."""
    tot_sec = gen_total_seconds()
    return f"""<!doctype html><html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Preview · {st.get('device_name') or 'Omvormer'}</title><style>{CSS}
.pv-house,.pv-week,.pv-panel{{margin:14px 20px;background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px}}
.pv-week .k,.pv-panel .k{{color:#94a3b8;font-size:13px;margin-bottom:8px}}
.wkrow{{display:flex;gap:6px}}.wk{{width:34px;height:34px;border-radius:6px;display:inline-block}}
.pv-big{{font-size:28px;font-weight:700;color:#fbbf24}}.pv-sub{{color:#94a3b8;font-size:14px;margin-top:4px}}
.pv-count{{font-variant-numeric:tabular-nums}}</style></head><body>
<header><div><h1>🎨 Preview</h1><div class="sub">Nieuwe ideeën · naast het dashboard</div></div>
<div><a href="/" style="color:#38bdf8;text-decoration:none">← Terug</a></div></header>
{HOUSE_SVG}
{preview_week_strip(datetime.now().strftime("%Y-%m-%d"))}
{preview_panel()}
<div class="pv-panel"><div class="k">Aggregaat-uren (cumulatief)</div><div class="pv-big pv-count" id="cnt">0</div></div>
<footer>Preview · alleen-lezen</footer>
<script>
(function(){{
  var el=document.getElementById('cnt');
  var target={tot_sec};
  var cur=0;
  function step(){{
    cur += Math.max(1, Math.floor((target-cur)/12));
    el.textContent = cur.toLocaleString('nl-NL');
    if(cur<target) requestAnimationFrame(step);
  }}
  step();
}})();
</script></body></html>"""


def dashboard():
    st = read_state()
    fields = st.get("fields", {})
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    en, n = energy_estimates(today)
    cards = []
    # Energy summary cards first.
    pv_day = counter_day_total(today, "pvGeneratedEnergyOfDay")
    if pv_day is None:
        pv_day = fields.get("pvGeneratedEnergyOfDay", {}).get("value")
    _avg7, _n7 = consumption_avg_7d(today)
    day_bars = (day_bar("PV vandaag", pv_day, BLUE, icon='<svg width="26" height="18" viewBox="0 0 26 18" class="pvico" role="img" aria-label="Zon"><rect x="1" y="2" width="24" height="14" rx="1" fill="#0c4a6e" stroke="#38bdf8" stroke-width="1"/><line x1="9" y1="2" x2="9" y2="16" stroke="#38bdf8" stroke-width="0.7"/><line x1="17" y1="2" x2="17" y2="16" stroke="#38bdf8" stroke-width="0.7"/><line x1="1" y1="9" x2="25" y2="9" stroke="#38bdf8" stroke-width="0.7"/><circle cx="13" cy="9" r="3.4" fill="#fbbf24"/></svg>', panel=True)
                + day_bar("Gem. verbruik 7 dgn (geschat)", _avg7, ORANGE, icon="\U0001f50c"))
    if "mainsPower" in en and en["mainsPower"] > 0.05:
        cards.append(f'<div class="card hl"><div class="k">Van net vandaag (geschat)</div>'
                     f'<div class="v">{en["mainsPower"]:.1f} <span class="u">kWh</span></div></div>')
    # Charge-rate tiles — only while the mains/generator is live (net voltage>0).
    acv = fields.get("acInputVoltage", {}).get("value")
    if acv is not None and acv > 1:
        cc = fields.get("batteryChargingCurrent", {}).get("value") or 0.0
        dd = fields.get("batteryDischargeCurrent", {}).get("value") or 0.0
        netc = cc - dd
        rate = (netc * SOC_CHARGE_EFF if netc > 0 else netc) / SOC_CAPACITY_AH * 100
        cards.append(f'<div class="card hl"><div class="k">Laadtempo</div>'
                     f'<div class="v">{rate:+.1f} <span class="u">%/uur</span></div></div>')
        soc = (fields.get("bmsSoc") or fields.get("batteryCapacity")
               or fields.get("socEstimate") or {}).get("value")
        if rate > 0.1 and soc is not None and soc < 99.5:
            hrs = (100 - soc) / rate
            h = int(hrs); mnt = int(round((hrs - h) * 60))
            if mnt == 60:
                h += 1; mnt = 0
            txt = f"{h}u {mnt:02d}m" if h else f"{mnt} min"
            cards.append(f'<div class="card hl"><div class="k">Vol over (schatting)</div>'
                         f'<div class="v">{txt}</div></div>')
    # Net battery current: charge positive, discharge negative.
    chg = fields.get("batteryChargingCurrent", {}).get("value")
    dis = fields.get("batteryDischargeCurrent", {}).get("value")
    if chg is not None or dis is not None:
        net = (chg or 0.0) - (dis or 0.0)
        cls = "card hl" if abs(net) > 0.05 else "card"
        state = "laden" if net > 0.05 else "ontladen" if net < -0.05 else "rust"
        cards.append(f'<div class="{cls}"><div class="k">Netto accustroom ({state})</div>'
                     f'<div class="v">{net:+g} <span class="u">A</span></div></div>')
    # Aggregaat-uurteller: vandaag + totaal (generator.json, zie gen_update).
    # Zolang de aggregaat draait (of <=10 min na het stoppen) staan deze twee
    # kaarten bovenaan de pagina (gen_cards), anders in "Actuele waarden".
    gg = _read_gen()
    today_sec = int((gg.get("per_day") or {}).get(today, 0))
    running_now = generator_running(fields)
    stopped = int(time.time()) - int(gg.get("last_seen") or 0)
    gen_visible = running_now or (gg.get("in_session") and stopped <= 600)
    dot = '<span style="color:#34d399">●</span> ' if running_now else ''
    gen_card_today = (f'<div class="card hl"><div class="k">🔌 {dot}Aggregaat vandaag</div>'
                      f'<div class="v">{gen_hhmm(today_sec)}</div></div>')
    gen_card_total = (f'<div class="card hl"><div class="k">🔌 Totaal aggregaat</div>'
                      f'<div class="v">{gen_hhmm(gen_total_seconds())}</div></div>')
    gen_cards = gen_card_today + gen_card_total if gen_visible else ""
    if not gen_visible:
        cards.append(gen_card_today.replace('card hl', 'card'))
        cards.append(gen_card_total.replace('card hl', 'card'))
    accents = {"generationPower": "#fbbf24", "outputActivePower": "#f87171",
               "outputLoadPercent": "#fb923c", "mainsPower": "#34d399"}
    # Accu % en -spanning van de omvormer staan bewust niet in KNOWN: hij heeft
    # geen verbinding met de BMS en gokt zijn SOC uit de spanning. Beide waarden
    # blijven wel zichtbaar in de tabel "Alle waarden".
    for key, label in KNOWN:
        if key in fields:
            f = fields[key]
            ac = accents.get(key)
            if ac:
                cards.append(f'<div class="card" style="border-left:4px solid {ac}">'
                             f'<div class="k">{label}</div>'
                             f'<div class="v" style="color:{ac}">{f["value"]:g} '
                             f'<span class="u">{f["unit"]}</span></div></div>')
            else:
                cards.append(f'<div class="card"><div class="k">{label}</div>'
                             f'<div class="v">{f["value"]:g} <span class="u">{f["unit"]}</span></div></div>')
    rows = "".join(f"<tr><td>{f.get('name',k)}</td><td>{f['value']:g} {f['unit']}</td>"
                   f"<td style='color:#475569'>{k}</td></tr>"
                   for k, f in sorted(fields.items()))
    banner = ""
    if st.get("offline"):
        banner = '<div class="warn">De omvormer is offline (geen recente gegevens in de cloud).</div>'
    elif st.get("error"):
        banner = f'<div class="warn">Laatste ophaalpoging mislukte: {st["error"]}</div>'
    elif not fields:
        banner = '<div class="warn">Nog geen gegevens. Even geduld na de start.</div>'
    when = st.get("time") or "—"
    fetched = st.get("fetched_at", "")[:19].replace("T", " ")
    note = ""
    if "outputActivePower" in en:
        note = (f" · verbruik geschat uit {n} metingen van vandaag, opgeteld over de tijd"
                f" (geen verbruiksteller in de cloud)")
    days = available_days()
    if today not in days:
        days.append(today)
    days = sorted(set(days))
    day_opts = "".join(f'<option value="{d}"{" selected" if d==today else ""}>{d}</option>'
                       for d in reversed(days))
    days_js = json.dumps(days)
    return f"""<!doctype html><html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Solar">
<meta name="theme-color" content="#0f172a">
<title>{st.get('device_name') or 'Omvormer'}</title><style>{CSS}</style></head><body>
<div id="tip"></div>
<header><div><h1>{st.get('device_name') or 'Omvormer'}</h1>
<div class="sub">Meting: {when} · opgehaald: {fetched} UTC</div></div>
<div><a href="/preview" style="color:#38bdf8;text-decoration:none;font-size:14px">🎨 Preview</a></div></header>
{banner}
<div class="grid" style="padding:12px 20px 0">{gen_cards}</div>
{battery_bar(fields)}
{pv_bar(fields)}
{load_bar(fields)}
{grid_bar(fields)}
{day_bars}
{pack_cards(st)}
<h2>Grafiek</h2>
<div class="ctl">
 <button id="prev" title="Vorige dag">◀</button>
 <select id="day">{day_opts}</select>
 <button id="next" title="Volgende dag">▶</button>
 <button id="todayBtn">Vandaag</button>
</div>
<div class="legend">
 <label><input type="checkbox" id="cb_pv" checked><i style="background:#fbbf24"></i>PV-opbrengst</label>
 <label><input type="checkbox" id="cb_load" checked><i style="background:#f87171"></i>Verbruik</label>
 <label><input type="checkbox" id="cb_gen" checked><i style="background:#34d399"></i>Aggregaat/net</label>
</div>
<canvas id="c" width="1000" height="420"></canvas>
<div class="legend" id="totals" style="padding:4px 20px 0;color:#94a3b8"></div>
<div class="ctl" style="padding-top:0"><a id="csv" href="#">CSV van deze dag</a></div>
<h2>Accu</h2>
<div class="legend">
 <label><input type="checkbox" id="cb_net" checked><i style="background:#38bdf8"></i>Accustroom (A · + laden / − ontladen)</label>
 <label><input type="checkbox" id="cb_bmssoc" checked><i style="background:#a78bfa"></i>Accu % (rechts)</label>
</div>
<canvas id="c2" width="1000" height="320"></canvas>
<h2>Actuele waarden</h2>
<div class="grid">{''.join(cards)}</div>
<details><summary>Alle waarden ({len(fields)})</summary><table>{rows}</table></details>
<footer>Cloud opgehaald elke {POLL_SECONDS} s · pagina ververst bij stilstand · vermogen in kW · gegevens van Solar of Things · alleen-lezen{note}</footer>
<script>
const DAYS={days_js};
const LINES=[
 {{id:'pv',  cb:'cb_pv',  name:'PV-opbrengst',  col:'#fbbf24',axis:'l',keys:['generationPower']}},
 {{id:'load',cb:'cb_load',name:'Verbruik',      col:'#f87171',axis:'l',keys:['outputActivePower']}},
 {{id:'gen', cb:'cb_gen', name:'Aggregaat/net', col:'#34d399',axis:'l',keys:['mainsPower']}}
];
const BLINES=[
 {{id:'net',   cb:'cb_net',   name:'Accustroom',col:'#38bdf8',axis:'l',key:'bmsCurrent'}},
 {{id:'bmssoc',cb:'cb_bmssoc',name:'Accu',      col:'#a78bfa',axis:'r',key:'bmsSoc'}}
];
const ALL=LINES.concat(BLINES);
const C=document.getElementById('c'),X=C.getContext('2d');
const C2=document.getElementById('c2'),X2=C2.getContext('2d');
const daySel=document.getElementById('day');
const cache={{}};
function kwh(P){{let e=0;for(let i=1;i<P.length;i++){{const dt=P[i][0]-P[i-1][0];
  if(dt>0&&dt<=1800)e+=(P[i][1]+P[i-1][1])/2*dt/3600;}}return e;}}
function posdelta(P){{let e=0;for(let i=1;i<P.length;i++){{const d=P[i][1]-P[i-1][1];
  if(d>0)e+=d;}}return e;}}
function enabled(ln){{const el=document.getElementById(ln.cb);return !el||el.checked;}}
function saveState(){{
 localStorage.setItem('sot_day',daySel.value);
 localStorage.setItem('sot_lines2',JSON.stringify(
   Object.fromEntries(ALL.map(l=>[l.id,enabled(l)]))));
}}
async function load(day){{
 if(cache[day])return cache[day];
 const out={{}};
 for(const ln of LINES){{
  const parts=await Promise.all(ln.keys.map(k=>
    fetch(`/data?day=${{day}}&key=${{k}}`).then(r=>r.json()).catch(()=>({{points:[]}}))));
  let P;
  if(ln.keys.length>1){{const m=new Map((parts[1].points||[]).map(p=>[p[0],p[1]]));
    P=(parts[0].points||[]).map(p=>[p[0],p[1]-(m.get(p[0])||0)]);}}
  else P=parts[0].points||[];
  out[ln.id]=P;
 }}
 // PV day-counter, for an accurate (reset-compensated) PV total.
 const cr=await fetch(`/data?day=${{day}}&key=pvGeneratedEnergyOfDay`)
   .then(r=>r.json()).catch(()=>({{points:[]}}));
 out._pv=cr.points||[];
 // Series for the dedicated battery chart (BMS: + laden / - ontladen).
 for(const ln of BLINES){{
  const r=await fetch(`/data?day=${{day}}&key=${{ln.key}}`)
    .then(r=>r.json()).catch(()=>({{points:[]}}));
  out['b_'+ln.id]=r.points||[];
 }}
 cache[day]=out;return out;
}}
async function draw(){{
 const day=daySel.value;
 document.getElementById('csv').href='/history.csv?day='+day;
 const data=await load(day);
 const act=LINES.filter(enabled).map(ln=>({{...ln,P:data[ln.id]||[]}}));
 X.clearRect(0,0,C.width,C.height);
 const anyR=act.some(l=>l.axis==='r'&&l.P.length);
 const L=56,R=anyR?52:16,T=20,B=34,W=C.width-L-R,H=C.height-T-B;
 X.font='12px system-ui';
 const left=[].concat(...act.filter(l=>l.axis==='l').map(l=>l.P));
 const right=[].concat(...act.filter(l=>l.axis==='r').map(l=>l.P));
 const timeAll=[].concat(...act.map(l=>l.P));
 if(!timeAll.length){{X.fillStyle='#94a3b8';X.fillText('Geen gegevens voor deze dag.',L,T+20);
   document.getElementById('totals').textContent='';C._st=null;return;}}
 let mn=0,mx=Math.max(...left.map(p=>p[1]),0.1);
 const mnv=Math.min(...left.map(p=>p[1]),0);if(mnv<0)mn=mnv*1.08;mx*=1.08;
 let amax=Math.max(1,...right.map(p=>Math.abs(p[1])))*1.1,amn=-amax,amx=amax;
 if(right.every(p=>p[1]>=0))amn=0;
 const t0=Math.min(...timeAll.map(p=>p[0])),t1=Math.max(...timeAll.map(p=>p[0])),tr=Math.max(1,t1-t0);
 const sx=t=>L+(t-t0)/tr*W, sy=v=>T+H-(v-mn)/(mx-mn)*H, sy2=v=>T+H-(v-amn)/(amx-amn)*H;
 X.strokeStyle='#334155';X.beginPath();
 for(let i=0;i<=4;i++){{const y=T+H*i/4;
  X.fillStyle='#94a3b8';X.fillText((mx-(mx-mn)*i/4).toFixed(2),4,y+4);
  if(anyR){{X.fillStyle='#38bdf8';X.fillText((amx-(amx-amn)*i/4).toFixed(0)+'A',L+W+6,y+4);}}
  X.moveTo(L,y);X.lineTo(L+W,y);}}
 X.stroke();
 X.fillStyle='#94a3b8';
 for(let i=0;i<=6;i++){{const t=t0+tr*i/6,x=sx(t);
  const hh=new Date(t*1000).toLocaleTimeString('nl-NL',{{hour:'2-digit',minute:'2-digit'}});
  X.fillText(hh,x-16,T+H+20);}}
 for(const l of act){{
  if(!l.P.length)continue;
  const f=l.axis==='r'?sy2:sy;
  X.strokeStyle=l.col;X.lineWidth=l.axis==='r'?1.5:2;X.beginPath();
  l.P.forEach((p,i)=>{{const x=sx(p[0]),y=f(p[1]);i?X.lineTo(x,y):X.moveTo(x,y);}});
  X.stroke();
 }}
 const tot=act.filter(l=>l.axis==='l').map(l=>{{
   const e=l.id==='pv'?posdelta(data._pv||[]):kwh(l.P);
   return `${{l.name}}: ${{e.toFixed(1)}} kWh`;}});
 document.getElementById('totals').textContent=tot.join('   ·   ');
 C._st={{L,W,T,H,t0,tr,sx,lines:act.filter(l=>l.P.length).map(l=>(
   {{name:l.name,col:l.col,P:l.P,sy:(l.axis==='r'?sy2:sy),
     unit:(l.axis==='r'?'A':'kW')}}))}};
 C._snap=X.getImageData(0,0,C.width,C.height);
}}
async function draw2(){{
 const data=await load(daySel.value);
 const act=BLINES.filter(enabled).map(ln=>({{...ln,P:data['b_'+ln.id]||[]}}));
 X2.clearRect(0,0,C2.width,C2.height);
 const anyR=act.some(l=>l.axis==='r'&&l.P.length);
 const L=46,R=anyR?44:16,T=16,B=30,W=C2.width-L-R,H=C2.height-T-B;
 X2.font='12px system-ui';
 const left=[].concat(...act.filter(l=>l.axis==='l').map(l=>l.P));
 const timeAll=[].concat(...act.map(l=>l.P));
 if(!timeAll.length){{X2.fillStyle='#94a3b8';
   X2.fillText('Geen accugegevens voor deze dag.',L,T+20);C2._st=null;return;}}
 // Current axis symmetric around 0 so the line crosses a zero line.
 const amax=Math.max(1,...left.map(p=>Math.abs(p[1])))*1.1;
 const mn=-amax,mx=amax,smn=0,smx=100;
 const t0=Math.min(...timeAll.map(p=>p[0])),t1=Math.max(...timeAll.map(p=>p[0])),tr=Math.max(1,t1-t0);
 const sx=t=>L+(t-t0)/tr*W, sy=v=>T+H-(v-mn)/(mx-mn)*H, sy2=v=>T+H-(v-smn)/(smx-smn)*H;
 X2.strokeStyle='#334155';X2.beginPath();
 for(let i=0;i<=4;i++){{const y=T+H*i/4;
  X2.fillStyle='#94a3b8';X2.fillText((mx-(mx-mn)*i/4).toFixed(0)+'A',4,y+4);
  if(anyR){{X2.fillStyle='#a78bfa';X2.fillText((smx-(smx-smn)*i/4).toFixed(0)+'%',L+W+6,y+4);}}
  X2.moveTo(L,y);X2.lineTo(L+W,y);}}
 X2.stroke();
 // Emphasised zero line + laden/ontladen labels.
 const zy=sy(0);
 X2.strokeStyle='#64748b';X2.lineWidth=1;X2.beginPath();
 X2.moveTo(L,zy);X2.lineTo(L+W,zy);X2.stroke();
 X2.fillStyle='#64748b';X2.fillText('laden +',L+4,T+10);X2.fillText('ontladen −',L+4,T+H-4);
 X2.fillStyle='#94a3b8';
 for(let i=0;i<=6;i++){{const t=t0+tr*i/6,x=sx(t);
  const hh=new Date(t*1000).toLocaleTimeString('nl-NL',{{hour:'2-digit',minute:'2-digit'}});
  X2.fillText(hh,x-16,T+H+20);}}
 for(const l of act){{
  if(!l.P.length)continue;
  const f=l.axis==='r'?sy2:sy;
  X2.strokeStyle=l.col;X2.lineWidth=2;X2.beginPath();
  l.P.forEach((p,i)=>{{const x=sx(p[0]),y=f(p[1]);i?X2.lineTo(x,y):X2.moveTo(x,y);}});
  X2.stroke();
 }}
 C2._st={{L,W,T,H,t0,tr,sx,lines:act.filter(l=>l.P.length).map(l=>(
   {{name:l.name,col:l.col,P:l.P,sy:(l.axis==='r'?sy2:sy),
     unit:(l.axis==='r'?'%':'A')}}))}};
 C2._snap=X2.getImageData(0,0,C2.width,C2.height);
}}
function redraw(){{draw();draw2();}}
function setDay(d){{if(DAYS.includes(d)){{daySel.value=d;syncBtns();saveState();redraw();}}}}
document.getElementById('prev').onclick=()=>{{const i=DAYS.indexOf(daySel.value);if(i>0)setDay(DAYS[i-1]);}};
document.getElementById('next').onclick=()=>{{const i=DAYS.indexOf(daySel.value);if(i<DAYS.length-1)setDay(DAYS[i+1]);}};
document.getElementById('todayBtn').onclick=()=>setDay(DAYS[DAYS.length-1]);
function syncBtns(){{const i=DAYS.indexOf(daySel.value);
 document.getElementById('prev').disabled=i<=0;
 document.getElementById('next').disabled=i>=DAYS.length-1;}}
daySel.onchange=()=>{{syncBtns();saveState();redraw();}};
ALL.forEach(l=>{{const el=document.getElementById(l.cb);
 if(el)el.onchange=()=>{{saveState();redraw();}};}});
// Restore day + line choices from the last visit.
try{{const d=localStorage.getItem('sot_day');if(d&&DAYS.includes(d))daySel.value=d;
 const s=JSON.parse(localStorage.getItem('sot_lines2')||'null');
 if(s)ALL.forEach(l=>{{const el=document.getElementById(l.cb);
   if(el&&l.id in s)el.checked=!!s[l.id];}});}}catch(e){{}}
// Hover tooltip: time + value of the nearest point on each visible line.
const TIP=document.getElementById('tip');
function fmtT(ep){{return new Date(ep*1000).toLocaleTimeString('nl-NL',
  {{hour:'2-digit',minute:'2-digit'}});}}
function nearest(P,t){{let b=null,bd=Infinity;
  for(const p of P){{const d=Math.abs(p[0]-t);if(d<bd){{bd=d;b=p;}}}}return b;}}
function dec(u){{return u==='%'?0:(u==='A'?1:2);}}
function attachHover(cv,ctx){{
 function hide(){{if(cv._snap)ctx.putImageData(cv._snap,0,0);TIP.style.display='none';}}
 function showAt(clientX,clientY){{
  const st=cv._st,snap=cv._snap;if(!st||!snap)return;
  const rc=cv.getBoundingClientRect();
  const x=(clientX-rc.left)*(cv.width/rc.width);
  ctx.putImageData(snap,0,0);
  if(x<st.L-6||x>st.L+st.W+6){{TIP.style.display='none';return;}}
  const xc=Math.max(st.L,Math.min(st.L+st.W,x));
  const t=st.t0+(xc-st.L)/st.W*st.tr;
  ctx.strokeStyle='#94a3b8';ctx.lineWidth=1;ctx.setLineDash([4,3]);
  ctx.beginPath();ctx.moveTo(xc,st.T);ctx.lineTo(xc,st.T+st.H);ctx.stroke();ctx.setLineDash([]);
  let html='',tl=null;
  for(const l of st.lines){{
   const p=nearest(l.P,t);if(!p)continue;if(tl===null)tl=p[0];
   const px=st.sx(p[0]),py=l.sy(p[1]);
   ctx.fillStyle=l.col;ctx.beginPath();ctx.arc(px,py,3.5,0,7);ctx.fill();
   html+=`<div><span style="color:${{l.col}}">●</span> ${{l.name}}: `
        +`${{p[1].toFixed(dec(l.unit))}} ${{l.unit}}</div>`;
  }}
  TIP.innerHTML=`<b>${{fmtT(tl!=null?tl:t)}}</b>${{html}}`;
  // Keep the tooltip on-screen (left of finger near the right edge).
  const tw=240,px0=clientX+14;
  TIP.style.left=((px0+tw>innerWidth?clientX-tw:px0))+'px';
  TIP.style.top=(Math.max(8,clientY-10))+'px';
  TIP.style.display='block';
 }}
 cv.addEventListener('mousemove',e=>showAt(e.clientX,e.clientY));
 cv.addEventListener('mouseleave',hide);
 // Touch: tap or drag across the chart to scrub; prevents page scroll meanwhile.
 const onT=e=>{{const t=e.touches[0];if(!t)return;showAt(t.clientX,t.clientY);
   if(e.cancelable)e.preventDefault();}};
 cv.addEventListener('touchstart',onT,{{passive:false}});
 cv.addEventListener('touchmove',onT,{{passive:false}});
 cv.addEventListener('touchend',()=>setTimeout(hide,2500));
}}
attachHover(C,X);attachHover(C2,X2);
// Refresh only while the user is idle, so interacting is never interrupted.
let idle=Date.now();
['click','change','keydown','touchstart','mousemove'].forEach(e=>
 document.addEventListener(e,()=>idle=Date.now(),{{passive:true}}));
setInterval(()=>{{if(Date.now()-idle>30000)location.reload();}},5000);
syncBtns();redraw();
</script></body></html>"""


def data_json(day, key):
    rows, idx = read_history(day)
    pts = []
    if "epoch" in idx and key in idx:
        for row in rows:
            try:
                pts.append([int(row[idx["epoch"]]), float(row[idx[key]])])
            except (ValueError, IndexError):
                pass
    unit = ""
    st = read_state()
    f = st.get("fields", {}).get(key)
    if f:
        unit = f.get("unit", "")
    return {"name": LOG_KEY_NAMES.get(key, key), "unit": unit, "points": pts}


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            self._send(dashboard())
        elif u.path == "/preview":
            self._send(preview_dashboard(read_state()))
        elif u.path == "/chart":  # old bookmark: chart now lives on the dashboard
            self.send_response(302); self.send_header("Location", "/")
            self.end_headers()
        elif u.path == "/data":
            day = (q.get("day") or [""])[0]
            key = (q.get("key") or [""])[0]
            if not day.replace("-", "").isdigit() or not key.isidentifier():
                self._send('{"points":[]}', "application/json", 400); return
            self._send(json.dumps(data_json(day, key)), "application/json")
        elif u.path == "/history.csv":
            day = (q.get("day") or [""])[0]
            path = hist_path(day)
            if day.replace("-", "").isdigit() and os.path.exists(path):
                with open(path, "rb") as f:
                    self._send(f.read(), "text/csv")
            else:
                self._send("not found", "text/plain", 404)
        else:
            self._send("not found", "text/plain", 404)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj), "application/json", code)

    def do_POST(self):
        """Lokale Pi: /enroll (eenmalige koppelcode) en /ingest (ondertekende push)."""
        u = urllib.parse.urlparse(self.path)
        if u.path not in ("/enroll", "/ingest"):
            self._send("not found", "text/plain", 404)
            return
        if ingest is None:
            self._json({"ok": False, "error": "ingest niet beschikbaar"}, 503)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 1_000_000:
            self._json({"ok": False, "error": "body ontbreekt of is te groot"}, 400)
            return
        body = self.rfile.read(n)
        try:
            if u.path == "/enroll":
                self._json(ingest.handle_enroll(body))
            else:
                device_id, _plain, samples = ingest.handle_ingest(self.headers, body)
                accepted, skipped = ingest_samples(samples)
                apply_local_state(samples)
                ingest.touch_device(device_id, accepted)
                self._json({"ok": True, "accepted": accepted, "skipped": skipped})
        except ingest.IngestError as e:
            self._json({"ok": False, "error": e.msg}, e.status)
            print(f"[ingest] {u.path} 4xx/5xx: {e.status} {e.msg}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            self._json({"ok": False, "error": "serverfout"}, 500)
            print(f"[ingest] {u.path} fout: {e!r}", file=sys.stderr)

    def log_message(self, *a):
        pass


def cmd_serve():
    os.makedirs(HIST_DIR, exist_ok=True)
    threading.Thread(target=poller, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Serving on :{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    cmds = {"login": cmd_login, "serve": cmd_serve, "once": cmd_once,
            "enroll": cmd_enroll, "devices": cmd_devices, "revoke": cmd_revoke,
            "gen-uur": lambda: cmd_gen_uur(sys.argv[2:])}
    cmds.get(cmd, cmd_serve)()

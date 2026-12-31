#!/usr/bin/env python3
"""Ingest van lokale Pi-metingen: koppel-handshake + ondertekende push.

Hoort bij USB-SSD-PLAN.md (D.2 transport, D.3 handshake, D.4 CASCADE-sleutellaag).

Twee POST-endpoints (aangeroepen vanuit main.py's Handler.do_POST):

  /enroll   eenmalige koppelcode -> device_id + server_pub (ML-KEM-1024 ek)
  /ingest   push met headers X-Device-Id / X-Timestamp / X-Nonce / X-Signature
            (HMAC-SHA256) en een CASCADEINGEST1:-envelope als body

Sleutels en toestand staan als 0600-file naast de rest van de monitor:
  solar-mlkem.key   ML-KEM-1024 keypair van herm (ek + dk)
  devices.json      per device: key_hash, device_key, created, last_seen, revoked
  enroll-codes.json eenmalige koppelcodes (10 min geldig)

Alleen stdlib, plus twee dingen die graceful mogen ontbreken:
  vendor/kyber_py (pure Python ML-KEM-1024) en cryptography (AES-256-GCM).
Ontbreken ze, dan is het ingest-endpoint uit en blijft het dashboard werken.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import threading
import time
from datetime import datetime, timezone

BASE_DIR = os.environ.get("SOT_DIR", os.path.dirname(os.path.abspath(__file__)))
KEY_FILE = os.environ.get("SOT_KEM_KEY", os.path.join(BASE_DIR, "solar-mlkem.key"))
DEVICES_FILE = os.environ.get("SOT_DEVICES", os.path.join(BASE_DIR, "devices.json"))
CODES_FILE = os.environ.get("SOT_ENROLL_CODES", os.path.join(BASE_DIR, "enroll-codes.json"))

MAGIC = b"CSI1\x07"          # 4 bytes, envelope-versie (CASCADE v1 zonder OTP-laag)
KEM_NAME = "ML-KEM-1024"
KEM_CT_LEN = 1568
GCM_NONCE_LEN = 12
TS_WINDOW = 300              # seconden: max. afwijking van X-Timestamp
CODE_TTL = 600               # seconden: geldigheid van een koppelcode
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # geen I/L/O/0/1
RATE_LIMIT_N = 10            # foutieve pogingen per device ...
RATE_LIMIT_WINDOW = 300      # ... per 5 minuten

_LOCK = threading.Lock()
_NONCES: dict[str, float] = {}      # "device|nonce" -> expiry epoch
_FAILS: dict[str, list[float]] = {}  # device_id -> tijdstippen van foute pogingen


class IngestError(Exception):
    """Fout met een HTTP-status; de tekst gaat naar het antwoord en het log."""

    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status
        self.msg = msg


# --------------------------------------------------------------- hulpfuncties
def _now() -> float:
    return time.time()


def _atomic_write(path: str, obj) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _b64d(s: str) -> bytes:
    try:
        return base64.b64decode(s.encode(), validate=True)
    except Exception:
        raise IngestError(400, "ongeldige base64")


# ------------------------------------------------------------------ ML-KEM
def _kem():
    """(ML_KEM_1024, AESGCM) of (None, None) als de laag niet te laden is."""
    vendor = os.path.join(BASE_DIR, "vendor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    try:
        from kyber_py.ml_kem import ML_KEM_1024
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as exc:  # noqa: BLE001
        print(f"[ingest] CASCADE-laag uit: {exc}", file=sys.stderr)
        return None, None
    return ML_KEM_1024, AESGCM


def kem_available() -> bool:
    kem, aes = _kem()
    return kem is not None and aes is not None


def kem_keypair() -> tuple[bytes, bytes]:
    """Laad (of genereer eenmalig) het ML-KEM-1024 keypair van herm."""
    kem, _ = _kem()
    if kem is None:
        raise IngestError(503, "CASCADE-laag niet beschikbaar op de server")
    data = _read_json(KEY_FILE, None)
    if data:
        return _b64d(data["ek"]), _b64d(data["dk"])
    ek, dk = kem.keygen()
    _atomic_write(KEY_FILE, {"kem": KEM_NAME, "ek": _b64e(ek), "dk": _b64e(dk),
                             "created": datetime.now(timezone.utc).isoformat()})
    return ek, dk


def fingerprint(ek: bytes) -> str:
    """SHA-256 van de publieke sleutel; het tweede-kanaal-bewijs tegen MITM."""
    return hashlib.sha256(ek).hexdigest()


def fingerprint_pretty(ek: bytes) -> str:
    fp = fingerprint(ek)
    return " ".join(fp[i:i + 8] for i in range(0, len(fp), 8))


def _key_id(ek: bytes) -> bytes:
    """uint16 BE lengte + SHA-256(ek): verwijst naar de gebruikte server-sleutel."""
    return struct.pack(">H", 32) + bytes.fromhex(fingerprint(ek))


# ------------------------------------------------------------------ devices
def load_devices() -> dict:
    return _read_json(DEVICES_FILE, {})


def save_devices(devs: dict) -> None:
    _atomic_write(DEVICES_FILE, devs)


# -------------------------------------------------------------- koppelcodes
def create_code() -> str:
    """Genereer een eenmalige koppelcode (10 min geldig) en toon hem."""
    kem, _ = _kem()
    if kem is None:
        raise IngestError(503, "CASCADE-laag niet beschikbaar op de server")
    ek, _dk = kem_keypair()
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    codes = _read_json(CODES_FILE, {})
    now = _now()
    codes = {c: v for c, v in codes.items() if v.get("expires", 0) > now and not v.get("used")}
    codes[code] = {"created": now, "expires": now + CODE_TTL, "used": False,
                   "phase": "fresh"}
    _atomic_write(CODES_FILE, codes)
    return code


def _code_record(code: str, phase: str) -> dict:
    """Lees de code en controleer dat hij in de verwachte fase is.

    Twee fasen op dezelfde code:
      fresh     -> /enroll {code, device} geeft device_id + server_pub
      await_key -> /enroll {code, device_id, key_env} bindt de apparaatsleutel
                   (versleuteld met de server-ek; de sleutel gaat nooit kaal over
                   de lijn, want Cloudflare termineert TLS)
      bound     -> opgebruikt
    """
    if not isinstance(code, str) or len(code) != 8:
        raise IngestError(403, "ongeldige koppelcode")
    with _LOCK:
        codes = _read_json(CODES_FILE, {})
        rec = codes.get(code)
        now = _now()
        if not rec or rec.get("used") or rec.get("expires", 0) <= now:
            raise IngestError(403, "koppelcode onbekend, gebruikt of verlopen")
        if rec.get("phase") != phase:
            raise IngestError(403, f"koppelcode is niet in de '{phase}'-fase")
        return rec


def _set_code_phase(code: str, phase: str, **extra) -> None:
    with _LOCK:
        codes = _read_json(CODES_FILE, {})
        rec = codes.get(code)
        if not rec:
            raise IngestError(403, "koppelcode onbekend")
        rec["phase"] = phase
        rec.update(extra)
        if phase == "bound":
            rec["used"] = True
            rec["used_at"] = _now()
        else:                       # nog één keer bruikbaar, kort venster
            rec["expires"] = _now() + CODE_TTL
        codes[code] = rec
        _atomic_write(CODES_FILE, codes)


# ------------------------------------------------------------------- enroll
def handle_enroll(raw: bytes) -> dict:
    """POST /enroll, twee fasen.

    fase 1: {code, device} -> {device_id, server_pub, fingerprint}
    fase 2: {code, device_id, enroll_ts, enroll_nonce, key_env}
            -> {bound: true}; key_env is CASCADEINGEST1 met {"key": "<b64 32B>"}
    """
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        raise IngestError(400, "body is geen JSON")
    if not isinstance(body, dict):
        raise IngestError(400, "body moet een object zijn")
    if body.get("key_env"):
        return _bind_key(body)

    device = str(body.get("device") or "").strip()[:64]
    if not device:
        raise IngestError(400, "device ontbreekt")
    _code_record(body.get("code"), "fresh")
    ek, _dk = kem_keypair()
    dev_id = f"{_slug(device)}-{secrets.token_hex(3)}"
    with _LOCK:
        devs = load_devices()
        devs[dev_id] = {
            "device": device,
            "created": _now(),
            "created_iso": datetime.now(timezone.utc).isoformat(),
            "revoked": False,
            "last_seen": None,
            # Vulling volgt bij fase 2: de Pi stuurt zijn sleutel versleuteld op.
            "device_key": None,
            "key_hash": None,
        }
        save_devices(devs)
    _set_code_phase(body.get("code"), "await_key", device_id=dev_id)
    return {"device_id": dev_id, "server_pub": _b64e(ek),
            "fingerprint": fingerprint(ek), "kem": KEM_NAME, "phase": 1}


def _bind_key(body: dict) -> dict:
    code = body.get("code")
    dev_id = str(body.get("device_id") or "")
    rec = _code_record(code, "await_key")
    if rec.get("device_id") != dev_id:
        raise IngestError(403, "koppelcode hoort niet bij dit device_id")
    plain = decrypt_envelope(body.get("key_env"), str(body.get("enroll_ts") or ""),
                             str(body.get("enroll_nonce") or ""))
    try:
        key = _b64d(json.loads(plain.decode("utf-8"))["key"])
    except IngestError:
        raise
    except Exception:
        raise IngestError(400, "key_env bevat geen {\"key\": ...}")
    if len(key) != 32:
        raise IngestError(400, "apparaatsleutel moet 32 bytes zijn")
    with _LOCK:
        devs = load_devices()
        if dev_id not in devs:
            raise IngestError(403, "onbekend device_id")
        bind_device_key(dev_id, key, devs)
        save_devices(devs)
    _set_code_phase(code, "bound")
    return {"bound": True, "device_id": dev_id}



def _slug(s: str) -> str:
    out = "".join(c.lower() if c.isalnum() else "-" for c in s).strip("-")
    return (out or "device")[:32]


def bind_device_key(device_id: str, device_key: bytes, devs: dict) -> None:
    """Leg de apparaatsleutel vast bij de eerste undertekende push.

    D.3 ging uit van `key_hash = sha256(key)` als enige opslag, maar dat kan
    niet: HMAC verifiëren vereist de sleutel zelf (een hash is niet terug te
    rekenen). herm bewaart daarom de device_key (0600, devices.json) en houdt
    de key_hash als index/vingerafdruk.
    """
    rec = devs[device_id]
    if rec.get("device_key"):
        return
    rec["device_key"] = _b64e(device_key)
    rec["key_hash"] = hashlib.sha256(device_key).hexdigest()


# ------------------------------------------------------------------- ingest
def _check_rate_limit(device_id: str) -> None:
    now = _now()
    fails = [t for t in _FAILS.get(device_id, []) if now - t < RATE_LIMIT_WINDOW]
    _FAILS[device_id] = fails
    if len(fails) >= RATE_LIMIT_N:
        raise IngestError(429, "te veel foute pogingen; even wachten")


def _note_failure(device_id: str) -> None:
    if device_id:
        _FAILS.setdefault(device_id, []).append(_now())


def _check_nonce(device_id: str, nonce: str) -> None:
    now = _now()
    key = f"{device_id}|{nonce}"
    with _LOCK:
        for k, exp in list(_NONCES.items()):
            if exp <= now:
                del _NONCES[k]
        if key in _NONCES:
            raise IngestError(401, "nonce al gezien (replay)")
        _NONCES[key] = now + TS_WINDOW + 60


def _signature(device_key: bytes, device_id: str, ts: str, nonce: str, body: bytes) -> str:
    msg = "|".join((device_id, ts, nonce, hashlib.sha256(body).hexdigest()))
    return hmac.new(device_key, msg.encode(), hashlib.sha256).hexdigest()


def verify_push(headers: dict, body: bytes) -> tuple[str, bytes]:
    """Controleer device_id, timestamp, nonce en HMAC. Geeft (device_id, device_key)."""
    h = {k.lower(): (headers.get(k) or "") for k in headers}
    device_id = h.get("x-device-id", "").strip()
    ts = h.get("x-timestamp", "").strip()
    nonce = h.get("x-nonce", "").strip()
    sig = h.get("x-signature", "").strip().lower()
    if not (device_id and ts and nonce and sig):
        raise IngestError(401, "verplichte headers ontbreken")
    _check_rate_limit(device_id)
    devs = load_devices()
    rec = devs.get(device_id)
    if not rec or rec.get("revoked"):
        _note_failure(device_id)
        raise IngestError(401, "onbekend of ingetrokken device")
    try:
        ts_n = int(ts)
    except ValueError:
        _note_failure(device_id)
        raise IngestError(401, "ongeldige X-Timestamp")
    if abs(_now() - ts_n) > TS_WINDOW:
        _note_failure(device_id)
        raise IngestError(401, "timestamp buiten het toegestane venster")
    if not rec.get("device_key"):
        _note_failure(device_id)
        raise IngestError(401, "device heeft nog geen sleutel gebonden (koppel eerst)")
    device_key = _b64d(rec["device_key"])
    want = _signature(device_key, device_id, ts, nonce, body)
    if not hmac.compare_digest(want, sig):
        _note_failure(device_id)
        raise IngestError(401, "handtekening klopt niet")
    _check_nonce(device_id, nonce)
    return device_id, device_key


def decrypt_envelope(envelope: str, ts: str, nonce_header: str) -> bytes:
    """CASCADEINGEST1:<b64> -> platte JSON (bytes)."""
    kem, aes = _kem()
    if kem is None:
        raise IngestError(503, "CASCADE-laag niet beschikbaar op de server")
    if not isinstance(envelope, str) or not envelope.startswith("CASCADEINGEST1:"):
        raise IngestError(400, "envelope moet met CASCADEINGEST1: beginnen")
    raw = _b64d(envelope.split(":", 1)[1])
    ek, dk = kem_keypair()
    kid = _key_id(ek)
    head = len(MAGIC) + len(kid)
    if len(raw) < head + KEM_CT_LEN + GCM_NONCE_LEN + 16:
        raise IngestError(400, "envelope te kort")
    if raw[:len(MAGIC)] != MAGIC:
        raise IngestError(400, "magic klopt niet")
    if raw[len(MAGIC):head] != kid:
        raise IngestError(400, "envelope is voor een andere server-sleutel gemaakt")
    off = head
    kem_ct = raw[off:off + KEM_CT_LEN]
    off += KEM_CT_LEN
    nonce = raw[off:off + GCM_NONCE_LEN]
    off += GCM_NONCE_LEN
    gcm_body = raw[off:]
    aad = MAGIC + kid + ts.encode() + nonce_header.encode()
    try:
        ss = kem.decaps(dk, kem_ct)
    except Exception:
        raise IngestError(400, "ML-KEM-decapsulatie mislukt (verkeerde sleutel of ciphertext)")
    try:
        return aes(ss).decrypt(nonce, gcm_body, aad)
    except Exception:
        raise IngestError(400, "AES-256-GCM-ontsleuteling mislukt (aad, nonce of sleutel)")


def handle_ingest(headers: dict, body: bytes) -> tuple[str, bytes, list]:
    """Volledige ingest-controle. Geeft (device_id, platte payload, samples)."""
    device_id, _key = verify_push(headers, body)
    ts = (headers.get("X-Timestamp") or headers.get("x-timestamp") or "").strip()
    nonce = (headers.get("X-Nonce") or headers.get("x-nonce") or "").strip()
    plain = decrypt_envelope(body.decode("utf-8", "replace").strip(), ts, nonce)
    try:
        payload = json.loads(plain.decode("utf-8"))
    except Exception:
        raise IngestError(400, "payload is geen JSON")
    samples = payload.get("samples") if isinstance(payload, dict) else None
    if not isinstance(samples, list):
        raise IngestError(400, "payload.samples ontbreekt of is geen lijst")
    if len(samples) > 500:
        raise IngestError(413, "maximaal 500 samples per push")
    return device_id, plain, samples


def touch_device(device_id: str, accepted: int) -> None:
    with _LOCK:
        devs = load_devices()
        rec = devs.get(device_id)
        if rec:
            rec["last_seen"] = _now()
            rec["last_seen_iso"] = datetime.now(timezone.utc).isoformat()
            rec["last_accepted"] = accepted
            save_devices(devs)


# --------------------------------------------------- CLI-helpers voor main.py
def print_devices() -> None:
    devs = load_devices()
    if not devs:
        print("Geen gekoppelde devices.")
        return
    for dev_id, r in sorted(devs.items()):
        seen = r.get("last_seen_iso") or "-"
        state = "INGETROKKEN" if r.get("revoked") else ("actief" if r.get("device_key") else "wacht op eerste push")
        print(f"  {dev_id:28s} {r.get('device', '?'):12s} {state:22s} laatst gezien: {seen}")

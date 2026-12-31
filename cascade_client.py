#!/usr/bin/env python3
"""Pi-zijde van de ingest: CASCADE-envelope maken, ondertekenen en pushen.

Tegenhanger van ingest.py (serverkant). Bewust zonder afhankelijkheid van
main.py, zodat dezelfde code op de Pi draait:

  env  = cascade_encrypt(json_bytes, server_ek_b64, ts, nonce_header)
  hdrs = sign_headers(device_key, device_id, ts, nonce_header, env.encode())
  push(PUSH_URL, hdrs, env)          # urllib, stdlib

De envelope (CASCADE v1 zonder OTP-laag, zie USB-SSD-PLAN.md D.4):

  CASCADEINGEST1:<base64(
      magic "CSI1\\x07" | keyId(uint16 BE 32 + SHA-256(ek)) |
      kemCt 1568 B      | nonce 12 B | AES-256-GCM(kem_ss, aad, msg) )>

  aad = magic | keyId | X-Timestamp (ascii) | X-Nonce (ascii)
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
import time
import urllib.error
import urllib.request

MAGIC = b"CSI1\x07"
KEM_CT_LEN = 1568
GCM_NONCE_LEN = 12
PREFIX = "CASCADEINGEST1:"

# Cloudflare (solar.hodc.nl) blokkeert de standaard python-urllib User-Agent met
# HTTP 403 / "error code: 1010"; met een eigen UA komt de POST er wel door.
USER_AGENT = "solar-pi/1.0 (CASCADE ingest)"


def _vendor_path() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "vendor"), here):
        if os.path.isdir(os.path.join(cand, "kyber_py")) and cand not in sys.path:
            sys.path.insert(0, cand)


def _kem():
    _vendor_path()
    from kyber_py.ml_kem import ML_KEM_1024
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return ML_KEM_1024, AESGCM


def fingerprint(ek: bytes) -> str:
    return hashlib.sha256(ek).hexdigest()


def fingerprint_pretty(ek: bytes) -> str:
    fp = fingerprint(ek)
    return " ".join(fp[i:i + 8] for i in range(0, len(fp), 8))


def key_id(ek: bytes) -> bytes:
    return struct.pack(">H", 32) + bytes.fromhex(fingerprint(ek))


def cascade_encrypt(msg: bytes, ek_b64: str, ts: str, nonce_header: str) -> str:
    """Versleutel één batch naar een CASCADEINGEST1-envelope."""
    kem, aes = _kem()
    ek = base64.b64decode(ek_b64.encode())
    kid = key_id(ek)
    ss, kem_ct = kem.encaps(ek)                 # (shared_secret, ciphertext)
    nonce = secrets.token_bytes(GCM_NONCE_LEN)
    aad = MAGIC + kid + ts.encode() + nonce_header.encode()
    body = aes(ss).encrypt(nonce, msg, aad)
    raw = MAGIC + kid + kem_ct + nonce + body
    return PREFIX + base64.b64encode(raw).decode()


def sign_headers(device_key: bytes, device_id: str, ts: str, nonce: str, body: bytes) -> dict:
    msg = "|".join((device_id, ts, nonce, hashlib.sha256(body).hexdigest()))
    sig = hmac.new(device_key, msg.encode(), hashlib.sha256).hexdigest()
    return {"X-Device-Id": device_id, "X-Timestamp": ts, "X-Nonce": nonce,
            "X-Signature": sig, "Content-Type": "text/plain; charset=utf-8",
            "User-Agent": USER_AGENT}


def make_push(device_key: bytes, device_id: str, ek_b64: str, payload: dict,
              now: int | None = None) -> tuple[dict, bytes]:
    """payload = {"device": "...", "samples": [...]} -> (headers, body)."""
    ts = str(int(now if now is not None else time.time()))
    nonce = base64.b64encode(secrets.token_bytes(16)).decode()
    env = cascade_encrypt(json.dumps(payload).encode(), ek_b64, ts, nonce)
    body = env.encode()
    return sign_headers(device_key, device_id, ts, nonce, body), body


def post(url: str, headers: dict, body: bytes, timeout: int = 20) -> tuple[int, dict]:
    """Eén POST; geeft (status, json) ook bij 4xx/5xx (geen exception)."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}


def enroll(url_base: str, code: str, device: str) -> dict:
    """Fase 1: code + device -> {device_id, server_pub, fingerprint}."""
    body = json.dumps({"code": code, "device": device}).encode()
    req = urllib.request.Request(url_base.rstrip("/") + "/enroll", data=body,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": USER_AGENT},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def bind_key(url_base: str, code: str, device_id: str, device_key: bytes,
             server_ek_b64: str) -> dict:
    """Fase 2: stuur de apparaatsleutel versleuteld naar de server-ek op.

    De sleutel gaat zo nooit kaal de lijn op (Cloudflare termineert TLS); de
    eenmalige code autoriseert de bind.
    """
    ts = str(int(time.time()))
    nonce = base64.b64encode(secrets.token_bytes(16)).decode()
    env = cascade_encrypt(json.dumps({"key": base64.b64encode(device_key).decode()}).encode(),
                          server_ek_b64, ts, nonce)
    body = json.dumps({"code": code, "device_id": device_id,
                       "enroll_ts": ts, "enroll_nonce": nonce, "key_env": env}).encode()
    req = urllib.request.Request(url_base.rstrip("/") + "/enroll", data=body,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": USER_AGENT},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


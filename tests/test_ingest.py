#!/usr/bin/env python3
"""End-to-end test van de Pi-ingest zonder hardware.

Draait de echte HTTP-handler (main.Handler) op een vrije poort in een tmpdir:
enroll -> push (CASCADE + HMAC) -> CSV/state -> replay/negatieve tests.

    python3 tests/test_ingest.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="solar-ingest-test-")
os.environ["SOT_DIR"] = TMP
os.environ["SOT_APP_SECRET"] = "test-secret"
os.environ["SOT_HIST"] = os.path.join(TMP, "history")
for p in (REPO, os.path.join(REPO, "vendor")):
    if p not in sys.path:
        sys.path.insert(0, p)

import cascade_client as cc          # noqa: E402
import ingest                        # noqa: E402
import main as solar                 # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def post(url, headers, body):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def post_json(url, obj):
    return post(url, {"Content-Type": "application/json"}, json.dumps(obj).encode())


def main_test():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), solar.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    print(f"test-server op {base}  (tmpdir {TMP})")

    check(ingest.kem_available(), "CASCADE-laag (kyber_py + AESGCM) geladen")

    # --- 1. koppelcode + enroll (fase 1) ----------------------------------
    code = ingest.create_code()
    check(len(code) == 8, f"koppelcode gegenereerd: {code}")
    st, r = post_json(base + "/enroll", {"code": "XXXXXXXX", "device": "testpi"})
    check(st == 403, f"foute code -> 403 (kreeg {st})")
    st, r = post_json(base + "/enroll", {"code": code, "device": "testpi"})
    check(st == 200 and "device_id" in r, f"enroll ok: {r.get('device_id')}")
    device_id, server_pub = r["device_id"], r["server_pub"]
    ek = __import__("base64").b64decode(server_pub)
    check(cc.fingerprint(ek) == r["fingerprint"], "fingerprint = SHA-256(ek), client kan pinnen")
    st, r = post_json(base + "/enroll", {"code": code, "device": "testpi"})
    check(st == 403, f"zelfde code nog een keer in fase 1 -> 403 (kreeg {st})")

    # --- 2. apparaatsleutel binden (fase 2, versleuteld) ------------------
    dev_key = os.urandom(32)
    r = cc.bind_key(base, code, device_id, dev_key, server_pub)
    check(r.get("bound") is True, f"fase 2: bind-antwoord {r}")
    check(bool(ingest.load_devices()[device_id].get("device_key")),
          "fase 2: apparaatsleutel gebonden op herm")
    check(ingest.load_devices()[device_id]["key_hash"]
          == __import__("hashlib").sha256(dev_key).hexdigest(),
          "key_hash = sha256(device_key)")
    st, r = post_json(base + "/enroll", {"code": code, "device": "testpi"})
    check(st == 403, f"code na bind opnieuw gebruiken -> 403 (kreeg {st})")

    now = int(time.time())
    samples = [
        {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
         "fields": {"bmsSoc": {"value": 63.5, "unit": "%", "name": "Accu % (BMS)"},
                    "bmsVoltage": {"value": 51.2, "unit": "V", "name": "Accuspanning (BMS)"},
                    "onbekendeKey": {"value": 1, "unit": "", "name": "x"}}},
        {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)),
         "fields": {"bmsSoc": {"value": 64.0, "unit": "%", "name": "Accu % (BMS)"},
                    "batteryVoltage": {"value": 51.4, "unit": "V", "name": "Accuspanning"}}},
    ]
    hdrs, body = cc.make_push(dev_key, device_id, server_pub,
                             {"device": "testpi", "samples": samples}, now=now)
    st, r = post(base + "/ingest", hdrs, body)
    check(st == 200 and r.get("accepted") == 2, f"push geaccepteerd: {r}")

    # --- 3. dedupe: zelfde batch nog eens --------------------------------
    hdrs2, body2 = cc.make_push(dev_key, device_id, server_pub,
                               {"device": "testpi", "samples": samples}, now=now)
    st, r = post(base + "/ingest", hdrs2, body2)
    check(st == 200 and r.get("accepted") == 0 and r.get("skipped") == 2,
          f"tweede keer alles geskipped: {r}")

    # --- 4. CSV en state --------------------------------------------------
    day = time.strftime("%Y-%m-%d", time.localtime(now - 60))
    path = os.path.join(TMP, "history", f"{day}.csv")
    with open(path) as f:
        lines = [ln.rstrip("\r\n") for ln in f]
    check(len(lines) == 3, f"dag-CSV heeft header + 2 rijen ({len(lines)} regels)")
    head = lines[0].split(",")
    check(head[:2] == ["time_local", "epoch"], f"kop begint met tijd: {head[:2]}")
    check([p[1] for p in solar.data_json(day, "bmsSoc")["points"]] == [63.5, 64.0],
          "grafiekdata leesbaar als de Pi het dagbestand aanmaakt")
    check("bmsSoc" in head and "onbekendeKey" not in head,
          "bmsSoc in de header, onbekende key genegeerd")
    epochs = [int(ln.split(",")[1]) for ln in lines[1:]]
    check(epochs == sorted(epochs), f"rijen op epoch gesorteerd: {epochs}")
    stt = solar.read_state()
    check(stt.get("last_push") == now - 30, f"state.last_push = {stt.get('last_push')}")
    check(abs(stt["fields"]["bmsSoc"]["value"] - 64.0) < 1e-9,
          f"state heeft de nieuwste bmsSoc: {stt['fields']['bmsSoc']['value']}")
    check(sorted(stt.get("local_keys", [])) == ["batteryVoltage", "bmsSoc", "bmsVoltage"],
          f"local_keys: {stt.get('local_keys')}")
    check(bool(ingest.load_devices()[device_id].get("last_seen")), "last_seen bijgewerkt")

    # --- 5. negatieve tests ----------------------------------------------
    # replay: zelfde nonce + body
    st, r = post(base + "/ingest", hdrs, body)
    check(st == 401, f"replay van dezelfde request -> 401 (kreeg {st}: {r})")

    # verkeerde sleutel
    bad_hdrs, bad_body = cc.make_push(os.urandom(32), device_id, server_pub,
                                     {"device": "testpi", "samples": samples}, now=now)
    st, r = post(base + "/ingest", bad_hdrs, bad_body)
    check(st == 401, f"verkeerde HMAC-sleutel -> 401 (kreeg {st})")

    # timestamp buiten venster
    old = now - 3600
    o_hdrs, o_body = cc.make_push(dev_key, device_id, server_pub,
                                 {"device": "testpi", "samples": samples}, now=old)
    st, r = post(base + "/ingest", o_hdrs, o_body)
    check(st == 401, f"verouderde timestamp -> 401 (kreeg {st})")

    # tamper: body met één byte anders -> HMAC faalt
    t_hdrs, t_body = cc.make_push(dev_key, device_id, server_pub,
                                 {"device": "testpi", "samples": samples}, now=now + 1)
    tampered = t_body[:-2] + (b"A" if t_body[-2:-1] != b"A" else b"B") + t_body[-1:]
    st, r = post(base + "/ingest", t_hdrs, tampered)
    check(st == 401, f"getamperde body -> 401 (kreeg {st})")

    # revoked device
    devs = ingest.load_devices()
    devs[device_id]["revoked"] = True
    ingest.save_devices(devs)
    r_hdrs, r_body = cc.make_push(dev_key, device_id, server_pub,
                                 {"device": "testpi", "samples": samples}, now=now + 2)
    st, r = post(base + "/ingest", r_hdrs, r_body)
    check(st == 401, f"ingetrokken device -> 401 (kreeg {st})")

    srv.shutdown()
    print("\nALLE TESTS GROEN")


if __name__ == "__main__":
    try:
        main_test()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

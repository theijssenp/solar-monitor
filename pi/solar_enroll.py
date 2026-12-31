#!/usr/bin/env python3
"""Koppel deze Pi aan herm: eenmalige code inwisselen voor een device_id.

    python3 solar_enroll.py K7M2QX9P

herm geeft de code met `python3 main.py enroll` en print daarbij de fingerprint
van zijn ML-KEM-1024-sleutel. Dit script toont de fingerprint die het van herm
heeft ontvangen; ze moeten gelijk zijn, anders zit er iets (of iemand) tussen —
dan NIET bevestigen.

Twee fasen, één code:
  1. {code, device} -> device_id + server_pub + fingerprint  (Pi pint de ek)
  2. {code, device_id, key_env} -> apparaatsleutel versleuteld naar herm
     (32 random bytes; ze gaan nooit kaal over de lijn, want Cloudflare
     termineert TLS). herm bindt hem aan het device_id.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import cascade_client as cc  # noqa: E402

CONFIG = os.path.join(HERE, "solar-pi.json")
KEY_FILE = os.path.join(HERE, "solar-ingest.key")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("code")
    ap.add_argument("--url", default="https://solar.hodc.nl")
    ap.add_argument("--device", default=os.uname().nodename)
    ap.add_argument("--yes", action="store_true", help="fingerprint niet vragen")
    args = ap.parse_args()

    if os.path.exists(KEY_FILE):
        print(f"Let op: {KEY_FILE} bestaat al — de oude sleutel vervalt hiermee.")

    print(f"Koppelen aan {args.url} als '{args.device}' ...")
    res = cc.enroll(args.url, args.code, args.device)
    device_id, server_pub, fp = res["device_id"], res["server_pub"], res["fingerprint"]

    print(f"  device_id   : {device_id}")
    print(f"  kem         : {res.get('kem', 'ML-KEM-1024')}")
    print(f"  fingerprint : {cc.fingerprint_pretty(base64.b64decode(server_pub))}")
    print("Vergelijk met wat `python3 main.py enroll` op herm toonde.")
    if not args.yes:
        if input("Klopt de fingerprint? [y/N] ").strip().lower() not in ("y", "yes", "j", "ja"):
            print("Afgebroken — er is niets opgeslagen. Op herm: main.py revoke "
                  f"{device_id}")
            sys.exit(1)

    key = secrets.token_bytes(32)
    print("Apparaatsleutel versleuteld insturen ...")
    cc.bind_key(args.url, args.code, device_id, key, server_pub)

    cfg = {}
    if os.path.exists(CONFIG):
        with open(CONFIG) as f:
            cfg = json.load(f)
    cfg.setdefault("device", args.device)
    cfg.setdefault("push_url", args.url)
    cfg.setdefault("interval", 30)
    cfg.setdefault("push_interval", 30)
    cfg.setdefault("inverter_port", "/dev/ttyUSB0")
    cfg.setdefault("inverter_baud", 2400)
    cfg.setdefault("battery_port", "/dev/ttyUSB1")
    cfg.setdefault("battery_baud", 115200)
    cfg.update({"device_id": device_id, "server_pub": server_pub, "fingerprint": fp})
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(CONFIG, 0o600)
    with open(KEY_FILE, "w") as f:
        f.write(base64.b64encode(key).decode())
    os.chmod(KEY_FILE, 0o600)

    print("\nGekoppeld en sleutel gebonden.")
    print("Volgende stappen:")
    print("  python3 collect.py                 # kijk of de poorten al antwoorden")
    print("  python3 daemon.py --once --no-push # lezen + queue vullen")
    print("  python3 daemon.py --once           # lezen + één push naar herm")


if __name__ == "__main__":
    main()

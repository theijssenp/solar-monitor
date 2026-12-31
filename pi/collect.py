#!/usr/bin/env python3
"""Eén meting samenstellen: omvormer (PI30) + accu (Pylontech console).

Geeft een sample in de ingest-vorm:

    {"time": "2026-12-31T11:00:00Z",
     "fields": {"batteryVoltage": {"value": 49.3, "unit": "V", "name": "..."}, ...}}

Wat niet leesbaar is (kabel los, poort weg) valt gewoon weg; de rest gaat door.
Zo blijft de accu-doorstromen als alleen de omvormerkabel ontbreekt.
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pylon            # noqa: E402
from inverter import Inverter, to_fields  # noqa: E402

DEFAULTS = {
    "inverter_port": "/dev/ttyUSB0",
    "inverter_baud": 2400,
    "battery_port": "/dev/ttyUSB1",
    "battery_baud": 115200,
}

BY_ID_DIR = "/dev/serial/by-id"
FIELDS_FILE = os.path.join(HERE, "var", "last_raw_battery.txt")


def by_id_listing() -> list[str]:
    """Stabiele USB-serial-namen (by-id) — ttyUSB0/1 wisselen namelijk per keer."""
    try:
        return sorted(os.listdir(BY_ID_DIR))
    except OSError:
        return []


def resolve_port(cfg: dict, which: str) -> str | None:
    """Los het poortpad op. `which` is 'inverter' of 'battery'.

    In config.json mag je naast `inverter_port`/`battery_port` ook
    `inverter_by_id`/`battery_by_id` zetten: een stukje van de by-id-naam
    (bijv. "Prolific" of "FT232"). Dat is veiliger dan ttyUSB0/ttyUSB1, want
    die nummers wisselen als je de stekkers omsteekt of de Pi herstart.
    """
    want = cfg.get(f"{which}_by_id")
    if want:
        hits = [n for n in by_id_listing() if want.lower() in n.lower()]
        if len(hits) == 1:
            return os.path.join(BY_ID_DIR, hits[0])
        if len(hits) > 1:
            raise RuntimeError(f"by-id '{want}' is niet eenduidig: {hits}")
    port = cfg.get(f"{which}_port")
    return port if port and os.path.exists(port) else None


def read_inverter(cfg: dict) -> tuple[dict, str | None]:
    port = resolve_port(cfg, "inverter")
    if not port:
        return {}, f"omvormer-poort niet aanwezig (by-id: {by_id_listing() or 'geen'})"
    dev = Inverter(port, int(cfg.get("inverter_baud", 2400)))
    try:
        res = dev.poll()
        return to_fields(res["qpigs"]), None
    finally:
        dev.close()


def read_battery(cfg: dict) -> tuple[dict, str | None]:
    port = resolve_port(cfg, "battery")
    if not port:
        return {}, f"accu-poort niet aanwezig (by-id: {by_id_listing() or 'geen'})"
    packs, raw = pylon.read(port, int(cfg.get("battery_baud", 115200)))
    try:                     # ruwe uitvoer bewaren voor het afstellen van de parser
        os.makedirs(os.path.dirname(FIELDS_FILE), exist_ok=True)
        with open(FIELDS_FILE, "w") as f:
            f.write(raw or "")
    except Exception:
        pass
    if not raw.strip():
        return {}, "geen antwoord van de BMS"
    fields = {}
    for k, (v, u, n) in pylon.to_fields(packs).items():
        fields[k] = {"value": round(float(v), 4), "unit": u, "name": n}
    if not fields:
        return {}, "BMS antwoordde, maar de pwr-tabel was niet te parsen"
    return fields, None


def collect(cfg: dict, now: int | None = None) -> tuple[int, dict, list[str]]:
    """(epoch, sample, fouten)."""
    epoch = int(now if now is not None else time.time())
    fields: dict = {}
    errors: list[str] = []
    for reader in (read_inverter, read_battery):
        try:
            f, err = reader(cfg)
        except Exception as exc:  # noqa: BLE001
            f, err = {}, f"{reader.__name__}: {exc!r}"
        fields.update(f)
        if err:
            errors.append(err)
    sample = {"time": datetime.fromtimestamp(epoch, timezone.utc)
              .strftime("%Y-%m-%dT%H:%M:%SZ"), "fields": fields}
    return epoch, sample, errors


def main() -> None:
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Eén meting lezen en tonen")
    ap.add_argument("--inverter-port", default=DEFAULTS["inverter_port"])
    ap.add_argument("--battery-port", default=DEFAULTS["battery_port"])
    args = ap.parse_args()
    cfg = dict(DEFAULTS)
    cfg["inverter_port"] = args.inverter_port
    cfg["battery_port"] = args.battery_port
    epoch, sample, errors = collect(cfg)
    print(json.dumps(sample, indent=2, ensure_ascii=False))
    for e in errors:
        print("  fout:", e)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Daemon op de Pi: leest lokaal (omvormer + accu) en pusht naar herm.

Twee threads:
  reader  — elke `interval` s één meting -> SQLite-queue (nooit direct het net op)
  pusher  — elke `push_interval` s tot 500 openstaande samples, ondertekend,
            als CASCADE-envelope naar https://solar.hodc.nl/ingest

    python3 daemon.py             # 24/7 (solar-pi.service)
    python3 daemon.py --once      # lees + push één keer, print wat er gebeurt
    python3 daemon.py --no-push   # alleen lezen (testen zonder herm)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import cascade_client as cc     # noqa: E402
import collect                  # noqa: E402
import queue_db                 # noqa: E402

CONFIG = os.path.join(HERE, "solar-pi.json")
DB = os.path.join(HERE, "var", "queue.db")
KEY_FILE = os.path.join(HERE, "solar-ingest.key")
BATCH = 500


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def load_cfg() -> dict:
    with open(CONFIG) as f:
        cfg = json.load(f)
    if not os.path.exists(KEY_FILE):
        raise SystemExit(f"geen apparaatsleutel ({KEY_FILE}) — eerst: python3 solar_enroll.py <code>")
    with open(KEY_FILE) as f:
        cfg["device_key"] = base64.b64decode(f.read().strip())
    return cfg


def do_push(cfg: dict, conn) -> None:
    rows = queue_db.pending(conn, BATCH)
    if not rows:
        return
    payload = {"device": cfg.get("device", "pi"), "samples": [p for _, p in rows]}
    hdrs, body = cc.make_push(cfg["device_key"], cfg["device_id"],
                              cfg["server_pub"], payload)
    try:
        status, resp = cc.post(cfg["push_url"].rstrip("/") + "/ingest", hdrs, body)
    except Exception as exc:  # noqa: BLE001
        queue_db.mark_failed(conn, [e for e, _ in rows], repr(exc))
        log(f"push mislukt (netwerk): {exc!r}")
        return
    if status == 200 and resp.get("ok"):
        queue_db.mark_sent(conn, [e for e, _ in rows])
        log(f"push ok: {resp.get('accepted')} geaccepteerd, {resp.get('skipped')} geskipped "
            f"(batch {len(rows)})")
    else:
        err = resp.get("error") or f"HTTP {status}"
        queue_db.mark_failed(conn, [e for e, _ in rows], err)
        log(f"push geweigerd: {status} {err}")


def run(once: bool = False, push: bool = True) -> None:
    cfg = load_cfg()
    conn = queue_db.connect(DB)   # --once: één thread
    interval = float(cfg.get("interval", 30))
    push_interval = float(cfg.get("push_interval", 30))

    if once:
        epoch, sample, errors = collect.collect(cfg)
        queue_db.put(conn, epoch, sample)
        log(f"meting: {len(sample['fields'])} velden" +
            (f", fouten: {'; '.join(errors)}" if errors else ""))
        if push:
            do_push(cfg, conn)
        log(f"queue: {queue_db.stats(conn)}")
        conn.close()
        return

    def reader_loop() -> None:
        # Eigen connectie: sqlite3-objecten mogen niet over threads worden
        # gebruikt (reader-fout in daemon-modus); WAL + timeout=30 vangt ruzie op.
        conn = queue_db.connect(DB)
        last_prune = 0
        while True:
            try:
                epoch, sample, errors = collect.collect(cfg)
                if queue_db.put(conn, epoch, sample):
                    log(f"meting opgeslagen: {len(sample['fields'])} velden"
                        + (f" (fouten: {'; '.join(errors)})" if errors else ""))
                if time.time() - last_prune > 3600:
                    last_prune = time.time()
                    n = queue_db.prune(conn)
                    if n:
                        log(f"queue opgeruimd: {n} rijen weg")
            except Exception as exc:  # noqa: BLE001
                log(f"reader-fout: {exc!r}")
            time.sleep(interval)

    threading.Thread(target=reader_loop, daemon=True).start()
    conn = queue_db.connect(DB)
    log(f"daemon gestart: interval {interval}s, push elke {push_interval}s, "
        f"doel {cfg['push_url']} (device {cfg['device_id']})")
    while True:
        try:
            do_push(cfg, conn)
        except Exception as exc:  # noqa: BLE001
            log(f"pusher-fout: {exc!r}")
        time.sleep(push_interval)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()
    run(once=args.once, push=not args.no_push)


if __name__ == "__main__":
    main()

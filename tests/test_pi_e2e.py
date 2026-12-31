#!/usr/bin/env python3
"""Volledige keten zonder hardware: fake omvormer + fake BMS -> Pi-code -> herm.

Draait de echte herm-handler op een vrije poort, koppelt een testdevice
(enroll fase 1 + 2), start tools/fake_inverter.py en tools/fake_pylon.py op
pty's, laat pi/collect.py één meting doen, zet die in de SQLite-queue en pusht
hem ondertekend naar herm. Daarna controleert het de CSV en state.

    python3 tests/test_pi_e2e.py

De nep-apparaten zijn synthetisch; dit bewijst de code-keten, niet het protocol
van de echte omvormer of BMS.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="solar-e2e-")
os.environ["SOT_DIR"] = TMP
os.environ["SOT_APP_SECRET"] = "test-secret"
os.environ["SOT_HIST"] = os.path.join(TMP, "history")
PI = os.path.join(REPO, "pi")
for p in (REPO, PI, os.path.join(REPO, "vendor")):
    if p not in sys.path:
        sys.path.insert(0, p)

import cascade_client as cc          # noqa: E402
import ingest                        # noqa: E402
import main as solar                 # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

# Pi-modules (losse map, dezelfde code die naar de Pi gaat)
import collect                       # noqa: E402
import queue_db                      # noqa: E402


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def _load_tool(name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        name.replace(".py", ""), os.path.join(PI, "tools", name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def start_fake(name: str) -> tuple[threading.Thread, str]:
    """Nep-apparaat in-process op een pty (geen subprocess, geen pipe-hang)."""
    import pty
    import termios
    mod = _load_tool(name)
    master, slave = pty.openpty()
    # Echo uit: anders kaatst de pty onze eigen bytes terug de lijn op.
    attrs = termios.tcgetattr(slave)
    attrs[3] &= ~termios.ECHO
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    path = os.ttyname(slave)

    def loop():
        if name == "fake_pylon.py":
            os.write(master, b"pylon>")
            buf = b""
            while True:
                try:
                    chunk = os.read(master, 128)
                except OSError:
                    time.sleep(0.05)
                    continue
                if not chunk:
                    continue
                buf += chunk
                while b"\r" in buf:
                    cmd, buf = buf.split(b"\r", 1)
                    c = cmd.strip().decode("ascii", "replace")
                    if c.lower().startswith("pwr"):
                        os.write(master, ("\r" + c + "\r\n" + mod.pwr_text()).encode())
                    else:
                        os.write(master, ("\r" + c + "\r\n" + "pylon>").encode())
        else:  # fake_inverter.py
            buf = b""
            t0 = time.time()
            while True:
                try:
                    chunk = os.read(master, 64)
                except OSError:
                    time.sleep(0.05)
                    continue
                if not chunk:
                    continue
                buf += chunk
                while b"\r" in buf:
                    frame, buf = buf.split(b"\r", 1)
                    os.write(master, mod.answer(frame, int(time.time() - t0)))

    th = threading.Thread(target=loop, daemon=True)
    th.start()
    time.sleep(0.2)
    return th, path



def main_test():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), solar.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    inv, inv_path = start_fake("fake_inverter.py")
    bms, bms_path = start_fake("fake_pylon.py")
    print(f"nep-omvormer {inv_path}, nep-BMS {bms_path}")

    # --- koppelen: code van herm, twee fasen -----------------------------
    code = ingest.create_code()
    res = cc.enroll(base, code, "testpi")
    device_id, server_pub = res["device_id"], res["server_pub"]
    dev_key = os.urandom(32)
    cc.bind_key(base, code, device_id, dev_key, server_pub)
    check(bool(ingest.load_devices()[device_id].get("device_key")),
          f"device {device_id} gekoppeld, sleutel gebonden")

    # --- meten met de Pi-code --------------------------------------------
    cfg = {"inverter_port": inv_path, "inverter_baud": 2400,
           "battery_port": bms_path, "battery_baud": 115200}
    epoch, sample, errors = collect.collect(cfg)
    f = sample["fields"]
    check(not errors, f"geen leesfouten ({errors})")
    check("batteryVoltage" in f and "generationPower" in f,
          f"omvormervelden: {sorted(k for k in f if k.startswith(('battery', 'gen', 'output')))}")
    check(abs(f["generationPower"]["value"] - 1.259) < 1e-6,
          f"PV 1259 W -> {f['generationPower']['value']} kW")
    check("bmsSoc" in f and abs(f["bmsSoc"]["value"] - 73.25) < 1e-9,
          f"BMS: SOC {f.get('bmsSoc', {}).get('value')} % (gem. van 4 packs), "
          f"{len(f)} velden totaal")
    check(abs(f["bmsCurrent"]["value"] + 43.697) < 1e-6,
          f"BMS: stroom {f['bmsCurrent']['value']} A (som van 4 packs, ontladen)")
    check(f.get("bmsPacks", {}).get("value") == 4.0,
          f"4 packs geteld: {f.get('bmsPacks', {}).get('value')}")
    check(abs(f["bmsVoltage"]["value"] - 49.639) < 1e-3,
          f"gem. packspanning {f['bmsVoltage']['value']} V (49.6 V, mV/1000)")
    check(abs(f["bmsTempMax"]["value"] - 22.1) < 1e-6,
          f"BMS temp max {f['bmsTempMax']['value']} C (22100 mC)")

    check([f[f"bmsP{n}Soc"]["value"] for n in range(1, 5)] == [73.0, 74.0, 73.0, 73.0]
          and abs(f["bmsP4Current"]["value"] + 12.76) < 1e-9
          and all(f[f"bmsP{n}Alarm"]["value"] == 0 for n in range(1, 5))
          and "bmsP5Soc" not in f, "4 packs apart, zonder alarm")
    import pylon
    alarm = pylon.to_fields([{"Power": "2", "Volt.St": "Normal", "B.T.St": "High"}])
    check(alarm["bmsP2Alarm"][0] == 1.0, "afwijkende status telt")

    # --- queue + push -----------------------------------------------------
    db = os.path.join(TMP, "queue.db")
    conn = queue_db.connect(db)
    check(queue_db.put(conn, epoch, sample), "sample in de queue")
    check(not queue_db.put(conn, epoch, sample), "zelfde epoch nog eens -> niet dubbel")
    rows = queue_db.pending(conn)
    check(len(rows) == 1, f"pending: {len(rows)}")
    payload = {"device": "testpi", "samples": [p for _, p in rows]}
    hdrs, body = cc.make_push(dev_key, device_id, server_pub, payload)
    status, resp = cc.post(base + "/ingest", hdrs, body)
    check(status == 200 and resp.get("ok") and resp.get("accepted") == 1,
          f"push naar herm: {status} {resp}")
    queue_db.mark_sent(conn, [e for e, _ in rows])
    check(queue_db.stats(conn)["pending"] == 0, "queue leeg na push")

    # --- wat staat er nu op herm? -----------------------------------------
    day = time.strftime("%Y-%m-%d", time.localtime(epoch))
    path = os.path.join(TMP, "history", f"{day}.csv")
    with open(path) as fh:
        lines = [ln.rstrip("\r\n") for ln in fh]
    head = lines[0].split(",")
    row = dict(zip(head, lines[1].split(",")))
    check(row["generationPower"] != "" and row["bmsSoc"] == "73.25",
          f"CSV-rij: PV {row['generationPower']} kW, BMS-SOC {row['bmsSoc']} %")
    stt = solar.read_state()
    check(stt.get("source") == "local" and stt.get("last_push") == epoch,
          f"state bron={stt.get('source')} last_push={stt.get('last_push')}")

    # --- dashboard rendert de nieuwe kaarten ------------------------------
    html = solar.dashboard()
    check(all(f'aria-label="Accu {n}"' in html for n in range(1, 5))
          and html.count(">Normaal<") == 4, "dashboard toont 4 losse accu's")
    check(row["bmsP2Soc"] == "74", f"CSV: accu 2 {row['bmsP2Soc']} %")
    check("Accu % (BMS)" in html and "Accuspanning (BMS)" in html,
          "dashboard toont BMS-kaarten")

    srv.shutdown()
    print("\nE2E-TEST GROEN")


if __name__ == "__main__":
    try:
        main_test()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

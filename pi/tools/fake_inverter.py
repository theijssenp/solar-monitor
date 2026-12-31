#!/usr/bin/env python3
"""Nep-inverter op een pty: antwoordt op QMOD/QPIGS/QPIWS met geldige PI30-frames.

Gebruik:
    python tools/fake_inverter.py &        # print het pad van de pty, bv. /dev/pts/7
    python poller.py --port /dev/pts/7 --once
Om de 3 seconden kantelt de simulatie: zon → accu → aggregaat (AC-in 230 V, 50 Hz).
"""
import os, sys, time, pty, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pi30

QPIGS = ("{acin:05.1f} {acinhz:04.1f} {acout:05.1f} {hz:04.1f} {va:04d} {w:04d} {load:03d} "
         "460 {bv:05.2f} {chg:03d} {soc:03d} {temp:04d} {pva:04.1f} {pvv:05.1f} {bv:05.2f} "
         "{dis:05d} {flags} 00 00 {pvw:05d} 010")


def statuses(t: int) -> dict:
    """Cyclus van 15 s: 0-5 zon, 5-10 accu, 10-15 aggregaat."""
    phase = t % 15
    if phase < 5:
        return dict(acin=230.0, acinhz=50.0, acout=230.0, hz=50.0, va=620, w=598,
                    load=12, bv=53.20, chg=18, soc=78, temp=41, pva=11.2, pvv=112.4,
                    dis=0, flags="00110110", pvw=1259)
    if phase < 10:
        return dict(acin=0.0, acinhz=0.0, acout=230.0, hz=50.0, va=780, w=741,
                    load=15, bv=51.80, chg=0, soc=64, temp=44, pva=0.0, pvv=8.2,
                    dis=14, flags="00010110", pvw=0)
    return dict(acin=229.4, acinhz=49.8, acout=230.0, hz=50.0, va=790, w=760,
                load=16, bv=54.10, chg=40, soc=61, temp=46, pva=0.0, pvv=9.1,
                dis=0, flags="00110111", pvw=0)


def answer(cmd: bytes, t: int) -> bytes:
    cmd = cmd.strip(b"\r")
    if cmd.startswith(b"QMOD"):
        mode = "L" if statuses(t)["acin"] > 100 else "B"
        payload = mode
    elif cmd.startswith(b"QPIGS"):
        payload = QPIGS.format(**statuses(t))
    elif cmd.startswith(b"QPIWS"):
        payload = "00000100000000001000000000000000"
    else:
        return b"(NAK\r"
    body = b"(" + payload.encode()
    return body + pi30.crc16(body) + b"\r"


def main() -> None:
    master, slave = pty.openpty()
    print(os.ttyname(slave), flush=True)     # pad voor --port
    t0 = time.time()
    buf = b""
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
            os.write(master, answer(frame, int(time.time() - t0)))


if __name__ == "__main__":
    main()

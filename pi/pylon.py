#!/usr/bin/env python3
"""Pylontech US5000C Plus uitlezen via de console-poort (RS232 over RJ45).

Console-poort op de master-pack: 115200 8N1, pin 3 = TX, pin 6 = RX, pin 8 = GND.
De BMS praat in tekstregels met een `pylon>`-prompt. `pwr` geeft een tabel:

    @
    Power Volt   Curr   Tempr  Tlow   Thigh  Vlow   Vhigh  Base.St  Volt.St ...
    1     49618  -11709 22100  20000  21200  3296   3315   Dischg   Normal  ...
    ...
    Command completed successfully
    $$

Gemeten conventies (bevestigd tegen de echte packs op 2026-12-31):
  Volt / Vlow / Vhigh : mV          49618 -> 49.618 V,  3296 -> 3.296 V
  Curr                : mA          -11709 -> -11.709 A (negatief = ontladen)
  Tempr / Tlow / Thigh: m°C         22100 -> 22.1 °C
  MosTempr            : m°C         21500 -> 21.5 °C
  Coulomb             : %           73% (SOC per pack)

    python3 pylon.py --capture /dev/ttyUSB0     # ruwe tabel + geparseerde velden
"""
from __future__ import annotations

import re
import sys
import time

PROMPT = "pylon>"
DEFAULT_TIMEOUT = 3.0

# Gemeten schaalfactoren (zie module-docstring).
SCALES = {"voltage": 1000.0, "current": 1000.0, "temperature": 1000.0}

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")
NUM_RE = re.compile(r"^-?\d+$")


class Pylontech:
    """Dunne seriële laag: stuur een commando, lees tot de prompt terugkomt."""

    def __init__(self, port: str, baud: int = 115200, timeout: float = DEFAULT_TIMEOUT):
        import serial  # pyserial (staat al op de Pi)

        self.ser = serial.Serial(port, baudrate=baud, bytesize=8, parity="N",
                                 stopbits=1, timeout=0.3)
        self.timeout = timeout

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass

    def command(self, cmd: str, timeout: float | None = None) -> str:
        """Stuur `cmd`, geef de tekst terug zonder echo en zonder prompt."""
        deadline = time.time() + (timeout or self.timeout)
        self.ser.reset_input_buffer()
        self.ser.write((cmd.strip() + "\r").encode("ascii"))
        buf = ""
        self.ser.timeout = 0.3
        while time.time() < deadline:
            chunk = self.ser.read(4096)
            if chunk:
                buf += chunk.decode("ascii", errors="replace")
                if buf.rstrip().endswith(PROMPT):
                    break
        return _clean(buf, cmd)

    def pwr(self) -> str:
        return self.command("pwr")

    def stat(self) -> str:
        return self.command("stat")


def _clean(buf: str, cmd: str) -> str:
    """Haal echo, prompts en de sluittregels uit de ruwe uitvoer."""
    out = []
    for line in buf.replace("\r", "\n").split("\n"):
        s = line.strip()
        if not s or s == "$$" or s.lower().startswith("command completed"):
            continue
        if s.startswith(PROMPT):
            s = s[len(PROMPT):].strip()
            if not s:
                continue
        if s.lower() == cmd.strip().lower():
            continue
        out.append(s)
    return "\n".join(out)


def parse_pwr(text: str) -> list[dict]:
    """Zet de `pwr`-tabel om in een lijst per aanwezige pack.

    De Time-kolom bevat een datum én een tijd (twee tokens); die twee worden
    samengevoegd zodat de kolomnamen en de waarden weer uitlijnen.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    head_idx = None
    for i, ln in enumerate(lines):
        if ln.startswith("@") or "Power" in ln.split()[:3]:
            if "Volt" in ln and "Curr" in ln:
                head_idx = i
                break
    if head_idx is None:
        return []
    columns = lines[head_idx].split()
    columns = [c for c in columns if c != "@"]
    packs: list[dict] = []
    for ln in lines[head_idx + 1:]:
        toks = ln.split()
        if not toks or not toks[0].isdigit():
            continue
        # datum + tijd samenvoegen tot één Time-waarde
        toks2 = []
        i = 0
        while i < len(toks):
            if i + 1 < len(toks) and DATE_RE.match(toks[i]) and TIME_RE.match(toks[i + 1]):
                toks2.append(toks[i] + " " + toks[i + 1])
                i += 2
            else:
                toks2.append(toks[i])
                i += 1
        rec = dict(zip(columns, toks2))
        if rec.get("Base.St") == "Absent" or rec.get("Volt") in (None, "-"):
            continue
        packs.append(rec)
    return packs


def _i(rec: dict, key: str):
    v = rec.get(key)
    return int(v) if v is not None and NUM_RE.match(v) else None


def _pct(rec: dict, key: str):
    v = rec.get(key)
    if not v:
        return None
    m = re.match(r"^(-?\d+(?:\.\d+)?)%?$", v)
    return float(m.group(1)) if m else None


def to_fields(packs: list[dict]) -> dict:
    """Pack-records -> samengevatte velden in de ingest-vorm {key: (value, unit, name)}.

    Systeemtotalen over de aanwezige packs:
      bmsVoltage = gemiddelde packspanning, bmsCurrent = som van de stromen,
      bmsPower = V * I, bmsSoc = gemiddelde Coulomb (packs zijn identiek),
      bmsCellVMin/Max = uitersten over alle packs, bmsTempMax/Min idem.
    Ontbrekende waarden vallen weg; er wordt niets geïnterpoleerd.
    """
    if not packs:
        return {}
    volts, currs, socs, vlow, vhigh, tmax, tmin = [], [], [], [], [], [], []
    for p in packs:
        v, c = _i(p, "Volt"), _i(p, "Curr")
        if v is not None:
            volts.append(v / SCALES["voltage"])
        if c is not None:
            currs.append(c / SCALES["current"])
        s = _pct(p, "Coulomb")
        if s is not None:
            socs.append(s)
        lo, hi = _i(p, "Vlow"), _i(p, "Vhigh")
        if lo is not None:
            vlow.append(lo / SCALES["voltage"])
        if hi is not None:
            vhigh.append(hi / SCALES["voltage"])
        t_hi, t_lo = _i(p, "Tempr"), _i(p, "Tlow")
        if t_hi is not None:
            tmax.append(t_hi / SCALES["temperature"])
        if t_lo is not None:
            tmin.append(t_lo / SCALES["temperature"])

    f: dict[str, tuple[float, str, str]] = {}
    if volts:
        f["bmsVoltage"] = (round(sum(volts) / len(volts), 3), "V", "Accuspanning (BMS)")
    if currs:
        tot = sum(currs)
        f["bmsCurrent"] = (round(tot, 3), "A", "Accustroom (BMS)")
        if volts:
            f["bmsPower"] = (round(sum(volts) / len(volts) * tot / 1000.0, 3),
                             "kW", "Accuvermogen (BMS)")
    if socs:
        f["bmsSoc"] = (round(sum(socs) / len(socs), 2), "%", "Accu % (BMS)")
    if vlow:
        f["bmsCellVMin"] = (min(vlow), "V", "Celspanning min (BMS)")
    if vhigh:
        f["bmsCellVMax"] = (max(vhigh), "V", "Celspanning max (BMS)")
    if tmax:
        f["bmsTempMax"] = (max(tmax), "°C", "Accu temp max (BMS)")
    if tmin:
        f["bmsTempMin"] = (min(tmin), "°C", "Accu temp min (BMS)")
    f["bmsPacks"] = (float(len(packs)), "", "Accu packs")
    for p in packs:
        f.update(_pack_fields(p))
    return f


STATUS_COLS = ("Volt.St", "Curr.St", "Temp.St", "B.V.St", "B.T.St", "M.T.St")


def _pack_fields(p: dict) -> dict:
    """Velden per pack: bmsP<n>Soc, -Voltage, -Current, ... (n = Power-kolom).

    bmsP<n>Alarm is het aantal statuskolommen dat niet "Normal" is (0 = goed).
    """
    n = _i(p, "Power")
    if n is None:
        return {}
    out: dict[str, tuple[float, str, str]] = {}
    soc = _pct(p, "Coulomb")
    if soc is not None:
        out[f"bmsP{n}Soc"] = (soc, "%", f"Accu {n} lading")
    for col, key, unit, name in (
            ("Volt", "Voltage", "V", "spanning"), ("Curr", "Current", "A", "stroom"),
            ("Tempr", "Temp", "°C", "temperatuur"),
            ("Vlow", "CellVMin", "V", "cel min"), ("Vhigh", "CellVMax", "V", "cel max")):
        v = _i(p, col)
        if v is not None:
            out[f"bmsP{n}{key}"] = (v / 1000.0, unit, f"Accu {n} {name}")
    states = [p[c] for c in STATUS_COLS if p.get(c) not in (None, "-")]
    if states:
        out[f"bmsP{n}Alarm"] = (float(sum(s != "Normal" for s in states)), "",
                                f"Accu {n} afwijkende statussen")
    return out


def read(port: str, baud: int = 115200) -> tuple[list[dict], str]:
    """Lees `pwr`, geef (packs, ruwe tekst)."""
    dev = Pylontech(port, baud)
    try:
        raw = dev.pwr()
    finally:
        dev.close()
    return parse_pwr(raw), raw


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Pylontech console uitlezen")
    ap.add_argument("--port", default="/dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--capture", action="store_true",
                    help="print de RUWE uitvoer, de packs en de velden")
    ap.add_argument("--stat", action="store_true", help="ook het stat-commando tonen")
    args = ap.parse_args()

    dev = Pylontech(args.port, args.baud)
    try:
        raw = dev.pwr()
        stat = dev.stat() if args.stat else ""
    finally:
        dev.close()

    if args.capture:
        print("--- ruwe uitvoer (pwr) ---")
        print(raw or "(leeg — geen antwoord van de BMS)")
        if stat:
            print("--- ruwe uitvoer (stat) ---")
            print(stat)
    packs = parse_pwr(raw)
    print(f"--- packs ({len(packs)}) ---")
    for p in packs:
        print("  " + ", ".join(f"{k}={v}" for k, v in p.items()))
    print("--- velden ---")
    for k, (v, u, n) in to_fields(packs).items():
        print(f"  {k:14s} {v:>10g} {u:3s}  {n}")


if __name__ == "__main__":
    main()

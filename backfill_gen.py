#!/usr/bin/env python3
"""Aggregaat-uurteller terugrekenen uit de dag-CSV's.

Detectie: mainsPower > 0,5 kW (dezelfde drempel als generator_running en de
balk "Binnen via net/aggregaat"). Per dag: som van de deltijden tussen opeenvolgende
metingen zolang mainsPower > 0,5 kW; gaten > GEN_GAP_SEC tellen niet mee.
Schrijft generator.json (per_day + _correctieoptie) en laat de live teller
met rust (de poller telt vanaf nu verder).
"""
import csv, json, os, sys

BASE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(BASE, "history")
GEN = os.path.join(BASE, "generator.json")
THRESHOLD = 0.5      # kW
GAP = 900            # sec, zelfde als GEN_GAP_SEC in main.py


def day_seconds(rows, idx):
    """Seconden dat het aggregaat draaide, op basis van epoch-deltijden.

    Rijetn zonder cloud-data (Pi-pushes zonder mainsPower/acV) worden
    OVERSLAGEN, niet als 0 behandeld: de toestand blijft aan tot een
    cloudmeting het tegendeel bewijst. AAN = mainsPower > 0,5 kW of
    acInputVoltage > 1 V (omvormer ziet AC-in).
    """
    total = 0
    prev_t = prev_on = None
    for row in rows:
        try:
            t = int(row[idx["epoch"]])
        except (ValueError, IndexError):
            continue
        mp_s = row[idx["mainsPower"]] if "mainsPower" in idx else ""
        ac_s = row[idx["acInputVoltage"]] if "acInputVoltage" in idx else ""
        if not mp_s and not ac_s:
            continue                      # geen clouddata: regel overslaan
        try:
            mp = float(mp_s) if mp_s else 0.0
            ac = float(ac_s) if ac_s else 0.0
        except ValueError:
            continue
        on = mp > THRESHOLD or ac > 1.0
        if prev_t is not None and prev_on:
            dt = t - prev_t
            if 0 < dt <= GAP:
                total += dt
        prev_t, prev_on = t, on
    return total


def main():
    per_day = {}
    for f in sorted(os.listdir(HIST)):
        if not f.endswith(".csv"):
            continue
        day = f[:-4]
        with open(os.path.join(HIST, f), newline="") as fh:
            r = list(csv.reader(fh))
        if len(r) < 2:
            continue
        idx = {k: i for i, k in enumerate(r[0])}
        if "epoch" not in idx or "mainsPower" not in idx:
            continue
        per_day[day] = day_seconds(r[1:], idx)

    # Bestaande live-teller niet verkwanselen: neem het maximum per dag.
    try:
        old = json.load(open(GEN))
    except Exception:
        old = {}
    old_pd = old.get("per_day") or {}
    for d, s in old_pd.items():
        if d != "_correctie":
            per_day[d] = max(per_day.get(d, 0), int(s))
    per_day["_correctie"] = int(old_pd.get("_correctie", 0))

    tmp = GEN + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"last_seen": old.get("last_seen", 0),
                   "in_session": old.get("in_session", False),
                   "manual_correctie_sec": old.get("manual_correctie_sec", 0),
                   "per_day": per_day}, fh, separators=(",", ":"))
    os.replace(tmp, GEN)
    for d in sorted(per_day):
        if per_day[d]:
            print(f"{d}: {per_day[d]//3600}u {per_day[d]%3600//60:02d}m")
    print("totaal:", sum(s for d, s in per_day.items() if d != "_correctie"), "s")


if __name__ == "__main__":
    main()
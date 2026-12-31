"""Kaal Voltronic PI30 protocol: framing, CRC en parsen van QPIGS / QMOD / QPIWS.

Geen externe afhankelijkheden behalve pyserial (alleen in poller.py).
Referentie: jblance/mpp-solar (definities + testframes), protocol is gelijk
voor de Techfine OEM DT4811B-11000W-48V (11 kW Datouboss).
"""

from __future__ import annotations

# --------------------------------------------------------------------------- CRC

def crc16(data: bytes) -> bytes:
    """Voltronic CRC-16 (init 0, poly 0x1021) met de bekende 0x28-correctie."""
    crc = 0
    for c in data:
        crc ^= c << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    low, high = crc & 0xFF, (crc >> 8) & 0xFF
    if low in (0x28, 0x0D, 0x0A, 0x00):
        low = (low + 1) & 0xFF
    if high in (0x28, 0x0D, 0x0A, 0x00):
        high = (high + 1) & 0xFF
    return bytes((high, low))


def build(cmd: str) -> bytes:
    """Frame dat je naar de inverter stuurt: <cmd><crc_hi><crc_lo>\\r"""
    body = cmd.encode("ascii")
    return body + crc16(body) + b"\r"


def strip_frame(raw: bytes, verify: bool = True) -> str:
    """Valideer een antwoordframe en geef de payload terug.

    Antwoord: '(' + payload + crc_hi + crc_lo + '\\r'.
    De CRC loopt over het hele frame inclusief de '(' (bevestigd tegen
    mpp-solar's check_response_valid en tegen echte QPIGS/QPIWS-frames).
    """
    if not raw:
        raise ValueError("leeg frame")
    raw = raw.rstrip(b"\r\n")
    if raw[:1] != b"(":
        raise ValueError(f"onverwacht frame: {raw[:40]!r}")
    body, got = raw[1:-2], raw[-2:]
    if len(body) == 0:
        raise ValueError("lege payload")
    want = crc16(raw[:-2])
    if verify and got != want:
        raise ValueError(f"CRC-fout: kreeg {got.hex()} verwachte {want.hex()}")
    return body.decode("ascii", errors="replace")


# ------------------------------------------------------------------- QMOD (mode)

MODES = {
    "P": "Power on",
    "S": "Standby",
    "L": "Line",       # net / aggregaat → laden + doorvoer
    "B": "Battery",    # accu → verbruik
    "F": "Fault",
    "H": "Power saving",
    "Y": "Bypass",
}


def parse_qmod(payload: str) -> dict:
    code = payload.strip()[:1]
    return {"mode": code, "mode_text": MODES.get(code, "onbekend")}


# ------------------------------------------------------------------ QPIGS (status)

# (key, label, type) in exacte protocolvolgorde — 21 velden bij een PI30-machine.
QPIGS_FIELDS = [
    ("ac_in_v", "AC-ingang spanning", float),
    ("ac_in_hz", "AC-ingang frequentie", float),
    ("ac_out_v", "AC-uitgang spanning", float),
    ("ac_out_hz", "AC-uitgang frequentie", float),
    ("ac_out_va", "Uitgang schijnbaar vermogen", int),
    ("ac_out_w", "Uitgang werkelijk vermogen", int),
    ("load_pct", "Belasting", int),
    ("bus_v", "DC-bus spanning", int),
    ("batt_v", "Batterijspanning", float),
    ("batt_charge_a", "Laadstroom", int),
    ("batt_soc", "Batterij capaciteit", int),
    ("temp_c", "Koelvin temperatuur", int),
    ("pv_a", "PV-stroom", float),
    ("pv_v", "PV-spanning", float),
    ("batt_v_scc", "Batterijspanning (SCC)", float),
    ("batt_discharge_a", "Ontlaadstroom", int),
]

DEVICE_STATUS_BITS = [
    "sbu_priority_version",
    "config_changed",
    "scc_firmware_updated",
    "load_on",
    "batt_steady_while_charging",
    "charging_on",
    "scc_charging_on",
    "ac_charging_on",
]

DEVICE_STATUS2_BITS = ["charging_to_float", "switched_on", "reserved"]


def _bits(s: str, names: list[str]) -> dict:
    return {name: (i < len(s) and s[i] == "1") for i, name in enumerate(names)}


def parse_qpigs(payload: str) -> dict:
    t = payload.split()
    if len(t) < 17:
        raise ValueError(f"QPIGS te kort ({len(t)} velden): {payload!r}")
    out: dict = {}
    for i, (key, _label, cast) in enumerate(QPIGS_FIELDS):
        out[key] = cast(t[i])
    out["flags"] = _bits(t[16], DEVICE_STATUS_BITS)
    out["pv_w"] = int(t[19]) if len(t) > 19 else 0
    out["flags2"] = _bits(t[20], DEVICE_STATUS2_BITS) if len(t) > 20 else {}
    # afgeleiden
    out["batt_a"] = out["batt_charge_a"] - out["batt_discharge_a"]
    out["batt_w"] = round(out["batt_v"] * out["batt_a"])          # + laden, - ontladen
    out["pv_expected"] = out["pv_v"] > 60 and out["pv_w"] > 30
    return out


# ------------------------------------------------------------------ QPIWS (warnings)

# Let op: offsets zijn die van mpp-solar; op een echte DT4811B nog te verifiëren.
WARNINGS = [
    "", "Inverter fault", "Bus over fault", "Bus under fault", "Bus soft fail fault",
    "Line fail warning", "OPV short warning", "Inverter voltage too low fault",
    "Inverter voltage too high fault", "Over temperature fault", "Fan locked fault",
    "Battery voltage too high fault", "Battery low alarm warning", "Reserved",
    "Battery under shutdown warning", "Reserved", "Overload fault", "EEPROM fault",
    "Inverter over current fault", "Inverter soft fail fault", "Self test fail fault",
    "OP DC voltage over fault", "Battery open fault", "Current sensor fail fault",
    "Battery short fault", "Power limit warning", "PV voltage high warning",
    "MPPT overload fault", "MPPT overload warning", "Battery too low to charge warning",
    "", "",
]


def parse_qpiws(payload: str) -> dict:
    s = payload.strip()
    active = [WARNINGS[i] if i < len(WARNINGS) and WARNINGS[i] else f"bit{i}" for i in range(len(s)) if s[i] == "1"]
    return {"raw": s, "active": active, "ok": not active}

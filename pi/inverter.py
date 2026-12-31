#!/usr/bin/env python3
"""Omvormer uitlezen via RS232 (Voltronic PI30, 2400 8N1).

Kabel: USB -> RS232 voor Voltronic/Axpert, in de RJ45-poort waar nu de
wifi-dongle zit. Let op: die poort is RS232, geen Ethernet — en de dongle en de
kabel kunnen er niet tegelijk in.
"""
from __future__ import annotations

import time

import pi30


class Inverter:
    """Vraag/antwoord met CRC-controle en retry (pyserial)."""

    def __init__(self, port: str, baud: int = 2400, timeout: float = 1.0):
        import serial

        self.ser = serial.Serial(port, baudrate=baud, bytesize=8, parity="N",
                                 stopbits=1, timeout=timeout)

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass

    def ask(self, cmd: str, retries: int = 3) -> str:
        last: Exception | None = None
        for _ in range(retries):
            self.ser.reset_input_buffer()
            self.ser.write(pi30.build(cmd))
            raw = self.ser.read_until(b"\r")
            try:
                return pi30.strip_frame(raw)
            except ValueError as exc:   # CRC-fout of rommel op de lijn
                last = exc
                time.sleep(0.2)
        raise RuntimeError(f"{cmd} faalde {retries}x: {last}")

    def poll(self) -> dict:
        """QMOD (EEPRAM-vrij) + QPIGS (status). QPIWS alleen op verzoek."""
        mode = pi30.parse_qmod(self.ask("QMOD"))
        g = pi30.parse_qpigs(self.ask("QPIGS"))
        return {"mode": mode, "qpigs": g}


# QPIGS -> veldnamen zoals de cloud ze noemt (zodat de grafiek/kaarten op herm
# ongewijzigd blijven werken). (key, bron, schaalfactor, eenheid, label)
INVERTER_FIELDS = [
    ("generationPower", "pv_w", 0.001, "kW", "PV totaal (kW)"),
    ("outputActivePower", "ac_out_w", 0.001, "kW", "Belasting (kW)"),
    ("batteryVoltage", "batt_v", 1.0, "V", "Accuspanning (V)"),
    ("batteryCapacity", "batt_soc", 1.0, "%", "Accu (%)"),
    ("batteryChargingCurrent", "batt_charge_a", 1.0, "A", "Laadstroom (A)"),
    ("batteryDischargeCurrent", "batt_discharge_a", 1.0, "A", "Ontlaadstroom (A)"),
    ("pvVoltage", "pv_v", 1.0, "V", "PV1-spanning (V)"),
    ("acInputVoltage", "ac_in_v", 1.0, "V", "Netspanning (V)"),
    ("outputVoltage", "ac_out_v", 1.0, "V", "Uitgang (V)"),
    ("outputLoadPercent", "load_pct", 1.0, "%", "Belasting (%)"),
    ("inverterTemperature", "temp_c", 1.0, "°C", "Temp. omvormer (°C)"),
    ("busVoltage", "bus_v", 1.0, "V", "Busspanning (V)"),
]


def to_fields(qpigs: dict) -> dict:
    """parse_qpigs-uitvoer -> {key: {'value','unit','name'}} (ingest-vorm)."""
    out = {}
    for key, src, scale, unit, name in INVERTER_FIELDS:
        if src not in qpigs or qpigs[src] is None:
            continue
        out[key] = {"value": round(float(qpigs[src]) * scale, 4),
                    "unit": unit, "name": name}
    return out

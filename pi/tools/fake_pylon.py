#!/usr/bin/env python3
"""NEP-BMS op een pty — alleen om de code-paden te testen.

De VORM van de uitvoer komt uit een echte capture (`pylon.py --capture`, 31 dec
2026, 4x US5000C Plus); de WAARDEN zijn synthetisch. Zo test de pty-keten
dezelfde tabelindeling als de echte BMS.

    python3 tools/fake_pylon.py &      # print het pad van de pty
    python3 pylon.py --port /dev/pts/N --capture
"""
import os
import pty
import time

PROMPT = b"pylon>"

HEADER = ("Power Volt   Curr   Tempr  Tlow   Thigh  Vlow   Vhigh  Base.St  Volt.St  "
          "Curr.St  Temp.St  Coulomb  Time                 B.V.St   B.T.St   "
          "MosTempr M.T.St")

# Synthetische packs (1-4 aanwezig, 5-16 absent), in dezelfde kolomvorm.
ROWS = [
    "1     49618  -11709 22100  20000  21200  3296   3315   Dischg   Normal   Normal   "
    "Normal   73%      2026-12-31 22:32:36  Normal   Normal  21500    Normal",
    "2     49642  -9778  21500  18700  20100  3304   3315   Dischg   Normal   Normal   "
    "Normal   74%      2026-12-31 22:32:36  Normal   Normal  21100    Normal",
    "3     49659  -9450  20400  18900  19900  3307   3315   Dischg   Normal   Normal   "
    "Normal   73%      2026-12-31 22:32:36  Normal   Normal  19700    Normal",
    "4     49636  -12760 21000  19200  20000  3304   3315   Dischg   Normal   Normal   "
    "Normal   73%      2026-12-31 22:32:36  Normal   Normal  20600    Normal",
]
for n in range(5, 17):
    ROWS.append(f"{n:<5} -      -      -      -      -      -      -      Absent   -        "
                " -        -        -        -                    -        -        -        -")


def pwr_text() -> str:
    body = "\r\n".join(["@", HEADER] + ROWS +
                       ["Command completed successfully", "$$", "pylon>"])
    return body


def main() -> None:
    master, slave = pty.openpty()
    print(os.ttyname(slave), flush=True)
    os.write(master, PROMPT)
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
            if "pwr" in c.lower():
                os.write(master, ("\r" + c + "\r\n" + pwr_text()).encode())
            else:
                os.write(master, ("\r" + c + "\r\n" + PROMPT.decode()).encode())


if __name__ == "__main__":
    main()

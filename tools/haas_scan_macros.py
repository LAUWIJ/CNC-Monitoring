"""Read a range of Haas macro / system variables with ?Q600 (read-only) and save them, to compare two moments.

    python tools/haas_scan_macros.py <ip> <label> [--ranges 1000-9999,10000-10999] [--port 5051]
    python tools/haas_scan_macros.py --diff <label1> <label2>

Results go to data/haas-tests/scan-<label>.json (data/ is not in git). Variables the control doesn't know
(answer "?") are left out. Setting 143 takes one client at a time: stop the monitor / recorder first.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from machine_monitor.drivers.base import DriverError          # noqa: E402
from machine_monitor.drivers.haas_mdc import HaasMdcDriver    # noqa: E402

OUT = ROOT / "data" / "haas-tests"


def parse_ranges(text: str) -> list[int]:
    out = []
    for part in text.split(","):
        a, _, b = part.strip().partition("-")
        out += range(int(a), int(b or a) + 1)
    return out


def scan(host: str, port: int, label: str, numbers: list[int]) -> None:
    d = HaasMdcDriver({"host": host, "port": port, "timeout_s": 4, "q_prefix": "?"})
    d.connect()
    values, t0, dropped = {}, time.time(), []
    for i, n in enumerate(numbers):
        try:
            a = d.ask(f"Q600 {n}")
        except DriverError as e:
            # e.g. #5031: the control closes the connection when asked for it - skip it and carry on
            print(f"#{n}: {e} - skipped, reconnecting", flush=True)
            dropped.append(n)
            if len(dropped) > 300:
                print("too many dropped connections - stopping", flush=True)
                break
            time.sleep(1)
            d.connect()
            continue
        if len(a) >= 2 and a[1] != "?":
            values[n] = a[1]
        if i % 500 == 499:
            print(f"  {i + 1}/{len(numbers)} read, {len(values)} known, {time.time() - t0:.0f}s", flush=True)
    d.close()
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"scan-{label}.json"
    path.write_text(json.dumps({"ts": time.time(), "values": values, "dropped": dropped}, indent=0))
    print(f"{len(values)} of {len(numbers)} variables known, {time.time() - t0:.0f}s -> {path}"
          + (f"; connection dropped at {dropped}" if dropped else ""))


def diff(a: str, b: str) -> None:
    va = json.loads((OUT / f"scan-{a}.json").read_text())["values"]
    vb = json.loads((OUT / f"scan-{b}.json").read_text())["values"]
    for n in sorted(set(va) | set(vb), key=int):
        if va.get(n) != vb.get(n):
            print(f"#{n:>6}: {va.get(n)!s:>20} -> {vb.get(n)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?")
    ap.add_argument("label", nargs="?")
    ap.add_argument("--ranges", default="1000-9999")
    ap.add_argument("--port", type=int, default=5051)
    ap.add_argument("--diff", nargs=2, metavar=("LABEL1", "LABEL2"))
    a = ap.parse_args()
    if a.diff:
        diff(*a.diff)
    else:
        scan(a.host, a.port, a.label, parse_ranges(a.ranges))


if __name__ == "__main__":
    main()

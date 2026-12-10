"""Record a Haas NGC over both connections at once, for testing (read-only).

    python tools/haas_record.py <ip> [--mdc-port 5051] [--mtc-port 8082] [--minutes 240]

Logs to data/haas-tests/rec-<time>.log (data/ is not in git: the log holds the machine's address and programs):
  MTC  raw    every MTConnect data item that changes (GET /current twice a second; noisy items left out)
  MDC  raw    every Q-command answer that changes (a fixed list of Q-commands, asked once a second)
  MTC/MDC sample   what the monitor's driver makes of it (state, mode, program, parts, tool) when that changes
  MTC/MDC engine   what the dashboard would show: state changes and closed cycles (the real CycleEngine)
  MARK   a line written to data/haas-tests/mark.txt (it is read, logged and deleted) - to mark test steps
Stops after --minutes, or when data/haas-tests/stop exists. Never writes to the machine (no E-commands).
"""
from __future__ import annotations

import argparse
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from machine_monitor.drivers.base import DriverError          # noqa: E402
from machine_monitor.drivers.haas_mdc import HaasMdcDriver    # noqa: E402
from machine_monitor.drivers.haas_mtconnect import HaasMTConnectDriver, haas_values   # noqa: E402
from machine_monitor.drivers.mtconnect import parse_current, sample_from_rows   # noqa: E402
from machine_monitor.engine import Cycle, CycleEngine, StateChange             # noqa: E402
from machine_monitor.model import ExecState, Sample           # noqa: E402

OUT = ROOT / "data" / "haas-tests"
# asked every second besides what the driver itself asks (Q500, Q402, Q104, Q201)
EXTRA_Q = ("Q200", "Q303", "Q304", "Q403", "Q600 3026", "Q600 3027", "Q600 3030", "Q600 3032", "Q600 3033",
           "Q600 3901", "Q600 3902", "Q600 3024", "Q600 1098", "Q600 4115")
# MTConnect items that change all the time without telling anything about the state
MTC_NOISY_TYPES = {"PathPosition"}
MTC_NOISY_IDS = {"tcycle", "machineruntime", "spindletime", "cyremtim"}
# timers: not logged on every tick, only when they start or stop counting (does one stop at M00 / feed hold?)
MDC_TIMERS = ("Q301", "Q600 3021", "Q600 3022", "Q600 3023")
MTC_TIMERS = ("tcycle", "machineruntime", "spindletime")


def timer_value(text: str):
    """'C.S. TIME, 03009:52:04' / 'MACRO, 24.323' / '24' -> seconds (float), or None."""
    v = text.split(",")[-1].strip()
    try:
        if ":" in v:
            h, m, s = v.split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
        return float(v)
    except ValueError:
        return None


class TimerWatch:
    """Logs 'counting' as soon as a timer goes up, 'stopped' after two reads without change (1 s resolution)."""

    def __init__(self, src):
        self.src, self.val, self.state, self.still = src, {}, {}, {}

    def update(self, name, value):
        if value is None:
            return
        prev = self.val.get(name)
        self.val[name] = value
        if prev is None:
            return
        if value > prev:
            self.still[name] = 0
            if self.state.get(name) != "counting":
                log(self.src, "timer", f"{name} counting ({value:g})")
                self.state[name] = "counting"
        else:
            self.still[name] = self.still.get(name, 0) + 1
            if self.still[name] >= 2 and self.state.get(name) != "stopped":
                log(self.src, "timer", f"{name} stopped ({value:g})")
                self.state[name] = "stopped"

stop = threading.Event()
lock = threading.Lock()
log_file = None


def log(src: str, kind: str, text: str) -> None:
    t = time.time()
    line = f"{time.strftime('%H:%M:%S', time.localtime(t))}.{int(t % 1 * 1000):03d}  {src:4} {kind:6} {text}"
    with lock:
        print(line, flush=True)
        log_file.write(line + "\n")
        log_file.flush()


def sample_key(s: Sample):
    return (s.online, s.exec_state.value, s.mode.value, s.alarm, s.main_program, s.current_program, s.part_count, s.tool,
            s.program_finished)


def sample_text(s: Sample) -> str:
    return (f"{s.exec_state.value} mode={s.mode.value} alarm={s.alarm} prog={s.main_program} now={s.current_program} parts={s.part_count} "
            f"tool={s.tool}" + (f" finished={s.program_finished}" if s.program_finished is not None else "")
            + f" extra={s.extra}")


def feed_engine(src: str, eng: CycleEngine, s: Sample, last: dict) -> None:
    k = sample_key(s)
    if k != last.get("key"):
        log(src, "sample", sample_text(s))
        last["key"] = k
    for ev in eng.update(s):
        if isinstance(ev, StateChange):
            log(src, "engine", f"STATE -> {ev.state.value} (program {ev.program})")
        elif isinstance(ev, Cycle):
            log(src, "engine", f"CYCLE CLOSED {ev.result} reason={ev.end_reason} program={ev.program} "
                               f"parts={ev.parts} run={ev.run_s:.0f}s pause={ev.pause_s:.0f}s "
                               f"alarm={ev.alarm_s:.0f}s total={ev.duration_s:.0f}s partial={ev.partial}")
    opened = eng.cycle is not None
    if opened != last.get("open"):
        if opened:
            log(src, "engine", f"CYCLE OPEN program={eng.cycle.program} (source {eng.cycle.program_source})")
        last["open"] = opened


def offline(src: str, eng: CycleEngine, last: dict, err: str) -> None:
    if err != last.get("err"):
        log(src, "error", err)
        last["err"] = err
    feed_engine(src, eng, Sample(ts=time.time(), online=False, exec_state=ExecState.OFFLINE), last)


def run_mtc(host: str, port: int) -> None:
    url = f"http://{host}:{port}/current"
    haas = HaasMTConnectDriver({"host": host, "port": port})       # the monitor's Haas corrections
    eng, last, seen = CycleEngine("mtc", has_completion_signal=haas.completion_counter), {}, {}
    timers = TimerWatch("MTC")
    try:
        probe = urllib.request.urlopen(f"http://{host}:{port}/probe", timeout=5).read()
        (OUT / "mtconnect-probe.xml").write_bytes(probe)
        log("MTC", "info", f"saved /probe ({len(probe)} bytes) to data/haas-tests/mtconnect-probe.xml")
    except Exception as e:
        log("MTC", "error", f"/probe: {type(e).__name__}: {e}")
    alarms_seen = None
    while not stop.is_set():
        t0 = time.time()
        try:
            raw = urllib.request.urlopen(url, timeout=5).read()
            rows = parse_current(raw)
            last.pop("err", None)
            # Haas: ActiveAlarms is a Message whose content is nested XML (<Alarm alarmNumber="..">text</Alarm>)
            al = re.findall(rb'<Alarm\b[^>]*alarmNumber="([^"]*)"[^>]*>([^<]*)</Alarm>', raw)
            al = [(n.decode(), " ".join(t.decode("utf-8", "replace").split())) for n, t in al]
            if al != alarms_seen:
                log("MTC", "alarms", "; ".join(f"{n}: {t}" for n, t in al) or "(none)")
                alarms_seen = al
        except Exception as e:
            offline("MTC", eng, last, f"{type(e).__name__}: {e}")
            stop.wait(2)
            continue
        first = not seen
        for r in rows:
            if r["id"] in MTC_TIMERS:
                timers.update(r["name"] or r["id"], timer_value(r["value"]))
            if r["type"] in MTC_NOISY_TYPES or r["id"] in MTC_NOISY_IDS:
                continue
            key = (r["id"], r["level"])
            v = r["value"]
            if seen.get(key) != v:
                if not first:
                    st = f"[{r['sub_type']}]" if r["sub_type"] else ""
                    lvl = f" {r['level']}" if r["level"] else ""
                    code = r["attrs"].get("nativeCode")
                    log("MTC", "raw", f"{r['category'][:4]} {r['type']}{st}{lvl} {r['name']} = {v!r}"
                                      f"{f' (code {code})' if code else ''}  (was {seen.get(key)!r})")
                seen[key] = v
        # a Condition that went away no longer appears: forget it so it is logged when it comes back
        present = {(r["id"], r["level"]) for r in rows}
        for key in [k for k in seen if k not in present]:
            log("MTC", "raw", f"gone: {key}")
            del seen[key]
        if first:
            log("MTC", "info", f"{len(rows)} data items; logging changes from now on")
        feed_engine("MTC", eng, haas.adjust(sample_from_rows(rows), haas_values(rows)), last)
        stop.wait(max(0.0, 0.5 - (time.time() - t0)))


def run_mdc(host: str, port: int) -> None:
    drv = HaasMdcDriver({"host": host, "port": port, "timeout_s": 4})
    answers: dict = {}
    orig_ask = drv.ask

    def ask(q):
        a = orig_ask(q)
        answers[q] = ", ".join(a)
        return a

    drv.ask = ask
    eng, last, seen = CycleEngine("mdc", has_completion_signal=HaasMdcDriver.completion_counter), {}, {}
    timers = TimerWatch("MDC")
    connected = False
    while not stop.is_set():
        t0 = time.time()
        try:
            if not connected:
                drv.connect()
                connected = True
                log("MDC", "info", f"connected, commands {'with' if drv.prefix else 'without'} '?'")
                last.pop("err", None)
            answers.clear()
            s = drv.read()
            for q in EXTRA_Q:
                try:
                    drv.ask(q)
                except DriverError as e:
                    if "unknown command" not in str(e):
                        raise
                    answers[q] = "unknown"
            for q in MDC_TIMERS:
                try:
                    timers.update(q, timer_value(", ".join(orig_ask(q))))
                except DriverError as e:
                    if "unknown command" not in str(e):
                        raise
        except DriverError as e:
            connected = False
            drv.close()
            offline("MDC", eng, last, str(e))
            stop.wait(2)
            continue
        for q, a in answers.items():
            if seen.get(q) != a:
                log("MDC", "raw", f"{q:10} = {a}" + (f"  (was {seen[q]})" if q in seen else ""))
                seen[q] = a
        feed_engine("MDC", eng, s, last)
        stop.wait(max(0.0, 1.0 - (time.time() - t0)))
    drv.close()


def main() -> None:
    global log_file
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--mdc-port", type=int, default=5051)
    ap.add_argument("--mtc-port", type=int, default=8082)
    ap.add_argument("--minutes", type=float, default=240)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    for f in ("stop", "mark.txt"):
        (OUT / f).unlink(missing_ok=True)
    path = OUT / f"rec-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log_file = open(path, "a", encoding="utf-8")
    log("REC", "info", f"recording {a.host} (MDC port {a.mdc_port}, MTConnect port {a.mtc_port}) to {path}")
    threads = [threading.Thread(target=run_mtc, args=(a.host, a.mtc_port), daemon=True),
               threading.Thread(target=run_mdc, args=(a.host, a.mdc_port), daemon=True)]
    for t in threads:
        t.start()
    end = time.time() + a.minutes * 60
    try:
        while time.time() < end and not (OUT / "stop").exists():
            mark = OUT / "mark.txt"
            if mark.exists():
                try:
                    text = mark.read_text(encoding="utf-8-sig").strip()
                    mark.unlink()
                    log("MARK", "", "=" * 20 + f" {text} " + "=" * 20)
                except OSError:
                    pass
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    stop.set()
    for t in threads:
        t.join(timeout=6)
    log("REC", "info", "stopped")
    log_file.close()


if __name__ == "__main__":
    main()

"""Haas Machine Data Collection (MDC): Q-commands over TCP (read-only, standard library only).

Haas Next Generation Control (NGC, 2017+): Setting 143 "Machine Data Collect" = a TCP port (Haas uses 5051 in
its own instructions; don't use 8082 or 9090-9999, the control uses those). The monitor connects to that port
and asks one question at a time:

    ?Q500  -> PROGRAM, O01234, IDLE, PARTS, 380     (program, status, M30 part counter)
              STATUS, BUSY                          (while a program runs: no program, no parts)
              status words: IDLE, BUSY, FEED HOLD, ALARM ON
    ?Q402  -> M30 #1, 380                           (M30 part counter #1 - also while a program runs)
    ?Q104  -> MODE, MEM                             (MEM, MDI, JOG, ZERO, LIST PROG, EDIT, DNC, ...)
    ?Q201  -> USING TOOL, 4
Commands end with a newline (NGC: "?Q500\n"); the classic control gets CR LF.
An unknown command is answered with "?, ?Q105". Answers start with ">" and end with CR LF; the classic control
wraps them in STX (0x02) ... ETB (0x17). Nothing is ever written: no E-commands (those write macro variables).

Classic Haas control (before NGC): Setting 143 is ON/OFF and the data come out of the RS-232 port; a serial to
Ethernet converter (e.g. Moxa NPort, raw TCP server mode) makes it reachable for this driver the same way. The
classic control expects the commands without "?" - the driver finds that out by itself.

Alarm texts and finer states (feed hold vs M0) are not available this way. A NGC control also has a built-in
MTConnect agent on port 8082 (control = "mtconnect", port = 8082) which does give alarm texts - see README.

Mapping: BUSY -> RUNNING, IDLE -> IDLE, ALARM ON -> ALARM, FEED HOLD -> PAUSED (also other words with ALARM /
HOLD / STOP), anything else -> IDLE (raw status kept in extra). Mode MEM / DNC -> AUTO, MDI -> MDI, the rest ->
MANUAL. The M30 counter #1 (Q402, else PARTS from Q500) is the completion signal: it ticks at M30, so a RESET
without a tick is an aborted cycle. While BUSY, Q500 doesn't name the program: the last one seen (the program
that was selected when the cycle started) is kept.
"""
from __future__ import annotations

import socket
import time

from ..model import ExecState, Mode, Sample
from .base import Driver, DriverError

DEFAULT_PORT = 5051
PROBE_QUERIES = ("Q100", "Q101", "Q102", "Q104", "Q200", "Q201", "Q300", "Q301", "Q303", "Q304", "Q402", "Q403",
                 "Q500")


class QUnknown(DriverError):
    """The control answered "?, ?Qnnn": it doesn't know this command (or wants it without "?")."""


def parse_answer(line: bytes) -> list[str] | None:
    """One answer line -> its comma-separated fields, or None for an empty line / a bare prompt."""
    s = line.replace(b"\x02", b"").replace(b"\x17", b"").decode("latin-1", "replace").strip()
    s = s.lstrip(">").strip()
    if not s:
        return None
    return [f.strip() for f in s.split(",")]


def map_status(status: str | None) -> ExecState:
    st = (status or "").upper()
    if not st:
        return ExecState.IDLE
    if "ALARM" in st:
        return ExecState.ALARM
    if "BUSY" in st or "RUN" in st or "CYCLE" in st:
        return ExecState.RUNNING
    if "HOLD" in st or "STOP" in st:
        return ExecState.PAUSED
    return ExecState.IDLE


def map_mode(mode: str | None) -> Mode:
    m = (mode or "").upper().strip("() ")
    if not m:
        return Mode.UNKNOWN
    if m.startswith("MEM") or m.startswith("DNC") or m.startswith("AUTO"):
        return Mode.AUTO
    if m.startswith("MDI"):
        return Mode.MDI
    return Mode.MANUAL


def parse_q500(fields: list[str]) -> dict:
    """PROGRAM, O01234, IDLE, PARTS, 380  |  STATUS, BUSY  ->  {program, status, parts} (missing = not in it)."""
    out = {}
    up = [f.upper() for f in fields]
    if up and up[0] == "STATUS":
        out["status"] = fields[1] if len(fields) > 1 else ""
        return out
    if up and up[0] == "PROGRAM" and len(fields) >= 3:
        out["program"] = fields[1]
        out["status"] = fields[2]
    if "PARTS" in up:
        i = up.index("PARTS")
        if i + 1 < len(fields):
            try:
                out["parts"] = int(float(fields[i + 1]))
            except ValueError:
                pass
    return out


class HaasMdcDriver(Driver):
    control = "haas"
    completion_counter = True          # the M30 counter decides completed vs aborted from the first cycle on

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.sock = None
        self.buf = b""
        self.prefix = cfg.get("q_prefix")          # "?" on NGC, "" on the classic control; None = find out
        self.last = {"program": None, "parts": None, "mode": None, "tool": None}
        self.q402 = None                           # None = not tried yet, False = this control doesn't know Q402

    # ---- connection --------------------------------------------------------------------------------------
    def _port(self):
        return int(self.cfg.get("port") or DEFAULT_PORT)

    def connect(self) -> None:
        self.close()
        host, port = self.cfg["host"], self._port()
        try:
            self.sock = socket.create_connection((host, port), timeout=self.cfg.get("timeout_s", 4))
        except OSError as e:
            raise DriverError(f"Haas MDC not reachable at {host}:{port} - is Setting 143 set to {port}? ({e})") from e
        self.buf = b""
        prefixes = [self.prefix] if self.prefix is not None else ["?", ""]
        for p in prefixes:
            self.prefix = p
            try:
                self.ask("Q100")
                return
            except QUnknown:
                continue
            except DriverError:
                if p == prefixes[-1]:
                    raise
        raise DriverError("Haas MDC: the control does not answer Q100 (with or without '?')")

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _readline(self, deadline):
        while b"\n" not in self.buf and b"\x17" not in self.buf:
            left = deadline - time.time()
            if left <= 0:
                raise DriverError("Haas MDC: no answer (timeout)")
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as e:
                raise DriverError("Haas MDC: no answer (timeout)") from e
            except OSError as e:
                raise DriverError(f"Haas MDC: connection lost: {e}") from e
            if not chunk:
                raise DriverError("Haas MDC: the control closed the connection")
            self.buf += chunk
        cut = min(i for i in (self.buf.find(b"\n"), self.buf.find(b"\x17")) if i >= 0)
        line, self.buf = self.buf[:cut], self.buf[cut + 1:]
        return line

    def ask(self, q: str) -> list[str]:
        """Send one Q-command, return the answer's fields (the first is the answer's name, e.g. 'MODE')."""
        if self.sock is None:
            raise DriverError("not connected")
        # anything still waiting (a late answer to an earlier question) would put us one answer behind
        try:
            self.sock.settimeout(0)
            while True:
                stale = self.sock.recv(4096)
                if not stale:
                    raise DriverError("Haas MDC: the control closed the connection")
        except (BlockingIOError, socket.timeout):
            pass
        except OSError as e:
            raise DriverError(f"Haas MDC: connection lost: {e}") from e
        self.buf = b""
        try:
            eol = "\n" if self.prefix else "\r\n"          # NGC: a newline (Haas manual); classic: CR LF
            self.sock.sendall(f"{self.prefix}{q}{eol}".encode("ascii"))
        except OSError as e:
            raise DriverError(f"Haas MDC: send failed: {e}") from e
        deadline = time.time() + self.cfg.get("timeout_s", 4)
        while True:
            f = parse_answer(self._readline(deadline))
            if f is None:
                continue
            if f[0] == "?":
                raise QUnknown(f"Haas MDC: unknown command {q} ({', '.join(f)})")
            return f

    # ---- reading -----------------------------------------------------------------------------------------
    def read(self) -> Sample:
        q500 = parse_q500(self.ask("Q500"))
        status = q500.get("status")
        if "program" in q500:                      # "STATUS, BUSY" carries neither: keep the last known value
            self.last["program"] = q500["program"]
        if "parts" in q500 and not self.q402:
            self.last["parts"] = q500["parts"]
        if self.q402 is not False:                 # M30 counter #1: Q500 has no parts while a program runs
            try:
                c = self.ask("Q402")
                self.last["parts"] = int(float(c[1]))
                self.q402 = True
            except QUnknown:
                self.q402 = False
            except (IndexError, ValueError):
                pass
        try:
            m = self.ask("Q104")
            if m and m[0].upper() == "MODE" and len(m) > 1:
                self.last["mode"] = m[1]
        except QUnknown:
            pass
        if self.cfg.get("read_tool", True):
            try:
                t = self.ask("Q201")
                if t and "TOOL" in t[0].upper() and len(t) > 1:
                    self.last["tool"] = t[1] if t[1] not in ("", "0") else None
            except QUnknown:
                pass
        mode = map_mode(self.last["mode"])
        exec_state = map_status(status)
        prog = self.last["program"]
        if prog and prog.upper() == "MDI":
            prog = None
        return Sample(ts=time.time(), online=True, exec_state=exec_state, mode=mode,
                      alarm=exec_state == ExecState.ALARM, main_program=prog, current_program=prog,
                      part_count=self.last["parts"], tool=self.last["tool"],
                      extra={"status": status, "mode": self.last["mode"]})

    # ---- --probe -----------------------------------------------------------------------------------------
    def probe(self, out) -> None:
        host = self.cfg["host"]
        ports = [self.cfg.get("port")] if self.cfg.get("port") else [DEFAULT_PORT]
        out.append(f"Haas MDC (Setting 143) on {host}:{ports[0]} ...")
        try:
            self.connect()
        except DriverError as e:
            out.append(f"FAILED: {e}")
            out.append("   on the control: Settings > 143 Machine Data Collect = 5051 (NGC; classic: ON + serial)")
        else:
            out.append(f"CONNECT OK - commands {'with' if self.prefix else 'without'} '?'")
            for q in PROBE_QUERIES:
                try:
                    out.append(f"   {q}: {', '.join(self.ask(q))}")
                except DriverError as e:
                    out.append(f"   {q}: {e}")
            try:
                out.append("monitor reads: " + repr(self.read()))
            except DriverError as e:
                out.append(f"read failed: {e}")
            out.append("samples for 30 s (start/stop a program, feed hold, open the door to see the status words):")
            last = None
            for _ in range(15):
                try:
                    raw = ", ".join(self.ask("Q500"))
                    s = self.read()
                    key = (raw, s.mode, s.tool)
                    if key != last:
                        out.append(f"  {time.strftime('%H:%M:%S')} Q500 = {raw} -> {s.exec_state.value} "
                                   f"{s.mode.value} tool={s.tool}")
                        last = key
                except DriverError as e:
                    out.append(f"  read failed: {e}")
                    break
                time.sleep(2)
            self.close()
        # the NGC's own MTConnect agent: gives alarm texts too
        import urllib.request
        url = f"http://{host}:8082/current"
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                n = len(r.read())
            out.append(f"MTConnect agent answers at {url} ({n} bytes): also usable with control = \"mtconnect\", "
                       f"port = 8082 (gives alarm texts) - see README")
        except Exception as e:
            out.append(f"no MTConnect agent at {url}: {type(e).__name__}: {e}")

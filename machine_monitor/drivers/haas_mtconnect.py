"""Haas NGC built-in MTConnect agent (port 8082, read-only): the MTConnect driver plus what the Haas agent does
differently from the standard. control = "haas", protocol = "mtconnect".

Verified on a VF-3SS, NGC 100.22, agent version 1.2 (2026-12-10, docs/HAAS_TEST_PLAN.md):
- Execution (name RunStatus): ACTIVE while a program runs, FEED_HOLD, INTERRUPTED (single block stop) and
  STOPPED - after M30, after Reset, at E-stop and when idle after power-on. A Haas never reports READY, so
  STOPPED is idle here (the standard mapping makes it PAUSED, and a part could never end by reset).
- M00, M01 and #3006 stops stay ACTIVE. The cycle timer ThisCycle (AccumulatedTime, whole seconds) stops
  counting during them: ACTIVE with ThisCycle unchanged for STOP_AFTER_S -> PAUSED.
- No PartCount: the M30 counters are Message items M30Counter1 / M30Counter2. Counter #1 is the completion
  signal (it rises at M30, together with STOPPED), so a Reset without it is an aborted part.
- No ToolNumber: the Message Pocket is a list with one entry per tool number (entry 1 = T1) giving the pocket
  the tool is in: -101 = none, 0 = in the spindle. (DHMT_Codes' T is the last T word - the next tool when the
  program pre-stages one - so it is not used.)
- Program = the main program file (O01234.nc stays through M98 sub-programs). The Message AddressCodes holds the
  last value of every address A-Z; its 15th field (O) is the program running now, sub-programs included.
- Power-up homing is ACTIVE in AUTOMATIC, with AddressCodes' O = O00000 (no program since power-on) and
  ThisCycle not counting: reported as MANUAL (setup, no part) until ThisCycle counts.
- Alarms: the Message ActiveAlarms is "NO ACTIVE ALARMS", or nested XML while alarms are active:
  <Haas><Alarms><Alarm alarmNumber="316" ...>1.316   X OVER TRAVEL RANGE</Alarm></Alarms></Haas>.
  The Condition MachineCondition is Fault during an alarm, without text or code.
"""
from __future__ import annotations

import re
import time
import urllib.error
import xml.etree.ElementTree as ET

from ..model import ExecState, Mode, Sample
from .base import DriverError
from .mtconnect import MTConnectDriver, _local, parse_current, sample_from_rows

STOP_AFTER_S = 2.5          # ThisCycle counts whole seconds: unchanged this long while ACTIVE = stopped
O_FIELD = 14                # AddressCodes: A=0 ... O=14


def haas_values(rows) -> dict:
    """Data item name -> value for the Haas-specific items (any component)."""
    want = {"M30Counter1", "Pocket", "AddressCodes", "ThisCycle", "ActiveAlarms"}
    return {r["name"]: r["value"] for r in rows if r["name"] in want}


def tool_in_spindle(pocket: str | None) -> str | None:
    """Pocket list ('8,23,...,0,...') -> the tool number whose pocket is 0 (in the spindle), else None."""
    if not pocket:
        return None
    entries = [p.strip() for p in pocket.split(",")]
    hits = [i + 1 for i, p in enumerate(entries) if p in ("0", "0.0")]
    return str(hits[0]) if len(hits) == 1 else None


def _digits(name: str | None) -> int | None:
    """'O01234' / '1234.nc' / 'O01234.NC' -> 1234; None when there is no number."""
    m = re.match(r"^O?0*(\d+)(\.\w+)?$", (name or "").strip(), re.I)
    return int(m.group(1)) if m else None


def running_program(address_codes: str | None, main: str | None) -> str | None:
    """The program running now from AddressCodes' O field: the main program itself when it has the same
    number (O01234 while running 1234.nc), else the O number (a sub-program, O09000). None if not known yet."""
    if not address_codes:
        return None
    f = address_codes.split(",")
    o = f[O_FIELD].strip() if len(f) > O_FIELD else ""
    n = _digits(o)
    if not n:                                   # O00000: no program has run since power-on
        return None
    return main if main and _digits(main) == n else o


def no_program_since_power_on(address_codes: str | None) -> bool:
    """AddressCodes' O field is O00000 after power-on until the first program runs."""
    if not address_codes:
        return False
    f = address_codes.split(",")
    return len(f) > O_FIELD and not _digits(f[O_FIELD].strip())


def parse_haas_alarms(xml: bytes | str) -> list | None:
    """ActiveAlarms' nested <Alarm alarmNumber=".."> elements -> [{code, text}]; [] for NO ACTIVE ALARMS;
    None when the agent has no ActiveAlarms item (older software)."""
    root = ET.fromstring(xml)
    for el in root.iter():
        if _local(el.tag) != "Message" or el.get("name") != "ActiveAlarms":
            continue
        out = []
        for a in el.iter():
            if _local(a.tag) != "Alarm":
                continue
            text = " ".join((a.text or "").split())
            code = a.get("alarmNumber") or ""
            # '1.316 X OVER TRAVEL RANGE' / '107 EMERGENCY STOP' / '1001 (TEST ALARM)': the number shown on
            # the control (1.316 = axis 1, alarm 316) is the code, the rest the text
            m = re.match(r"^(\d+(?:\.\d+)?)\s+(.*)$", text)
            if m:
                code, text = m.group(1), m.group(2)
            if text.startswith("(") and text.endswith(")"):
                text = text[1:-1].strip()
            out.append({"code": code, "text": text or code})
        return out
    return None


class HaasMTConnectDriver(MTConnectDriver):
    control = "haas"
    completion_counter = True          # M30 counter #1: a Reset without it is an aborted part

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self._tc = None                # (ThisCycle, when it last changed) while ACTIVE
        self._tc_moved = False         # ThisCycle has counted since ACTIVE began
        self._alarms = None

    def read(self) -> Sample:
        try:
            data = self._get(self._url())
            self._rows = parse_current(data, None)
            self._alarms = parse_haas_alarms(data)
        except (urllib.error.URLError, OSError, ET.ParseError) as e:
            raise DriverError(f"MTConnect read failed: {e}") from e
        return self.adjust(sample_from_rows(self._rows, self.cfg.get("path"), self.cfg.get("part_count_subtype")),
                           haas_values(self._rows))

    def adjust(self, s: Sample, hv: dict, now: float | None = None) -> Sample:
        """The standard MTConnect Sample, corrected for the Haas agent (see the module docstring)."""
        if not s.online:
            return s
        now = time.time() if now is None else now
        ex = (s.extra or {}).get("execution") or ""
        if ex == "STOPPED" and s.exec_state == ExecState.PAUSED:
            s.exec_state = ExecState.IDLE
        if s.part_count is None:
            try:
                s.part_count = int(float(hv.get("M30Counter1")))
            except (TypeError, ValueError):
                pass
        if s.tool is None and self.cfg.get("read_tool", True):
            s.tool = tool_in_spindle(hv.get("Pocket"))
        cur = running_program(hv.get("AddressCodes"), s.main_program)
        # only inside a program: while idle (and in MDI) it is the O number of the LAST program run
        if cur and s.mode != Mode.MDI and s.exec_state in (ExecState.RUNNING, ExecState.PAUSED):
            s.current_program = cur
        try:
            tc = float(hv.get("ThisCycle"))
        except (TypeError, ValueError):
            tc = None
        if ex == "ACTIVE" and s.exec_state == ExecState.RUNNING and tc is not None:
            if self._tc is None:
                self._tc, self._tc_moved = (tc, now), False
            elif tc != self._tc[0]:
                self._tc, self._tc_moved = (tc, now), True
            if not self._tc_moved and no_program_since_power_on(hv.get("AddressCodes")):
                # power-up homing: ACTIVE in AUTOMATIC, but no program has run since power-on and the cycle
                # timer doesn't count - setup, not a part (a program without an O line starts the timer)
                s.mode = Mode.MANUAL
                s.extra = {**(s.extra or {}), "stop": "homing (no program run since power-on)"}
            elif now - self._tc[1] >= STOP_AFTER_S:
                s.exec_state, s.m_stop = ExecState.PAUSED, "M00 / M01"
                s.extra = {**(s.extra or {}), "stop": "program stop (M00 / M01)"}
        elif ex != "ACTIVE":
            self._tc = None
        return s

    def read_alarms(self):
        if self._alarms is None:
            return super().read_alarms()
        return list(self._alarms)

"""m00_waiting: a programmed stop (M00/M01) the driver recognises -> WAITING for the operator (option per machine)."""
import time
from machine_monitor.collector import MachineWorker
from machine_monitor.drivers.mtconnect import EXEC
from machine_monitor.model import ExecState, Sample


def _coll(on):
    c = MachineWorker.__new__(MachineWorker)
    c.m00_waiting = on
    return c


def _paused(m_stop):
    return Sample(ts=time.time(), online=True, exec_state=ExecState.PAUSED, m_stop=m_stop)


def test_m00_becomes_waiting_only_when_switched_on():
    s = _paused("M00")
    _coll(True).m_stop_wait(s)
    assert s.exec_state == ExecState.WAITING and s.wait_reason == "operator"
    assert "M00" in s.extra["waiting_for"]
    s = _paused("M00")
    _coll(False).m_stop_wait(s)
    assert s.exec_state == ExecState.PAUSED


def test_feed_hold_stays_paused():
    s = _paused(None)                       # feed hold / NC stop: no m_stop
    _coll(True).m_stop_wait(s)
    assert s.exec_state == ExecState.PAUSED


def test_mtconnect_program_stops_are_marked():
    from machine_monitor.drivers.mtconnect import parse_current, sample_from_rows
    xml = ('<MTConnectStreams xmlns="urn:mtconnect.org:MTConnectStreams:1.3"><Streams><DeviceStream name="d" uuid="d">'
           '<ComponentStream component="Path" name="p" componentId="p"><Events>'
           '<Execution dataItemId="e" timestamp="t">{ex}</Execution>'
           '<ControllerMode dataItemId="m" timestamp="t">AUTOMATIC</ControllerMode>'
           '<Availability dataItemId="a" timestamp="t">AVAILABLE</Availability>'
           '</Events></ComponentStream></DeviceStream></Streams></MTConnectStreams>')
    got = {}
    for ex in ("PROGRAM_STOPPED", "OPTIONAL_STOP", "FEED_HOLD"):
        s = sample_from_rows(parse_current(xml.format(ex=ex)))
        got[ex] = (s.exec_state, s.m_stop)
    assert got["PROGRAM_STOPPED"] == (ExecState.PAUSED, "M00")
    assert got["OPTIONAL_STOP"] == (ExecState.PAUSED, "M01")
    assert got["FEED_HOLD"] == (ExecState.PAUSED, None)
    assert EXEC["FEED_HOLD"] == ExecState.PAUSED


def test_a_wait_at_m00_keeps_the_part_open():
    from machine_monitor.engine import Cycle, CycleEngine, EngineConfig
    from machine_monitor.model import Mode
    e = CycleEngine("m1", EngineConfig(), has_completion_signal=True)
    t, cycles = 1000.0, []

    def feed(state, secs, parts, reason=None):
        nonlocal t
        for _ in range(int(secs)):
            s = Sample(ts=t, online=True, exec_state=state, mode=Mode.AUTO, main_program="O1000",
                       current_program="O1000", part_count=parts, wait_reason=reason)
            cycles.extend(ev for ev in e.update(s) if isinstance(ev, Cycle))
            t += 1
    feed(ExecState.IDLE, 5, 0)
    feed(ExecState.RUNNING, 60, 0)
    feed(ExecState.WAITING, 30, 0, "operator")          # M00 with m00_waiting on
    feed(ExecState.RUNNING, 60, 0)
    feed(ExecState.IDLE, 10, 1)                          # M30: counter +1
    done = [c for c in cycles if c.result == "COMPLETED"]
    assert len(done) == 1 and len(cycles) == 1
    assert 140 <= done[0].end_ts - done[0].start_ts <= 160

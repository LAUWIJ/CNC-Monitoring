"""Haas NGC MTConnect agent: the Haas differences on top of the MTConnect driver. The XML follows what a VF-3SS
with NGC 100.22 (agent 1.2) sent on 2026-12-10, cut down to the items that matter; program names are generic."""
from machine_monitor.drivers import make_driver
from machine_monitor.drivers.haas_mtconnect import (HaasMTConnectDriver, haas_values, parse_haas_alarms,
                                                    running_program, tool_in_spindle)
from machine_monitor.drivers.mtconnect import parse_current, sample_from_rows
from machine_monitor.engine import Cycle, CycleEngine
from machine_monitor.model import ExecState, Mode

NO_ALARMS = "NO ACTIVE ALARMS"
ESTOP = """
<Haas><Alarms><Alarm alarmNumber="107" timestamp="t">107     EMERGENCY STOP</Alarm></Alarms></Haas>"""
OVERTRAVEL_AND_PROGRAMMED = """
<Haas><Alarms>
  <Alarm alarmNumber="316" timestamp="t">1.316   X OVER TRAVEL RANGE</Alarm>
  <Alarm alarmNumber="1001" timestamp="t">1001    (TEST ALARM)</Alarm>
</Alarms></Haas>"""


def pockets(in_spindle: int, n: int = 30) -> str:
    """Pocket list: tool T in pocket T+1, -101 for unused numbers, 0 for the tool in the spindle."""
    return ",".join("0" if t == in_spindle else (str(t + 1) if t % 3 else "-101") for t in range(1, n + 1))


def address_codes(o: str) -> str:
    f = ["0."] * 26
    f[13], f[14] = "460", o                     # N, O
    return ",".join(f)


def current(execution="STOPPED", mode="AUTOMATIC", program="O01234.nc", m30=380, tool=10, o="O01234",
            this_cycle=0, alarms=NO_ALARMS, estop="ARMED", condition="Normal"):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MTConnectStreams xmlns="urn:mtconnect.org:MTConnectStreams:1.2">
 <Header creationTime="t" sender="NGC" instanceId="1" version="1.2.0.1.2"/>
 <Streams><DeviceStream name="VF-3SS" uuid="x">
  <ComponentStream component="Device" name="VF-3SS" componentId="dev">
   <Events><Availability dataItemId="avail" timestamp="t" name="Availability">AVAILABLE</Availability></Events>
  </ComponentStream>
  <ComponentStream component="Controller" name="MachineController" componentId="ctrl">
   <Samples><AccumulatedTime dataItemId="tcycle" timestamp="t" name="ThisCycle">{this_cycle}</AccumulatedTime>
    <AccumulatedTime dataItemId="lcycle" timestamp="t" name="LastCycle">30</AccumulatedTime></Samples>
   <Events>
    <EmergencyStop dataItemId="estop" timestamp="t" name="EmergencyStop">{estop}</EmergencyStop>
    <ControllerMode dataItemId="mode" timestamp="t" name="Mode">{mode}</ControllerMode>
    <Execution dataItemId="rstat" timestamp="t" name="RunStatus">{execution}</Execution>
    <Message dataItemId="aalarms" timestamp="t" name="ActiveAlarms">{alarms}</Message>
    <Message dataItemId="m30c2" timestamp="t" name="M30Counter2">{m30}</Message>
    <Message dataItemId="m30c1" timestamp="t" name="M30Counter1">{m30}</Message>
    <Program dataItemId="ncprog" timestamp="t" name="Program">{program}</Program>
   </Events>
   <Condition><{condition} dataItemId="mcond" timestamp="t" type="SYSTEM" name="MachineCondition"/></Condition>
  </ComponentStream>
  <ComponentStream component="Controller" name="LengthAndWearMill" componentId="lw">
   <Events><Message dataItemId="pocket" timestamp="t" name="Pocket">{pockets(tool)}</Message></Events>
  </ComponentStream>
  <ComponentStream component="Controller" name="ActiveCodes" componentId="ac">
   <Events><Message dataItemId="addresscodes" timestamp="t" name="AddressCodes">{address_codes(o)}</Message>
    <Message dataItemId="dhmtcodes" timestamp="t" name="DHMT_Codes">00,10,08,21</Message></Events>
  </ComponentStream>
 </DeviceStream></Streams>
</MTConnectStreams>"""


def read(d: HaasMTConnectDriver, xml: str, now: float):
    rows = parse_current(xml)
    return d.adjust(sample_from_rows(rows), haas_values(rows), now=now)


def test_helpers():
    assert tool_in_spindle(pockets(10)) == "10" and tool_in_spindle(pockets(21)) == "21"
    assert tool_in_spindle("8,-101,5") is None and tool_in_spindle("") is None
    assert tool_in_spindle("0,2,0") is None                       # two "in the spindle": don't guess
    assert running_program(address_codes("O01234"), "1234.nc") == "1234.nc"
    assert running_program(address_codes("O01234"), "O01234.nc") == "O01234.nc"
    assert running_program(address_codes("O09000"), "1234.nc") == "O09000"     # M98 sub-program
    assert running_program(address_codes("O00000"), "1234.nc") is None         # nothing run since power-on
    assert parse_haas_alarms(current(alarms=NO_ALARMS)) == []
    assert parse_haas_alarms(current(alarms=ESTOP)) == [{"code": "107", "text": "EMERGENCY STOP"}]
    assert parse_haas_alarms(current(alarms=OVERTRAVEL_AND_PROGRAMMED)) == [
        {"code": "1.316", "text": "X OVER TRAVEL RANGE"}, {"code": "1001", "text": "TEST ALARM"}]


def test_states_counter_tool_program():
    d = HaasMTConnectDriver({"host": "127.0.0.1", "port": 8082})
    s = read(d, current(o="O09000"), 0)
    # STOPPED = idle on a Haas (after M30, Reset, power-on), not PAUSED
    assert (s.exec_state, s.mode, s.part_count, s.tool, s.main_program) == (
        ExecState.IDLE, Mode.AUTO, 380, "10", "O01234.nc")
    assert s.current_program == "O01234.nc"     # idle: AddressCodes' O is the LAST program run - not used
    s = read(d, current(execution="ACTIVE", this_cycle=1, tool=21, o="O09000"), 1)
    assert s.exec_state == ExecState.RUNNING and s.tool == "21" and s.current_program == "O09000"
    assert read(d, current(execution="FEED_HOLD", this_cycle=3), 3).exec_state == ExecState.PAUSED
    assert read(d, current(execution="INTERRUPTED", mode="SEMI_AUTOMATIC"), 4).exec_state == ExecState.PAUSED
    s = read(d, current(execution="STOPPED", estop="TRIGGERED", alarms=ESTOP, condition="Fault"), 5)
    assert s.exec_state == ExecState.ALARM and s.alarm
    s = read(d, current(execution="ACTIVE", mode="MANUAL_DATA_INPUT", o="O01234", program="1234.nc"), 6)
    assert s.mode == Mode.MDI and s.current_program == "1234.nc"


def test_m00_stop_from_this_cycle():
    """M00 / M01 / #3006 stay ACTIVE; ThisCycle (whole seconds) stops counting."""
    d = HaasMTConnectDriver({"host": "127.0.0.1"})
    for t in range(1, 6):
        assert read(d, current(execution="ACTIVE", this_cycle=t), t).exec_state == ExecState.RUNNING
    assert read(d, current(execution="ACTIVE", this_cycle=5), 7).exec_state == ExecState.RUNNING   # 2 s
    s = read(d, current(execution="ACTIVE", this_cycle=5), 7.6)
    assert s.exec_state == ExecState.PAUSED and "M00" in s.extra["stop"]
    assert read(d, current(execution="ACTIVE", this_cycle=6), 20).exec_state == ExecState.RUNNING


def test_power_up_homing_is_not_a_part():
    """Seen after a power cycle: homing is ACTIVE in AUTOMATIC, O00000 in AddressCodes, ThisCycle standing."""
    d = HaasMTConnectDriver({"host": "127.0.0.1"})
    eng = CycleEngine("h1", has_completion_signal=d.completion_counter)
    events = []
    for t in range(1, 13):
        s = read(d, current(execution="ACTIVE", o="O00000", this_cycle=3), t)
        s.ts = t
        assert s.exec_state == ExecState.RUNNING and s.mode == Mode.MANUAL and "homing" in s.extra["stop"]
        events += eng.update(s)
    for t in range(13, 25):
        s = read(d, current(execution="STOPPED", o="O00000", this_cycle=3), t)
        s.ts = t
        events += eng.update(s)
    assert not [e for e in events if isinstance(e, Cycle)] and eng.cycle is None
    # a program without an O line right after power-on: the timer counts, so it is a program after all
    s = read(d, current(execution="ACTIVE", o="O00000", this_cycle=0), 30)
    assert s.mode == Mode.MANUAL
    s = read(d, current(execution="ACTIVE", o="O00000", this_cycle=1), 31)
    assert s.mode == Mode.AUTO and s.exec_state == ExecState.RUNNING


def test_alarms_from_active_alarms(monkeypatch):
    d = HaasMTConnectDriver({"host": "127.0.0.1"})
    xml = current(estop="TRIGGERED", alarms=ESTOP, condition="Fault").encode()
    monkeypatch.setattr(d, "_get", lambda url, timeout=None: xml)
    s = d.read()
    assert s.exec_state == ExecState.ALARM
    assert d.read_alarms() == [{"code": "107", "text": "EMERGENCY STOP"}]
    xml = current().encode()
    d.read()
    assert d.read_alarms() == []


def test_parts_completed_and_aborted():
    """The bug from the first test on a real NGC: STOPPED was PAUSED and there was no PartCount, so a part
    never ended. Now: M30 counter +1 with STOPPED = completed; STOPPED without it = aborted (Reset)."""
    d = HaasMTConnectDriver({"host": "127.0.0.1"})
    eng = CycleEngine("h1", has_completion_signal=d.completion_counter)
    events, t = [], [0.0]

    def run(seconds, **kw):
        for _ in range(seconds):
            t[0] += 1
            if kw.get("execution") == "ACTIVE":
                kw["this_cycle"] = kw.get("this_cycle", 0) + 1
            s = read(d, current(**kw), t[0])
            s.ts = t[0]
            events.extend(e for e in eng.update(s) if isinstance(e, Cycle))

    run(5)
    run(30, execution="ACTIVE", o="O01234")
    run(10, m30=381)
    run(20, execution="ACTIVE", m30=381)
    run(10, m30=381)                                              # Reset: no count
    assert [(c.result, c.end_reason, c.program, c.parts) for c in events] == [
        ("COMPLETED", "PART_COUNTER", "O01234.nc", 1), ("ABORTED", "RESET", "O01234.nc", 0)]


def test_make_driver():
    d = make_driver({"id": "h1", "control": "haas", "host": "192.168.1.50", "protocol": "mtconnect"})
    assert isinstance(d, HaasMTConnectDriver) and d.cfg["port"] == 8082

"""DMG MORI MDC OPC UA mapping (values from the live CLX 450TC browse, 2026-11-25)."""
from machine_monitor.drivers.dmg_mdc import DmgMdcDriver
from machine_monitor.model import ExecState, Mode


class Node:
    def __init__(self, value):
        self.value = value

    def read_value(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class Client:
    def __init__(self, by_nid=None):
        self.by_nid = by_nid or {}

    def read_values(self, nodes):
        return [n.value for n in nodes]

    def get_node(self, nid):
        return Node(self.by_nid.get(nid, 0))


def driver(vals, alarms_n=0):
    d = DmgMdcDriver({"id": "m13", "control": "dmgmdc", "host": "x"})
    d._nodes = {k: Node(vals.get(k)) for k in d.node_paths}
    d.client = Client({"ns=2;s=NumberOfActiveAlarms": alarms_n})
    return d


CLX = {"exec": 1, "mode": 1, "program": "/_N_SPF_DIR/_N_WARMLOOP_SPF", "tool_no": 24, "tool_name": "VF-6.0-UNI",
       "part_count": 5530, "part_overall": 6384, "parts_desired": 0, "alarms_n": 0, "estop": False,
       "serial": "10000003533", "run_time": 687}


def test_running_automatic():
    s = driver(CLX).read()
    assert s.online and s.exec_state == ExecState.RUNNING and s.mode == Mode.AUTO
    assert s.main_program == "/_N_SPF_DIR/_N_WARMLOOP_SPF" and s.tool == "24"
    assert s.part_count == 5530 and not s.alarm
    assert s.tool_name == "VF-6.0-UNI" and s.extra["serial"] == "10000003533"


def test_execution_and_mode_maps():
    assert driver({**CLX, "exec": 3}).read().exec_state == ExecState.IDLE          # Idle
    assert driver({**CLX, "exec": 2}).read().exec_state == ExecState.PAUSED        # Interrupted
    assert driver({**CLX, "exec": 0}).read().exec_state == ExecState.IDLE          # Undefined
    assert driver({**CLX, "mode": 2}).read().mode == Mode.MDI                      # MdaMdi
    assert driver({**CLX, "mode": 3}).read().mode == Mode.MANUAL                   # JogManual


def test_estop_and_alarms():
    s = driver({**CLX, "estop": True}).read()
    assert s.exec_state == ExecState.ALARM and s.alarm
    s2 = driver({**CLX, "alarms_n": 4}).read()
    assert s2.alarm and s2.extra["active_alarms"] == 4


def test_no_tool_when_zero():
    s0 = driver({**CLX, "tool_no": 0}).read()
    assert s0.tool is None and s0.tool_name is None


def test_channel_2_uses_channel_2_nodes():
    d = DmgMdcDriver({"id": "m", "control": "dmgmdc", "host": "x", "channel": 2})
    assert d.node_paths["exec"] == "ns=2;s=Channel_2-ExecutionState"


def test_read_alarms_when_folder_missing():
    d = driver(CLX, alarms_n=2)
    d._alarm_folder_tried = True            # folder lookup "failed" -> count only
    assert d.read_alarms() == [{"code": "", "text": "active alarm(s) - list not readable"}]
    assert driver(CLX, alarms_n=0).read_alarms() == []


def test_only_active_alarms_with_their_own_time():
    """The MDC Alarms folder holds every known condition; only ActiveState 'Active' ones count (CLX 2026-11-27:
    39 entries, 3 active)."""
    import datetime as dt

    class LT:                                   # LocalizedText
        def __init__(self, t):
            self.Text = t

    class Folder:
        def get_children(self):
            return [Named(i) for i in ("51_700133", "0_65578", "51_700051")]

    class Named:
        def __init__(self, n):
            self.n = n

        def read_browse_name(self):
            return type("B", (), {"Name": self.n})()
    t1 = dt.datetime(2026, 11, 27, 17, 33, 29, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 11, 27, 13, 54, 52, tzinfo=dt.timezone.utc)
    vals = {"ns=1;s=Alarms.51_700133-ActiveState": LT("Inactive"),
            "ns=1;s=Alarms.0_65578-ActiveState": LT("Active"),
            "ns=1;s=Alarms.51_700051-ActiveState": LT("Active"),
            "ns=1;s=Alarms.0_65578-Message": LT("PROBE FAIL"), "ns=1;s=Alarms.0_65578-Time": t1,
            "ns=1;s=Alarms.51_700051-Message": LT("M: Safety Integrated: test stop required"),
            "ns=1;s=Alarms.51_700051-Time": t2}

    class C(Client):
        def get_node(self, nid):
            n = Node(vals.get(nid))
            n.nid = nid
            return n

        def read_values(self, nodes):
            return [n.value for n in nodes]
    d = driver(CLX)
    d.client = C()
    d._alarm_folder_tried, d._alarm_folder = True, Folder()
    got = d.read_alarms()
    assert [a["code"] for a in got] == ["65578", "700051"]
    assert got[0]["text"] == "PROBE FAIL" and got[0]["ts"] == t1.timestamp() and got[1]["ts"] == t2.timestamp()


def test_alarm_logged_at_its_own_time_and_not_twice_after_restart(tmp_path):
    from machine_monitor.collector import MachineWorker
    from machine_monitor.store import Store as S
    st = S(str(tmp_path / "m.db"))
    w = MachineWorker({"id": "m13", "name": "CLX", "control": "dmgmdc", "host": "x"}, {}, st)
    w.track_alarms([{"code": "65578", "text": "PROBE FAIL", "ts": 1000.0}], 5000.0)
    w.close_alarms(6000.0)                                       # monitor restarts
    w2 = MachineWorker({"id": "m13", "name": "CLX", "control": "dmgmdc", "host": "x"}, {}, st)
    w2.track_alarms([{"code": "65578", "text": "PROBE FAIL", "ts": 1000.0}], 6100.0)
    rows = st.db.execute("SELECT start_ts, end_ts FROM alarms WHERE machine_id='m13'").fetchall()
    assert len(rows) == 1 and rows[0][0] == 1000.0 and rows[0][1] is None


def test_completion_counter_seeded_so_first_reset_is_aborted(tmp_path):
    """Cold start: a program reset that didn't advance PartCounter is ABORTED from the very first cycle,
    not COMPLETED - the DMG MDC driver declares PartCounter as the completion counter."""
    from machine_monitor.collector import MachineWorker
    from machine_monitor.model import ExecState as E, Mode as M, Sample
    from machine_monitor.store import Store as S
    st = S(str(tmp_path / "m.db"))
    w = MachineWorker({"id": "m13", "name": "CLX 450TC", "control": "dmgmdc", "host": "x"}, {}, st)
    assert w.engine.has_completion_signal is True

    def smp(ts, ex, pc=5530):
        return Sample(ts=ts, online=True, exec_state=ex, mode=M.AUTO, main_program="3DT240374.mpf",
                      tool="24", part_count=pc)
    w.handle(smp(1000.0, E.IDLE))
    for t in range(1001, 1061):                  # a program runs ~1 min, counter does NOT advance
        w.handle(smp(float(t), E.RUNNING))
    closed = []
    for t in range(1061, 1075):                  # operator resets -> back to idle past end_grace
        closed += [e for e in [w.engine] if False]  # no-op to keep structure
        for ev in w.engine.update(smp(float(t), E.IDLE)):
            if hasattr(ev, "result"):
                closed.append(ev)
    assert closed and closed[0].result == "ABORTED" and closed[0].end_reason == "RESET"
    assert closed[0].parts == 0


def test_tool_name_is_the_one_seen_most_not_the_first():
    """CLX 2026-11-27: the tool number switched one poll before the name, so T27 (VF-12.0-UNI) was stored as
    VF-8.0-UNI (the previous tool, T25)."""
    from machine_monitor.engine import CycleEngine, EngineConfig
    from machine_monitor.model import ExecState as E, Mode as M, Sample
    e = CycleEngine("m13", EngineConfig())

    def smp(ts, tool, name):
        return Sample(ts=ts, online=True, exec_state=E.RUNNING, mode=M.AUTO, main_program="P.MPF",
                      tool=tool, tool_name=name)
    e.update(Sample(ts=999.0, online=True, exec_state=E.IDLE, mode=M.AUTO, main_program="P.MPF"))
    for t in range(1000, 1060):
        e.update(smp(float(t), "25", "VF-8.0-UNI"))
    e.update(smp(1060.0, "27", "VF-8.0-UNI"))                 # number already 27, name still the old one
    for t in range(1061, 1120):
        e.update(smp(float(t), "27", "VF-12.0-UNI"))
    e.update(smp(1120.0, "27", "VF-12.0-UNI"))
    ti = e.cycle.tool_info
    assert ti["25"]["name"] == "VF-8.0-UNI" and ti["27"]["name"] == "VF-12.0-UNI"

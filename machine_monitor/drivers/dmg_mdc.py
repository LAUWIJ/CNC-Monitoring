"""DMG MORI MDC (Machine Data Connector) OPC UA driver.

DMG MORI machines with an IoTconnector / CELOS expose a *Machine Data Connector* OPC UA server. It is NOT the
native SINUMERIK/FANUC address space (/Channel/State/...) - it is DMG MORI's own, control-independent one. So a
Siemens-, Fanuc- or Heidenhain-backed DMG machine all look the same here. Use this when `--browse` shows nodes
under `.../ChannelInformation`, `.../OverallTimerAndCounter`, `.../MessagesAndAlarms` instead of /Channel/State.

Verified on a CLX 450TC (MDC 2.22.4, 2026-11-25), anonymous login, unencrypted, port 4840:
  ns=2;s=Channel_1-ExecutionState   0 Undefined | 1 Running | 2 Interrupted | 3 Idle
  ns=2;s=Channel_1-ControllerMode   0 Undefined | 1 Automatic | 2 MdaMdi | 3 JogManual
  ns=2;s=Channel_1-CurrentNcProgram '/_N_SPF_DIR/_N_WARMLOOP_SPF'
  ns=2;s=Channel_1-NumberOfActiveTool 24      ns=2;s=Channel_1-ToolName 'VF-6.0-UNI'
  ns=2;s=PartCounter 5530    ns=2;s=PartCounterOverall 6384    ns=2;s=PartsDesired 0
  ns=2;s=EmergencyStop False    ns=2;s=NumberOfActiveAlarms 0    ns=2;s=MachineSerialNumber '10000003533'
Active alarms (when NumberOfActiveAlarms > 0) live under MessagesAndAlarms/Alarms/<number>/Message (+ /Time).

Everything is read-only, in one OPC UA read per poll. Reuses the OPC UA connection of the Siemens driver.
Multi-channel machines: set `channel = 2` (etc.) in config; the default is channel 1.
"""
from __future__ import annotations

import time

from ..model import ExecState, Mode, Sample
from .siemens_opcua import SiemensOpcUaDriver, _bname, _child, _num, _text

EXEC = {0: ExecState.IDLE, 1: ExecState.RUNNING, 2: ExecState.PAUSED, 3: ExecState.IDLE}
MODE = {0: Mode.UNKNOWN, 1: Mode.AUTO, 2: Mode.MDI, 3: Mode.MANUAL}


class DmgMdcDriver(SiemensOpcUaDriver):
    completion_counter = True            # PartCounter is the workpiece counter: a reset without it = aborted

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        ch = int(cfg.get("channel", 1))
        self._channel = ch
        flat = {"part_count": "PartCounter", "part_overall": "PartCounterOverall", "parts_desired": "PartsDesired",
                "alarms_n": "NumberOfActiveAlarms", "estop": "EmergencyStop", "serial": "MachineSerialNumber",
                "run_time": "CurrentRunTime"}
        chan = {"exec": f"Channel_{ch}-ExecutionState", "mode": f"Channel_{ch}-ControllerMode",
                "program": f"Channel_{ch}-CurrentNcProgram", "tool_no": f"Channel_{ch}-NumberOfActiveTool",
                "tool_name": f"Channel_{ch}-ToolName"}
        self.node_paths = {k: f"ns=2;s={v}" for k, v in {**flat, **chan}.items()}
        self.extra_paths = dict(cfg.get("extra_nodes", {}))
        self._alarm_folder = None
        self._alarm_folder_tried = False

    def read(self) -> Sample:
        v = self._read_all()
        ex = _num(v.get("exec"))
        mode_v = _num(v.get("mode"))
        exec_state = EXEC.get(ex, ExecState.IDLE) if ex is not None else ExecState.IDLE
        estop = bool(getattr(v.get("estop"), "value", v.get("estop")))
        n_alarms = _num(v.get("alarms_n")) or 0
        if estop:
            exec_state = ExecState.ALARM
        tool = _num(v.get("tool_no"))
        prog = _text(v.get("program"))
        return Sample(ts=time.time(), online=True, exec_state=exec_state,
                      mode=MODE.get(mode_v, Mode.UNKNOWN) if mode_v is not None else Mode.UNKNOWN,
                      alarm=bool(estop or n_alarms), main_program=prog, current_program=prog,
                      part_count=_num(v.get("part_count")),
                      tool=str(tool) if tool not in (None, 0) else None,
                      tool_name=(_text(v.get("tool_name")) or None) if tool not in (None, 0) else None,
                      extra={"mdc_execution": ex, "mdc_controller_mode": mode_v, "active_alarms": n_alarms,
                             "emergency_stop": estop, "tool_name": _text(v.get("tool_name")),
                             "serial": _text(v.get("serial"))})

    # ---- alarms: MDC does not send OPC UA alarm events; it exposes a count + a folder of active alarms
    def _alarms_root(self):
        if self._alarm_folder_tried:
            return self._alarm_folder
        self._alarm_folder_tried = True
        try:
            for machine in self.client.nodes.objects.get_children():   # the single DMGMORI-<serial> object
                mna = _child(machine, "MessagesAndAlarms")
                if mna is not None:
                    self._alarm_folder = _child(mna, "Alarms")
                    if self._alarm_folder is not None:
                        break
        except Exception:
            self._alarm_folder = None
        return self._alarm_folder

    def _read_many(self, nids: list) -> list:
        nodes = [self.client.get_node(n) for n in nids]
        try:
            return list(self.client.read_values(nodes))
        except Exception:
            out = []
            for nd in nodes:
                try:
                    out.append(nd.read_value())
                except Exception:
                    out.append(None)
            return out

    def read_alarms(self):
        """Active alarms and messages. The MDC Alarms folder is NOT a list of active alarms: it holds every
        condition the control has known (39 on the CLX, 3 of them active - 2026-11-27), each with
        ActiveState 'Active'/'Inactive', its own Time and Message. Only the Active ones are returned, each with
        its own Time as "ts" so it is logged when it really came, not when the monitor read it.
        NumberOfActiveAlarms counts alarms only (not 'M:' messages), so the folder is read on every poll."""
        if self.client is None or not self.cfg.get("alarms", True):
            return None
        root = self._alarms_root()
        if root is None:
            try:
                n = _num(self.client.get_node("ns=2;s=NumberOfActiveAlarms").read_value()) or 0
            except Exception:
                return None
            return [{"code": "", "text": "active alarm(s) - list not readable"}] if n > 0 else []
        try:
            ids = [_bname(a) for a in root.get_children()]          # e.g. 51_700051, 0_65578
        except Exception:
            return None
        ids = [i for i in ids if i and i != "?"]
        if not ids:
            return []
        states = self._read_many([f"ns=1;s=Alarms.{i}-ActiveState" for i in ids])
        active = [i for i, st in zip(ids, states) if (_text(st) or "").lower() == "active"]
        if not active:
            return []
        vals = self._read_many([f"ns=1;s=Alarms.{i}-{f}" for i in active for f in ("Message", "Time")])
        out = []
        for k, i in enumerate(active):
            msg, t = vals[2 * k], vals[2 * k + 1]
            code = i.split("_", 1)[1] if "_" in i else i               # 51_700051 -> 700051
            a = {"code": code, "text": _text(msg) or i}
            try:
                a["ts"] = t.timestamp()
            except Exception:
                pass
            out.append(a)
        return out

    def probe(self, lines=None) -> list:
        """Reuse the Siemens endpoint/security check, then read the MDC nodes."""
        lines = lines if lines is not None else []
        try:
            self.connect()
            lines.append("CONNECT OK")
            lines.append(repr(self.read()))
            lines.append(f"alarms: {self.read_alarms()}")
        except Exception as e:
            lines.append(f"FAILED: {type(e).__name__}: {e}")
        finally:
            self.close()
        return lines

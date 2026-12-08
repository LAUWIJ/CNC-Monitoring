"""Bambu Lab local MQTT driver (X1C, P1S/P1P, A1, ... - read-only, standard library only).

Connects directly to the printer's local MQTT broker over TLS (port 8883, username "bblp", password = LAN
Access Code) using a minimal built-in MQTT 3.1.1 client so no extra pip packages are needed.

Only subscribes to `device/<serial>/report` and (unless `pushall = false`) sends a single read-only
`pushall` status sync request on connect so the full printer state is available right away. Nothing that
controls or changes the printer is ever sent.

State mapping:
  - PREPARE / SLICING -> ExecState.WARMUP (shown as Warm-up on the timeline, excluded from print cycle time).
  - RUNNING while still in a pre-print preparation stage (heating, homing, auto bed leveling, nozzle clean,
    vibration / lidar / extrusion calibration) before layer 1 -> ExecState.WARMUP (disable with
    `prepare_stages = false` to treat only literal PREPARE as warm-up).
  - RUNNING (layer >= 1 or active printing stage) -> ExecState.RUNNING, Mode.AUTO.
  - PAUSE -> ExecState.PAUSED (or ExecState.ALARM when paused by a hardware fault stage such as thermal
    malfunction, front cover falling, AMS lost, or nozzle blockage).
  - FINISH -> ExecState.IDLE with program_finished = True (closes the print cycle as COMPLETED).
  - FAILED -> ExecState.IDLE with program_aborted = True (closes the print cycle as ABORTED).
  - IDLE -> ExecState.IDLE.

Alarms: HMS (`hms`) entries and non-zero `print_error` are exposed via `read_alarms()` (display only, unless
listed in `operator_alarms`). Active AMS slot / external spool is mapped to `tool` / `tool_name` when
`read_tool` is enabled (default on).
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
from typing import Optional

from ..model import ExecState, Mode, Sample
from .base import Driver, DriverError

log = logging.getLogger("bambu")

DEFAULT_PORT = 8883
MQTT_USER = "bblp"
KEEPALIVE_S = 60

CONNACK_ERRORS = {
    1: "unacceptable MQTT protocol version",
    2: "client identifier rejected",
    3: "MQTT broker unavailable",
    4: "bad username or password - check the LAN Access Code on the printer",
    5: "not authorized - check the LAN Access Code on the printer",
}

# Bambu Lab `stg_cur` (current stage IDs)
STAGES = {
    -1: "Idle",
    0: "Printing",
    1: "Auto bed leveling",
    2: "Heatbed preheating",
    3: "Sweeping XY mech mode",
    4: "Changing filament",
    5: "M400 pause",
    6: "Paused (filament runout)",
    7: "Heating hotend",
    8: "Calibrating extrusion",
    9: "Scanning bed surface",
    10: "Inspecting first layer",
    11: "Identifying build plate",
    12: "Calibrating micro lidar",
    13: "Homing toolhead",
    14: "Cleaning nozzle tip",
    15: "Checking extruder temperature",
    16: "Paused by user",
    17: "Paused (front cover falling)",
    18: "Calibrating micro lidar",
    19: "Calibrating extrusion flow",
    20: "Paused (nozzle temperature malfunction)",
    21: "Paused (heatbed temperature malfunction)",
    22: "Unloading filament",
    23: "Paused (skipped step)",
    24: "Loading filament",
    25: "Calibrating motor noise",
    26: "Paused (AMS lost)",
    27: "Paused (heatbreak fan low speed)",
    28: "Paused (chamber temperature error)",
    29: "Cooling chamber",
    30: "Paused by user G-code",
    31: "Calibrating motor noise",
    32: "Paused (nozzle filament covered)",
    33: "Paused (cutter error)",
    34: "Paused (first layer error)",
    35: "Paused (nozzle clog)",
    53: "Live view camera calibration",
    54: "Waiting for heatbed temp",
    55: "Checking material position",
    56: "Cutting module offset calibration",
    255: "Idle",
}

# Pause stages (both user/M400/runout pauses and hardware fault pauses)
PAUSE_STAGES = frozenset({5, 6, 16, 17, 20, 21, 23, 26, 27, 28, 30, 32, 33, 34, 35})

# Pause stages caused by a hardware / printer fault (vs user pause or filament runout)
FAULT_PAUSE_STAGES = frozenset({17, 20, 21, 23, 26, 27, 28, 32, 33, 34, 35})

_HMS_DB: Optional[dict] = None


def _hms_db() -> dict:
    """Load an optional local Bambu HMS + print_error description table once.

    The table is NOT shipped: the descriptions are Bambu's text (on their site, and in Bambu Studio's AGPL-3.0
    repository under resources/hms), which this Apache-2.0 project can't redistribute. Without the file an alert
    shows its code (HMS_XXXX-XXXX-XXXX-XXXX) with a generic text."""
    global _HMS_DB
    if _HMS_DB is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bambu_hms.json.gz")
        try:
            with gzip.open(path, "rb") as f:
                doc = json.loads(f.read().decode("utf-8"))
            _HMS_DB = {"hms": doc.get("hms") or {}, "err": doc.get("err") or {}}
        except (OSError, ValueError):
            _HMS_DB = {"hms": {}, "err": {}}
    return _HMS_DB


def lookup_hms(attr: int, code: int) -> str:
    """Resolve a Bambu HMS (attr, code) pair to its English description."""
    hms = _hms_db()["hms"]
    a, c = attr & 0xFFFFFFFF, code & 0xFFFFFFFF
    for mask in (0xFFFFFFFF, 0xFF00FFFF, 0xFF00FF00):
        txt = hms.get(f"{a & mask:08X}{c:08X}")
        if txt:
            return txt
    return "Bambu HMS alert"


def lookup_print_error(err: int) -> str:
    """Resolve a Bambu 32-bit `print_error` integer to its English description."""
    errs = _hms_db()["err"]
    e = err & 0xFFFFFFFF
    for mask in (0xFFFFFFFF, 0xFF00FFFF):
        txt = errs.get(f"{e & mask:08X}")
        if txt:
            return txt
    return f"Print error {format_print_error(e)}"


# -------------------------------------------------------------------- minimal MQTT 3.1.1 wire codec
def encode_remaining_length(n: int) -> bytes:
    if n < 0 or n > 268_435_455:
        raise ValueError(f"MQTT remaining length out of range: {n}")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def encode_string(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def pkt_connect(client_id: str, username: str, password: str, keepalive: int = KEEPALIVE_S) -> bytes:
    vh = encode_string("MQTT") + bytes([0x04, 0xC2]) + struct.pack("!H", keepalive)
    pl = encode_string(client_id) + encode_string(username) + encode_string(password)
    body = vh + pl
    return bytes([0x10]) + encode_remaining_length(len(body)) + body


def pkt_subscribe(pkt_id: int, topic: str) -> bytes:
    body = struct.pack("!H", pkt_id) + encode_string(topic) + b"\x00"
    return bytes([0x82]) + encode_remaining_length(len(body)) + body


def pkt_publish(topic: str, payload: bytes) -> bytes:
    body = encode_string(topic) + payload
    return bytes([0x30]) + encode_remaining_length(len(body)) + body


def pkt_puback(pkt_id: int) -> bytes:
    return struct.pack("!BBH", 0x40, 2, pkt_id)


PKT_PINGREQ = b"\xC0\x00"
PKT_DISCONNECT = b"\xE0\x00"


def parse_publish(flags: int, body: bytes) -> tuple[str, bytes, Optional[int]]:
    """Decode a PUBLISH packet body -> (topic, payload, pkt_id_or_None)."""
    if len(body) < 2:
        raise DriverError("Bambu MQTT: truncated PUBLISH packet")
    qos = (flags >> 1) & 0x03
    tlen = struct.unpack("!H", body[:2])[0]
    pos = 2 + tlen
    if pos > len(body):
        raise DriverError("Bambu MQTT: truncated PUBLISH topic")
    topic = body[2:pos].decode("utf-8", "replace")
    pkt_id = None
    if qos > 0:
        if pos + 2 > len(body):
            raise DriverError("Bambu MQTT: truncated PUBLISH packet id")
        pkt_id = struct.unpack("!H", body[pos:pos + 2])[0]
        pos += 2
    return topic, body[pos:], pkt_id


# -------------------------------------------------------------------- payload parsing & state mapping
def _as_int(v) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None


def _as_float(v) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _merge_list_by_id(old_list: list, new_list: list, sub_key: Optional[str] = None) -> list:
    """Merge dicts in Bambu lists (`ams.ams`, `unit.tray`) by their 'id' field without dropping unchanged keys."""
    by_id = {}
    order = []
    for item in old_list:
        if isinstance(item, dict) and "id" in item:
            k = str(item["id"])
            by_id[k] = dict(item)
            order.append(k)
    for item in new_list:
        if not isinstance(item, dict) or "id" not in item:
            continue
        k = str(item["id"])
        if k in by_id:
            merged = {**by_id[k], **item}
            if sub_key and isinstance(by_id[k].get(sub_key), list) and isinstance(item.get(sub_key), list):
                merged[sub_key] = _merge_list_by_id(by_id[k][sub_key], item[sub_key])
            by_id[k] = merged
        else:
            by_id[k] = dict(item)
            order.append(k)
    return [by_id[k] for k in order]


def merge_print_state(state: dict, report: dict) -> Optional[str]:
    """Merge a Bambu `print` report delta into `state` in place.

    Returns the new `gcode_state` (uppercase) if this delta transitioned INTO a terminal state
    ('FINISH' or 'FAILED'), else None.
    """
    if not isinstance(report, dict):
        return None
    prev_gs = str(state.get("gcode_state") or "").upper()
    new_gs = str(report["gcode_state"]).upper() if "gcode_state" in report and report["gcode_state"] is not None else None

    # Starting a fresh print from IDLE/FINISH/FAILED: clear stale layer/progress from the previous job
    # if this delta didn't include them yet, so pre-print stage detection starts cleanly at layer 0.
    if new_gs in ("PREPARE", "SLICING", "RUNNING") and prev_gs in ("", "IDLE", "FINISH", "FAILED"):
        if "layer_num" not in report:
            state["layer_num"] = 0
        if "mc_percent" not in report:
            state["mc_percent"] = 0

    for k, v in report.items():
        if k == "ams" and isinstance(v, dict) and isinstance(state.get("ams"), dict):
            old_ams = state["ams"]
            merged_ams = {**old_ams, **v}
            if isinstance(old_ams.get("ams"), list) and isinstance(v.get("ams"), list):
                merged_ams["ams"] = _merge_list_by_id(old_ams["ams"], v["ams"], sub_key="tray")
            state["ams"] = merged_ams
        elif k == "vt_tray" and isinstance(v, dict) and isinstance(state.get("vt_tray"), dict):
            state["vt_tray"] = {**state["vt_tray"], **v}
        else:
            state[k] = v

    if new_gs in ("FINISH", "FAILED") and prev_gs != new_gs:
        return new_gs
    return None


def format_hms_code(attr: int, code: int) -> str:
    ah = f"{attr & 0xFFFFFFFF:08X}"
    ch = f"{code & 0xFFFFFFFF:08X}"
    return f"HMS_{ah[:4]}-{ah[4:]}-{ch[:4]}-{ch[4:]}"


def format_print_error(err: int) -> str:
    e = err & 0xFFFFFFFF
    return f"{(e >> 16) & 0xFFFF:04X}-{e & 0xFFFF:04X}"


def alarms_from_state(state: dict) -> list[dict]:
    """Extract active HMS alerts and print_error from merged `print` state (display only)."""
    out = []
    seen = set()
    hms = state.get("hms")
    if isinstance(hms, list):
        for item in hms:
            if not isinstance(item, dict):
                continue
            attr = _as_int(item.get("attr"))
            code = _as_int(item.get("code"))
            if attr is None or code is None or (attr == 0 and code == 0):
                continue
            hms_id = format_hms_code(attr, code)
            if hms_id in seen:
                continue
            seen.add(hms_id)
            out.append({"code": hms_id, "text": lookup_hms(attr, code)})
    pe = _as_int(state.get("print_error"))
    if pe and pe > 0:
        code_s = format_print_error(pe)
        if code_s not in seen:
            out.append({"code": code_s, "text": lookup_print_error(pe)})
    return out


def active_filament(state: dict) -> tuple[Optional[str], Optional[str]]:
    """Map active AMS slot or external spool to (tool_key, tool_name)."""
    ams = state.get("ams") if isinstance(state.get("ams"), dict) else {}
    tray_now = _as_int(ams.get("tray_now"))
    if tray_now is None or tray_now == 255:
        return None, None
    if tray_now == 254:
        vt = state.get("vt_tray") if isinstance(state.get("vt_tray"), dict) else {}
        mat = str(vt.get("tray_sub_brands") or vt.get("tray_type") or vt.get("filament_type") or vt.get("name") or "").strip()
        return "EXT", (f"External ({mat})" if mat else "External spool")
    if 0 <= tray_now < 64:
        ams_id, slot_id = divmod(tray_now, 4)
        key = f"A{ams_id + 1}-{slot_id + 1}"
        mat = ""
        units = ams.get("ams")
        if isinstance(units, list):
            for u in units:
                if not isinstance(u, dict) or _as_int(u.get("id")) != ams_id:
                    continue
                for tr in u.get("tray") or []:
                    if isinstance(tr, dict) and _as_int(tr.get("id")) == slot_id:
                        mat = str(tr.get("tray_sub_brands") or tr.get("tray_type")
                                  or tr.get("filament_type") or tr.get("name") or "").strip()
                        break
        return key, (mat or None)
    return None, None


def sample_from_state(state: dict, ts: Optional[float] = None,
                      prepare_stages: bool = True, read_tool: bool = True,
                      latched_terminal: Optional[str] = None) -> Sample:
    """Translate a merged Bambu `print` dict into a normalized `Sample`."""
    ts = time.time() if ts is None else ts
    gs = str(state.get("gcode_state") or "").strip().upper()
    stg = _as_int(state.get("stg_cur"))
    layer = _as_int(state.get("layer_num"))
    total_layers = _as_int(state.get("total_layer_num"))
    pct = _as_int(state.get("mc_percent"))
    rem_min = _as_int(state.get("mc_remaining_time"))

    program_finished = (gs == "FINISH") or (latched_terminal == "FINISH")
    program_aborted = (gs == "FAILED") or (latched_terminal == "FAILED")
    alarm = False
    mode = Mode.AUTO if gs in ("RUNNING", "PREPARE", "SLICING", "PAUSE") else Mode.UNKNOWN

    if gs in ("PREPARE", "SLICING"):
        exec_state = ExecState.WARMUP
    elif gs == "RUNNING":
        pre_layer = layer is None or layer <= 0
        if prepare_stages and pre_layer and (
            (total_layers and total_layers > 0)
            or (stg is not None and stg not in (-1, 0, 255) and stg not in PAUSE_STAGES)
        ):
            exec_state = ExecState.WARMUP
        else:
            exec_state = ExecState.RUNNING
    elif gs == "PAUSE":
        if stg in FAULT_PAUSE_STAGES:
            exec_state = ExecState.ALARM
            alarm = True
        else:
            exec_state = ExecState.PAUSED
    elif gs in ("FINISH", "FAILED", "IDLE", ""):
        exec_state = ExecState.IDLE
    else:
        exec_state = ExecState.IDLE

    prog = str(state.get("subtask_name") or "").strip() or str(state.get("gcode_file") or "").strip() or None
    tool, tool_name = active_filament(state) if read_tool else (None, None)

    extra = {}
    if gs:
        extra["gcode_state"] = gs
    if stg is not None:
        extra["stg_cur"] = stg
        if stg in STAGES:
            extra["stage"] = STAGES[stg]
        elif exec_state == ExecState.WARMUP and stg not in (-1, 0, 255):
            extra["stage"] = f"Preparing (stage {stg})"
    if pct is not None and exec_state in (ExecState.RUNNING, ExecState.PAUSED, ExecState.WARMUP, ExecState.ALARM):
        extra["progress"] = max(0, min(100, pct))
    if rem_min is not None and rem_min >= 0 and exec_state in (ExecState.RUNNING, ExecState.PAUSED, ExecState.WARMUP, ExecState.ALARM):
        extra["remaining_min"] = rem_min
    if total_layers and total_layers > 0 and layer is not None and exec_state in (ExecState.RUNNING, ExecState.PAUSED, ExecState.WARMUP, ExecState.ALARM):
        extra["layer"] = f"{layer}/{total_layers}"
    nt, ntt = _as_float(state.get("nozzle_temper")), _as_float(state.get("nozzle_target_temper"))
    if nt is not None:
        extra["nozzle_temp"] = round(nt, 1)
        if ntt is not None:
            extra["nozzle_target"] = round(ntt, 1)
    bt, btt = _as_float(state.get("bed_temper")), _as_float(state.get("bed_target_temper"))
    if bt is not None:
        extra["bed_temp"] = round(bt, 1)
        if btt is not None:
            extra["bed_target"] = round(btt, 1)
    ct = _as_float(state.get("chamber_temper"))
    if ct is not None:
        extra["chamber_temp"] = round(ct, 1)

    return Sample(
        ts=ts,
        online=True,
        exec_state=exec_state,
        mode=mode,
        alarm=alarm,
        main_program=prog,
        current_program=prog,
        program_finished=program_finished,
        program_aborted=program_aborted,
        tool=tool,
        tool_name=tool_name,
        extra=extra,
    )


# -------------------------------------------------------------------- driver
class BambuMqttDriver(Driver):
    control = "bambu"
    completion_counter = True          # FINISH / FAILED are authoritative completion signals

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self._sock = None
        self._tx_lock = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._got_report = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state: dict = {}
        self._pending_terminal: Optional[str] = None
        self._error: Optional[str] = None
        self._last_rx = 0.0
        self._last_tx = 0.0
        self._msg_count = 0

    def _port(self) -> int:
        return int(self.cfg.get("port") or DEFAULT_PORT)

    def _serial(self) -> str:
        s = str(self.cfg.get("serial") or "").strip().upper()
        if not s:
            raise DriverError("Bambu: serial number is required (touchscreen: Settings > Device)")
        return s

    def _access_code(self) -> str:
        c = str(self.cfg.get("access_code") or self.cfg.get("password") or "").strip()
        if not c:
            raise DriverError("Bambu: LAN access code is required (touchscreen: Settings > Network)")
        return c

    def _timeout(self) -> float:
        return float(self.cfg.get("timeout_s", 8.0))

    def _keepalive(self) -> int:
        return max(10, int(self.cfg.get("keepalive_s", KEEPALIVE_S)))

    # ---- low-level socket I/O
    def _send(self, data: bytes) -> None:
        with self._tx_lock:
            if self._sock is None:
                raise DriverError("Bambu MQTT: not connected")
            try:
                self._sock.sendall(data)
                self._last_tx = time.monotonic()
            except OSError as e:
                raise DriverError(f"Bambu MQTT: send failed: {e}") from e

    def _recv_exact(self, n: int, deadline: Optional[float] = None) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            if self._stop.is_set():
                raise DriverError("Bambu MQTT: stopped")
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise DriverError("Bambu MQTT: timed out waiting for broker")
                self._sock.settimeout(min(1.0, left))
            try:
                chunk = self._sock.recv(n - len(buf))
            except (socket.timeout, TimeoutError, ssl.SSLWantReadError):
                if deadline is not None:
                    continue
                if not buf:
                    raise                   # caller handles idle timeout between packets
                continue
            except OSError as e:
                raise DriverError(f"Bambu MQTT: connection lost: {e}") from e
            if not chunk:
                raise DriverError("Bambu MQTT: broker closed the connection")
            buf += chunk
        return bytes(buf)

    def _read_packet(self, deadline: Optional[float] = None) -> tuple[int, int, bytes]:
        hdr = self._recv_exact(1, deadline)[0]
        # Once the header byte arrived, finish reading the full packet with a bounded deadline
        pkt_deadline = deadline if deadline is not None else (time.monotonic() + max(10.0, self._timeout()))
        mul, rem_len = 1, 0
        for _ in range(4):
            b = self._recv_exact(1, pkt_deadline)[0]
            rem_len += (b & 0x7F) * mul
            if not (b & 0x80):
                break
            mul *= 128
        else:
            raise DriverError("Bambu MQTT: malformed remaining length")
        if rem_len > 4_194_304:
            raise DriverError(f"Bambu MQTT: packet too large ({rem_len} bytes)")
        body = self._recv_exact(rem_len, pkt_deadline) if rem_len else b""
        self._last_rx = time.monotonic()
        return hdr >> 4, hdr & 0x0F, body

    # ---- connection lifecycle
    def connect(self) -> None:
        self.close()
        host, port = self.cfg["host"], self._port()
        serial = self._serial()
        access_code = self._access_code()
        timeout = self._timeout()
        keepalive = self._keepalive()
        use_tls = bool(self.cfg.get("tls", True))

        try:
            raw = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise DriverError(f"Bambu printer not reachable at {host}:{port} ({e})") from e

        try:
            if use_tls:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                sock = ctx.wrap_socket(raw, server_hostname=host)
            else:
                sock = raw
        except OSError as e:
            try:
                raw.close()
            except OSError:
                pass
            raise DriverError(f"Bambu TLS handshake failed at {host}:{port}: {e}") from e

        self._sock = sock
        self._stop.clear()
        self._got_report.clear()
        with self._lock:
            self._state = {}
            self._pending_terminal = None
            self._error = None
            self._msg_count = 0
        self._last_rx = self._last_tx = time.monotonic()

        try:
            deadline = time.monotonic() + timeout
            cid = f"cncmon-{str(self.cfg.get('id', 'bambu'))[:8]}-{int(time.time()) & 0xFFFF:04x}"
            self._send(pkt_connect(cid, MQTT_USER, access_code, keepalive=keepalive))
            ptype, _, body = self._read_packet(deadline)
            if ptype != 2 or len(body) < 2:
                raise DriverError(f"Bambu MQTT: expected CONNACK, got packet type {ptype}")
            rc = body[1]
            if rc != 0:
                raise DriverError(f"Bambu MQTT: {CONNACK_ERRORS.get(rc, f'connection refused (code {rc})')}")

            report_topic = f"device/{serial}/report"
            self._send(pkt_subscribe(1, report_topic))
            while True:
                ptype, flags, body = self._read_packet(deadline)
                if ptype == 9:                           # SUBACK
                    if len(body) >= 3 and body[2] == 0x80:
                        raise DriverError(f"Bambu MQTT: subscription to {report_topic} refused")
                    break
                if ptype == 3:                           # PUBLISH can arrive before SUBACK
                    self._handle_publish(flags, body)

            if self.cfg.get("pushall", True):
                req = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}).encode("utf-8")
                self._send(pkt_publish(f"device/{serial}/request", req))
        except Exception:
            self.close()
            raise

        self._sock.settimeout(1.0)
        self._thread = threading.Thread(target=self._reader_loop, daemon=True, name=f"bambu-mqtt-{self.cfg.get('id', 'x')}")
        self._thread.start()

        # Wait briefly for the initial status report so the first read() / Settings test has live state
        wait_s = float(self.cfg.get("initial_wait_s", min(timeout, 5.0)))
        if wait_s > 0:
            self._got_report.wait(wait_s)

    def _handle_publish(self, flags: int, body: bytes) -> None:
        _, payload, pkt_id = parse_publish(flags, body)
        if pkt_id is not None and ((flags >> 1) & 0x03) == 1:
            self._send(pkt_puback(pkt_id))
        try:
            doc = json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(doc, dict):
            return
        pr = doc.get("print")
        if not isinstance(pr, dict):
            return
        with self._lock:
            term = merge_print_state(self._state, pr)
            if term is not None:
                self._pending_terminal = term
            self._msg_count += 1
        self._got_report.set()

    def _reader_loop(self) -> None:
        keepalive = self._keepalive()
        ping_every = max(5.0, keepalive * 0.5)
        stale_after = keepalive * 1.5 + 5.0
        try:
            while not self._stop.is_set():
                try:
                    ptype, flags, body = self._read_packet(deadline=None)
                except (socket.timeout, TimeoutError, ssl.SSLWantReadError):
                    now = time.monotonic()
                    if now - self._last_rx > stale_after:
                        raise DriverError("Bambu MQTT: broker stopped responding (keepalive timeout)")
                    if now - self._last_tx >= ping_every:
                        self._send(PKT_PINGREQ)
                    continue
                if ptype == 3:
                    self._handle_publish(flags, body)
                elif ptype == 13:                        # PINGRESP
                    pass
                elif ptype == 14:                        # DISCONNECT
                    raise DriverError("Bambu MQTT: broker disconnected")
        except Exception as e:
            if not self._stop.is_set():
                with self._lock:
                    self._error = str(e)

    def close(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                with self._tx_lock:
                    if self._sock is not None:
                        self._sock.settimeout(0.5)
                        self._sock.sendall(PKT_DISCONNECT)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._sock = None
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)

    # ---- polling API
    def read(self) -> Sample:
        with self._lock:
            err = self._error
            if err:
                raise DriverError(err)
            if self._sock is None or (self._thread is not None and not self._thread.is_alive()):
                raise DriverError("Bambu MQTT: connection closed")
            state = dict(self._state)
            if "ams" in state and isinstance(state["ams"], dict):
                state["ams"] = dict(state["ams"])
            term, self._pending_terminal = self._pending_terminal, None
            got = self._got_report.is_set()

        if not got:
            return Sample(ts=time.time(), online=True, exec_state=ExecState.IDLE, mode=Mode.UNKNOWN,
                          extra={"no_report": True,
                                 "note": "connected to MQTT broker, but no status report received yet - check the Serial Number"})
        return sample_from_state(
            state,
            prepare_stages=bool(self.cfg.get("prepare_stages", True)),
            read_tool=bool(self.cfg.get("read_tool", True)),
            latched_terminal=term,
        )

    def read_alarms(self):
        with self._lock:
            if self._sock is None or self._error or not self._got_report.is_set():
                return None
            state = dict(self._state)
        return alarms_from_state(state)

    # ---- --probe
    def probe(self, out) -> None:
        host, port = self.cfg["host"], self._port()
        out.append(f"Bambu Lab local MQTT on {host}:{port} (TLS={'on' if self.cfg.get('tls', True) else 'off'}) ...")
        try:
            self.connect()
        except DriverError as e:
            out.append(f"FAILED: {e}")
            out.append("   on the printer: Settings > Network (IP + LAN Access Code) and Settings > Device (Serial Number)")
            return
        try:
            out.append(f"CONNECT OK (subscribed to device/{self._serial()}/report)")
            if not self._got_report.is_set():
                out.append("WARNING: no status report received yet - double-check the printer's Serial Number")
            s = self.read()
            out.append("monitor reads: " + repr(s))
            out.append("alarms: " + repr(self.read_alarms()))
            out.append("watching live MQTT reports for 20 s ...")
            last = None
            for _ in range(10):
                s = self.read()
                key = (s.exec_state, s.main_program, s.extra.get("stage"), s.extra.get("layer"),
                       s.extra.get("progress"), s.tool, s.program_finished, s.program_aborted)
                if key != last:
                    out.append(f"  {time.strftime('%H:%M:%S')} {s.exec_state.value} prog={s.main_program!r} "
                               f"stage={s.extra.get('stage')!r} layer={s.extra.get('layer')} "
                               f"pct={s.extra.get('progress')} tool={s.tool_name or s.tool}")
                    last = key
                time.sleep(2)
        except DriverError as e:
            out.append(f"read failed: {e}")
        finally:
            self.close()

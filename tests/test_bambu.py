"""Bambu Lab local MQTT driver: wire codec, state mapping, prepare/warm-up separation, alarms, fake broker."""
import json
import os
import socket
import socketserver
import struct
import tempfile
import threading
import time
import tomllib
import unittest

from machine_monitor import doctor
from machine_monitor.drivers import make_driver
from machine_monitor.drivers.base import DriverError
from machine_monitor.drivers.bambu_mqtt import (
    active_filament,
    alarms_from_state,
    encode_remaining_length,
    encode_string,
    format_hms_code,
    merge_print_state,
    parse_publish,
    pkt_connect,
    pkt_publish,
    pkt_subscribe,
    sample_from_state,
)
from machine_monitor.engine import Cycle, CycleEngine, EngineConfig, StateChange
from machine_monitor.model import ExecState, MachineState, Mode
from machine_monitor.settings import SettingsService


def _read_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf += chunk
    return bytes(buf)


def _read_mqtt_packet(sock):
    hdr = _read_exact(sock, 1)[0]
    mul, rem = 1, 0
    for _ in range(4):
        b = _read_exact(sock, 1)[0]
        rem += (b & 0x7F) * mul
        if not (b & 0x80):
            break
        mul *= 128
    body = _read_exact(sock, rem) if rem else b""
    return hdr >> 4, hdr & 0x0F, body


def _read_str(buf, pos):
    n = struct.unpack("!H", buf[pos:pos + 2])[0]
    return buf[pos + 2:pos + 2 + n].decode("utf-8"), pos + 2 + n


def _make_publish_qos(topic: str, payload: bytes, qos: int = 0, pkt_id: int = 1) -> bytes:
    body = encode_string(topic) + (struct.pack("!H", pkt_id) if qos else b"") + payload
    flags = (qos & 0x03) << 1
    return bytes([0x30 | flags]) + encode_remaining_length(len(body)) + body


class FakeBambuBroker:
    """Minimal MQTT 3.1.1 broker over plain TCP for testing BambuMqttDriver end to end."""

    def __init__(self, expected_code="12345678", initial_report=None):
        self.expected_code = expected_code
        self.initial_report = initial_report
        self.connect_creds = []
        self.subscriptions = []
        self.requests = []
        self.pubacks = []
        self._clients = []
        self._lock = threading.Lock()
        broker = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                sock = self.request
                sock.settimeout(5.0)
                try:
                    ptype, _, body = _read_mqtt_packet(sock)
                    if ptype != 1:
                        return
                    proto, pos = _read_str(body, 0)
                    _level, _flags, _ka = struct.unpack("!BBH", body[pos:pos + 4])
                    pos += 4
                    _cid, pos = _read_str(body, pos)
                    user, pos = _read_str(body, pos)
                    pw, pos = _read_str(body, pos)
                    broker.connect_creds.append((proto, user, pw))
                    if user != "bblp" or pw != broker.expected_code:
                        sock.sendall(bytes([0x20, 2, 0, 4]))     # CONNACK bad user/pass
                        return
                    sock.sendall(bytes([0x20, 2, 0, 0]))         # CONNACK accepted
                    with broker._lock:
                        broker._clients.append(sock)
                    while True:
                        try:
                            ptype, flags, body = _read_mqtt_packet(sock)
                        except (socket.timeout, TimeoutError):
                            continue
                        except (EOFError, OSError):
                            break
                        if ptype == 8:                           # SUBSCRIBE
                            pid = struct.unpack("!H", body[:2])[0]
                            topic, _ = _read_str(body, 2)
                            broker.subscriptions.append(topic)
                            sock.sendall(struct.pack("!BBHB", 0x90, 3, pid, 0))
                        elif ptype == 3:                         # PUBLISH (pushall request)
                            topic, payload, _ = parse_publish(flags, body)
                            broker.requests.append((topic, json.loads(payload.decode())))
                            if broker.initial_report is not None:
                                rep_topic = topic.replace("/request", "/report")
                                sock.sendall(pkt_publish(rep_topic, json.dumps(broker.initial_report).encode()))
                        elif ptype == 4:                         # PUBACK
                            broker.pubacks.append(struct.unpack("!H", body[:2])[0])
                        elif ptype == 12:                        # PINGREQ
                            sock.sendall(b"\xD0\x00")
                        elif ptype == 14:                        # DISCONNECT
                            break
                finally:
                    with broker._lock:
                        if sock in broker._clients:
                            broker._clients.remove(sock)

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def push(self, serial: str, report: dict, qos: int = 0, pkt_id: int = 7):
        pkt = _make_publish_qos(f"device/{serial}/report", json.dumps(report).encode(), qos=qos, pkt_id=pkt_id)
        with self._lock:
            for c in list(self._clients):
                try:
                    c.sendall(pkt)
                except OSError:
                    pass

    def close(self):
        with self._lock:
            for c in list(self._clients):
                try:
                    c.close()
                except OSError:
                    pass
        self.srv.shutdown()
        self.srv.server_close()


class TestBambuCodecAndParsing(unittest.TestCase):
    def test_mqtt_codec(self):
        self.assertEqual(encode_remaining_length(0), b"\x00")
        self.assertEqual(encode_remaining_length(127), b"\x7f")
        self.assertEqual(encode_remaining_length(128), b"\x80\x01")
        self.assertEqual(encode_remaining_length(16384), b"\x80\x80\x01")
        p = pkt_connect("cid1", "bblp", "secret12")
        self.assertEqual(p[0], 0x10)
        s = pkt_subscribe(1, "device/SER1/report")
        self.assertEqual(s[0], 0x82)
        pub = pkt_publish("device/SER1/report", b'{"print":{}}')
        topic, payload, pid = parse_publish(pub[0] & 0x0F, pub[2:])
        self.assertEqual((topic, payload, pid), ("device/SER1/report", b'{"print":{}}', None))
        pub1 = _make_publish_qos("device/SER1/report", b"{}", qos=1, pkt_id=42)
        topic1, payload1, pid1 = parse_publish(pub1[0] & 0x0F, pub1[2:])
        self.assertEqual((topic1, payload1, pid1), ("device/SER1/report", b"{}", 42))

    def test_state_merge_and_ams_preservation(self):
        st = {}
        self.assertIsNone(merge_print_state(st, {
            "gcode_state": "RUNNING", "layer_num": 5, "total_layer_num": 50, "subtask_name": "Bracket",
            "ams": {"tray_now": "1", "ams": [{"id": "0", "humidity": "3", "tray": [
                {"id": "0", "tray_type": "PLA", "tray_sub_brands": "PLA Basic"},
                {"id": "1", "tray_type": "PETG", "tray_sub_brands": "PETG HF"},
            ]}]},
        }))
        # Partial AMS delta updates humidity only -> tray metadata must survive
        merge_print_state(st, {"ams": {"ams": [{"id": "0", "humidity": "4"}]}})
        self.assertEqual(active_filament(st), ("A1-2", "PETG HF"))
        # Switch to external spool
        merge_print_state(st, {"ams": {"tray_now": "254"}, "vt_tray": {"tray_type": "TPU"}})
        self.assertEqual(active_filament(st), ("EXT", "External (TPU)"))
        # Empty / unloaded
        merge_print_state(st, {"ams": {"tray_now": "255"}})
        self.assertEqual(active_filament(st), (None, None))
        # Terminal edge returned only on transition
        self.assertEqual(merge_print_state(st, {"gcode_state": "FINISH"}), "FINISH")
        self.assertIsNone(merge_print_state(st, {"gcode_state": "FINISH"}))
        # Starting a fresh print clears stale layer_num if omitted
        merge_print_state(st, {"gcode_state": "PREPARE", "stg_cur": 2})
        self.assertEqual(st["layer_num"], 0)

    def test_sample_mapping_prepare_running_pause_alarm(self):
        # PREPARE -> WARMUP
        s = sample_from_state({"gcode_state": "PREPARE", "stg_cur": 2, "subtask_name": "PartA",
                               "nozzle_temper": 140.2, "nozzle_target_temper": 220, "bed_temper": 60.0})
        self.assertEqual(s.exec_state, ExecState.WARMUP)
        self.assertEqual(s.main_program, "PartA")
        self.assertEqual(s.extra["stage"], "Heatbed preheating")
        self.assertEqual(s.extra["nozzle_temp"], 140.2)

        # RUNNING before layer 1 in bed leveling -> WARMUP when prepare_stages=True
        prep_run = {"gcode_state": "RUNNING", "stg_cur": 1, "layer_num": 0, "total_layer_num": 120,
                    "subtask_name": "PartA"}
        self.assertEqual(sample_from_state(prep_run, prepare_stages=True).exec_state, ExecState.WARMUP)
        self.assertEqual(sample_from_state(prep_run, prepare_stages=False).exec_state, ExecState.RUNNING)

        # Observed on real X1C: stg_cur=54 ("Waiting for heatbed temp"), brief stg_cur=0, or unknown future
        # stage ID while still at layer 0/127 must all stay WARMUP so a cycle never opens before layer 1.
        s54 = sample_from_state({"gcode_state": "RUNNING", "stg_cur": 54, "layer_num": 0, "total_layer_num": 127,
                                 "subtask_name": "Body1"})
        self.assertEqual(s54.exec_state, ExecState.WARMUP)
        self.assertEqual(s54.extra["stage"], "Waiting for heatbed temp")
        s0_pre = sample_from_state({"gcode_state": "RUNNING", "stg_cur": 0, "layer_num": 0, "total_layer_num": 127,
                                    "subtask_name": "Body1"})
        self.assertEqual(s0_pre.exec_state, ExecState.WARMUP)
        s_future = sample_from_state({"gcode_state": "RUNNING", "stg_cur": 77, "layer_num": 0, "total_layer_num": 0,
                                      "subtask_name": "Body1"})
        self.assertEqual(s_future.exec_state, ExecState.WARMUP)
        self.assertEqual(s_future.extra["stage"], "Preparing (stage 77)")
        # Minimal RUNNING report with no layer counts and stg_cur=0 still counts as RUNNING
        s_min = sample_from_state({"gcode_state": "RUNNING", "stg_cur": 0, "subtask_name": "Body1"})
        self.assertEqual(s_min.exec_state, ExecState.RUNNING)

        # RUNNING at layer 1 -> RUNNING
        s = sample_from_state({"gcode_state": "RUNNING", "stg_cur": 0, "layer_num": 1, "total_layer_num": 120,
                               "mc_percent": 3, "mc_remaining_time": 45, "subtask_name": "PartA"})
        self.assertEqual(s.exec_state, ExecState.RUNNING)
        self.assertEqual(s.mode, Mode.AUTO)
        self.assertEqual(s.extra["layer"], "1/120")
        self.assertEqual(s.extra["progress"], 3)
        self.assertEqual(s.extra["remaining_min"], 45)

        # Mid-print filament change at layer 12 stays RUNNING inside the cycle
        s = sample_from_state({"gcode_state": "RUNNING", "stg_cur": 4, "layer_num": 12, "total_layer_num": 120,
                               "subtask_name": "PartA"})
        self.assertEqual(s.exec_state, ExecState.RUNNING)

        # User pause vs hardware fault pause
        s = sample_from_state({"gcode_state": "PAUSE", "stg_cur": 16, "subtask_name": "PartA"})
        self.assertEqual(s.exec_state, ExecState.PAUSED)
        self.assertFalse(s.alarm)
        s = sample_from_state({"gcode_state": "PAUSE", "stg_cur": 20, "subtask_name": "PartA"})
        self.assertEqual(s.exec_state, ExecState.ALARM)
        self.assertTrue(s.alarm)

        # FINISH & FAILED
        s = sample_from_state({"gcode_state": "FINISH", "subtask_name": "PartA"})
        self.assertEqual(s.exec_state, ExecState.IDLE)
        self.assertTrue(s.program_finished)
        self.assertFalse(s.program_aborted)
        s = sample_from_state({"gcode_state": "FAILED", "subtask_name": "PartA"})
        self.assertEqual(s.exec_state, ExecState.IDLE)
        self.assertTrue(s.program_aborted)
        self.assertFalse(s.program_finished)

    def test_hms_and_print_error_alarms(self):
        self.assertEqual(format_hms_code(0x0C000100, 0x00010004), "HMS_0C00-0100-0001-0004")
        alarms = alarms_from_state({
            "hms": [
                {"attr": 0x0C000100, "code": 0x00010004},
                {"attr": 0x09999999, "code": 0x00019999},   # unknown code -> generic fallback
                {"attr": 0, "code": 0},
            ],
            "print_error": 0x0300400C,
        })
        self.assertEqual(len(alarms), 3)
        self.assertEqual(alarms[0]["code"], "HMS_0C00-0100-0001-0004")
        # no description table is shipped (Bambu's text): the code with a generic text
        self.assertEqual(alarms[0], {"code": "HMS_0C00-0100-0001-0004", "text": "Bambu HMS alert"})
        self.assertEqual(alarms[1], {"code": "HMS_0999-9999-0001-9999", "text": "Bambu HMS alert"})
        self.assertEqual(alarms[2]["code"], "0300-400C")
        self.assertIn("0300-400C", alarms[2]["text"])
        self.assertEqual(alarms_from_state({"hms": [], "print_error": 0}), [])


class TestBambuEngineIntegration(unittest.TestCase):
    def test_prepare_excluded_from_cycle_and_finish_vs_abort(self):
        eng = CycleEngine("x1c", EngineConfig(state_debounce_s=2, end_grace_s=5, min_run_s=3),
                          has_completion_signal=True)
        cycles, states = [], []
        t = 1000.0

        def step(st_dict, secs):
            nonlocal t
            for _ in range(secs):
                for ev in eng.update(sample_from_state(st_dict, ts=t)):
                    if isinstance(ev, Cycle):
                        cycles.append(ev)
                    elif isinstance(ev, StateChange):
                        states.append(ev)
                t += 1.0

        step({"gcode_state": "IDLE"}, 5)
        # PREPARE + pre-print bed leveling (30 s total): should be WARMUP, NOT part of cycle
        step({"gcode_state": "PREPARE", "stg_cur": 2, "subtask_name": "Benchy"}, 10)
        step({"gcode_state": "RUNNING", "stg_cur": 1, "layer_num": 0, "total_layer_num": 100, "subtask_name": "Benchy"}, 20)
        self.assertIsNone(eng.cycle)
        # Actual print: 40 s run + 10 s pause + 20 s run
        step({"gcode_state": "RUNNING", "stg_cur": 0, "layer_num": 1, "total_layer_num": 100, "subtask_name": "Benchy"}, 40)
        self.assertIsNotNone(eng.cycle)
        step({"gcode_state": "PAUSE", "stg_cur": 16, "layer_num": 50, "total_layer_num": 100, "subtask_name": "Benchy"}, 10)
        step({"gcode_state": "RUNNING", "stg_cur": 0, "layer_num": 51, "total_layer_num": 100, "subtask_name": "Benchy"}, 20)
        # Stays in FINISH for 15 s -> exactly 1 COMPLETED cycle
        step({"gcode_state": "FINISH", "layer_num": 100, "total_layer_num": 100, "subtask_name": "Benchy"}, 15)
        self.assertEqual(len(cycles), 1)
        c = cycles[0]
        self.assertEqual((c.program, c.result, c.end_reason, c.parts), ("Benchy", "COMPLETED", "FINISHED", 1))
        self.assertAlmostEqual(c.run_s, 60.0, delta=1.5)
        self.assertAlmostEqual(c.pause_s, 10.0, delta=1.5)
        self.assertAlmostEqual(c.duration_s, 70.0, delta=1.5)       # 30 s prepare was excluded
        self.assertIn(MachineState.WARMUP, [s.state for s in states])

        # Second print cancelled during printing -> ABORTED
        step({"gcode_state": "PREPARE", "stg_cur": 7, "subtask_name": "Case"}, 5)
        step({"gcode_state": "RUNNING", "stg_cur": 0, "layer_num": 1, "total_layer_num": 80, "subtask_name": "Case"}, 15)
        step({"gcode_state": "FAILED", "subtask_name": "Case"}, 5)
        self.assertEqual(len(cycles), 2)
        self.assertEqual((cycles[1].program, cycles[1].result, cycles[1].end_reason, cycles[1].parts),
                         ("Case", "ABORTED", "CANCELLED", 0))

        # Third print cancelled during PREPARE before layer 1 -> no cycle recorded
        step({"gcode_state": "PREPARE", "stg_cur": 1, "subtask_name": "Draft"}, 10)
        step({"gcode_state": "FAILED", "subtask_name": "Draft"}, 5)
        self.assertEqual(len(cycles), 2)


class TestBambuLiveFakeBroker(unittest.TestCase):
    def test_connect_read_qos1_latch_and_alarms(self):
        init = {"print": {
            "gcode_state": "PREPARE", "stg_cur": 2, "subtask_name": "Mount",
            "nozzle_temper": 120.5, "bed_temper": 55.0, "hms": [], "print_error": 0,
            "ams": {"tray_now": "0", "ams": [{"id": "0", "tray": [{"id": "0", "tray_sub_brands": "PLA Matte"}]}]},
        }}
        broker = FakeBambuBroker(expected_code="12345678", initial_report=init)
        try:
            d = make_driver({
                "id": "x1c", "control": "bambu", "host": "127.0.0.1", "port": broker.port,
                "serial": "00m09a123456789", "access_code": "12345678", "tls": False,
                "timeout_s": 3, "initial_wait_s": 2,
            })
            d.connect()
            self.assertEqual(broker.connect_creds, [("MQTT", "bblp", "12345678")])
            self.assertEqual(broker.subscriptions, ["device/00M09A123456789/report"])
            self.assertEqual(broker.requests[0][0], "device/00M09A123456789/request")
            self.assertEqual(broker.requests[0][1]["pushing"]["command"], "pushall")

            s = d.read()
            self.assertEqual((s.exec_state, s.main_program, s.tool, s.tool_name),
                             (ExecState.WARMUP, "Mount", "A1-1", "PLA Matte"))
            self.assertEqual(d.read_alarms(), [])

            # Push QoS 1 delta -> driver must send PUBACK and update state + alarms
            broker.push("00M09A123456789", {"print": {
                "gcode_state": "RUNNING", "stg_cur": 0, "layer_num": 4, "total_layer_num": 40,
                "mc_percent": 10, "hms": [{"attr": 0x05000500, "code": 0x00020001}],
            }}, qos=1, pkt_id=99)
            time.sleep(0.15)
            self.assertIn(99, broker.pubacks)
            s = d.read()
            self.assertEqual((s.exec_state, s.extra["layer"], s.extra["progress"]), (ExecState.RUNNING, "4/40", 10))
            self.assertEqual(d.read_alarms()[0]["code"], "HMS_0500-0500-0002-0001")

            # Brief FINISH immediately followed by IDLE before next poll -> latched!
            broker.push("00M09A123456789", {"print": {"gcode_state": "FINISH"}})
            broker.push("00M09A123456789", {"print": {"gcode_state": "IDLE"}})
            time.sleep(0.15)
            s = d.read()
            self.assertEqual(s.exec_state, ExecState.IDLE)
            self.assertTrue(s.program_finished)
            # Consumed on next read
            self.assertFalse(d.read().program_finished)
            d.close()
        finally:
            broker.close()

    def test_bad_access_code_and_missing_fields(self):
        broker = FakeBambuBroker(expected_code="12345678")
        try:
            d = make_driver({
                "id": "x1c", "control": "bambu", "host": "127.0.0.1", "port": broker.port,
                "serial": "00M09A123456789", "access_code": "wrong999", "tls": False, "timeout_s": 2,
            })
            with self.assertRaisesRegex(DriverError, "LAN Access Code"):
                d.connect()
        finally:
            broker.close()

        with self.assertRaisesRegex(DriverError, "serial number"):
            make_driver({"id": "x1c", "control": "bambu", "host": "127.0.0.1", "access_code": "12345678"}).connect()
        with self.assertRaisesRegex(DriverError, "access code"):
            make_driver({"id": "x1c", "control": "bambu", "host": "127.0.0.1", "serial": "ABC"}).connect()

    def test_settings_and_doctor_support_bambu(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "config.toml")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('[server]\nport = 1\n')
            svc = SettingsService(cfg, os.path.join(td, "data"), None)
            svc.save({
                "id": "x1c", "new": True, "control": "bambu",
                "values": {"name": "Bambu X1C", "host": "127.0.0.1", "serial": "00M09A123456789",
                           "access_code": "12345678", "prepare_stages": True},
            })
            with open(cfg, encoding="utf-8") as f:
                raw = tomllib.loads(f.read())["machine"][0]
            self.assertEqual((raw["control"], raw["serial"], raw["access_code"]),
                             ("bambu", "00M09A123456789", "12345678"))
            ui = svc.machines()["machines"][0]["values"]
            self.assertEqual(ui["access_code"], {"set": True})       # secret never sent back to browser
            rep = doctor.run(td, cfg, connect=False)
            self.assertTrue(rep.ok)

            # Settings connection test: works when a report arrives, reports failure when serial gets no report
            broker = FakeBambuBroker(expected_code="12345678", initial_report={"print": {
                "gcode_state": "IDLE", "nozzle_temper": 28.0, "bed_temper": 25.0,
            }})
            try:
                res = svc.test({
                    "id": "x1c", "new": True, "control": "bambu",
                    "values": {"name": "X1C", "host": "127.0.0.1", "port": broker.port,
                               "serial": "00M09A123456789", "access_code": "12345678"},
                }, defaults={"tls": False, "initial_wait_s": 1.0})
                self.assertTrue(res["ok"], res["lines"])
                self.assertTrue(any("nozzle 28.0" in ln for ln in res["lines"]))
            finally:
                broker.close()

            silent = FakeBambuBroker(expected_code="12345678", initial_report=None)
            try:
                res = svc.test({
                    "id": "x1c", "new": True, "control": "bambu",
                    "values": {"name": "X1C", "host": "127.0.0.1", "port": silent.port,
                               "serial": "WRONG_SERIAL", "access_code": "12345678"},
                }, defaults={"tls": False, "initial_wait_s": 0.3})
                self.assertFalse(res["ok"])
                self.assertTrue(any("Serial Number" in ln for ln in res["lines"]))
            finally:
                silent.close()


if __name__ == "__main__":
    unittest.main()

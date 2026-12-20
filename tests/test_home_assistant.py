"""Home Assistant integration tests: MQTT 3.1.1 codec, fake broker lifecycle, schema, throttling, API & doctor."""
from __future__ import annotations

import json
import socketserver
import struct
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from machine_monitor import doctor
from machine_monitor.admin import Admin
from machine_monitor.home_assistant import (
    STATE_OPTIONS,
    HomeAssistantBridge,
    build_ha_snapshot,
    discovery_configs,
)
from machine_monitor.mqtt_client import (
    MqttClient,
    encode_remaining_length,
    parse_publish,
    pkt_connect,
    pkt_publish,
    pkt_subscribe,
)
from machine_monitor.store import Store
from machine_monitor.web import serve


# -------------------------------------------------------------------- fake MQTT broker
def _read_exact(rfile, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = rfile.read(n - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf.extend(chunk)
    return bytes(buf)


def _read_packet(rfile):
    first = _read_exact(rfile, 1)[0]
    ptype = (first >> 4) & 0x0F
    flags = first & 0x0F
    mult = 1
    length = 0
    for _ in range(4):
        b = _read_exact(rfile, 1)[0]
        length += (b & 0x7F) * mult
        if not (b & 0x80):
            break
        mult *= 128
    body = _read_exact(rfile, length) if length else b""
    return ptype, flags, body


def _decode_str(body: bytes, pos: int) -> tuple[str, int]:
    ln = struct.unpack("!H", body[pos:pos + 2])[0]
    return body[pos + 2:pos + 2 + ln].decode("utf-8"), pos + 2 + ln


def _decode_connect(body: bytes) -> dict:
    proto, pos = _decode_str(body, 0)
    level = body[pos]
    flags = body[pos + 1]
    keepalive = struct.unpack("!H", body[pos + 2:pos + 4])[0]
    pos += 4
    cid, pos = _decode_str(body, pos)
    will_topic = will_payload = None
    if flags & 0x04:
        will_topic, pos = _decode_str(body, pos)
        wlen = struct.unpack("!H", body[pos:pos + 2])[0]
        will_payload = body[pos + 2:pos + 2 + wlen]
        pos += 2 + wlen
    user = pw = None
    if flags & 0x80:
        user, pos = _decode_str(body, pos)
    if flags & 0x40:
        pw, pos = _decode_str(body, pos)
    return {
        "proto": proto,
        "level": level,
        "flags": flags,
        "keepalive": keepalive,
        "client_id": cid,
        "will_topic": will_topic,
        "will_payload": will_payload,
        "will_retain": bool(flags & 0x20),
        "will_qos": (flags >> 3) & 0x03,
        "username": user,
        "password": pw,
    }


class FakeBrokerHandler(socketserver.StreamRequestHandler):
    def handle(self):
        srv = self.server
        lock = srv.state_lock
        try:
            while True:
                ptype, flags, body = _read_packet(self.rfile)
                if ptype == 1:  # CONNECT
                    info = _decode_connect(body)
                    with lock:
                        srv.connects.append(info)
                        srv.clients.append(self.wfile)
                        rc = srv.connack_rc
                    self.wfile.write(bytes([0x20, 0x02, 0x00, rc]))
                    self.wfile.flush()
                    if rc != 0:
                        return
                elif ptype == 3:  # PUBLISH
                    topic, payload, pkt_id = parse_publish(flags, body)
                    with lock:
                        srv.publishes.append((topic, payload, bool(flags & 0x01)))
                        srv.retained[topic] = payload
                    if pkt_id is not None:
                        self.wfile.write(struct.pack("!BBH", 0x40, 2, pkt_id))
                        self.wfile.flush()
                elif ptype == 8:  # SUBSCRIBE
                    pid = struct.unpack("!H", body[:2])[0]
                    topic, _ = _decode_str(body, 2)
                    with lock:
                        srv.subscribes.append(topic)
                    self.wfile.write(struct.pack("!BBHB", 0x90, 3, pid, 0))
                    self.wfile.flush()
                elif ptype == 12:  # PINGREQ
                    self.wfile.write(b"\xD0\x00")
                    self.wfile.flush()
                elif ptype == 14:  # DISCONNECT
                    with lock:
                        srv.disconnects += 1
                    return
        except (EOFError, OSError):
            return
        finally:
            with lock:
                if self.wfile in srv.clients:
                    srv.clients.remove(self.wfile)


class FakeBroker(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, connack_rc: int = 0):
        super().__init__(("127.0.0.1", 0), FakeBrokerHandler)
        self.state_lock = threading.Lock()
        self.connack_rc = connack_rc
        self.connects: list[dict] = []
        self.publishes: list[tuple[str, bytes, bool]] = []
        self.retained: dict[str, bytes] = {}
        self.subscribes: list[str] = []
        self.disconnects = 0
        self.clients: list = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def send_publish(self, topic: str, payload: bytes):
        pkt = pkt_publish(topic, payload, qos=0, retain=False)
        with self.state_lock:
            for wf in list(self.clients):
                wf.write(pkt)
                wf.flush()

    def close(self):
        self.shutdown()
        self.server_close()


def _wait_for(pred, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


# -------------------------------------------------------------------- 1. MQTT wire codec
def test_encode_remaining_length():
    assert encode_remaining_length(0) == b"\x00"
    assert encode_remaining_length(127) == b"\x7F"
    assert encode_remaining_length(128) == b"\x80\x01"
    assert encode_remaining_length(16383) == b"\xFF\x7F"
    assert encode_remaining_length(16384) == b"\x80\x80\x01"
    with pytest.raises(ValueError):
        encode_remaining_length(-1)
    with pytest.raises(ValueError):
        encode_remaining_length(268_435_456)


def test_pkt_connect_variants():
    # anonymous, no will
    p = pkt_connect("cid1")
    assert p[0] == 0x10
    d = _decode_connect(p[2:])
    assert d["flags"] == 0x02 and d["username"] is None and d["password"] is None and d["will_topic"] is None

    # username only (no password flag)
    p = pkt_connect("cid2", username="alice")
    d = _decode_connect(p[2:])
    assert d["flags"] == 0x82 and d["username"] == "alice" and d["password"] is None

    # password without username is ignored per MQTT 3.1.1 §3.1.2.9
    p = pkt_connect("cid3", username="", password="secret")
    d = _decode_connect(p[2:])
    assert d["flags"] == 0x02 and d["username"] is None and d["password"] is None

    # user + password + LWT retain QoS 1
    p = pkt_connect("cid4", username="bob", password="pw", will_topic="cnc/status",
                    will_payload=b"offline", will_qos=1, will_retain=True)
    d = _decode_connect(p[2:])
    assert d["username"] == "bob" and d["password"] == "pw"
    assert d["will_topic"] == "cnc/status" and d["will_payload"] == b"offline"
    assert d["will_retain"] is True and d["will_qos"] == 1


def test_pkt_publish_and_subscribe_and_parse():
    p0 = pkt_publish("a/b", b"hi", qos=0, retain=True)
    assert p0[0] == 0x31
    assert parse_publish(p0[0] & 0x0F, p0[2:]) == ("a/b", b"hi", None)

    p1 = pkt_publish("a/b", b"yo", qos=1, retain=False, pkt_id=7)
    assert p1[0] == 0x32
    assert parse_publish(p1[0] & 0x0F, p1[2:]) == ("a/b", b"yo", 7)

    sub = pkt_subscribe(3, "homeassistant/status", qos=0)
    assert sub[0] == 0x82
    assert struct.unpack("!H", sub[2:4])[0] == 3


# -------------------------------------------------------------------- helper store
def _seed_store(tmp_path, now: float):
    st = Store(str(tmp_path / "m.db"))
    st.register_machine("m1", "Puma 2600", "fanuc")
    st.register_machine("x1c", "Bambu X1C", "bambu")

    # Seed completed cycles for typical cycle time & last cycle duration
    for i in range(3):
        c = SimpleNamespace(
            machine_id="m1",
            program="O1234",
            program_path="O1234",
            program_source="control",
            start_ts=now - 1000 - i * 300,
            end_ts=now - 760 - i * 300,
            duration_s=240.0,
            run_s=230.0,
            pause_s=10.0,
            alarm_s=0.0,
            result="COMPLETED",
            end_reason="PART_COUNTER",
            parts=1,
            part_count_end=100 - i,
            subprograms=[],
            mode="AUTO",
            wait_s=0.0,
            sub_times={},
            tool_times={"101": 60.0},
            tool_info={"101": {"group": 1, "name": "ROUGH"}},
        )
        st.add_cycle(c)

    # Tool life group for m1 (parts)
    st.add_tool_life("m1", now - 60, {
        "grp": 1, "count_type": "cycles", "life": 20, "count": 5, "ntool": 1, "nfree": 0,
        "use_tool": 1, "tools": [{"num": 101, "status": 1, "life": 20, "count": 5}],
    })
    # Open alarm on m1
    st.alarm_open("m1", "EX1001", "Lubrication low", now - 30)

    # Live state segments
    st.add_state("m1", "RUNNING", now - 120, "O1234")
    st._live["m1"] = ({
        "state": "RUNNING",
        "state_since": now - 120,
        "online": True,
        "exec_state": "RUNNING",
        "mode": "AUTO",
        "alarm": False,
        "program": "O1234",
        "current_program": "O9015",
        "cycle_start": now - 120,
        "cycle_wait_s": 0.0,
        "tool": "101",
        "tool_name": "ROUGH",
        "tool_group": 1,
        "cycle_tool_times": {"101": 60},
        "extra": {},
    }, True, now)

    st.add_state("x1c", "RUNNING", now - 300, "bracket.gcode")
    st._live["x1c"] = ({
        "state": "RUNNING",
        "state_since": now - 300,
        "online": True,
        "exec_state": "RUNNING",
        "mode": "AUTO",
        "alarm": False,
        "program": "bracket.gcode",
        "cycle_start": now - 300,
        "cycle_wait_s": 0.0,
        "tool": "A1-1",
        "tool_name": "PLA Black",
        "extra": {
            "progress": 42,
            "remaining_min": 18,
            "layer": "34/80",
            "stage": "Printing",
            "nozzle_temp": 220.4,
            "nozzle_target": 220.0,
            "bed_temp": 60.1,
            "bed_target": 60.0,
            "chamber_temp": 34.8,
        },
    }, True, now)
    return st


# -------------------------------------------------------------------- 2. snapshot & schema validation
def test_snapshot_and_discovery_schema(tmp_path):
    now = time.time()
    st = _seed_store(tmp_path, now)
    snap = build_ha_snapshot(st, now=now)

    assert snap["shop"]["machines_total"] == 2
    assert snap["shop"]["machines_running"] == 2
    assert snap["shop"]["machines_offline"] == 0
    assert "generated_at" in snap

    m1 = snap["machines"]["m1"]
    assert m1["state"] == "running"
    assert m1["progress"] == 50  # 120 / 240
    assert m1["estimated_finish"] is not None
    assert m1["has_tool_life"] is True
    assert m1["tool_life_left"] == 15
    assert m1["tool_life_unit"] == "parts"
    assert m1["active_alarm"] == "EX1001 Lubrication low"
    assert m1["active_alarm_count"] == 1
    assert m1["last_cycle_s"] == 240.0
    assert m1["alarm"] is True  # open alarm row
    assert "_eta_ts" not in m1

    x1c = snap["machines"]["x1c"]
    assert x1c["progress"] == 42
    assert x1c["nozzle_temp"] == 220.4
    assert x1c["layer"] == "34/80"
    assert x1c["tool"] == "PLA Black"
    assert x1c["has_tool_life"] is False

    # Validate discovery configs strictly against HA rules
    cfgs = discovery_configs(snap, {
        "base_topic": "cnc_monitor",
        "discovery_prefix": "homeassistant",
        "dashboard_url": "http://192.168.1.20:8080",
    })
    assert "homeassistant/sensor/cnc_monitor_m1/tool_life_left/config" in cfgs
    assert "homeassistant/sensor/cnc_monitor_x1c/tool_life_left/config" not in cfgs
    assert "homeassistant/sensor/cnc_monitor_x1c/nozzle_temp/config" in cfgs
    assert "homeassistant/sensor/cnc_monitor_m1/nozzle_temp/config" not in cfgs
    assert cfgs["homeassistant/sensor/cnc_monitor_m1/state/config"]["device"]["via_device"] == "cnc_monitor_shop"
    assert cfgs["homeassistant/sensor/cnc_monitor_m1/state/config"]["device"]["configuration_url"] == "http://192.168.1.20:8080/?machine=m1"

    uids = set()
    for topic, payload in cfgs.items():
        assert payload["unique_id"] not in uids
        uids.add(payload["unique_id"])
        assert payload["availability_topic"] == "cnc_monitor/status"
        assert "device" in payload and "origin" in payload
        dc = payload.get("device_class")
        if dc == "enum":
            assert payload["options"] == STATE_OPTIONS
            assert "state_class" not in payload
            assert "unit_of_measurement" not in payload
        if dc == "timestamp":
            assert "state_class" not in payload
            assert "unit_of_measurement" not in payload


# -------------------------------------------------------------------- 3. recorder-safety / quantization / throttle
def test_sync_quantization_and_throttling(tmp_path):
    now = time.time()
    st = _seed_store(tmp_path, now)
    broker = FakeBroker()
    try:
        bridge = HomeAssistantBridge(st, str(tmp_path / "data"), active=lambda: ["m1", "x1c"])
        bridge.save({
            "enabled": False,
            "host": "127.0.0.1",
            "port": broker.port,
            "publish_interval_s": 15,
        })
        client = MqttClient("127.0.0.1", broker.port, client_id="unit-sync")
        client.connect()
        bridge._client = client

        n1 = bridge.sync(force=True, now=now)
        assert n1 > 0

        # Unchanged poll 1 s later -> 0 publishes
        assert bridge.sync(force=False, now=now + 1) == 0

        # Small ETA drift (20 s < 60 s) + slow progress drift -> suppressed within publish_interval_s
        st._live["m1"][0]["cycle_wait_s"] = 20.0
        st._live["m1"] = (st._live["m1"][0], True, now + 2)
        assert bridge.sync(force=False, now=now + 2) == 0

        # Large ETA drift (80 s >= 60 s) -> publishes immediately
        st._live["m1"][0]["cycle_wait_s"] = 80.0
        st._live["m1"] = (st._live["m1"][0], True, now + 3)
        assert bridge.sync(force=False, now=now + 3) >= 1

        # Slow change (temperature) inside interval -> deferred; past interval -> published
        st._live["x1c"][0]["extra"]["nozzle_temp"] = 221.5
        st._live["x1c"] = (st._live["x1c"][0], True, now + 4)
        assert bridge.sync(force=False, now=now + 4) == 0
        assert bridge.sync(force=False, now=now + 20) >= 1

        # Removing a machine cleans up its discovery topics with empty retained payload
        bridge.active = lambda: ["m1"]
        bridge.sync(force=False, now=now + 21)
        assert broker.retained.get("homeassistant/sensor/cnc_monitor_x1c/state/config") == b""
        assert broker.retained.get("homeassistant/sensor/cnc_monitor_x1c/nozzle_temp/config") == b""

        client.disconnect(graceful=True)
    finally:
        broker.close()


# -------------------------------------------------------------------- 4. fake broker lifecycle & birth recovery
def test_bridge_lifecycle_and_birth_recovery(tmp_path):
    now = time.time()
    st = _seed_store(tmp_path, now)
    broker = FakeBroker()
    try:
        bridge = HomeAssistantBridge(st, str(tmp_path / "data"), active=lambda: ["m1", "x1c"])
        bridge.save({
            "enabled": True,
            "host": "127.0.0.1",
            "port": broker.port,
            "username": "ha",
            "password": "pw",
        })
        bridge.start()
        assert _wait_for(lambda: broker.retained.get("cnc_monitor/status") == b"online")
        assert _wait_for(lambda: "homeassistant/status" in broker.subscribes)
        assert _wait_for(lambda: "homeassistant/sensor/cnc_monitor_m1/state/config" in broker.retained)
        assert broker.connects[0]["will_topic"] == "cnc_monitor/status"
        assert broker.connects[0]["will_payload"] == b"offline"
        assert broker.connects[0]["will_retain"] is True
        assert broker.connects[0]["username"] == "ha"
        assert broker.connects[0]["password"] == "pw"

        # Simulate Home Assistant birth message -> triggers full republish
        before_count = len(broker.publishes)
        broker.send_publish("homeassistant/status", b"online")
        assert _wait_for(lambda: len(broker.publishes) > before_count + 10)

        # Clean stop publishes offline + DISCONNECT
        bridge.stop(timeout=3.0)
        assert broker.retained.get("cnc_monitor/status") == b"offline"
        assert broker.disconnects >= 1
    finally:
        broker.close()


def test_bridge_test_method(tmp_path):
    st = Store(str(tmp_path / "m.db"))
    bridge = HomeAssistantBridge(st, str(tmp_path / "data"))

    ok_broker = FakeBroker(connack_rc=0)
    bad_broker = FakeBroker(connack_rc=4)
    try:
        r_ok = bridge.test({"host": "127.0.0.1", "port": ok_broker.port, "username": "u", "password": "p"})
        assert r_ok["ok"] is True and r_ok["result"] == "connected"
        # Saved config must remain untouched
        assert bridge.cfg["host"] == "" and bridge.cfg["enabled"] is False

        r_bad = bridge.test({"host": "127.0.0.1", "port": bad_broker.port, "username": "u", "password": "bad"})
        assert r_bad["ok"] is False and "login refused" in r_bad["result"].lower()
    finally:
        ok_broker.close()
        bad_broker.close()

    # Unreachable port
    r_unreach = bridge.test({"host": "127.0.0.1", "port": 1})
    assert r_unreach["ok"] is False


# -------------------------------------------------------------------- 5. settings validation & secret masking
def test_settings_validation_and_secret_masking(tmp_path):
    st = Store(str(tmp_path / "m.db"))
    bridge = HomeAssistantBridge(st, str(tmp_path / "data"))

    with pytest.raises(ValueError):
        bridge.save({"enabled": True, "host": ""})
    with pytest.raises(ValueError):
        bridge.save({"port": 70000})
    with pytest.raises(ValueError):
        bridge.save({"base_topic": "cnc/#"})
    with pytest.raises(ValueError):
        bridge.save({"discovery_prefix": "home assistant"})
    with pytest.raises(ValueError):
        bridge.save({"publish_interval_s": 1})

    res = bridge.save({"enabled": True, "host": "broker.local", "password": "secret"})
    assert res["settings"]["password"] == {"set": True}
    assert (tmp_path / "data" / "ha.json").exists()

    # Reload preserves password when omitted, clears with password_clear
    bridge2 = HomeAssistantBridge(st, str(tmp_path / "data"))
    assert bridge2.cfg["password"] == "secret"
    bridge2.save({"host": "broker2.local"})
    assert bridge2.cfg["password"] == "secret"
    bridge2.save({"password_clear": True})
    assert bridge2.cfg["password"] == ""


# -------------------------------------------------------------------- 6. HTTP API
def _http(url: str, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_http_api_ha_endpoints(tmp_path):
    now = time.time()
    st = _seed_store(tmp_path, now)
    adm = Admin(str(tmp_path / "data"))
    tok = adm.setup("adminpass123", "127.0.0.1")
    settings_stub = SimpleNamespace(admin=adm, cfg_path=str(tmp_path / "config.toml"))
    ha = HomeAssistantBridge(st, str(tmp_path / "data"), active=lambda: ["m1", "x1c"])

    broker = FakeBroker()
    srv = serve(st, "127.0.0.1", 0, settings=settings_stub, ha=ha)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        code, snap = _http(f"{base}/api/ha")
        assert code == 200 and "shop" in snap and "m1" in snap["machines"]

        code, one = _http(f"{base}/api/ha?machine=m1")
        assert code == 200 and one["id"] == "m1" and one["program"] == "O1234"

        code, missing = _http(f"{base}/api/ha?machine=nope")
        assert code == 404

        code, _ = _http(f"{base}/api/ha/settings")
        assert code == 403

        hdr = {"X-Admin-Token": tok, "Content-Type": "application/json"}
        code, hs = _http(f"{base}/api/ha/settings", headers=hdr)
        assert code == 200 and hs["available"] is True and hs["settings"]["password"] == {"set": False}

        code, saved = _http(f"{base}/api/settings/ha",
                            data={"enabled": False, "host": "127.0.0.1", "port": broker.port, "password": "pw"},
                            headers=hdr)
        assert code == 200 and saved["settings"]["password"] == {"set": True}

        code, tested = _http(f"{base}/api/settings/ha-test",
                             data={"host": "127.0.0.1", "port": broker.port},
                             headers=hdr)
        assert code == 200 and tested["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        broker.close()


# -------------------------------------------------------------------- 7. doctor check
def test_doctor_home_assistant_check(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[server]\nport = 0\n', encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()

    # Missing ha.json -> no HA check added
    rep = doctor.run(str(tmp_path), str(cfg), connect=False)
    assert not any(c["name"] == "home assistant" for c in rep.checks)

    # Enabled reachable broker -> OK
    broker = FakeBroker()
    try:
        (data / "ha.json").write_text(json.dumps({"enabled": True, "host": "127.0.0.1", "port": broker.port}))
        rep = doctor.run(str(tmp_path), str(cfg), connect=True)
        hc = next(c for c in rep.checks if c["name"] == "home assistant")
        assert hc["status"] == "OK"

        # --no-connect skips TCP probe
        rep_nc = doctor.run(str(tmp_path), str(cfg), connect=False)
        hc_nc = next(c for c in rep_nc.checks if c["name"] == "home assistant")
        assert hc_nc["status"] == "OK" and "skipped" in hc_nc["detail"]
    finally:
        broker.close()

    # Unreachable broker -> WARN (does not fail overall report)
    (data / "ha.json").write_text(json.dumps({"enabled": True, "host": "127.0.0.1", "port": 1}))
    rep_w = doctor.run(str(tmp_path), str(cfg), connect=True)
    hc_w = next(c for c in rep_w.checks if c["name"] == "home assistant")
    assert hc_w["status"] == "WARN"

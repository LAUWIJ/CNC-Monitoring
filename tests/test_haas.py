"""Haas MDC driver against a fake control (NGC answers with "?", classic without, STX/ETB framing)."""
import socket
import socketserver
import threading

import pytest

from machine_monitor.drivers import make_driver
from machine_monitor.drivers.haas_mdc import map_mode, map_status, parse_answer, parse_q500
from machine_monitor.model import ExecState, Mode


class FakeHaas:
    """Answers Q-commands like a Haas control. answers: {"Q500": "PROGRAM, O01234, IDLE, PARTS, 380", ...}"""

    def __init__(self, answers, classic=False):
        self.answers, self.classic, self.asked, self.raw_ends = dict(answers), classic, [], set()
        fake = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                for raw in self.rfile:
                    fake.raw_ends.add(raw[-2:] if raw.endswith(b"\r\n") else raw[-1:])
                    cmd = raw.decode().strip()
                    fake.asked.append(cmd)
                    q = cmd.lstrip("?")
                    known = (cmd.startswith("?") != fake.classic) and q in fake.answers
                    text = fake.answers[q] if known else f"?, {cmd}"
                    if fake.classic:
                        self.wfile.write(b"\x02" + text.encode() + b"\x17\r\n>")
                    else:
                        self.wfile.write(b">" + text.encode() + b"\r\n")

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


BASE = {"Q100": "SERIAL NUMBER, 1234567", "Q104": "MODE, MEM", "Q201": "USING TOOL, 4", "Q402": "M30 #1, 380",
        "Q500": "PROGRAM, O01234, IDLE, PARTS, 380"}


@pytest.fixture
def ngc():
    f = FakeHaas(BASE)
    yield f
    f.close()


def drv(port, **kw):
    return make_driver({"id": "h1", "control": "haas", "host": "127.0.0.1", "port": port, "timeout_s": 2, **kw})


def test_parsers():
    assert parse_answer(b">PROGRAM, O01234, IDLE, PARTS, 380\r") == ["PROGRAM", "O01234", "IDLE", "PARTS", "380"]
    assert parse_answer(b"\x02MODE, (MEM)") == ["MODE", "(MEM)"]
    assert parse_answer(b">") is None
    assert parse_q500(["STATUS", "BUSY"]) == {"status": "BUSY"}
    assert parse_q500(["PROGRAM", "MDI", "IDLE", "PARTS", "380"]) == {"program": "MDI", "status": "IDLE", "parts": 380}
    assert map_status("BUSY") == ExecState.RUNNING and map_status("IDLE") == ExecState.IDLE
    assert map_status("ALARM ON") == ExecState.ALARM and map_status("FEED HOLD") == ExecState.PAUSED
    assert map_mode("(MEM)") == Mode.AUTO and map_mode("MDI") == Mode.MDI and map_mode("JOG") == Mode.MANUAL
    assert map_mode("") == Mode.UNKNOWN


def test_ngc_read(ngc):
    d = drv(ngc.port)
    d.connect()
    s = d.read()
    assert (s.exec_state, s.mode, s.main_program, s.part_count, s.tool) == (ExecState.IDLE, Mode.AUTO, "O01234", 380, "4")
    assert d.completion_counter is True
    ngc.answers["Q500"] = "STATUS, BUSY"              # while running Q500 names neither program nor parts
    ngc.answers["Q402"] = "M30 #1, 381"               # ... but the M30 counter is still read
    s = d.read()
    assert (s.exec_state, s.main_program, s.part_count) == (ExecState.RUNNING, "O01234", 381)
    ngc.answers["Q500"] = "PROGRAM, O01234, FEED HOLD, PARTS, 381"
    assert d.read().exec_state == ExecState.PAUSED
    ngc.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 381"
    s = d.read()
    assert s.exec_state == ExecState.ALARM and s.alarm
    ngc.answers["Q500"] = "PROGRAM, MDI, IDLE, PARTS, 381"
    assert d.read().main_program is None
    assert all(c.startswith("?") for c in ngc.asked)
    assert ngc.raw_ends == {b"\n"}                    # NGC: a plain newline, as in the Haas manual
    d.close()


def test_classic_without_question_mark():
    f = FakeHaas({**BASE, "Q104": "MODE, (MEM)"}, classic=True)
    try:
        d = drv(f.port)
        d.connect()
        assert d.prefix == ""
        s = d.read()
        assert (s.exec_state, s.mode, s.part_count) == (ExecState.IDLE, Mode.AUTO, 380)
        d.close()
    finally:
        f.close()


def test_unknown_tool_query_is_skipped():
    f = FakeHaas({k: v for k, v in BASE.items() if k not in ("Q201", "Q402")})
    try:
        d = drv(f.port)
        d.connect()
        s = d.read()
        assert s.tool is None and s.part_count == 380      # no Q402: parts from Q500
        d.close()
    finally:
        f.close()


def test_no_control_gives_clear_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(Exception, match="Setting 143"):
        drv(port).connect()


def test_haas_connection_choice_picks_the_driver():
    from machine_monitor.drivers import make_driver
    from machine_monitor.drivers.haas_mdc import HaasMdcDriver
    from machine_monitor.drivers.mtconnect import MTConnectDriver
    base = {"id": "h1", "control": "haas", "host": "192.168.1.50"}
    assert isinstance(make_driver(base), HaasMdcDriver)
    assert isinstance(make_driver({**base, "protocol": "mdc", "port": 5051}), HaasMdcDriver)
    d = make_driver({**base, "protocol": "mtconnect"})
    assert isinstance(d, MTConnectDriver) and d.cfg["port"] == 8082
    assert make_driver({**base, "protocol": "mtconnect", "port": 8083}).cfg["port"] == 8083


def test_haas_port_of_the_other_connection_is_explained():
    from machine_monitor.doctor import _target
    from machine_monitor.settings import haas_port_hint
    m = {"control": "haas", "host": "192.168.1.50"}
    assert "MTConnect" in haas_port_hint({**m, "port": 8082})
    assert haas_port_hint({**m, "port": 5051}) == "" and haas_port_hint(m) == ""
    assert "8082" in haas_port_hint({**m, "protocol": "mtconnect", "port": 5051})
    assert haas_port_hint({**m, "protocol": "mtconnect"}) == ""
    assert _target(m) == ("192.168.1.50", 5051)
    assert _target({**m, "protocol": "mtconnect"}) == ("192.168.1.50", 8082)

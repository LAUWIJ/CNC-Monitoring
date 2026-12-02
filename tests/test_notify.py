"""E-mail notifications: triggers, once-per-problem, cooldown, deny list, and a real SMTP conversation."""
import socketserver
import threading
import time

import pytest

from machine_monitor.notify import Notifier, direct_send_host
from machine_monitor.store import Store


def test_direct_send_host():
    assert direct_send_host("monitoring@company.nl") == "company-nl.mail.protection.outlook.com"
    assert direct_send_host("") == ""


def make(tmp_path, **cfg):
    st = Store(str(tmp_path / "m.db"))
    st.register_machine("m13", "CLX 450TC", "dmgmdc")
    st.register_machine("m2", "DVF Erowa", "heidenhain")
    n = Notifier(st, str(tmp_path / "data"), active=lambda: ["m13", "m2"])
    n.cfg.update({"enabled": True, "sender": "monitoring@shop.nl", "recipients": "a@shop.nl\nb@shop.nl", **cfg})
    sent = []
    n.send = lambda subj, body, cfg=None: sent.append((subj, body)) or "sent"
    return n, st, sent


def live(st, mid, state, since, **kw):
    st._live[mid] = ({"state": state, "state_since": since, "program": "AMF.mpf", "tool": "27",
                      "tool_name": "VF-12.0-UNI", **kw}, True, time.time())


def test_wait_robot_once_per_episode(tmp_path):
    n, st, sent = make(tmp_path)
    now = 100000.0
    live(st, "m13", "WAIT_ROBOT", now - 5 * 60)
    assert n.check(now) == []                          # 5 min: not yet
    live(st, "m13", "WAIT_ROBOT", now - 11 * 60)
    assert len(n.check(now)) == 1 and "waiting for the robot" in sent[0][0]
    assert n.check(now + 60) == []                     # same episode: not again
    live(st, "m13", "RUNNING", now)
    n.check(now + 120)
    live(st, "m13", "WAIT_ROBOT", now + 200 - 11 * 60 + 1000)   # a new wait
    assert len(n.check(now + 2000)) == 1


def test_switched_off_machine_not_emailed(tmp_path):
    n, st, sent = make(tmp_path)
    n.active = lambda: ["m2"]
    live(st, "m13", "OFFLINE", 0.0)
    assert n.check(100000.0) == []


def test_new_alarm_cooldown_age_deny_and_messages(tmp_path):
    n, st, sent = make(tmp_path)
    now = time.time()
    st.alarm_open("m13", "65578", "PROBE FAIL", now - 30)
    st.alarm_open("m13", "700051", "M: Safety Integrated: test stop required", now - 30)   # message: skipped
    st.alarm_open("m13", "1", "old one", now - 3600)                                       # not news
    st.alarm_open("m13", "279", "Machine guard is open !", now - 30)                       # door open: skipped
    live(st, "m13", "ALARM", now - 30)
    got = n.check(now)
    assert [s for _, s in got] == ["[CLX 450TC] alarm 65578 PROBE FAIL"]
    assert n.check(now + 60) == []                     # cooldown
    n.cfg["deny"] = "m2: PROBE FAIL"                   # other machine only: still e-mailed for m13 after cooldown
    assert n._denied("m13", "65578", "PROBE FAIL") is False
    n.cfg["deny"] = "m13: probe fail"
    assert n._denied("m13", "65578", "PROBE FAIL") is True
    n.cfg["deny"] = "M: Operating modes"               # a line that starts like "x:" but x is no machine id
    assert n._denied("m13", "700133", "M: Operating modes: set-up mode not allowed") is True


def test_save_validates_and_hides_password(tmp_path):
    n, st, _ = make(tmp_path)
    with pytest.raises(ValueError):
        n.save({"enabled": True, "sender": "", "recipients": ""})
    r = n.save({"enabled": True, "sender": "x@shop.nl", "recipients": "y@shop.nl", "password": "geheim"})
    assert r["settings"]["password"] == {"set": True} and r["settings"]["host_used"] == "shop-nl.mail.protection.outlook.com"
    assert Notifier(st, str(tmp_path / "data")).cfg["password"] == "geheim"      # kept on the monitor only


class SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        w = lambda s: self.wfile.write((s + "\r\n").encode())
        w("220 test")
        data = False
        while True:
            line = self.rfile.readline().decode().rstrip("\r\n")
            if not line and not data:
                return
            if data:
                if line == ".":
                    data = False
                    w("250 queued")
                else:
                    self.server.msg.append(line)
                continue
            cmd = line.split(" ")[0].upper()
            if cmd in ("EHLO", "HELO"):
                w("250-test")
                w("250 8BITMIME")
            elif cmd == "DATA":
                data = True
                w("354 go")
            elif cmd == "QUIT":
                w("221 bye")
                return
            else:
                self.server.cmds.append(line)
                w("250 ok")


def test_real_smtp_conversation(tmp_path):
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SMTPHandler)
    srv.msg, srv.cmds = [], []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    st = Store(str(tmp_path / "m.db"))
    n = Notifier(st, str(tmp_path / "d"))
    res = n.test({"sender": "monitoring@shop.nl", "recipients": "a@shop.nl\nb@shop.nl",
                  "smtp_host": "127.0.0.1", "smtp_port": srv.server_address[1]})
    srv.shutdown()
    assert res["result"] == "sent"
    assert "mail from:<monitoring@shop.nl>" in " ".join(srv.cmds).lower()
    assert sum("rcpt to" in c.lower() for c in srv.cmds) == 2
    assert any("Subject: [Machine Monitoring] test e-mail" in m for m in srv.msg)
    assert n.recent()[0]["result"] == "sent"


def ts(y, mo, d, h, mi):
    return time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))


def test_working_hours_window(tmp_path):
    n, st, sent = make(tmp_path, send_when="outside", work_days="0,1,2,3,4", work_start="07:00", work_end="16:30")
    fri_noon, fri_evening, sat = ts(2026, 11, 27, 12, 0), ts(2026, 11, 27, 18, 0), ts(2026, 11, 28, 10, 0)
    assert not n.allowed(fri_noon) and n.allowed(fri_evening) and n.allowed(sat)
    n.cfg["send_when"] = "inside"
    assert n.allowed(fri_noon) and not n.allowed(fri_evening) and not n.allowed(sat)
    n.cfg.update(send_when="inside", work_start="22:00", work_end="06:00")     # night shift Mon-Fri
    assert n.allowed(ts(2026, 11, 28, 3, 0))           # Sat 03:00 = Friday's night shift
    assert not n.allowed(ts(2026, 11, 29, 3, 0))       # Sun 03:00 = Saturday night: not a work day


def test_alarm_left_at_end_of_day_is_mailed_when_hours_end(tmp_path):
    n, st, sent = make(tmp_path, send_when="outside", work_start="07:00", work_end="16:30")
    a_start = ts(2026, 11, 27, 16, 20)                 # Friday, during working hours
    st.alarm_open("m13", "65578", "PROBE FAIL", a_start)
    live(st, "m13", "ALARM", a_start)
    assert n.check(ts(2026, 11, 27, 16, 25)) == []     # working hours: no e-mail
    got = n.check(ts(2026, 11, 27, 16, 31))            # hours over: the alarm is still there -> e-mail
    assert [s for _, s in got] == ["[CLX 450TC] alarm 65578 PROBE FAIL"]
    assert n.check(ts(2026, 11, 27, 22, 0)) == []      # not again


def test_wait_during_hours_mailed_when_they_end(tmp_path):
    n, st, sent = make(tmp_path, send_when="outside", work_start="07:00", work_end="16:30")
    live(st, "m13", "WAIT_ROBOT", ts(2026, 11, 27, 16, 0))
    assert n.check(ts(2026, 11, 27, 16, 15)) == []
    assert len(n.check(ts(2026, 11, 27, 16, 30))) == 1


def test_save_checks_times(tmp_path):
    n, _, _ = make(tmp_path)
    with pytest.raises(ValueError):
        n.save({"work_start": "7 uur"})
    r = n.save({"send_when": "outside", "work_days": "0,1,2,9,x,4", "work_start": "6:30"})
    assert r["settings"]["work_days"] == "0,1,2,4" and r["settings"]["work_start"] == "06:30"

    assert n.allowed(ts(2026, 11, 27, 6, 0)) and not n.allowed(ts(2026, 11, 27, 6, 45))   # Fri, starts 06:30


def test_door_open_skipped_by_default():
    from machine_monitor.notify import DEFAULTS, is_door_open
    assert DEFAULTS["skip_doors"] is True
    for t in ("Machine guard is open !", "DOOR OPEN", "Door not closed", "open door", "Deur open", "Schutztür offen"):
        assert is_door_open(t), t
    for t in ("DOOR INTERLOCK FAULT", "Door switch defect", "Open circuit encoder", "PROBE FAIL", "Tool door close timeout"):
        assert not is_door_open(t), t


def test_active_alarm_mailed_once_even_with_short_cooldown(tmp_path):
    n, st, sent = make(tmp_path)
    n.cfg["cooldown_min"] = 0
    now = time.time()
    st.alarm_open("m13", "PLC 100", "PLC Module %d(1) - Error: %", now - 5)
    live(st, "m13", "ALARM", now - 5)
    assert len(n.check(now)) == 1
    for k in range(1, 15):                              # still active a minute later, and later: no repeats
        assert n.check(now + 60 * k) == []


def test_mail_shows_current_state(tmp_path):
    n, st, sent = make(tmp_path)
    now = time.time()
    st.alarm_open("m13", "65578", "PROBE FAIL", now - 30)
    live(st, "m13", "ALARM", now - 125)
    n.check(now)
    body = sent[0][1]
    assert "State now: Alarm since " in body and "(2 min)" in body


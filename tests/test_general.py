"""Settings > General: time zone (days, weeks, daily totals), backup schedule, CSV formats, what is refused."""
import datetime
import json
import os
import threading
import time
import urllib.request
import zoneinfo

import pytest

from machine_monitor import general as G
from machine_monitor.general import Backup, General, next_time
from machine_monitor.store import Store

pytestmark = pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows follows the PC")


@pytest.fixture(autouse=True)
def own_zone():
    was = os.environ.get("TZ")
    yield
    os.environ.pop("TZ", None) if was is None else os.environ.__setitem__("TZ", was)
    time.tzset()


def at(zone, *a):
    return datetime.datetime(*a, tzinfo=zoneinfo.ZoneInfo(zone)).timestamp()


def running(st, a, b):
    st.db.execute("INSERT INTO state_segments(machine_id,state,start_ts,end_ts) VALUES('m1','RUNNING',?,?)", (a, b))
    st.db.commit()


def test_zone_moves_the_days_and_rebuilds_the_totals(tmp_path):
    g = General(str(tmp_path))
    g.save({"timezone": "Europe/Amsterdam"})
    st = g.store = Store(str(tmp_path / "m.db"))
    st.register_machine("m1", "Mill", "fanuc")
    assert st.check_zone(g.zone()) is False              # the first time: nothing to compare with
    # 20:00-22:00 in Chicago on 1 December = 03:00-05:00 on 2 December in Amsterdam
    a = at("America/Chicago", 2026, 12, 1, 20)
    running(st, a, a + 7200)
    st.refresh_daily()
    span = (a - 3 * 86400, a + 3 * 86400)
    assert list(st.daily(*span)["m1"]) == ["2026-12-02"]
    g.save({"timezone": "America/Chicago"})
    assert st.db.execute("SELECT COUNT(*) FROM daily_done").fetchone()[0] == 0 and st.daily_due.is_set()
    assert st.refresh_daily() > 0
    d = st.daily(*span)["m1"]
    assert list(d) == ["2026-12-01"] and round(d["2026-12-01"]["states"]["RUNNING"]) == 7200
    # the next start: same zone = nothing to do; another one (set on the computer) = made again
    assert st.check_zone("America/Chicago") is False
    assert st.check_zone("America/Denver") is True
    assert st.db.execute("SELECT COUNT(*) FROM daily_done").fetchone()[0] == 0


def test_other_settings_leave_the_totals_alone(tmp_path):
    g = General(str(tmp_path))
    g.store = Store(str(tmp_path / "m.db"))
    g.save({"shop_name": "  My   shop ", "time_format": "24", "start_with": "hours", "csv": "comma"})
    assert not g.store.daily_due.is_set()
    assert General(str(tmp_path)).view() == {"tz": G.device_zone(), "chosen": False, "name": "My shop", "time": "24", "start": "hours", "csv": "comma"}


def test_same_as_the_computer_is_its_zone(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "device_zone", lambda: "Europe/Paris")
    g = General(str(tmp_path))
    assert (g.view()["tz"], g.view()["chosen"]) == ("Europe/Paris", False)
    g.save({"timezone": "America/Chicago"})
    assert (g.view()["tz"], g.view()["chosen"]) == ("America/Chicago", True)
    monkeypatch.setattr(G, "device_zone", lambda: "")          # Windows: the page keeps the browser's time
    assert General(str(tmp_path / "w")).view()["tz"] == ""


def test_refused(tmp_path):
    g = General(str(tmp_path))
    for bad in ({"timezone": "Europe/Buren"}, {"timezone": "../../etc/passwd"}, {"time_format": "13"}, {"csv": "tab"},
                {"backup_time": "25:00"}, {"backup_time": "02:15\nExecStart=x"}, {"shop_name": "x" * 41}):
        with pytest.raises(ValueError):
            g.save(bad)
    assert not os.path.exists(g.path)


def test_unknown_zone_in_the_file_is_ignored(tmp_path):
    (tmp_path / "general.json").write_text('{"timezone": "Mars/Base", "csv": 5}')
    g = General(str(tmp_path))
    assert g.cfg["timezone"] == "" and g.cfg["csv"] == "auto"


def test_next_time():
    os.environ["TZ"] = "Europe/Amsterdam"
    time.tzset()
    assert next_time("02:15", at("Europe/Amsterdam", 2026, 12, 24, 1)) == at("Europe/Amsterdam", 2026, 12, 24, 2, 15)
    assert next_time("02:15", at("Europe/Amsterdam", 2026, 12, 31, 9)) == at("Europe/Amsterdam", 2027, 1, 1, 2, 15)


class Systemd:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def __call__(self, *cmd, timeout=0):
        if cmd[2] != "is-active":
            self.calls.append(cmd[2:])
        if self.fail and cmd[2] == "restart":
            self.fail = False
            return 1, "Failed to restart"
        return 0, "active"


def backup(tmp_path, **kw):
    units = tmp_path / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    (units / Backup.TIMER).write_text("[Timer]\nOnCalendar=*-*-* 02:15\n")
    return Backup(str(tmp_path), Systemd(**kw)), units / (Backup.TIMER + ".d") / "time.conf"


def test_backup_time_follows_the_shop(tmp_path):
    b, conf = backup(tmp_path)
    g = General(str(tmp_path / "data"), backup=b)
    g.save({"shop_name": "x"})
    assert not conf.exists() and not b.run.calls          # nothing about the backup changed
    g.save({"backup_time": "4:30", "timezone": "America/Chicago"})
    assert "OnCalendar=\nOnCalendar=*-*-* 04:30:00 America/Chicago\n" in conf.read_text()
    assert "TZ=America/Chicago" in (conf.parent.parent / "machine-monitor-backup.service.d" / "time.conf").read_text()
    assert b.run.calls == [("daemon-reload",), ("restart", Backup.TIMER)]
    g.save({"timezone": ""})
    assert "OnCalendar=*-*-* 04:30:00\n" in conf.read_text()
    assert not (conf.parent.parent / "machine-monitor-backup.service.d" / "time.conf").exists()


def test_backup_refused_saves_nothing(tmp_path):
    b, conf = backup(tmp_path, fail=True)
    g = General(str(tmp_path / "data"), backup=b)
    with pytest.raises(ValueError, match="could not be changed"):
        g.save({"backup_time": "05:00"})
    assert g.cfg["backup_time"] == "02:15" and not conf.exists() and not os.path.exists(g.path)


def test_backup_status(tmp_path):
    b, _ = backup(tmp_path)
    assert b.status("02:15")["last"] is None
    (tmp_path / "backups").mkdir()
    f = tmp_path / "backups" / "monitor-2026-12-20.db"
    f.write_bytes(b"x" * 100)
    s = b.status("02:15")
    assert s["bytes"] == 100 and s["late"] is False and s["on"] is True
    os.utime(f, (time.time() - 3 * 86400,) * 2)
    assert b.status("02:15")["late"] is True
    assert Backup(str(tmp_path / "other")).status("02:15") == {"available": False}


def test_web(tmp_path):
    from machine_monitor.web import serve
    st = Store(str(tmp_path / "m.db"))
    st.register_machine("m1", "Mill", "fanuc")
    now = time.time()
    st.db.execute("INSERT INTO cycles(machine_id,program,start_ts,end_ts,duration_s,run_s,pause_s,alarm_s,wait_s,result,end_reason,parts,"
                  "program_source,subprograms) VALUES('m1','O1',?,?,12.5,12.5,0,0,0,'COMPLETED','FINISHED',1,'main','[]')", (now - 60, now - 40))
    st.db.commit()
    g = General(str(tmp_path))
    g.save({"shop_name": "A</script><b>"})
    srv = serve(st, "127.0.0.1", 0, general=g)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    get = lambda p: urllib.request.urlopen(base + p).read().decode("utf-8-sig")
    try:
        page = get("/")
        view = page.split('id="shopCfg">', 1)[1].split("</script>", 1)[0]
        assert json.loads(view)["name"] == "A</script><b>"        # can't end the script early
        assert json.loads(get("/api/overview"))["view"]["name"] == "A</script><b>"
        row = lambda q: get("/api/cycles.csv" + q).splitlines()[1]
        assert ";12.5;" in row("") and ";12,5;" in row("?format=semicolon") and ",12.5," in row("?format=comma")
        with pytest.raises(urllib.error.HTTPError):
            get("/api/general")                                   # needs the admin password
    finally:
        srv.shutdown()


def test_sender_name(tmp_path, monkeypatch):
    from machine_monitor import notify
    got = []

    class Smtp:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def ehlo(self): pass
        def has_extn(self, x): return False
        def send_message(self, m): got.append(m)
    monkeypatch.setattr(notify.smtplib, "SMTP", Smtp)
    n = notify.Notifier(Store(str(tmp_path / "m.db")), str(tmp_path), shop_name=lambda: "Müller, Söhne")
    n.cfg.update(sender="monitor@shop.nl", recipients="a@shop.nl")
    assert n.test()["result"] == "sent"
    a = got[0]["From"].addresses[0]
    assert (a.display_name, a.addr_spec) == ("Müller, Söhne", "monitor@shop.nl")
    assert "Müller, Söhne" in got[0]["Subject"]

"""Settings › General: time zone, shop name, how times / running time / the CSV look, and the nightly backup.
Stored in data/general.json (not in config.toml, so a change never reconnects a machine).

Time zone: everything is recorded in universal time; the zone only decides where a day and a week start, and the times in
e-mails and the CSV. It is set for this process only (TZ + tzset), so it needs no administrator rights and the computer's
own time zone doesn't have to match. Python can't do that on Windows: there the monitor follows the PC.

Nightly backup: a systemd *user* timer (pi/machine-monitor-backup.timer), so the monitor may change it. Our time goes in a
drop-in next to it (….timer.d/time.conf), because deploy.bat puts the standard timer back with every update.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import threading
import time

log = logging.getLogger("general")

DEFAULTS = {"timezone": "", "shop_name": "", "time_format": "auto", "start_with": "pct", "csv": "auto", "backup_time": "02:15"}
CHOICES = {"time_format": ("auto", "24", "12"), "start_with": ("pct", "hours"), "csv": ("auto", "semicolon", "comma")}
MAX_NAME = 40
BACKUP_LATE_S = 2 * 86400            # warn when the newest backup is older than this
_ENV_TZ = os.environ.get("TZ")       # what this process was started with


def zones() -> list[str]:
    """The time zones to choose from; empty where the monitor can't use its own (Windows)."""
    if not hasattr(time, "tzset"):
        return []
    try:
        import zoneinfo
        z = zoneinfo.available_timezones()
    except Exception:
        return []
    areas = ("Africa/", "America/", "Antarctica/", "Asia/", "Atlantic/", "Australia/", "Europe/", "Indian/", "Pacific/")
    return sorted(x for x in z if x.startswith(areas)) + (["UTC"] if "UTC" in z else [])


def _run(*cmd, timeout=8):
    """(exit code, output). The computer's own settings, so without the TZ of this process."""
    env = {k: v for k, v in os.environ.items() if k != "TZ"}
    if hasattr(os, "getuid"):
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout or r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)


def device_zone() -> str:
    """The time zone this computer is set to ("Europe/Amsterdam"), "" when it can't be told (Windows)."""
    if _ENV_TZ and "/" in _ENV_TZ:
        return _ENV_TZ.lstrip(":")
    try:
        p = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in p:
            return re.sub(r"^(posix|right)/", "", p.split("zoneinfo/", 1)[1])
        with open("/etc/timezone", encoding="ascii") as f:
            return f.read().strip()
    except (OSError, ValueError):
        return ""


def device() -> dict:
    """What the page shows about this computer."""
    out = {"system": platform.system(), "name": "", "zone": device_zone(), "offset_min": None, "synced": None}
    try:
        with open("/proc/device-tree/model", encoding="ascii", errors="replace") as f:
            out["name"] = f.read().strip("\0 \n")
    except OSError:
        pass
    if out["zone"]:
        out["offset_min"] = offset_min(out["zone"])
    if shutil.which("timedatectl"):
        rc, t = _run("timedatectl", "show", "-p", "NTPSynchronized", "--value")
        if rc == 0 and t in ("yes", "no"):
            out["synced"] = t == "yes"
    return out


def offset_min(zone: str):
    """Minutes ahead of universal time now, None when unknown."""
    try:
        import datetime
        import zoneinfo
        return int(datetime.datetime.now(zoneinfo.ZoneInfo(zone)).utcoffset().total_seconds() // 60)
    except Exception:
        return None


class Backup:
    """The nightly backup of a Raspberry Pi (or another Linux where setup_pi.sh installed it)."""
    TIMER = "machine-monitor-backup.timer"

    def __init__(self, home: str | None = None, run=_run):
        self.home = home or os.path.expanduser("~")
        self.units = os.path.join(self.home, ".config", "systemd", "user")
        self.run = run

    def available(self) -> bool:
        return os.path.exists(os.path.join(self.units, self.TIMER))

    def status(self, at: str) -> dict:
        if not self.available():
            return {"available": False}
        files = []
        for p in glob.glob(os.path.join(self.home, "backups", "monitor-*.db")):
            try:
                st = os.stat(p)
                files.append((st.st_mtime, st.st_size))
            except OSError:
                pass
        last = max(files, default=None)
        rc, state = self.run("systemctl", "--user", "is-active", self.TIMER)
        on = None if rc == -1 or not re.fullmatch(r"\w+", state) else state == "active"
        return {"available": True, "on": on, "last": last[0] if last else None, "bytes": last[1] if last else None,
                "count": len(files), "next": next_time(at), "late": bool(last and time.time() - last[0] > BACKUP_LATE_S)}

    def set_time(self, at: str, zone: str) -> None:
        """Every night at `at`, in the shop's time zone. Puts the old schedule back when systemd doesn't accept it."""
        tz = f" {zone}" if zone else ""
        new = {self.TIMER: f"# written by the dashboard (Settings, General)\n[Timer]\nOnCalendar=\nOnCalendar=*-*-* {at}:00{tz}\n"}
        # the date in the file name is that of the shop, too
        new["machine-monitor-backup.service"] = f"[Service]\nEnvironment=TZ={zone}\n" if zone else ""
        old = {}
        for unit, text in new.items():
            old[unit] = self._read(unit)
            self._write(unit, text)
        try:
            for cmd in (("daemon-reload",), ("restart", self.TIMER)):
                rc, out = self.run("systemctl", "--user", *cmd, timeout=30)
                if rc != 0:
                    raise ValueError(f"the backup time could not be changed ({out[:200]})")
        except ValueError:
            for unit, text in old.items():
                self._write(unit, text)
            self.run("systemctl", "--user", "daemon-reload", timeout=30)
            self.run("systemctl", "--user", "restart", self.TIMER, timeout=30)
            raise

    def _file(self, unit):
        return os.path.join(self.units, unit + ".d", "time.conf")

    def _read(self, unit) -> str:
        try:
            with open(self._file(unit), encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def _write(self, unit, text) -> None:
        p = self._file(unit)
        if text:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
        elif os.path.exists(p):
            os.remove(p)


def next_time(at: str, now: float | None = None) -> float:
    """The next moment it is `at` ("02:15") in the shop's time zone."""
    now = time.time() if now is None else now
    h, m = map(int, at.split(":"))
    lt = time.localtime(now)
    for add in (0, 1):
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + add, h, m, 0, 0, 0, -1))
        if t > now:
            return t
    return t


class General:
    def __init__(self, data_dir: str, name: str = "general.json", backup: Backup | None = None):
        self.path = os.path.join(data_dir, name)
        self.lock = threading.Lock()
        self.backup = backup
        self.store = None                  # set by run.py once there is one: its daily totals follow the time zone
        self.own_zone = device_zone()      # as this process uses it: a change on the computer counts after a restart
        self.cfg = dict(DEFAULTS)
        try:
            with open(self.path, encoding="utf-8") as f:
                self.cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS and isinstance(v, str)})
        except (OSError, ValueError, AttributeError):
            pass
        if self.cfg["timezone"] and self.cfg["timezone"] not in zones():
            log.warning("time zone %s is not known here - using that of this computer", self.cfg["timezone"])
            self.cfg["timezone"] = ""

    # ------------------------------------------------------------------ time zone
    def zone(self) -> str:
        """The time zone in use: the chosen one, else this computer's ("" when that can't be told)."""
        return self.cfg["timezone"] or self.own_zone

    def apply_zone(self) -> None:
        """Makes time.localtime() and friends use the chosen time zone, in this process only."""
        if not hasattr(time, "tzset"):
            return
        tz = self.cfg["timezone"] or _ENV_TZ
        if tz:
            os.environ["TZ"] = tz
        else:
            os.environ.pop("TZ", None)
        time.tzset()
        self.own_zone = device_zone()

    # ------------------------------------------------------------------ for the dashboard
    def view(self) -> dict:
        """What every dashboard page needs (no login). tz: the shop's time zone, "" when unknown (Windows: the page then uses
        that of the browser). chosen: picked in Settings, so the page needn't ask whether that of the computer is right."""
        c = self.cfg
        return {"tz": self.zone(), "chosen": bool(c["timezone"]), "name": c["shop_name"], "time": c["time_format"], "start": c["start_with"], "csv": c["csv"]}

    def page(self) -> dict:
        z = zones()
        return {"settings": dict(self.cfg), "zones": z, "zone": self.zone(), "now": time.time(),
                "offset_min": round(-(time.altzone if time.localtime().tm_isdst > 0 else time.timezone) / 60),
                "device": device(), "backup": self.backup.status(self.cfg["backup_time"]) if self.backup else {"available": False}}

    def save(self, new: dict) -> dict:
        with self.lock:
            c = dict(self.cfg)
            for k in DEFAULTS:
                if k in new:
                    c[k] = " ".join(str(new[k] if new[k] is not None else "").split())
            if len(c["shop_name"]) > MAX_NAME:
                raise ValueError(f"the shop name can have at most {MAX_NAME} characters")
            for k, allowed in CHOICES.items():
                if c[k] not in allowed:
                    raise ValueError(f"{k}: {', '.join(allowed)}")
            if c["timezone"] and c["timezone"] not in zones():
                raise ValueError("this time zone is not known on the monitor")
            m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)(?::\d\d)?", c["backup_time"])
            if not m:
                raise ValueError("backup time: a time as HH:MM is needed")
            c["backup_time"] = f"{int(m[1]):02d}:{m[2]}"
            was = self.cfg
            moved = c["timezone"] != was["timezone"]
            if self.backup and self.backup.available() and (moved or c["backup_time"] != was["backup_time"]):
                self.backup.set_time(c["backup_time"], c["timezone"])       # first: when this fails nothing is saved
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(c, f, indent=1, ensure_ascii=False)
            os.replace(self.path + ".tmp", self.path)
            self.cfg = c
            if moved:
                if self.store is not None:
                    self.store.change_zone(self.apply_zone, self.zone())
                else:
                    self.apply_zone()
                log.info("time zone: %s", self.zone() or "that of this computer")
        return self.page()

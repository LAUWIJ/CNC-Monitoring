"""E-mail notifications (phase 1).

Sends a short e-mail when something needs a person:
  - a new alarm (everything except the "don't e-mail" list - so a new kind of problem is never missed)
  - waiting for the robot / for the operator longer than N minutes
  - a machine offline longer than N minutes
One e-mail per problem (no repeats while it lasts), and the same alarm at most once per cooldown.

Mail: Microsoft 365 "direct send" by default - port 25, STARTTLS, no login, server
<domain-with-dashes>.mail.protection.outlook.com derived from the sender's domain. 365 accepts it from the
building's own public IP and only delivers to addresses in the own domain. Any other SMTP server works too
(host/port/login in the settings).

Settings live in data/notify.json (edited on the Settings page, admin password), never in config.toml or Git.
It only reads the monitor's own live state and alarm table - it never talks to the machines.
"""
from __future__ import annotations

import json
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

log = logging.getLogger(__name__)

DEFAULTS = {
    "enabled": False,
    "sender": "",                 # e.g. monitoring@company.nl
    "recipients": "",             # one address per line
    "smtp_host": "",              # empty = 365 direct send for the sender's domain
    "smtp_port": 25,
    "starttls": True,
    "username": "",
    "password": "",
    "alarms": True,
    "skip_messages": True,        # alarm texts starting with "M:" (DMG MDC messages, not alarms)
    "skip_doors": True,           # door / guard open - the operator opened it, not news
    "deny": "",                   # one per line, "text" or "<machine-id>: text" - whole words, any case
    "wait_robot_min": 10,
    "wait_operator_min": 10,
    "offline_min": 30,
    "cooldown_min": 30,
    "alarm_max_age_min": 15,      # an alarm already older than this when first seen is not news (e.g. after a restart)
    "dashboard_url": "",          # e.g. http://<monitor-ip>:8080 - for the link in the e-mail
    "send_when": "always",        # always | outside (only outside working hours) | inside (only during them)
    "work_days": "0,1,2,3,4",     # 0 = Monday ... 6 = Sunday
    "work_start": "07:00",
    "work_end": "16:30",          # earlier than work_start = a night shift past midnight
}
NUMS = ("smtp_port", "wait_robot_min", "wait_operator_min", "offline_min", "cooldown_min", "alarm_max_age_min")
BOOLS = ("enabled", "starttls", "alarms", "skip_messages", "skip_doors")

# "door open", "Machine guard is open", "DOOR NOT CLOSED", "open door", "deur open", "Schutztür offen"
_DOOR = r"(?:doors?|guards?|deur(?:en)?|kap|t(?:ü|ue)r(?:e|en)?|schutzt(?:ü|ue)r(?:e|en)?)"
_OPEN = r"(?:open(?:ed)?|unlocked|not\s+(?:closed|locked)|niet\s+(?:dicht|gesloten)|offen|ge(?:ö|oe)ffnet|nicht\s+geschlossen)"
DOOR_RE = re.compile(rf"(?<!\w){_DOOR}(?!\w)(?:\W+\w+){{0,3}}?\W+{_OPEN}(?!\w)|(?<!\w)open(?:ed)?\s+{_DOOR}(?!\w)", re.I)


STATE_LABELS = {"RUNNING": "Running", "SETUP": "Setup / MDI", "WARMUP": "Warm-up", "PAUSED": "Paused",
                "WAITING": "Waiting for operator", "WAIT_ROBOT": "Waiting for robot", "IDLE": "Stationary",
                "ALARM": "Alarm", "OFFLINE": "Offline"}


def is_door_open(text: str) -> bool:
    return bool(DOOR_RE.search(text or ""))


def direct_send_host(sender: str) -> str:
    """monitoring@company.nl -> company-nl.mail.protection.outlook.com"""
    dom = sender.rsplit("@", 1)[-1].strip().lower() if "@" in sender else ""
    return f"{dom.replace('.', '-')}.mail.protection.outlook.com" if dom else ""


def _lines(text) -> list:
    return [" ".join(x.split()) for x in str(text or "").splitlines() if x.strip()]


class Notifier:
    CHECK_S = 15

    def __init__(self, store, data_dir: str, active=None, shop_name=None):
        self.store = store
        self.shop_name = shop_name or (lambda: "")      # Settings › General: the sender's name in the e-mail
        self.active = active          # callable -> ids of the machines being monitored (switched-off ones are skipped)
        self.path = os.path.join(data_dir, "notify.json")
        self.lock = threading.Lock()
        self.cfg = self._load()
        self._episodes = {}           # (mid, kind) -> state_since already e-mailed
        self._stop = threading.Event()
        with store.lock:
            store.db.execute("""CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, machine_id TEXT, kind TEXT, key TEXT,
                subject TEXT, recipients TEXT, result TEXT)""")
            store.db.execute("CREATE INDEX IF NOT EXISTS ix_ntf ON notifications(machine_id, key, ts)")
            store.db.commit()

    # ------------------------------------------------------------------ settings
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                return {**DEFAULTS, **json.load(f)}
        except (OSError, ValueError):
            return dict(DEFAULTS)

    def settings(self) -> dict:
        """For the Settings page: the password is never sent back, only whether one is stored."""
        with self.lock:
            c = dict(self.cfg)
        c["password"] = {"set": bool(c.get("password"))}
        c["host_used"] = c["smtp_host"] or direct_send_host(c["sender"])
        return {"settings": c, "log": self.recent()}

    def save(self, new: dict) -> dict:
        with self.lock:
            c = dict(self.cfg)
            for k in DEFAULTS:
                if k not in new or k == "password":
                    continue
                v = new[k]
                if k in NUMS:
                    try:
                        v = max(0, int(float(v)))
                    except (TypeError, ValueError):
                        raise ValueError(f"{k}: not a number")
                elif k in BOOLS:
                    v = bool(v)
                else:
                    v = str(v or "").strip()
                c[k] = v
            if new.get("password_clear"):
                c["password"] = ""
            elif new.get("password"):
                c["password"] = str(new["password"])
            if c["send_when"] not in ("always", "outside", "inside"):
                raise ValueError("send_when: always, outside or inside")
            for k in ("work_start", "work_end"):
                if not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", c[k]):
                    raise ValueError(f"{k}: time as HH:MM")
                h, m = c[k].split(":")
                c[k] = f"{int(h):02d}:{m}"
            c["work_days"] = ",".join(sorted({d for d in re.split(r"[,\s]+", c["work_days"]) if d in "0123456"}))
            if c["enabled"] and not (c["sender"] and _lines(c["recipients"])):
                raise ValueError("a sender and at least one recipient are needed to switch e-mail on")
            tmp = self.path + ".tmp"
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(c, f, indent=1)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            self.cfg = c
        return self.settings()

    def recent(self, limit: int = 20) -> list:
        with self.store.lock:
            return [dict(r) for r in self.store.db.execute(
                "SELECT ts, machine_id, kind, subject, result FROM notifications ORDER BY ts DESC LIMIT ?", (limit,))]

    # ------------------------------------------------------------------ sending
    def send(self, subject: str, body: str, cfg: dict = None) -> str:
        """Send one e-mail now. Returns 'sent' or the error text (never raises)."""
        c = cfg or self.cfg
        to = _lines(c["recipients"])
        host = c["smtp_host"] or direct_send_host(c["sender"])
        if not (c["sender"] and to and host):
            return "not set up: sender and recipients needed"
        msg = EmailMessage()
        shop = self.shop_name()
        msg["From"], msg["To"], msg["Subject"] = formataddr((shop, c["sender"])) if shop else c["sender"], ", ".join(to), subject
        msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain=c["sender"].split("@")[-1])
        msg.set_content(body)
        try:
            with smtplib.SMTP(host, int(c["smtp_port"] or 25), timeout=20) as s:
                s.ehlo()
                if c["starttls"] and s.has_extn("starttls"):
                    s.starttls(context=ssl.create_default_context())
                    s.ehlo()
                if c["username"]:
                    s.login(c["username"], c["password"])
                s.send_message(msg)
            return "sent"
        except Exception as e:
            return self._explain(e, host, int(c["smtp_port"] or 25))[:300]

    @staticmethod
    def _explain(e, host, port) -> str:
        """The common failures in plain words (the raw error stays at the end)."""
        raw = f"{type(e).__name__}: {e}"
        if isinstance(e, OSError) and type(e).__name__ == "gaierror":
            return f"mail server {host} not found - check the sender's domain and that the monitor can reach DNS/internet ({raw})"
        if isinstance(e, (ConnectionRefusedError, TimeoutError)) or "timed out" in str(e):
            return f"cannot reach {host}:{port} - is port {port} blocked on this network? ({raw})"
        if isinstance(e, smtplib.SMTPRecipientsRefused):
            return f"recipient refused - with 365 direct send only addresses in your own domain ({raw})"
        if isinstance(e, smtplib.SMTPSenderRefused):
            return f"sender refused - use an address in your own domain ({raw})"
        if isinstance(e, smtplib.SMTPAuthenticationError):
            return f"login refused - check user/password, or leave them empty for 365 direct send ({raw})"
        if isinstance(e, smtplib.SMTPDataError) and " 5.7." in str(e):
            return f"rejected by the mail server - is this monitor's public IP allowed to send? ({raw})"
        return raw

    def _log(self, mid, kind, key, subject, result):
        with self.store.lock:
            self.store.db.execute(
                "INSERT INTO notifications(ts,machine_id,kind,key,subject,recipients,result) VALUES(?,?,?,?,?,?,?)",
                (time.time(), mid, kind, key, subject, ", ".join(_lines(self.cfg["recipients"])), result))
            self.store.db.commit()

    def _sent_recently(self, mid, key, within_s) -> bool:
        with self.store.lock:
            r = self.store.db.execute(
                "SELECT 1 FROM notifications WHERE machine_id=? AND key=? AND ts>? AND result='sent' LIMIT 1",
                (mid, key, time.time() - within_s)).fetchone()
        return r is not None

    def test(self, new: dict = None) -> dict:
        c = {**self.cfg, **{k: v for k, v in (new or {}).items() if k in DEFAULTS and k != "password"}}
        if (new or {}).get("password"):
            c["password"] = new["password"]
        host = c["smtp_host"] or direct_send_host(c["sender"])
        shop = self.shop_name() or "Machine Monitoring"
        res = self.send(f"[{shop}] test e-mail",
                        f"This is a test e-mail from {shop}.\n\n"
                        f"Sent via {host}:{c['smtp_port']} to {', '.join(_lines(c['recipients']))}.\n"
                        "If you can read this, e-mail notifications will arrive.\n", c)
        self._log(None, "test", "test", "test e-mail", res)
        return {"result": res, "host": host}

    # ------------------------------------------------------------------ when to e-mail
    def _working(self, t: float) -> bool:
        c = self.cfg
        lt = time.localtime(t)
        days = {int(d) for d in str(c["work_days"]).split(",") if d.strip().isdigit()}
        hm = lt.tm_hour * 60 + lt.tm_min
        a = int(c["work_start"][:2]) * 60 + int(c["work_start"][3:5])
        b = int(c["work_end"][:2]) * 60 + int(c["work_end"][3:5])
        if a <= b:
            return lt.tm_wday in days and a <= hm < b
        # night shift past midnight: the part after midnight belongs to the day before
        if hm >= a:
            return lt.tm_wday in days
        return hm < b and (lt.tm_wday - 1) % 7 in days

    def allowed(self, t: float) -> bool:
        w = self.cfg.get("send_when", "always")
        if w == "always":
            return True
        return self._working(t) == (w == "inside")

    def window_start(self, now: float) -> float:
        """When the current e-mail window opened (5-min steps, up to 8 days back). A problem that began while
        e-mail was not allowed counts as new from that moment: a machine left in alarm at 16:20 is e-mailed
        when working hours end at 16:30 ("outside" mode)."""
        if self.cfg.get("send_when", "always") == "always":
            return 0.0
        t = now - now % 300
        for _ in range(8 * 288):
            if not self.allowed(t - 300):
                return t
            t -= 300
        return 0.0

    # ------------------------------------------------------------------ what to e-mail
    def _denied(self, mid, code, text, ids=None) -> bool:
        """'Don't e-mail' list: one per line, whole words, any case, matched against "code text".
        "m13: PROBE FAIL" applies to machine m13 only; any other line to all machines."""
        full = " ".join(f"{code or ''} {text or ''}".split())
        ids = ids if ids is not None else {m["id"].lower() for m in self.store.machines()}
        for line in _lines(self.cfg["deny"]):
            m = re.match(r"^([\w.-]+)\s*:\s*(.+)$", line)
            if m and m.group(1).lower() in ids:
                if m.group(1).lower() != mid.lower():
                    continue
                pat = m.group(2)
            else:
                pat = line
            if re.search(r"(?<!\w)" + re.escape(pat) + r"(?!\w)", full, re.I):
                return True
        return False

    def _link(self, mid) -> str:
        u = (self.cfg.get("dashboard_url") or "").rstrip("/")
        return f"\n\nOpen: {u}/?machine={mid}" if u else ""

    @staticmethod
    def _dur(s) -> str:
        s = int(max(0, s))
        return f"{s // 3600} h {s % 3600 // 60:02d} min" if s >= 3600 else f"{s // 60} min"

    def _describe(self, live: dict, now: float = None) -> str:
        parts = []
        st = live.get("state")
        if st:
            since = live.get("state_since")
            parts.append(f"State now: {STATE_LABELS.get(st, st.title())}" + (
                f" since {time.strftime('%H:%M', time.localtime(since))} ({self._dur((now or time.time()) - since)})"
                if since else ""))
        if live.get("program"):
            parts.append(f"Program: {live['program']}")
        if live.get("tool"):
            parts.append(f"Tool: {live.get('tool_name') or ''} T{live['tool']}".replace("  ", " ").strip())
        return "\n".join(parts)

    def check(self, now: float = None) -> list:
        """One round: returns the (machine, subject) pairs e-mailed. Called every CHECK_S seconds."""
        c = self.cfg
        if not c["enabled"]:
            return []
        now = now or time.time()
        sent = []
        if not self.allowed(now):
            return []                 # outside the e-mail window: nothing is marked sent, so it comes when it opens
        opened = self.window_start(now)
        machines = self.store.machines()
        names = {m["id"]: m.get("name") or m["id"] for m in machines}
        ids = {m["id"].lower() for m in machines}
        with self.store.lock:
            lives = {mid: v[0] for mid, v in self.store._live.items()}
        watched = set(self.active()) if self.active else None
        for mid, live in lives.items():
            if watched is not None and mid not in watched:
                continue
            name = names.get(mid, mid)
            state, since = live.get("state"), live.get("state_since") or now
            # ---- long waits / offline: once per episode (state_since identifies it)
            for kind, st, mins, what in (("wait_robot", "WAIT_ROBOT", c["wait_robot_min"], "waiting for the robot"),
                                         ("wait_operator", "WAITING", c["wait_operator_min"], "waiting for the operator"),
                                         ("offline", "OFFLINE", c["offline_min"], "offline")):
                if not mins:
                    continue
                if state == st and now - since >= mins * 60:
                    if self._episodes.get((mid, kind)) == since:
                        continue
                    self._episodes[(mid, kind)] = since
                    why = (live.get("extra") or {}).get("waiting_for")
                    subj = f"[{name}] {what} for {self._dur(now - since)}" + (f" - {why}" if why else "")
                    body = (f"{name} has been {what} since {time.strftime('%H:%M', time.localtime(since))} "
                            f"({self._dur(now - since)}).\n" + (f"Reason: {why}\n" if why else "") +
                            self._describe(live, now) + self._link(mid))
                    res = self.send(subj, body)
                    self._log(mid, kind, f"{kind}:{since}", subj, res)
                    sent.append((mid, subj))
                elif state != st:
                    self._episodes.pop((mid, kind), None)
            # ---- new alarms
            if not c["alarms"]:
                continue
            with self.store.lock:
                active = [dict(r) for r in self.store.db.execute(
                    "SELECT code, text, start_ts FROM alarms WHERE machine_id=? AND end_ts IS NULL", (mid,))]
            for a in active:
                code, text = a["code"] or "", a["text"] or ""
                if now - max(a["start_ts"], opened) > c["alarm_max_age_min"] * 60:
                    continue                                   # not new (e.g. already active before a restart)
                if c["skip_doors"] and is_door_open(text):
                    continue
                if c["skip_messages"] and text.startswith("M:"):
                    continue
                if self._denied(mid, code, text, ids):
                    continue
                key = f"alarm:{code}:{text}"[:300]
                # once per occurrence (however long it stays active), and a returning alarm not within the cooldown
                since = min(a["start_ts"] - 1, now - max(1, c["cooldown_min"]) * 60)
                if self._sent_recently(mid, key, time.time() - since):
                    continue
                subj = f"[{name}] alarm {code} {text}".replace("  ", " ").strip()[:150]
                body = (f"{name}: alarm {code} {text}\n"
                        f"Since {time.strftime('%H:%M', time.localtime(a['start_ts']))}.\n" +
                        self._describe(live, now) + self._link(mid) +
                        "\n\nTo stop e-mails for this alarm: add it to \"Don't e-mail\" on the Settings page.")
                res = self.send(subj, body)
                self._log(mid, "alarm", key, subj, res)
                sent.append((mid, subj))
        return sent

    def run_forever(self):
        while not self._stop.wait(self.CHECK_S):
            try:
                self.check()
            except Exception as e:                  # never let notifications disturb the monitor
                log.warning("notifications: %s", e)

    def start(self):
        threading.Thread(target=self.run_forever, daemon=True, name="notify").start()
        return self

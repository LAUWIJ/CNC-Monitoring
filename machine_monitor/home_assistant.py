"""Home Assistant integration: shared read-only snapshot + MQTT Discovery bridge.

Read-only: reads only the monitor's own Store (live snapshots, daily summary, alarms, cycles,
tool life, week record). Never talks to CNC controls or TransferService.

Settings live in data/ha.json (file mode 0600, edited in the Settings UI behind the admin password),
never in config.toml or Git.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from . import SOURCE_URL, __version__
from .mqtt_client import MqttClient, explain_error

log = logging.getLogger(__name__)

DEFAULTS = {
    "enabled": False,
    "host": "",
    "port": 1883,
    "tls": False,
    "tls_verify": True,
    "username": "",
    "password": "",
    "base_topic": "cnc_monitor",
    "discovery_prefix": "homeassistant",
    "client_id": "cnc_monitor",
    "dashboard_url": "",
    "publish_interval_s": 15,
    "include_disabled": False,
}
NUMS = ("port", "publish_interval_s")
BOOLS = ("enabled", "tls", "tls_verify", "include_disabled")

STATE_OPTIONS = ["running", "setup", "warmup", "paused", "waiting", "wait_robot", "idle", "alarm", "offline"]
STATE_LABELS = {
    "RUNNING": "Running",
    "SETUP": "Setup / MDI",
    "WARMUP": "Warm-up",
    "PAUSED": "Paused",
    "WAITING": "Waiting for operator",
    "WAIT_ROBOT": "Waiting for robot",
    "IDLE": "Stationary",
    "ALARM": "Alarm",
    "OFFLINE": "Offline",
}
MANUFACTURERS = {
    "fanuc": "FANUC",
    "siemens": "Siemens",
    "heidenhain": "HEIDENHAIN",
    "dmgmdc": "DMG MORI",
    "haas": "Haas",
    "mtconnect": "MTConnect",
    "bambu": "Bambu Lab",
    "simulator": "Simulated",
}

SHOP_DISCRETE_KEYS = (
    "machines_total",
    "machines_running",
    "machines_alarm",
    "machines_waiting",
    "machines_offline",
    "shop_alarm",
    "parts_today",
    "week_record",
)
MACHINE_DISCRETE_KEYS = (
    "state",
    "running",
    "alarm",
    "connected",
    "program",
    "cycle_start",
    "estimated_finish",
    "parts_today",
    "last_cycle_s",
    "tool",
    "tool_life_left",
    "tool_life_expired",
    "active_alarm",
    "active_alarm_count",
)
ETA_QUANTIZE_S = 60.0
BACKOFF_STEPS = (2.0, 5.0, 15.0, 30.0)


def _iso_utc(ts: Optional[float]) -> Optional[str]:
    if not ts or ts <= 0:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")


def _today_start(now: float) -> float:
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, -1))


def _sanitize_id(s: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", str(s or "").strip().lower()).strip("_")
    return cleaned or "item"


def _validate_topic(t: str, field: str) -> str:
    val = str(t or "").strip().strip("/")
    if not val:
        raise ValueError(f"{field}: cannot be empty")
    if any(ch.isspace() for ch in val) or "+" in val or "#" in val:
        raise ValueError(f"{field}: must not contain spaces, '+' or '#'")
    return val


def _round_opt(val, ndigits: int = 1):
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val), ndigits)
    except (TypeError, ValueError):
        return None


def _build_snapshot_internal(
    store,
    now: Optional[float] = None,
    active_ids: Optional[set] = None,
    include_disabled: bool = True,
) -> dict:
    """Build a normalized HA snapshot from Store (includes internal _eta_ts for quantization)."""
    now = time.time() if now is None else float(now)
    day0 = _today_start(now)
    machines = store.machines()
    summ = store.summary(day0, now)

    active_alarms_by_mid: dict[str, list[dict]] = {}
    last_cycle_by_mid: dict[str, float] = {}
    with store.lock:
        for r in store.db.execute(
            "SELECT machine_id, code, text, start_ts FROM alarms WHERE end_ts IS NULL ORDER BY start_ts DESC"
        ):
            active_alarms_by_mid.setdefault(r["machine_id"], []).append(dict(r))
        for r in store.db.execute(
            "SELECT c.machine_id, c.duration_s FROM cycles c "
            "JOIN (SELECT machine_id, MAX(end_ts) mx FROM cycles "
            "WHERE result IN ('COMPLETED','PARTIAL') GROUP BY machine_id) m "
            "ON c.machine_id=m.machine_id AND c.end_ts=m.mx"
        ):
            last_cycle_by_mid[r["machine_id"]] = float(r["duration_s"])

    try:
        week = store.week_record(now)
    except Exception:
        log.exception("week record")
        week = None

    out_machines: dict[str, dict] = {}
    sum_run_s = 0.0
    sum_on_s = 0.0
    total_parts = 0

    for m in machines:
        mid = m["id"]
        if active_ids is not None and not include_disabled and mid not in active_ids:
            continue
        control = str(m.get("control") or "").lower()
        live = m.get("live") or {}
        stale = (now - (m.get("updated_ts") or 0)) > 30
        raw_state = str(live.get("state") or "OFFLINE").upper()
        if stale:
            raw_state = "OFFLINE"
        state = raw_state.lower() if raw_state.lower() in STATE_OPTIONS else "offline"
        state_label = STATE_LABELS.get(raw_state, STATE_LABELS.get(state.upper(), state.title()))
        in_cycle = bool(live.get("cycle_start")) and state != "offline"
        extra = live.get("extra") or {}

        typ_info = store.typical(mid, live.get("program"))
        typ_s = typ_info.get("typical_s")
        progress = None
        eta_ts = None
        if in_cycle and typ_s and typ_s > 0:
            cstart = float(live["cycle_start"])
            cwait = float(live.get("cycle_wait_s") or 0.0)
            el = max(0.0, now - cstart - cwait)
            progress = int(round(min(100.0, max(0.0, 100.0 * el / float(typ_s)))))
            if state == "running" and el <= float(typ_s):
                eta_ts = cstart + cwait + float(typ_s)
        elif in_cycle and extra.get("progress") is not None:
            try:
                progress = max(0, min(100, int(extra["progress"])))
            except (TypeError, ValueError):
                progress = None
            rem = extra.get("remaining_min")
            try:
                if state == "running" and rem is not None and int(rem) > 0:
                    eta_ts = now + int(rem) * 60.0
            except (TypeError, ValueError):
                eta_ts = None

        sm = summ.get(mid, {})
        util = sm.get("utilization") or {}
        run_s = float(util.get("RUNNING", 0.0))
        all_s = sum(float(v) for v in util.values())
        on_s = max(0.0, all_s - float(util.get("OFFLINE", 0.0)))
        parts_today = int(sm.get("parts", 0))
        sum_run_s += run_s
        sum_on_s += on_s
        total_parts += parts_today

        tool_id = live.get("tool")
        tool_name = live.get("tool_name")
        if control == "bambu":
            tool_fmt = tool_name or (str(tool_id) if tool_id is not None else None)
        elif tool_id and tool_name:
            tool_fmt = f"{tool_name} (T{tool_id})"
        elif tool_id:
            tool_fmt = f"T{tool_id}"
        elif tool_name:
            tool_fmt = str(tool_name)
        else:
            tool_fmt = None

        has_tool_life = bool(store.tool_life_now(mid))
        tl = store.tool_status(mid, live.get("program"), live) if has_tool_life else {}

        al = active_alarms_by_mid.get(mid, [])
        top_alarm = " ".join(f"{al[0]['code'] or ''} {al[0]['text'] or ''}".split()) if al else None
        active_alarms = [
            {"code": a["code"] or "", "text": a["text"] or "", "since": _iso_utc(a["start_ts"])}
            for a in al[:5]
        ]

        last_c = last_cycle_by_mid.get(mid)
        md = {
            "id": mid,
            "name": m.get("name") or mid,
            "control": control,
            "state": state,
            "state_label": state_label,
            "running": state == "running",
            "alarm": state == "alarm" or bool(live.get("alarm")) or bool(al),
            "connected": state != "offline",
            "stale": stale,
            "mode": live.get("mode"),
            "program": live.get("program"),
            "current_program": live.get("current_program"),
            "waiting_for": extra.get("waiting_for"),
            "state_since": _iso_utc(live.get("state_since")),
            "cycle_start": _iso_utc(live.get("cycle_start")) if in_cycle else None,
            "estimated_finish": _iso_utc(eta_ts),
            "_eta_ts": eta_ts,
            "progress": progress,
            "parts_today": parts_today,
            "completed_today": int(sm.get("completed", 0)),
            "aborted_today": int(sm.get("aborted", 0)),
            "running_hours_today": round(run_s / 3600.0, 2),
            "utilization_today": round(100.0 * run_s / on_s, 1) if on_s > 0 else 0.0,
            "last_cycle_s": round(last_c, 1) if last_c is not None else None,
            "typical_s": round(float(typ_s), 1) if typ_s else None,
            "last_part_at": _iso_utc(typ_info.get("last_part_ts")),
            "tool": tool_fmt,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "has_tool_life": has_tool_life,
            "tool_life_left": tl.get("tool_left"),
            "tool_life_unit": tl.get("tool_left_unit"),
            "tool_life_expired": bool(tl.get("tool_left_expired", False)),
            "tool_life_group": tl.get("tool_left_group"),
            "tool_life_tool": tl.get("tool_left_tool"),
            "tool_life_name": tl.get("tool_left_name"),
            "active_alarm": top_alarm,
            "active_alarm_count": len(al),
            "active_alarms": active_alarms,
        }
        if control == "bambu":
            md["nozzle_temp"] = _round_opt(extra.get("nozzle_temp"))
            md["nozzle_target"] = _round_opt(extra.get("nozzle_target"))
            md["bed_temp"] = _round_opt(extra.get("bed_temp"))
            md["bed_target"] = _round_opt(extra.get("bed_target"))
            md["chamber_temp"] = _round_opt(extra.get("chamber_temp"))
            md["layer"] = extra.get("layer")
            md["stage"] = extra.get("stage")
        out_machines[mid] = md

    ms = list(out_machines.values())
    n_alarm = sum(1 for md in ms if md["state"] == "alarm")
    shop = {
        "machines_total": len(ms),
        "machines_running": sum(1 for md in ms if md["state"] == "running"),
        "machines_alarm": n_alarm,
        "machines_waiting": sum(1 for md in ms if md["state"] in ("waiting", "wait_robot")),
        "machines_offline": sum(1 for md in ms if md["state"] == "offline"),
        "shop_alarm": n_alarm > 0,
        "parts_today": total_parts,
        "running_hours_today": round(sum_run_s / 3600.0, 2),
        "utilization_today": round(100.0 * sum_run_s / sum_on_s, 1) if sum_on_s > 0 else 0.0,
        "week_running_hours": round(float(week["hours"]), 2) if week else 0.0,
        "week_best_hours": round(float(week["best"]["hours"]), 2) if (week and week.get("best")) else None,
        "week_record": bool(week.get("record")) if week else False,
    }
    return {"generated_at": _iso_utc(now), "shop": shop, "machines": out_machines}


def _strip_internal(snap: dict) -> dict:
    machines = {mid: {k: v for k, v in md.items() if not k.startswith("_")} for mid, md in snap["machines"].items()}
    return {"generated_at": snap["generated_at"], "shop": dict(snap["shop"]), "machines": machines}


def build_ha_snapshot(
    store,
    now: Optional[float] = None,
    active_ids: Optional[set] = None,
    dashboard_url: str = "",
) -> dict:
    """Public read-only snapshot for GET /api/ha and external REST consumers."""
    snap = _build_snapshot_internal(store, now=now, active_ids=active_ids, include_disabled=True)
    return _strip_internal(snap)


# -------------------------------------------------------------------- MQTT discovery configs
def discovery_configs(snap: dict, cfg: dict) -> dict[str, dict]:
    """Generate component-based Home Assistant MQTT Discovery payloads.

    Returns {discovery_config_topic: payload_dict}.
    """
    base = str(cfg.get("base_topic") or "cnc_monitor").strip("/")
    prefix = str(cfg.get("discovery_prefix") or "homeassistant").strip("/")
    base_slug = _sanitize_id(base)
    dash_url = str(cfg.get("dashboard_url") or "").strip().rstrip("/")
    avail_topic = f"{base}/status"
    origin = {
        "name": "CNC Machine Monitoring",
        "sw_version": __version__,
        "support_url": SOURCE_URL,
    }

    configs: dict[str, dict] = {}

    def add(component: str, node_id: str, obj_id: str, payload: dict, device: dict, state_topic: str) -> None:
        topic = f"{prefix}/{component}/{node_id}/{obj_id}/config"
        configs[topic] = {
            "unique_id": f"{node_id}_{obj_id}",
            "state_topic": state_topic,
            "availability_topic": avail_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device,
            "origin": origin,
            **payload,
        }

    # ---- Shop Hub device
    shop_id = f"{base_slug}_shop"
    shop_state = f"{base}/shop/state"
    shop_dev = {
        "identifiers": [shop_id],
        "name": "CNC Shop",
        "manufacturer": "CNC Machine Monitoring",
        "model": "Shop Monitor",
        "sw_version": __version__,
    }
    if dash_url:
        shop_dev["configuration_url"] = dash_url

    add("sensor", shop_id, "machines_running", {
        "name": "Machines running",
        "value_template": "{{ value_json.machines_running }}",
        "state_class": "measurement",
        "icon": "mdi:play-circle-outline",
    }, shop_dev, shop_state)
    add("sensor", shop_id, "machines_alarm", {
        "name": "Machines in alarm",
        "value_template": "{{ value_json.machines_alarm }}",
        "state_class": "measurement",
        "icon": "mdi:alert-circle-outline",
    }, shop_dev, shop_state)
    add("sensor", shop_id, "machines_waiting", {
        "name": "Machines waiting",
        "value_template": "{{ value_json.machines_waiting }}",
        "state_class": "measurement",
        "icon": "mdi:clock-alert-outline",
    }, shop_dev, shop_state)
    add("sensor", shop_id, "machines_offline", {
        "name": "Machines offline",
        "value_template": "{{ value_json.machines_offline }}",
        "state_class": "measurement",
        "icon": "mdi:lan-disconnect",
    }, shop_dev, shop_state)
    add("binary_sensor", shop_id, "shop_alarm", {
        "name": "Shop alarm",
        "device_class": "problem",
        "value_template": "{{ 'ON' if value_json.shop_alarm else 'OFF' }}",
        "payload_on": "ON",
        "payload_off": "OFF",
    }, shop_dev, shop_state)
    add("sensor", shop_id, "parts_today", {
        "name": "Parts today",
        "value_template": "{{ value_json.parts_today }}",
        "unit_of_measurement": "parts",
        "state_class": "total_increasing",
        "icon": "mdi:counter",
    }, shop_dev, shop_state)
    add("sensor", shop_id, "running_hours_today", {
        "name": "Running hours today",
        "value_template": "{{ value_json.running_hours_today }}",
        "device_class": "duration",
        "unit_of_measurement": "h",
        "state_class": "total_increasing",
    }, shop_dev, shop_state)
    add("sensor", shop_id, "utilization_today", {
        "name": "Utilization today",
        "value_template": "{{ value_json.utilization_today }}",
        "unit_of_measurement": "%",
        "state_class": "measurement",
        "icon": "mdi:gauge",
    }, shop_dev, shop_state)
    add("sensor", shop_id, "week_running_hours", {
        "name": "Week running hours",
        "value_template": "{{ value_json.week_running_hours }}",
        "device_class": "duration",
        "unit_of_measurement": "h",
        "state_class": "total_increasing",
    }, shop_dev, shop_state)
    add("binary_sensor", shop_id, "week_record", {
        "name": "Week record",
        "value_template": "{{ 'ON' if value_json.week_record else 'OFF' }}",
        "payload_on": "ON",
        "payload_off": "OFF",
        "icon": "mdi:trophy",
        "json_attributes_topic": shop_state,
        "json_attributes_template": "{{ {'week_best_hours': value_json.week_best_hours} | tojson }}",
    }, shop_dev, shop_state)

    # ---- Per-Machine devices
    for mid, m in snap["machines"].items():
        safe_mid = _sanitize_id(mid)
        node_id = f"{base_slug}_{safe_mid}"
        state_topic = f"{base}/machine/{safe_mid}/state"
        ctrl = str(m.get("control") or "").lower()
        dev = {
            "identifiers": [node_id],
            "name": m.get("name") or mid,
            "manufacturer": MANUFACTURERS.get(ctrl, ctrl.upper() or "CNC"),
            "model": ctrl.upper() or "CNC",
            "via_device": shop_id,
        }
        if dash_url:
            dev["configuration_url"] = f"{dash_url}/?machine={mid}"

        add("sensor", node_id, "state", {
            "name": "State",
            "device_class": "enum",
            "options": list(STATE_OPTIONS),
            "value_template": "{{ value_json.state }}",
            "icon": "mdi:state-machine",
            "json_attributes_topic": state_topic,
            "json_attributes_template": (
                "{{ {'state_label': value_json.state_label, "
                "'mode': value_json.mode, 'waiting_for': value_json.waiting_for} | tojson }}"
            ),
        }, dev, state_topic)
        add("binary_sensor", node_id, "running", {
            "name": "Running",
            "device_class": "running",
            "value_template": "{{ 'ON' if value_json.running else 'OFF' }}",
            "payload_on": "ON",
            "payload_off": "OFF",
        }, dev, state_topic)
        add("binary_sensor", node_id, "alarm", {
            "name": "Alarm",
            "device_class": "problem",
            "value_template": "{{ 'ON' if value_json.alarm else 'OFF' }}",
            "payload_on": "ON",
            "payload_off": "OFF",
        }, dev, state_topic)
        add("binary_sensor", node_id, "connected", {
            "name": "Connected",
            "device_class": "connectivity",
            "value_template": "{{ 'ON' if value_json.connected else 'OFF' }}",
            "payload_on": "ON",
            "payload_off": "OFF",
        }, dev, state_topic)
        add("sensor", node_id, "program", {
            "name": "Program",
            "value_template": "{{ value_json.program or '' }}",
            "icon": "mdi:file-code-outline",
            "json_attributes_topic": state_topic,
            "json_attributes_template": (
                "{{ {'current_program': value_json.current_program, 'mode': value_json.mode} | tojson }}"
            ),
        }, dev, state_topic)
        add("sensor", node_id, "cycle_start", {
            "name": "Cycle start",
            "device_class": "timestamp",
            "value_template": "{{ value_json.cycle_start or '' }}",
        }, dev, state_topic)
        add("sensor", node_id, "estimated_finish", {
            "name": "Estimated finish",
            "device_class": "timestamp",
            "value_template": "{{ value_json.estimated_finish or '' }}",
        }, dev, state_topic)
        add("sensor", node_id, "progress", {
            "name": "Progress",
            "value_template": "{{ value_json.progress if value_json.progress is not none else '' }}",
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:progress-clock",
        }, dev, state_topic)
        add("sensor", node_id, "parts_today", {
            "name": "Parts today",
            "value_template": "{{ value_json.parts_today }}",
            "unit_of_measurement": "parts",
            "state_class": "total_increasing",
            "icon": "mdi:counter",
        }, dev, state_topic)
        add("sensor", node_id, "running_hours_today", {
            "name": "Running hours today",
            "value_template": "{{ value_json.running_hours_today }}",
            "device_class": "duration",
            "unit_of_measurement": "h",
            "state_class": "total_increasing",
        }, dev, state_topic)
        add("sensor", node_id, "utilization_today", {
            "name": "Utilization today",
            "value_template": "{{ value_json.utilization_today }}",
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:gauge",
        }, dev, state_topic)
        add("sensor", node_id, "last_cycle_duration", {
            "name": "Last cycle duration",
            "value_template": "{{ value_json.last_cycle_s if value_json.last_cycle_s is not none else '' }}",
            "device_class": "duration",
            "unit_of_measurement": "s",
            "state_class": "measurement",
        }, dev, state_topic)
        add("sensor", node_id, "tool", {
            "name": "Tool",
            "value_template": "{{ value_json.tool or '' }}",
            "icon": "mdi:wrench",
        }, dev, state_topic)
        add("sensor", node_id, "active_alarm", {
            "name": "Active alarm",
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.active_alarm or '' }}",
            "icon": "mdi:alert",
            "json_attributes_topic": state_topic,
            "json_attributes_template": (
                "{{ {'active_alarm_count': value_json.active_alarm_count, "
                "'active_alarms': value_json.active_alarms} | tojson }}"
            ),
        }, dev, state_topic)

        if m.get("has_tool_life"):
            add("sensor", node_id, "tool_life_left", {
                "name": "Tool life left",
                "value_template": "{{ value_json.tool_life_left if value_json.tool_life_left is not none else '' }}",
                "unit_of_measurement": m.get("tool_life_unit") or "parts",
                "state_class": "measurement",
                "icon": "mdi:wrench-clock",
                "json_attributes_topic": state_topic,
                "json_attributes_template": (
                    "{{ {'unit': value_json.tool_life_unit, 'group': value_json.tool_life_group, "
                    "'tool': value_json.tool_life_tool, 'name': value_json.tool_life_name, "
                    "'expired': value_json.tool_life_expired} | tojson }}"
                ),
            }, dev, state_topic)

        if ctrl == "bambu":
            add("sensor", node_id, "nozzle_temp", {
                "name": "Nozzle temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
                "state_class": "measurement",
                "value_template": "{{ value_json.nozzle_temp if value_json.nozzle_temp is not none else '' }}",
            }, dev, state_topic)
            add("sensor", node_id, "bed_temp", {
                "name": "Bed temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
                "state_class": "measurement",
                "value_template": "{{ value_json.bed_temp if value_json.bed_temp is not none else '' }}",
            }, dev, state_topic)
            add("sensor", node_id, "chamber_temp", {
                "name": "Chamber temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
                "state_class": "measurement",
                "value_template": "{{ value_json.chamber_temp if value_json.chamber_temp is not none else '' }}",
            }, dev, state_topic)
            add("sensor", node_id, "layer", {
                "name": "Layer",
                "value_template": "{{ value_json.layer or '' }}",
                "icon": "mdi:layers-outline",
            }, dev, state_topic)

    return configs


# -------------------------------------------------------------------- bridge service
class HomeAssistantBridge:
    """Background MQTT Discovery publisher mirroring Store state to Home Assistant."""

    def __init__(self, store, data_dir: str, active=None):
        self.store = store
        self.active = active  # callable -> iterable of enabled machine IDs
        self.path = os.path.join(data_dir, "ha.json")
        self.lock = threading.Lock()
        self.cfg = self._load()

        self._stop = threading.Event()
        self._reload_evt = threading.Event()
        self._birth_evt = threading.Event()
        self._sync_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._client: Optional[MqttClient] = None
        self._connected = False
        self._last_error = ""
        self._last_publish_ts = 0.0

        self._published_discovery: dict[str, bytes] = {}
        self._last_state: dict[str, bytes] = {}
        self._last_discrete: dict[str, tuple] = {}
        self._last_slow_ts: dict[str, float] = {}
        self._eta_quantized: dict[str, tuple[Optional[str], Optional[float]]] = {}

    # ------------------------------------------------------------------ settings
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                return {**DEFAULTS, **json.load(f)}
        except (OSError, ValueError):
            return dict(DEFAULTS)

    def settings(self) -> dict:
        """For the Settings page: never return the stored password."""
        with self.lock:
            c = dict(self.cfg)
            status = {
                "enabled": bool(c.get("enabled")),
                "connected": self._connected,
                "broker": f"{c['host']}:{c['port']}" if c.get("host") else "",
                "last_error": self._last_error,
                "last_publish_ts": self._last_publish_ts or None,
                "entities": len(self._published_discovery),
            }
        c["password"] = {"set": bool(c.get("password"))}
        return {"settings": c, "status": status, "rest_url": "/api/ha"}

    def _validate_cfg(self, c: dict) -> dict:
        out = dict(c)
        try:
            out["port"] = int(float(out["port"]))
        except (TypeError, ValueError):
            raise ValueError("port: must be a number")
        if not (1 <= out["port"] <= 65535):
            raise ValueError("port: must be between 1 and 65535")

        try:
            out["publish_interval_s"] = int(float(out["publish_interval_s"]))
        except (TypeError, ValueError):
            raise ValueError("publish_interval_s: must be a number")
        if not (5 <= out["publish_interval_s"] <= 300):
            raise ValueError("publish_interval_s: must be between 5 and 300")

        out["base_topic"] = _validate_topic(out["base_topic"], "base_topic")
        out["discovery_prefix"] = _validate_topic(out["discovery_prefix"], "discovery_prefix")
        out["client_id"] = str(out.get("client_id") or "").strip()
        if not out["client_id"]:
            raise ValueError("client_id: cannot be empty")
        out["host"] = str(out.get("host") or "").strip()
        out["username"] = str(out.get("username") or "").strip()
        out["dashboard_url"] = str(out.get("dashboard_url") or "").strip().rstrip("/")
        if out.get("enabled") and not out["host"]:
            raise ValueError("host: MQTT broker address is required when Home Assistant is enabled")
        return out

    def save(self, new: dict) -> dict:
        with self.lock:
            c = dict(self.cfg)
            for k in DEFAULTS:
                if k not in new or k == "password":
                    continue
                v = new[k]
                if k in BOOLS:
                    c[k] = bool(v)
                elif k in NUMS:
                    c[k] = v
                else:
                    c[k] = str(v or "").strip()
            if new.get("password_clear"):
                c["password"] = ""
            elif new.get("password"):
                c["password"] = str(new["password"])
            c = self._validate_cfg(c)

            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(c, f, indent=1)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            self.cfg = c
        self._reload_evt.set()
        return self.settings()

    def test(self, new: Optional[dict] = None) -> dict:
        """Test an MQTT connection using unsaved form values without changing saved settings."""
        with self.lock:
            c = dict(self.cfg)
        if new:
            for k in DEFAULTS:
                if k not in new or k == "password":
                    continue
                v = new[k]
                if k in BOOLS:
                    c[k] = bool(v)
                else:
                    c[k] = v
            if new.get("password_clear"):
                c["password"] = ""
            elif new.get("password"):
                c["password"] = str(new["password"])
        c["enabled"] = False
        try:
            c = self._validate_cfg({**c, "enabled": True})
        except ValueError as e:
            return {"ok": False, "result": str(e), "broker": f"{c.get('host', '')}:{c.get('port', '')}"}
        host, port = c["host"], int(c["port"])
        broker = f"{host}:{port}"
        client = MqttClient(
            host=host,
            port=port,
            username=c["username"],
            password=c["password"],
            client_id=f"{c['client_id']}-test",
            use_tls=c["tls"],
            tls_verify=c["tls_verify"],
            timeout=10.0,
        )
        try:
            client.connect()
            client.disconnect(graceful=True)
            return {"ok": True, "result": "connected", "broker": broker}
        except Exception as e:
            return {"ok": False, "result": explain_error(e, host, port), "broker": broker}

    # ------------------------------------------------------------------ state quantization & sync
    def _quantize_eta(self, mid: str, md: dict) -> dict:
        cstart = md.get("cycle_start")
        raw_eta = md.get("_eta_ts")
        prev = self._eta_quantized.get(mid)
        if raw_eta is None:
            self._eta_quantized[mid] = (cstart, None)
            out = dict(md)
            out["estimated_finish"] = None
            return out
        if prev is None or prev[0] != cstart or prev[1] is None or abs(raw_eta - prev[1]) >= ETA_QUANTIZE_S:
            self._eta_quantized[mid] = (cstart, raw_eta)
            chosen = raw_eta
        else:
            chosen = prev[1]
        out = dict(md)
        out["estimated_finish"] = _iso_utc(chosen)
        return out

    def _reset_cache(self) -> None:
        self._published_discovery.clear()
        self._last_state.clear()
        self._last_discrete.clear()
        self._last_slow_ts.clear()
        self._eta_quantized.clear()

    def _publish_if_needed(
        self,
        client: MqttClient,
        topic: str,
        payload_dict: dict,
        discrete_keys: tuple[str, ...],
        interval_s: float,
        now: float,
        force: bool,
    ) -> int:
        raw = json.dumps(payload_dict, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        prev_raw = self._last_state.get(topic)
        if not force and prev_raw == raw:
            return 0
        disc = tuple(json.dumps(payload_dict.get(k), sort_keys=True, default=str) for k in discrete_keys)
        prev_disc = self._last_discrete.get(topic)
        last_slow = self._last_slow_ts.get(topic, 0.0)
        should_send = force or prev_raw is None or disc != prev_disc or (now - last_slow) >= interval_s
        if not should_send:
            return 0
        client.publish(topic, raw, retain=True)
        self._last_state[topic] = raw
        self._last_discrete[topic] = disc
        self._last_slow_ts[topic] = now
        return 1

    def sync(self, force: bool = False, now: Optional[float] = None) -> int:
        """Publish changed discovery configs, remove stale ones, and publish changed states.

        Returns the number of MQTT messages published.
        """
        client = self._client
        if client is None or not client.connected:
            return 0
        with self.lock:
            cfg = dict(self.cfg)
        now = time.time() if now is None else float(now)
        active_ids = set(self.active()) if self.active is not None else None
        snap = _build_snapshot_internal(
            self.store,
            now=now,
            active_ids=active_ids,
            include_disabled=bool(cfg.get("include_disabled", False)),
        )
        # Quantize ETA per machine before stripping internal fields
        clean_machines: dict[str, dict] = {}
        for mid, md in snap["machines"].items():
            q = self._quantize_eta(mid, md)
            clean_machines[mid] = {k: v for k, v in q.items() if not k.startswith("_")}
        clean_snap = {"generated_at": snap["generated_at"], "shop": snap["shop"], "machines": clean_machines}

        published = 0
        base = str(cfg.get("base_topic") or "cnc_monitor").strip("/")
        interval_s = float(cfg.get("publish_interval_s") or 15)

        # ---- discovery configs (add/update + cleanup removed)
        cfgs = discovery_configs(clean_snap, cfg)
        for topic, payload_obj in cfgs.items():
            raw = json.dumps(payload_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if force or self._published_discovery.get(topic) != raw:
                client.publish(topic, raw, retain=True)
                self._published_discovery[topic] = raw
                published += 1
        stale_topics = [t for t in self._published_discovery if t not in cfgs]
        for topic in stale_topics:
            client.publish(topic, b"", retain=True)
            self._published_discovery.pop(topic, None)
            published += 1

        # ---- shop state
        shop_topic = f"{base}/shop/state"
        published += self._publish_if_needed(
            client, shop_topic, clean_snap["shop"], SHOP_DISCRETE_KEYS, interval_s, now, force
        )

        # ---- per-machine states
        for mid, md in clean_snap["machines"].items():
            safe_mid = _sanitize_id(mid)
            m_topic = f"{base}/machine/{safe_mid}/state"
            published += self._publish_if_needed(
                client, m_topic, md, MACHINE_DISCRETE_KEYS, interval_s, now, force
            )

        if published:
            with self.lock:
                self._last_publish_ts = now
        return published

    # ------------------------------------------------------------------ lifecycle
    def trigger_sync(self) -> None:
        self._sync_evt.set()

    def _on_message(self, topic: str, payload: bytes) -> None:
        with self.lock:
            birth_topic = f"{str(self.cfg.get('discovery_prefix') or 'homeassistant').strip('/')}/status"
        if topic == birth_topic and payload.strip().lower() == b"online":
            log.info("Home Assistant birth message received - republishing discovery and states")
            self._birth_evt.set()

    def _connect(self, cfg: dict) -> MqttClient:
        base = str(cfg.get("base_topic") or "cnc_monitor").strip("/")
        avail_topic = f"{base}/status"
        birth_topic = f"{str(cfg.get('discovery_prefix') or 'homeassistant').strip('/')}/status"
        client = MqttClient(
            host=cfg["host"],
            port=int(cfg["port"]),
            username=cfg.get("username") or "",
            password=cfg.get("password") or "",
            client_id=cfg.get("client_id") or "cnc_monitor",
            use_tls=bool(cfg.get("tls")),
            tls_verify=bool(cfg.get("tls_verify", True)),
            will_topic=avail_topic,
            will_payload=b"offline",
            will_retain=True,
            timeout=10.0,
            on_message=self._on_message,
        )
        client.connect()
        self._client = client
        self._reset_cache()
        client.publish(avail_topic, b"online", retain=True)
        client.subscribe(birth_topic, qos=0)
        with self.lock:
            self._connected = True
            self._last_error = ""
        log.info("Home Assistant MQTT connected to %s:%s (base topic: %s)", cfg["host"], cfg["port"], base)
        self.sync(force=True)
        return client

    def _disconnect_clean(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            if client.connected:
                try:
                    with self.lock:
                        base = str(self.cfg.get("base_topic") or "cnc_monitor").strip("/")
                    client.publish(f"{base}/status", b"offline", retain=True)
                except OSError:
                    pass
                except Exception:
                    pass
            client.disconnect(graceful=True)
        with self.lock:
            self._connected = False

    def run_forever(self) -> None:
        backoff_idx = 0
        next_sync = 0.0
        while not self._stop.is_set():
            if self._reload_evt.is_set():
                self._reload_evt.clear()
                self._disconnect_clean()
                backoff_idx = 0
                next_sync = 0.0

            with self.lock:
                cfg = dict(self.cfg)
            if not cfg.get("enabled") or not cfg.get("host"):
                if self._client is not None:
                    self._disconnect_clean()
                self._reload_evt.wait(1.0)
                continue

            if self._client is None or not self._client.connected:
                try:
                    self._connect(cfg)
                    backoff_idx = 0
                    next_sync = time.monotonic() + 1.0
                except Exception as e:
                    err = explain_error(e, cfg["host"], int(cfg["port"]))
                    with self.lock:
                        self._connected = False
                        self._last_error = err
                    log.warning("Home Assistant MQTT connect failed: %s", err)
                    wait_s = BACKOFF_STEPS[min(backoff_idx, len(BACKOFF_STEPS) - 1)]
                    backoff_idx += 1
                    deadline = time.monotonic() + wait_s
                    while time.monotonic() < deadline and not self._stop.is_set() and not self._reload_evt.is_set():
                        self._stop.wait(0.25)
                    continue

            try:
                self._client.poll(timeout=0.5)
                if self._birth_evt.is_set():
                    self._birth_evt.clear()
                    self.sync(force=True)
                    next_sync = time.monotonic() + 1.0
                elif self._sync_evt.is_set() or time.monotonic() >= next_sync:
                    self._sync_evt.clear()
                    self.sync(force=False)
                    next_sync = time.monotonic() + 1.0
            except Exception as e:
                err = explain_error(e, cfg["host"], int(cfg["port"]))
                with self.lock:
                    self._connected = False
                    self._last_error = err
                log.warning("Home Assistant MQTT connection lost: %s", err)
                self._disconnect_clean()

        self._disconnect_clean()

    def start(self) -> "HomeAssistantBridge":
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self.run_forever, daemon=True, name="home-assistant")
            self._thread.start()
        return self

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._reload_evt.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self._disconnect_clean()

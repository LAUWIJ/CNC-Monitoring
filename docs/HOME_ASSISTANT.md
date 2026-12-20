# Home Assistant Integration

CNC Machine Monitoring integrates with Home Assistant in two ways, both **strictly read-only** (it only reads the monitor's own state and database—never the machine controls):

1. **MQTT Discovery (recommended)** — zero custom Home Assistant components to install. Machines and a shop-wide hub appear automatically as native devices with real-time push updates, clickable links back to the dashboard, and automatic cleanup when machines are removed or disabled.
2. **REST API (`/api/ha`)** — works without an MQTT broker using Home Assistant's built-in `rest:` integration.

Both options require **no extra Python packages** (standard library only, including on 32-bit Raspberry Pi OS).

---

## Quick Setup (MQTT Discovery)

1. In Home Assistant, make sure you have an MQTT broker (for example the **Mosquitto broker** add-on) and the built-in **MQTT** integration configured.
2. Open the CNC Machine Monitoring dashboard and click **⚙ Settings → 🏠 Home Assistant**.
3. Fill in:
   - **MQTT broker**: hostname or IP of your broker (e.g. `homeassistant.local` or `192.168.1.50`).
   - **Port**: `1883` (or `8883` with **Use TLS** enabled).
   - **User / Password**: your MQTT user (leave empty if your broker allows anonymous login).
   - **Dashboard address**: URL of this monitor (e.g. `http://192.168.1.20:8080`) so every Home Assistant device gets a **Visit** link straight to that machine's detail view.
4. Click **Test connection** to verify credentials and reachability.
5. Turn **MQTT Discovery on** and click **Save**.
6. In Home Assistant, open **Settings → Devices & Services → MQTT**. You will see **CNC Shop** plus one device per enabled machine (linked under CNC Shop).

Settings are stored in `data/ha.json` (file mode `0600`, never in `config.toml` or Git). The MQTT password is never sent back to the browser.

> **Demo mode**: `--demo` disables outbound MQTT publishing so simulated machines never pollute a real Home Assistant instance. The read-only `/api/ha` REST endpoint still works in demo mode.

---

## Recorder-Safe Updates

Home Assistant writes a row to its SQLite recorder database on every entity state change. To keep Home Assistant fast and avoid SD-card bloat:

- **No 1-second elapsed/remaining timers.** Cycle start and estimated finish are published as ISO-8601 UTC `timestamp` sensors so Home Assistant's browser UI ticks relative elapsed/countdown times live with zero database writes.
- **ETA quantization.** Estimated finish only republishes when the cycle changes or shifts by at least **60 s**.
- **Event-driven discrete states.** State, running, alarm, connected, program, parts today, tool, tool life left, and active alarm publish immediately on change.
- **Throttled slow numerics.** Progress %, utilization %, running hours, and Bambu temperatures publish at most every **Slow update interval** (default `15 s`, configurable `5–300 s`) and only when changed.
- **Availability & restart recovery.** A retained Last Will & Testament (`<base_topic>/status` = `online`/`offline`) marks entities unavailable if the monitor stops. The bridge subscribes to `<discovery_prefix>/status` so restarting Home Assistant immediately triggers a full discovery and state re-publish.

---

## Entities Created

### Shop Hub (`CNC Shop`)

| Entity | Platform | Class / Unit | Notes |
|---|---|---|---|
| Machines running | `sensor` | `measurement` | Count of machines currently in `running` |
| Machines in alarm | `sensor` | `measurement` | Count of machines currently in `alarm` |
| Machines waiting | `sensor` | `measurement` | Count in `waiting` or `wait_robot` |
| Machines offline | `sensor` | `measurement` | Count offline or stale (> 30 s) |
| Shop alarm | `binary_sensor` | `problem` | `on` if any machine is in alarm |
| Parts today | `sensor` | `total_increasing`, `parts` | Supports Long-Term Statistics |
| Running hours today | `sensor` | `duration`, `total_increasing`, `h` | Total running hours across machines today |
| Utilization today | `sensor` | `measurement`, `%` | Running share of powered-on time today |
| Week running hours | `sensor` | `duration`, `total_increasing`, `h` | Current ISO week running hours |
| Week record | `binary_sensor` | — | `on` when beating the best prior week; attribute `week_best_hours` |

### Per-Machine Devices

All machines are linked to **CNC Shop** via `via_device`, with `manufacturer` / `model` derived from the control type and `configuration_url` pointing to `/?machine=<id>`.

| Entity | Platform | Class / Unit | Notes |
|---|---|---|---|
| State | `sensor` | `enum` | `running`, `setup`, `warmup`, `paused`, `waiting`, `wait_robot`, `idle`, `alarm`, `offline`. Attributes: `state_label`, `mode`, `waiting_for` |
| Running | `binary_sensor` | `running` | `on` when cutting / printing |
| Alarm | `binary_sensor` | `problem` | `on` when in alarm state, driver alarm flag set, or open alarm row exists |
| Connected | `binary_sensor` | `connectivity` | `off` when offline or stale |
| Program | `sensor` | — | Active main program. Attributes: `current_program`, `mode` |
| Cycle start | `sensor` | `timestamp` | UTC ISO-8601 while a cycle is open |
| Estimated finish | `sensor` | `timestamp` | UTC ISO-8601 while running (quantized to ≥ 60 s shifts) |
| Progress | `sensor` | `measurement`, `%` | Current cycle progress vs typical cycle (or printer progress) |
| Parts today | `sensor` | `total_increasing`, `parts` | Resets at local midnight; Long-Term Statistics handles resets automatically |
| Running hours today | `sensor` | `duration`, `total_increasing`, `h` | Today's running time |
| Utilization today | `sensor` | `measurement`, `%` | Running share of powered-on time today |
| Last cycle duration | `sensor` | `duration`, `measurement`, `s` | Most recent completed or partial cycle |
| Tool | `sensor` | — | Active tool / AMS slot |
| Active alarm | `sensor` | `diagnostic` | Latest active alarm code + text. Attributes: `active_alarm_count`, `active_alarms` (up to 5) |
| Tool life left *(when managed)* | `sensor` | `measurement`, `parts` or `min` | Only created for machines with control-managed tool life. Attributes: `unit`, `group`, `tool`, `name`, `expired` |
| Nozzle / Bed / Chamber temp *(Bambu only)* | `sensor` | `temperature`, `measurement`, `°C` | Created only for `control = "bambu"` |
| Layer *(Bambu only)* | `sensor` | — | e.g. `42/180` |

---

## Example Lovelace Dashboard (Sections View)

Replace `m1` / `m2` with your own entity slugs (check **Settings → Devices & Services → MQTT** in Home Assistant to confirm exact entity IDs).

```yaml
title: CNC Shop
views:
  - title: Shop Floor
    type: sections
    max_columns: 3
    badges:
      - type: entity
        entity: sensor.cnc_shop_machines_running
        name: Running
      - type: entity
        entity: sensor.cnc_shop_machines_alarm
        name: Alarms
      - type: entity
        entity: sensor.cnc_shop_parts_today
        name: Parts today
      - type: entity
        entity: sensor.cnc_shop_utilization_today
        name: Utilization
    sections:
      - type: grid
        column_span: 3
        cards:
          - type: markdown
            title: Active Shop Alarm
            visibility:
              - condition: state
                entity: binary_sensor.cnc_shop_shop_alarm
                state: "on"
            content: >-
              One or more machines need attention. Check the machines highlighted below.

      - type: grid
        title: Machines
        column_span: 3
        cards:
          - type: tile
            entity: sensor.machine_1_state
            name: Machine 1
            state_content:
              - state
              - last-changed
            features_position: bottom
          - type: tile
            entity: sensor.machine_1_program
            name: Program
            visibility:
              - condition: state
                entity: binary_sensor.machine_1_connected
                state: "on"
          - type: tile
            entity: sensor.machine_1_estimated_finish
            name: Ready
            visibility:
              - condition: state
                entity: sensor.machine_1_state
                state: running
          - type: tile
            entity: sensor.machine_1_parts_today
            name: Parts today

      - type: grid
        title: Timeline (last 12 hours)
        column_span: 3
        cards:
          - type: history-graph
            hours_to_show: 12
            entities:
              - entity: sensor.machine_1_state
                name: Machine 1
              - entity: sensor.machine_2_state
                name: Machine 2

      - type: grid
        title: Trends
        column_span: 3
        cards:
          - type: statistics-graph
            title: Daily parts
            period: day
            days_to_show: 14
            stat_types:
              - state
            entities:
              - sensor.cnc_shop_parts_today
          - type: statistics-graph
            title: Daily running hours
            period: day
            days_to_show: 14
            stat_types:
              - state
            entities:
              - sensor.cnc_shop_running_hours_today
```

---

## Example Automations

### High-priority notification when a machine enters alarm

```yaml
alias: "CNC: Machine 1 alarm alert"
trigger:
  - platform: state
    entity_id: binary_sensor.machine_1_alarm
    to: "on"
    for: "00:00:15"
action:
  - service: notify.mobile_app_your_phone
    data:
      title: "Alarm on Machine 1"
      message: >-
        {{ states('sensor.machine_1_active_alarm') or 'Check the control' }}
        (program: {{ states('sensor.machine_1_program') or 'unknown' }})
      data:
        url: "http://192.168.1.20:8080/?machine=m1"
mode: single
```

### Notification when a machine waits too long for an operator

```yaml
alias: "CNC: Machine 1 waiting for operator"
trigger:
  - platform: state
    entity_id: sensor.machine_1_state
    to: "waiting"
    for: "00:10:00"
action:
  - service: notify.mobile_app_your_phone
    data:
      title: "Machine 1 waiting"
      message: >-
        Waiting for operator for 10 minutes
        ({{ state_attr('sensor.machine_1_state', 'waiting_for') or 'check machine' }}).
mode: single
```

### Notification when a cycle finishes

```yaml
alias: "CNC: Machine 1 cycle finished"
trigger:
  - platform: state
    entity_id: sensor.machine_1_state
    from: "running"
    to: "idle"
action:
  - service: notify.mobile_app_your_phone
    data:
      title: "Machine 1 finished"
      message: >-
        {{ states('sensor.machine_1_program') }} completed.
        Parts today: {{ states('sensor.machine_1_parts_today') }}.
mode: single
```

---

## Without an MQTT Broker (REST API)

CNC Machine Monitoring always serves a read-only JSON snapshot at:

- `http://<monitor-ip>:8080/api/ha` — shop totals + every machine
- `http://<monitor-ip>:8080/api/ha?machine=<id>` — a single machine (`404` if not found)

Add this to Home Assistant's `configuration.yaml` (replace the IP and machine IDs):

```yaml
rest:
  - resource: http://192.168.1.20:8080/api/ha
    scan_interval: 15
    sensor:
      - name: "CNC Shop Running"
        value_template: "{{ value_json.shop.machines_running }}"
        state_class: measurement
      - name: "CNC Shop Parts Today"
        value_template: "{{ value_json.shop.parts_today }}"
        unit_of_measurement: "parts"
        state_class: total_increasing
      - name: "CNC Shop Utilization Today"
        value_template: "{{ value_json.shop.utilization_today }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Machine 1 State"
        value_template: "{{ value_json.machines.m1.state }}"
        device_class: enum
        options:
          - running
          - setup
          - warmup
          - paused
          - waiting
          - wait_robot
          - idle
          - alarm
          - offline
      - name: "Machine 1 Program"
        value_template: "{{ value_json.machines.m1.program or '' }}"
      - name: "Machine 1 Parts Today"
        value_template: "{{ value_json.machines.m1.parts_today }}"
        unit_of_measurement: "parts"
        state_class: total_increasing
    binary_sensor:
      - name: "CNC Shop Alarm"
        value_template: "{{ 'ON' if value_json.shop.shop_alarm else 'OFF' }}"
        device_class: problem
      - name: "Machine 1 Alarm"
        value_template: "{{ 'ON' if value_json.machines.m1.alarm else 'OFF' }}"
        device_class: problem
```

---

## Troubleshooting

- **Check broker connectivity**: run `python run.py --doctor` (read-only TCP check for enabled `data/ha.json`).
- **Devices do not appear in Home Assistant**: confirm **Discovery prefix** matches Home Assistant's MQTT integration (`homeassistant` by default), check `Settings → Home Assistant` for connection errors, and ensure MQTT Discovery is turned on in Home Assistant.
- **Entity IDs look different**: Home Assistant prepends the device name to each entity name (e.g. device `"Puma 2600"` + entity `"State"` → `sensor.puma_2600_state`).
- **TLS certificate error**: self-signed certificates fail verification by default; disable **Verify TLS certificate** under *Advanced MQTT*.

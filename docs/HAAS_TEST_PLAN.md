# Haas NGC test plan

What the monitor should do on a Haas NGC for each thing an operator does at the control, so both connections
(Setting 143 Q-commands and the built-in MTConnect agent) can be checked on a real machine, one step at a time.

The expected behaviour comes from the cycle engine (`machine_monitor/engine.py`), the two drivers
(`drivers/haas_mdc.py`, `drivers/mtconnect.py`) and the docs (`docs/TECHNICAL.md`, `AI_HANDOVER.md` 5k).

## How the monitor decides

- **Dashboard states:** RUNNING (a program in MEM), SETUP (running in MDI), PAUSED (inside a cycle but stopped),
  IDLE, ALARM, OFFLINE. A state shows after it has held for 2 s; the machine is read once per second.
- **A cycle (one part)** opens when the machine starts RUNNING in automatic mode. Feed hold, M00/M01,
  subprograms, tool changes and alarms do not end it.
- **A cycle ends** when:
  - the M30 part counter goes up: COMPLETED, reason PART_COUNTER;
  - the machine is back to IDLE for 5 s without the counter going up: ABORTED, reason RESET (a Haas always
    has a part counter, so a stop without it is an aborted part);
  - the connection is lost for 2 minutes: UNKNOWN, reason CONNECTION_LOST.
- **If the counter goes up while the machine is still RUNNING** (M99 loop, bar feeder), the cycle stays open
  until the machine goes IDLE. If it is still running 30 s later, the cycle is split at the moment the counter
  went up.

## What each connection can supply

| Data | Setting 143 (Q-commands, port 5051) | MTConnect (port 8082) |
|---|---|---|
| Running / idle | Q500 status word (BUSY / IDLE) | `Execution` |
| Feed hold | Q500 "FEED HOLD" | `Execution` FEED_HOLD or INTERRUPTED |
| M00 / M01 / single block | not known: may show as IDLE or BUSY | `Execution` OPTIONAL_STOP / PROGRAM_STOPPED (to confirm) |
| Alarm | Q500 "ALARM ON", no text | `EmergencyStop`, Conditions with alarm text |
| Mode (MEM / MDI / JOG) | Q104 | `ControllerMode` |
| Program name | Q500 while idle; while running, the last name seen is kept | `Program` |
| Part counter | Q402 (M30 counter #1), else PARTS in Q500 | `PartCount` (which counter it is: to confirm) |
| Tool in spindle | Q201 | `ToolNumber` (to confirm) |

## Causes of the problems seen on 2026-12-09 (confirmed by the tests, fixed)

- **MTConnect stuck on PAUSED after the program ends:** the Haas agent reports `STOPPED` (never `READY`) after
  M30, Reset and E-stop, and the driver made `STOPPED` PAUSED. Fixed in `drivers/haas_mtconnect.py`: STOPPED is
  idle on a Haas.
- **MTConnect counted one part, then stopped counting:** the agent has no `PartCount` item at all (the M30
  counters are Message items), so a part could only end by reset - which never came because of the PAUSED
  above. Fixed: the counter comes from `M30Counter1`.
- **Setting 143 partly working:** while a program runs, Q500 answers `STATUS BUSY` without a comma, and the
  driver read that as no status at all, so a running machine showed IDLE and no part was ever opened. Fixed
  in `drivers/haas_mdc.py`, together with M00/M01 (part timer), handle jog and the Single Block Reset.

The results in the tables below are from BEFORE these fixes: they show what the monitor did then.

## Re-test after the fixes (2026-12-10, same machine)

Both connections, logged side by side with `tools/haas_record.py`, each fed into the real cycle engine:

| What was done at the control | Setting 143 | MTConnect |
|---|---|---|
| Power cycle, power-up homing | OFFLINE, reconnects by itself; homing = SETUP (`STARTUP_MODE`), no part | OFFLINE, reconnects; homing = SETUP (O00000, timer standing), no part |
| O09990, Opt Stop on: M00 10 s, M01 10 s, Feed Hold 10 s, M30 | RUNNING, PAUSED at each stop, COMPLETED (1 part, 63 s: 26 s running, 38 s paused), IDLE | the same (24 s running, 39 s paused) |
| Single Block, then Reset | PAUSED between blocks; IDLE; ABORTED, 0 parts | the same |
| E-stop during a part, release, Reset | ALARM; IDLE; ABORTED | ALARM with `107 EMERGENCY STOP`; IDLE; ABORTED |
| MDI `G04 P5.` | SETUP, no part | SETUP, no part |
| Real program with tool changes and an M98 sub-program | tool 21 -> 10 -> 21; part named from #4115 (`O01234`); sub-program seen as such; COMPLETED, 107 s | tool 21 -> 10 -> 21; part named from the file; sub-program seen; COMPLETED, 107 s |

## Findings on a VF-3SS, NGC software 100.22.000.1021 (2026-12-10)

**Setting 143**
- **Only one client at a time.** A second connection to port 5051 is accepted, but the two then get each
  other's answers (the recorder's Q500 came back as `MACRO, 9000.0`, the answer to the other connection's
  `Q600 4115`). The monitor, a probe and any other Q-command tool must never be connected together.
- **A network drop can lock it up.** After the cable was out for about 30 s and back in, the connection worked
  again for 30 s, then the control stopped answering (15:07:31). It still accepted TCP connections but never
  answered, not even Q100, and never closed the connections the client closed (13 left in FIN_WAIT_2 on the
  PC). MTConnect kept working. Still stuck after 3 minutes, and still stuck after pressing Reset on the control.
  **Setting 143 off (0) and back to 5051 cured it**: Q100 answered at once and the half-closed connections were
  gone. Not yet known whether every network drop does this. Straight after the restart Q500 answered
  `PROGRAM, O09990, IDLE` (with the name) and macro #4115 `9990`.
- **No alarm number or text.** During alarm 316 (X OVER TRAVEL RANGE) only Q500 `ALARM ON` showed it. Of
  Q100-Q110, Q200-Q205, Q300-Q310, Q400-Q410, Q500-Q510, Q700-Q710, Q800-Q805 and Q900-Q905, only the 13
  documented commands answer (Q100, Q101, Q102, Q104, Q200, Q201, Q300, Q301, Q303, Q304, Q402, Q403, Q500),
  plus Q600. Macro #3000 (programmable alarm) can't be read (`?`). No Haas or vendor page found lists an alarm
  Q-command or alarm variable. Port 9998 (named as a data-collection port by one monitoring vendor) is open
  but sends nothing until asked; not tried further.
- Programmable stop and alarm (test program O09991):
  - `#3006=1 (TEST STOP MESSAGE)`: Q500 stays `STATUS BUSY`, no text anywhere; the timers stop as at M00.
  - `#3000=1 (TEST ALARM)`: Q500 `ALARM ON`, no number or text. The control ends the cycle (last cycle time
    recorded, as at Reset); the program has to be restarted.
  - Neither variable can be read back with Q600: both answer `?`, also while their own stop (#3006) or alarm
    (#3000, alarm 1001 showing in MTConnect) is active. Write-only.
  - All macro variables #1000-#9999 were read with Q600 (tools/haas_scan_macros.py) with no alarm and again
    during E-stop (alarm 107). Only timers (#3001, #3002, #3012, #3020) and the Z position (#5003) changed;
    the one variable holding 107 (#5738) is the tool-38 entry of a per-tool table. No variable holds today's
    earlier alarm numbers either. **There is no alarm variable in #1000-#9999.**
  - Asking for #5031-#5036 and about 140 variables in #6000-#6249 (probably the settings) makes the control
    close the connection (harmless; Setting 143 kept working). The driver must never read those.
  - Per-tool tables (one entry per tool number): #5401-#5500 feed time (s), #5501-#5600 total time (s),
    #5601-#5700 tool life limit (all 0 here: the Haas tool life monitor is not used), #5701-#5800 usage
    counter, #5801-#5900 highest spindle load (%). Tool life over Setting 143 is possible (follow-up).
  - A wait with a reason would need the program to set a common variable (e.g. `#500=1` before the stop,
    `#500=0` after), which Q600 can read. Possible follow-up feature, not built.
- Macro #4115 (last O number) answers `9000` after a program that ends in an O09000 subprogram: the program
  running now, sub-programs included, like MTConnect's `AddressCodes`.
- While running, Q500 answers `STATUS BUSY`, as one field with no comma. The driver expects `STATUS, BUSY`, so
  it finds no status and shows IDLE whenever the machine is running.
- Idle in MEM, Q500 answers `PROGRAM, , IDLE, PARTS, 380`: the program name is empty. In MDI it is `MDI`.
- Q104 answers `STARTUP_MODE` after power-on and `ZERO` during homing; the driver treats both as MANUAL.
- Q104 answers `MDI_JOG` in Handle Jog. The driver checks for "MDI" at the start, so jog shows as MDI.
- Selecting another program changed nothing in any answer, and the name stayed empty after the program had
  run, too. But later (after an MDI session, back in MEM) Q500 answered `PROGRAM, O09990, IDLE` and kept the
  name during the run (`PROGRAM, O09990, FEED HOLD`) and after M30. What makes the name appear is not yet known.
- Selecting another program (1234.nc) made the name empty again.
- Later (15:14-15:16, both programs in User Data): selecting `1234.nc` gives an empty name, selecting
  `O09990.nc` gives `O09990`, at once and without running it. Pressing MEMORY after selecting 1234.nc changed
  nothing. 1234.nc starts with `O01234 (...)`, so the name seems to come from the file name, and
  only when that is an O number. Why O09990.nc was also empty this morning is not known.
- Macro #4115 (last O number) is the reliable name source while running: `9990` throughout the O09990 run,
  `O01234` then `O09000` (its subprogram) during 1234.nc (seen in MTConnect's `AddressCodes`, which is the
  same value).
- Tool in the spindle: Q201 and macro #3026 change at each tool change (within about 1 s); Q200 (tool changes)
  goes up by one.
- Door open during a cycle: Q500 answers `DOOR HOLD` while the door is open, `FEED HOLD` once it is closed.
- The M30 counters (Q402, Q403, macro #3901/#3902) go up at M30, about when the status goes back to IDLE.
  Macro #3024 (last cycle time) changes at the same moment.
- M00 and M01 stops are invisible in the status: Q500 stays `STATUS BUSY`. But the cycle timers stop counting
  during them, within about 2 s, and start again at Cycle Start: Q301 (C.S. TIME, 1 s steps), macro #3021 (same
  timer) and macro #3023 (present part timer, millisecond steps - the best signal). Feed hold stops them too.
  Macro #3022 (feed timer) only counts during feed moves.
- Feed hold: Q500 answers `PROGRAM, , FEED HOLD, PARTS, n` (with the program name empty), so it reads PAUSED.
  A dwell keeps running during feed hold.
- Opt Stop on/off: macro #3033 (1 / 0). Single Block on/off: macro #3030 (1 / 0).
- Single block: Q500 answers `PROGRAM, , SINGLE BLOCK STOP, PARTS, n` between blocks.
- Reset pressed with Single Block on leaves Q500 on `SINGLE BLOCK STOP`; it only goes to IDLE after another
  Reset (or, presumably, the next start).
- Both M30 and Reset update the last cycle time (Q303, macro #3024); only M30 moves the counter. That is a
  "cycle ended" signal for both ways a program can end.

**MTConnect (agent version 1.2, sender NGC)**
- Idle answers `Execution` = `STOPPED`, which the driver shows as PAUSED. The machine is never IDLE, so a cycle
  can never end by reset.
- No `PartCount` item: the M30 counters are Message items `M30Counter1` / `M30Counter2`.
- No tool number item.
- Homing after power-on is `ACTIVE` in `AUTOMATIC`, so it opens a cycle.
- At M30, `Execution` goes `ACTIVE` -> `STOPPED` and `M30Counter1` goes up in the same update. `LastCycle`
  gets the cycle time.
- Programmable alarm `#3000=1 (TEST ALARM)`: `ActiveAlarms` = `<Alarm alarmNumber="1001">1001 (TEST ALARM)`, so an
  "alarms = waiting for operator" rule can match it. Programmable stop `#3006=1 (TEST STOP MESSAGE)`: the
  message appears nowhere; `Execution` stays `ACTIVE`, `DHMT_Codes` shows M00, `ThisCycle` stops counting.
- The agent publishes some macro variables in Message items `MacroRange1`-`MacroRange6` (lists of values) and
  `MacroDispl1`/`MacroDispl2`; which variables they hold is not yet known.
- M00 and M01 stops are invisible in `Execution` (stays `ACTIVE`), but `ThisCycle` (AccumulatedTime, whole
  seconds) stops counting during them. Because it only counts in whole seconds, it needs about 2.5 s without
  change before it can be called stopped.
- Feed hold: `Execution` = `FEED_HOLD`. Single block stop: `INTERRUPTED`, with `ControllerMode` =
  `SEMI_AUTOMATIC` while Single Block is on.
- Reset: `Execution` = `STOPPED`, the same as after M30. Only `M30Counter1` tells them apart. `LastCycle` is
  updated on both.
- `AddressCodes` holds the O number of the running program (`O09990`), and `DHMT_Codes` the last M code (01,
  97, 99, 30 as the program went through them).
- Alarms: `EmergencyStop` TRIGGERED/ARMED; Condition `MachineCondition` Fault/Normal (no text, no code);
  Message `ActiveAlarms`: `NO ACTIVE ALARMS` as plain text when clear, and while an alarm is active, nested
  XML instead of text:
  `<Haas><Alarms><Alarm alarmNumber="107" timestamp="...">107 EMERGENCY STOP</Alarm></Alarms></Haas>`
  (another example: `alarmNumber="316"`, `1.316 X OVER TRAVEL RANGE`). The driver reads only an item's own
  text, so it sees an empty string and shows no alarm text. Reading the nested `Alarm` elements gives number
  and text.
- Door open: only `FEED_HOLD`, no separate door state.
- Tool: no `ToolNumber` item, but the Message `Pocket` holds it: a list with one entry per tool number (entry 1 =
  T1), each the pocket the tool is in, `-101` = no pocket, and **`0` = in the spindle**. At `M06 T10` entry 10
  went from 2 to 0 and entry 200 (the tool that came out) from 0 to 2; at `M06 T21` entry 21 became 0. This
  matches Q201 exactly.
- `DHMT_Codes` is D, H, M, T of the last blocks: its T is the last T word, which is the next tool when the
  program pre-stages one (T21 right after `M06 T10`). Not usable for the tool in the spindle.
- `AddressCodes` is the last value of every address A-Z (macro #4101-#4126); its 15th field (O, macro #4115)
  is the program running now: `O01234` for 1234.nc, then `O09000` while in its M98 subprogram.
- `Program` stays on the main program through `M98` subprogram calls (`LoopsRemaining` shows the call).
- MDI: `ControllerMode` = `MANUAL_DATA_INPUT`, `Execution` `ACTIVE` while a block runs.
- E-stop during a program: `Execution` goes `STOPPED` in the same update as `EmergencyStop` TRIGGERED.

## Test program

Some tests need a program that runs without cutting. Before running this one, check it on your machine: it
only dwells (`G04`), stops (`M00`, `M01`) and calls a subprogram in the same file (`M97`). It has no axis or
spindle moves. The same program is in [haas/O09990.nc](haas/O09990.nc), ready to copy to the control.

```
%
O09990 (MONITOR TEST - NO MOTION)
G04 P5.
M00 (TEST STOP - PRESS CYCLE START)
G04 P5.
M01 (TEST OPTIONAL STOP)
G04 P5.
M97 P1000
G04 P5.
M30
N1000 (LOCAL SUB)
G04 P10.
M99
%
```

## Tests

Each test: what you do at the control, then what the dashboard and the cycle log should show. Record the raw
data of both connections at the same time; the "Setting 143" and "MTConnect" columns get the result
(pass / fail and what it showed).

### A. Idle and connection

| # | Do at the control | Expected | Setting 143 | MTConnect |
|---|---|---|---|---|
| 1 | Nothing: machine on, a program selected in MEM, not running | IDLE, mode AUTO, program name and part count shown | IDLE, AUTO, parts OK; **no program name** (`PROGRAM, , IDLE`) | **PAUSED** (`STOPPED`), AUTO, program OK; **no part count** |
| 2 | Select a different program | The new program name shows, still IDLE | **no name** (empty) | name OK; still **PAUSED** |
| 3 | Switch to MDI, then to Handle Jog | Mode MDI, then MANUAL; still IDLE | MDI OK; Handle Jog = `MDI_JOG`, shown as **MDI** | MDI OK, MANUAL OK; still **PAUSED** |

### B. A normal part

| # | Do at the control | Expected | Setting 143 | MTConnect |
|---|---|---|---|---|
| 4 | Cycle start on the test program (Opt Stop off) | RUNNING within about 3 s; a cycle opens with name O09990 | **IDLE throughout** (`STATUS BUSY` not read); no cycle | RUNNING, cycle opens as O09990.nc (and closes the homing "cycle" as UNKNOWN) |
| 5 | Program reaches M00: wait 10 s, then Cycle Start | PAUSED during the stop, RUNNING again after; still the same cycle | **not visible**: `STATUS BUSY` throughout the 17 s stop | **not visible**: `ACTIVE` throughout |
| 6 | Program reaches M30 | Part count +1; cycle closed COMPLETED, reason PART_COUNTER; IDLE within about 5 s | counter +1 at M30 OK; no cycle to close; IDLE OK; still **no program name** | **cycle not closed**, **PAUSED** (`STOPPED`); `M30Counter1` +1 at the same moment |
| 7 | Run it again, with Opt Stop on | PAUSED at M01, RUNNING after Cycle Start; COMPLETED at M30 | **M01 not visible** (BUSY); Opt Stop switch = macro #3033; counter +1 OK | **M01 not visible** (ACTIVE); the second run joined the first, still-open cycle |
| 8 | Run it in Single Block | PAUSED between blocks (or RUNNING throughout); one cycle; COMPLETED at M30 | PAUSED between blocks OK (`SINGLE BLOCK STOP`); **IDLE** while a block runs (`STATUS BUSY`); switch = macro #3030 | PAUSED between blocks OK (`INTERRUPTED`); mode `SEMI_AUTOMATIC` = AUTO OK |
| 9 | Run one of your real programs with tool changes | One cycle; tool number follows each tool change; COMPLETED at M30 | tool OK: Q201 200 -> 10 -> 21 at each M06; **IDLE throughout**; **no program name**; counter +1 OK | program `1234.nc` stays through M98 subprograms OK; **no tool**; **cycle not closed**, PAUSED after M30 |

### C. Interruptions

| # | Do at the control | Expected | Setting 143 | MTConnect |
|---|---|---|---|---|
| 10 | Start, Feed Hold for 10 s, Cycle Start again | PAUSED, then RUNNING; one cycle; pause time recorded | PAUSED OK (`FEED HOLD`); after resume **IDLE** (`STATUS BUSY`) | PAUSED OK (`FEED_HOLD`), RUNNING after resume OK |
| 11 | Start, open the door (if your door setting allows it) | PAUSED; RUNNING again after closing it and Cycle Start | PAUSED OK (`DOOR HOLD` while open, `FEED HOLD` once closed); **IDLE** after resume | PAUSED OK (`FEED_HOLD`, no separate door state); RUNNING after resume OK |
| 12 | Start, then Reset in the middle of the program | IDLE; cycle closed ABORTED, reason RESET; part count unchanged | Reset with Single Block on: **stays `SINGLE BLOCK STOP` (PAUSED)** until a second Reset; then IDLE. Last cycle time updated, counter unchanged | **PAUSED** (`STOPPED`, same as after M30); last cycle time updated, counter unchanged |
| 13 | Start, then E-stop during a dwell | ALARM (MTConnect: with alarm text); after Reset, IDLE and the cycle ABORTED | ALARM OK (`ALARM ON`); IDLE after Reset OK; no cycle (`STATUS BUSY`) | ALARM OK; alarm text is in `ActiveAlarms` as nested XML, which the driver **can't read yet**; **PAUSED** after Reset |
| 14 | E-stop while idle | ALARM, no cycle | ALARM OK (seen at power-on) | ALARM OK (seen at power-on) |

### D. Not a part

| # | Do at the control | Expected | Setting 143 | MTConnect |
|---|---|---|---|---|
| 15 | MDI: run a block (e.g. `G04 P5.`) | SETUP while it runs, no cycle in the log | **IDLE** (`STATUS BUSY`); program `MDI` | SETUP OK (`ACTIVE` in `MANUAL_DATA_INPUT`); **PAUSED** after |
| 16 | Reset the M30 counter on the control | Part count drops; no cycle, no error | | |
| 17 | Only if you use them: M99 at the end of the program (Setting 118 "M99 bumps M30 counters") | Each pass counts a part; cycles split at each counter step | | |

### E. Connection

| # | Do at the control | Expected | Setting 143 | MTConnect |
|---|---|---|---|---|
| 18 | Unplug the network (or switch the machine off) while idle | OFFLINE after the connection timeout | OFFLINE OK (timeout after 4 s); the error asks "is Setting 143 set to 5051?", misleading when the network is down | OFFLINE OK (timeout after 6 s) |
| 19 | Plug it back in (or switch on) | Reconnects by itself; IDLE | reconnects OK within ~2 s; IDLE OK; **but 30 s later the control stopped answering** (see findings) | reconnects OK within ~2 s; **PAUSED** (`STOPPED`) |
| 20 | Unplug during a cycle for more than 2 minutes | OFFLINE; cycle closed UNKNOWN, reason CONNECTION_LOST | | |

## How the raw data is recorded

- **MTConnect** answers `GET http://<ip>:8082/current` with every data item. Read twice a second, every
  value that changes is logged with its time, including the items the monitor ignores today.
- **Setting 143** only answers questions. Asking a fixed list of Q-commands every second and logging every
  answer that changes gives the same kind of record, accurate to about a second. A state that lasts less than
  a second can be missed.
- Both are logged at the same time to one file, so each step gives both answers. The recording goes in
  `data/` (not in git), because it holds the machine's address and program names.

# NEBULA Ball & Robot: project status

_Last updated: 2026-12-03 · app version 0.3.0 · database schema v1_

**Approval:** the v0.2.0 software build (production architecture, no mocks) was approved by the project owner on 2026-12-03. That approval covers the software only. ECI integration and physical robot validation are still open (§9).

**v0.3.0 (2026-12-03):** ECI show-socket integration written against the ECI source (`nebula-eci-reference`, github.com/aakashb-Nebula/Nebula-Expo @ dbf8f8e) and checked against ECI's own show code in a scratch harness, then **live-tested against the running ECI application** (backend + frontend from the repo, §5). Robots R1–R5 show ECI Phases 1–5 (confirmed by the project owner); Phase 6 stays on its own ECI display PC. Not yet tested on the exhibition network, on the CPUs A/B/C, or with robots.

## 1. Summary

| Area | Software status | Validated against the real system? |
|---|---|---|
| Robot state machines (9 states) | Implemented, unit-tested | n/a (software) |
| Command lifecycle (ACK / NAK / DONE, timeouts, idempotency) | Implemented, unit-tested | **No.** Needs real controllers |
| Ball relay scheduler (confirmed RELEASE / CATCH) | Implemented, unit-tested | **No.** Needs real controllers and taught programs |
| Kawasaki TCP driver | Implemented, tested against an in-process TCP test peer | **No.** The protocol is a **PROPOSED** contract (§6) |
| Persistence and restart recovery (SQLite) | Implemented, unit-tested | n/a (software) |
| Operating modes (PRODUCTION / COMMISSIONING / MAINTENANCE) | Implemented, unit-tested | n/a |
| NEBULA ECI integration | Implemented (decoder `eci_show_v1`, observer socket) | **Yes, on the laptop:** live run against the running ECI app, one test visitor through Phases 1–5, 0 mismatches (§5). Not yet on the exhibition network / with ECI's own .env |
| Visitor-driven presenting (automation) | Implemented, incl. lowering `present_lead_s` ahead; active only in PRODUCTION, armed, ECI connected | **No.** Needs live ECI and real robots |
| Kiosk pages (5) | Implemented. Host ECI's own `/display/phase-k` page when the robot can present | ECI's display page loaded inside the kiosk with the live ECI frontend (laptop browser). Not yet on CPUs A/B/C |
| Supervisor dashboard | Implemented | Checked in a browser on the laptop only |
| Physical robot validation | **Not started** | **No** |

**Nothing in this app has been tested with a Kawasaki controller.** The ECI link has been live-tested on this laptop (§5). All tests are software tests. In the robot and relay tests, the controller is a test-only double that reports exactly what each test tells it to (controlled fault injection).

NEBULA ECI is a separate application. A read-only reference clone of its source is in `../nebula-eci-reference` (never modified). This app only observes ECI's show socket; it never sends ECI commands and never registers as a display or employee.

## 2. Completed components

- **Robot state manager** (`app/manager.py`)
  - Validated state machines for R1–R5, with every transition recorded (reason, actor, time).
  - Commands carry unique IDs, and only one command can be open per robot.
  - Physical state changes only on controller confirmation: an ACK, a DONE, a RELEASE or CATCH event, or a status read. Elapsed time is never treated as success.
  - Stale events are rejected: wrong session, a sequence number that isn't higher than the last, a command that isn't open, or a step out of order. Rejected events are still stored, with the reason.
  - Reconciliation reads the controller's status and never moves the arm. A busy controller is waited for, not commanded.
- **Ball relay scheduler** (`app/relay.py`)
  - Ownership of the ball is exclusive.
  - THROW → ACK → **confirmed RELEASE**, then CATCH → ACK → **confirmed CATCH**. Ownership moves only on the confirmed CATCH.
  - A missing confirmation stops that pass. The robot is faulted on a timeout; a NAK only drops the ball.
  - Robots that are unavailable or have no connected screen are skipped.
  - When the coordinator needs a robot back, the relay lets the current pass finish first.
  - Every pass is stored. The relay never restarts automatically after a restart.
- **Kawasaki controller communication** (`app/controllers/`)
  - A typed controller interface, a line-protocol codec, and a TCP driver.
  - The driver handles connect timeout, reconnect with growing delays, a HELLO identity check and a heartbeat watchdog.
  - Protocol errors are reported, never guessed around.
- **ECI integration adapter** (`app/eci.py`)
  - Read-only. Disabled by default. Pluggable decoder.
  - The default decoder (`unverified`) derives nothing. Raw frames are kept only for later protocol analysis.
- **Event processing** (`app/automation.py`)
  - Turns ECI phase information into robot actions in this order: visitor next → finish the relay action → PRESENT; visitor busy → stay down; phase free → wait the idle delay → RAISE.
  - Active only in PRODUCTION, when armed, and when ECI is READY.
- **Operating modes** (`app/modes.py`)
  - The mode is stored and survives restarts. The ARMED flag is not stored: after a restart, an operator must arm again.
  - Every action needs a named operator.
- **Kiosk screen management**
  - `app/kiosk.py` (what each screen shows) and `app/screens.py` (screen connections and CPU A/B/C status). Neither contains any robot-control logic.
- **Persistence** (`app/storage.py`) and **structured logging** (`app/events.py`): SQLite in WAL mode, plus a JSONL log file.
- **Frontend**
  - Supervisor dashboard: mode panel, ECI panel, relay, CPUs and screens, robot cards and detail, history, commands and faults tabs, event log, kiosk previews.
  - Kiosk page: 3D ball, the ECI display layer, and status cards.

## 3. Architecture and module boundaries

```
             NEBULA ECI (separate app, 5173/8000) ──read-only WS──►  eci.py (adapter + decoder)
                                                                         │ PhaseInfo (only if READY)
 dashboard ◄──WS/REST──  main.py (API, wiring, mode policy, failure policy)  ◄── modes.py
 (React)                    │            │              │
                            ▼            ▼              ▼
                     automation.py   relay.py      kiosk.py ──► screens.py ──WS──► kiosk pages on CPU A/B/C
                            │            │
                            ▼            ▼
                        manager.py (state machines, commands, reconciliation)
                            │                         │
                            ▼                         ▼
                   controllers/kawasaki_tcp.py   storage.py (SQLite) + events.py (JSONL)
                            │ TCP (robot VLAN)
                            ▼
                   Kawasaki controllers R1–R5 (taught AS programs)
```

Rules:
- Only `manager.py` changes robot state.
- Only `manager.py` sends commands. Automation, the relay and the API all go through `manager.execute()`.
- `kiosk.py` and `screens.py` never control robots.
- `eci.py` never sends application messages to ECI.
- The laptop sends only high-level commands (HOME, PRESENT, RAISE, THROW, CATCH). It never sends motor, joint, brake or trajectory commands.

### Robot states

States:
- `OFFLINE`: the initial state. The controller's status hasn't been read since start-up.
- `COMMUNICATION_LOST`: the link was up and then dropped.
- `HOME`: the arm is home and idle.
- `RELAY`: the arm is home and taking part in the relay.
- `PREPARING`: PRESENT was acknowledged and the screen is lowering.
- `PRESENTING`: the screen is down. Known from a DONE or a status read.
- `RETURNING`: RAISE or HOME was acknowledged and the arm is moving up.
- `FAULT`: a controller error, a timeout, or a pose that isn't one of the taught poses.
- `MAINTENANCE`: an operator has taken the robot out of service.

The allowed transitions are listed in `app/models.py` (`ALLOWED`). Any other transition is rejected.

A robot can leave `OFFLINE` or `COMMUNICATION_LOST` only after a status read. The read puts it in `HOME`, `PRESENTING`, `FAULT` or `MAINTENANCE`.

### Failure handling

| Event | Behaviour |
|---|---|
| Controller link lost | The open command is marked LINK_LOST (outcome unknown). The robot goes to COMMUNICATION_LOST and leaves the relay; the ball is dropped. |
| Controller reconnects | The status is read. The robot settles into the pose the controller reports. **Nothing is resent or resumed.** |
| No ACK / RELEASE / CATCH / DONE in time | The command is marked FAILED, the robot goes to FAULT and a fault is recorded. A status read is needed before the robot is used again. |
| NAK | The command is marked REJECTED. The robot's state doesn't change. |
| Controller ERROR event | The robot goes to FAULT and a fault is recorded. ERROR events are always accepted from the current session. |
| Robot in FAULT | Clear fault = a status read. A HOME is allowed only after a status read that came **after** the fault and shows no error. |
| App restart | Stored states are shown as "last known" only. Open commands are marked ABANDONED. Relay ownership is cleared and open passes are marked ABORTED. The relay stays OFF and production is not armed. Every robot stays OFFLINE until its status has been read. |
| ECI disconnect (policy "hold") | Production is disarmed and the relay stops. Robots hold their position. An operator must re-arm after checking the system. |
| Kiosk screen / CPU disconnect | The screen shows as offline. With `require_screen`, the relay skips that robot. |
| Ball & Robot server lost (seen from a kiosk) | The kiosk shows "Ball & Robot server unavailable" and keeps reconnecting. |

### Operating modes

- **PRODUCTION**
  - To enter it, ECI must be READY (connected, with a verified decoder) and every robot that isn't in maintenance must be verified.
  - Robot movement comes only from automation and the relay, after an operator ARMs production.
  - No manual movement commands.
- **COMMISSIONING**
  - Individual commands and relay tests, each approved by a named technician.
  - No visitor events.
- **MAINTENANCE**
  - HOME, PRESENT and RAISE only, and only for robots in MAINTENANCE state.
  - The relay and automation are off.

No mode generates visitor data.

## 4. Database schema (SQLite, `backend/data/ballrobot.sqlite3`, v1)

| Table | Purpose | Key columns |
|---|---|---|
| `meta` | Schema version, current mode, who changed the mode and when | key, value |
| `robots` | Last persisted state of each robot (shown as "last known" after a restart) | robot_id, state, since, reason, pose, fault, link_up, last_status (JSON) |
| `state_history` | Every state transition | event_id, robot_id, old_state, new_state, reason, actor, at |
| `commands` | Every command: lifecycle and outcome | command_id (unique), request_id (UNIQUE, for idempotency), robot_id, name, source, actor, mode, status, created/sent/acked/completed_at, detail |
| `controller_events` | Every event received from a controller, accepted or rejected | event_id, robot_id, session, seq, command_id, kind, data, accepted, reject_reason, received_at |
| `relay_passes` | Every ball handover | pass_id, ball_id, from_robot, to_robot, skipped, throw_command, catch_command, started/released/caught_at, outcome, detail |
| `relay_state` | Current ball owner (cleared on restart) | ball_id, owner |
| `faults` | Fault history | fault_id, robot_id, source, message, command_id, raised_at, cleared_at, cleared_by |
| `log` | Structured event log (also written to `data/events.jsonl`) | event_id, seq (continues across restarts), at, level, kind, robot_id, message, data |
| `eci_frames` | Raw ECI frames for protocol analysis (capped) | id, at, size, text |

Possible command statuses:
- `PENDING`, `SENT`, `ACKED` (still open)
- `DONE`, `REJECTED`, `FAILED`, `TIMEOUT`, `LINK_LOST`, `ABANDONED` (closed)

On start-up the app refuses to run against a database whose schema version doesn't match.

## 5. NEBULA ECI integration (show socket, decoder `eci_show_v1`)

Source of the contract: `nebula-eci-reference/backend/app/api/v1/show.py`, `backend/app/services/show_manager.py`, `docs/MULTI_SCREEN.md` (commit dbf8f8e). Nothing in the ECI repository was changed.

**Connection.** `ws://127.0.0.1:8000/api/v1/show/ws?role=ball-robot` (ECI's backend on the same laptop; through Vite it is `ws://<laptop>:5173/api/v1/show/ws`). ECI has no authentication on this socket. A socket without `screen=` / `employee=` is a plain observer: it gets a full snapshot on connect and after every change and has no effect on ECI's scheduling. `config.toml` **refuses** a URL containing `screen=` (ECI would treat this app as a display PC and give it visitors) or `employee=`. The adapter sends no application messages (only WebSocket protocol pings).

**What is read (per display station k = Phase k).**

| PhaseInfo | From ECI's snapshot |
|---|---|
| `busy` | `stations[k].owner` is set (PLAYING, PAUSED, COMPLETED = phase done but waiting for the next PC, FEEDBACK) |
| `next_pending` | `stations[k].queue` / `next` not empty |
| `screen_online` | `stations[k].connected` (ECI marks a display offline after 7 s without pings) |
| `next_due_at` | Earliest time a visitor upstream needs station k, from that visitor's own ECI clock: `remaining` of its running stage (laptop introduction = stage 0, station j = stage j) + the `durations` ECI set for the stages in between. Optimistic if a station in between is busy (the robot lowers early, never late). Visitors waiting or paused give none. |
| `station_state` | `stations[k].state` (shown on the dashboard) |

Snapshots with a lower `seq` than the last one on the same connection are ignored; on reconnect the first snapshot is taken as-is. On disconnect all phase data is dropped (policy "hold": production disarmed, relay stopped, robots hold position).

**Why robots lower ahead (`present_lead_s`, default 20 s).** ECI gives a free, online station to the next visitor instantly, so the screen must already be lowering when the previous phase ends. Default ECI phase lengths: laptop 20 s, Phase 1 15 s, Phases 2–6 27 s. The lead must be at least the measured PRESENT time (commissioning).

**ECI's display on the robot screen.** ECI plays each phase live in its own page `/display/phase-k`; there is no video URL. That page must stay connected for ECI to count the station online. So the kiosk keeps it loaded (hidden behind the ball) when `eci.display_url` is set **and** the robot can present: coordination is active (PRODUCTION, armed, ECI connected) or the screen is already lowering/lowered, and the robot is not OFFLINE / COMMUNICATION_LOST / FAULT / MAINTENANCE. Otherwise the page is not loaded, ECI sees the station offline and, by its own rules, holds visitors until it is back (the ECI admin can still "Start anyway"). Dashboard thumbnails never load it.

Mapping (confirmed by the project owner, 2026-12-03): R1–R5 → ECI Phases 1–5. ECI Phase 6 (with the contact form) stays on its own ECI display PC.

**Verification.**

1. *Recorded frames* (software test): frames from ECI's own show router and ShowManager (unmodified copy in a scratch harness, simulated display sockets, two test visitors) are in `backend/tests/fixtures/eci_show_frames.jsonl` and drive `tests/test_eci_show.py`: introduction, queue for PC1, display phase-3 unplugged (OFFLINE + waiting visitor), reconnection and allocation, PC6 contact form.
2. *Live test on the laptop, 2026-12-03.* ECI was run from a separate copy of the repo (commit dbf8f8e, code unchanged; backend `uvicorn app.main:app` on 127.0.0.1:8000, frontend `npm run dev` on 5173). Ball & Robot ran on 7000 with the default config.
   - Ball & Robot connected as an observer. ECI's state showed **no extra display or employee** (all stations 0 connections, no employee online).
   - ECI's `/display/phase-k` page **loads inside the robot kiosk** (no frame-blocking headers). While loaded, ECI counts that station online; **hidden** (as behind the ball) it stays online and ECI does not flag it as hidden; removed, ECI marks it offline.
   - **One test visitor** ("BALL-ROBOT LIVE TEST", sector general, ECI's normal API: session → prepare → register → intro with the default 20 / 15 / 27 s lengths) went laptop → PC1 … PC5 with display pages for Phases 1–5 loaded in the kiosk tab. Ball & Robot's decoded station state, busy and queue were compared with ECI's own `/show/state` every second for 165 s: **0 mismatches**. Predicted phase starts vs actual: Phase 1 20/20 s, Phase 2 35/36 s, Phase 3 62/63 s, Phase 4 89/89 s, Phase 5 116/117 s, all predicted from the moment the introduction started (so each robot gets its full `present_lead_s`). The test visitor was cancelled afterwards.
   - **ECI stopped:** Ball & Robot went NOT CONNECTED within one retry, dropped all phase data, and logged one line per change of state. When ECI came back it reconnected by itself.
   - Limits of this run: robots were OFFLINE (no controllers), so no movement or kiosk view switching was exercised; ECI ran without its `.env` (a placeholder Gemini value only so it could start, no Supabase), so company identification was skipped via ECI's unlisted-company path; everything ran on one laptop, not over the exhibition network.
   - Notes for the ECI team (ECI not changed): `soundfile` is imported by `film_timeline_service.py` but missing from `backend/requirements.txt`; ECI does not start without `GEMINI_API_KEY` (created at import by `company_researcher.py`).

**Still to do:**
1. On the exhibition setup, set `display_url` to `http://<laptop-LAN-IP>:5173/display/phase-{phase}` and confirm the kiosk on CPUs A/B/C loads ECI's page (Chrome `--autoplay-policy=no-user-gesture-required`).
2. Retire (or don't start) the separate ECI display PCs for Phases 1–5: two pages for the same `phase-k` would both play.
3. Check the mini-PCs can render the ball scene and ECI's film page together.
4. With robots: a full visitor through Phases 1–5, measuring that each screen is down before its phase starts (adjust `present_lead_s`).

## 6. Controller protocol requirements (PROPOSED, to be agreed with the Kawasaki integrator)

The transport is TCP on the robot VLAN. The laptop is the client and connects to `<controller ip>:<port>`; the port is configured in `[controllers]` and is still TBC. Messages are ASCII lines ending in LF.

**Laptop → controller**

| Message | Meaning |
|---|---|
| `CMD <command_id> <HOME\|PRESENT\|RAISE\|THROW\|CATCH>` | Run the taught program |
| `STATUS <request_id>` | Report actual status |
| `PING <n>` | Heartbeat, sent every `heartbeat_s` |

**Controller → laptop**

| Message | When |
|---|---|
| `HELLO <robot_id> <session_id> [k=v…]` | First line after connecting. A new session_id for every connection or boot. A wrong robot_id is rejected. |
| `ACK <command_id>` / `NAK <command_id> <reason>` | The command was accepted or refused, before any motion starts |
| `EVT <seq> <command_id\|-> RELEASE` | The THROW program reached its release keyframe |
| `EVT <seq> <command_id> CATCH` | The CATCH program reached its catch keyframe |
| `EVT <seq> <command_id> DONE` | The program finished (the arm is in the target pose) |
| `EVT <seq> <command_id\|-> ERROR code=… message=…` | Controller error, including E-stop and collision |
| `STATUS <request_id> pose=<HOME\|PRESENT\|OTHER> busy=<command_id\|-> error=<code\|-> mode=<REPEAT\|TEACH…> estop=<0\|1>` | Reply to STATUS |
| `PONG <n>` | Reply to PING |

**Requirements for the AS program:**
- `seq` increases strictly within a session.
- Every event carries the command_id it belongs to.
- THROW must report RELEASE before DONE, and CATCH must report CATCH before DONE.
- Refuse (NAK) any command while another is running, or when the arm is not in the program's start pose.
- Report the actual pose from the controller's own position check against the taught HOME and PRESENT poses.
- A command must never be executed twice.
- After a reconnect, the controller must not resume or repeat anything because of the new connection.
- Safety functions (E-stops, Cubic-S zones, fences) stay in the controller and safety hardware. **This app is not a safety system.**

**Still to be confirmed with the integrator:**
- the port
- the TCP server implementation in AS (TCP_LISTEN/ACCEPT)
- string length limits for command IDs (currently 32 hex characters)
- the pose tolerance
- how teach mode and E-stop are reported
- realistic timeouts per program, measured on the taught programs

## 7. Configuration (`backend/config.toml`)

| Section | Key settings |
|---|---|
| `[server]` | host 0.0.0.0, port 7000 |
| `[app]` | `initial_mode` (first start only), `data_dir` |
| `[relay]` | `grasp_ms` 4500, `enter_ms`, `exit_ms`, `flight_min_ms` 600 / `flight_max_ms` 1000, `flight_per_skip_ms`, `respawn_ms`, `require_screen` |
| `[controllers]` | `driver` = kawasaki_tcp, `port` (TBC), connect/reconnect, heartbeat 1.0 s / timeout 3.5 s, `ack_timeout_s`, `status_timeout_s`, `release_timeout_s`, `catch_timeout_s`, `[controllers.done_timeout_s]` per command (TBC) |
| `[eci]` | `enabled` = true, `url` = ws://127.0.0.1:8000/api/v1/show/ws?role=ball-robot (no `screen=`/`employee=`, enforced), `decoder` = eci_show_v1, `display_url` (empty until the laptop LAN IP is set), `present_lead_s` 20, reconnect, `silence_timeout_s` 0, `record_frames`, `idle_delay_s` 8, `on_disconnect` = hold |
| `[cpus]`, `[[robots]]` | R1/R2 → CPU A, R3/R4 → CPU B, R5 → CPU C. Robot IPs 192.168.20.11–15. Optional per-robot `port` |

Environment overrides: `BALLROBOT_CONFIG` (config file path) and `BALLROBOT_DATA` (data directory).

Settings that can be changed while the app runs:
- grasp period: 1–20 s
- idle delay: 0–600 s

## 8. Test results (software only)

Run on 2026-12-03 on the master laptop (Windows 11, Python 3.13, Node, TypeScript 5.6.3):

| Suite | Tests | Result |
|---|---|---|
| `test_states_protocol.py`: state machine (valid and invalid transitions), protocol codec, malformed lines | 41 | passed |
| `test_manager.py`: start-up verification, reconciliation per status, busy controller, ACK/DONE lifecycle, NAK, ACK and DONE timeouts, duplicate commands and request IDs, invalid commands, stale and out-of-order events, link loss and recovery, faults, clear fault, supervised HOME, maintenance, history | 21 | passed |
| `test_relay.py`: order, exclusive ownership, CATCH and RELEASE timeouts, NAK, skipping, no-screen skip, finishing the relay action on a release request, link loss during a pass, disable, settings | 11 | passed |
| `test_recovery.py`: restart reconciliation without movement, maintenance kept across restart, open pass aborted, database reopen and integrity, schema mismatch, log sequence continuing | 6 | passed |
| `test_eci_automation.py`: disabled adapter, unverified decoder derives and sends nothing, disconnect clears data and reconnects, phase-driven PRESENT and delayed RAISE (test-only decoder), inactive coordination never moves | 5 | passed |
| `test_kawasaki_tcp.py`: connect, command and status over real TCP to a test peer; identity check; heartbeat loss and reconnect; protocol errors; sending without a link | 5 | passed |
| `test_eci_show.py`: decoder on frames recorded from ECI's own code (idle, introduction due, queue, offline station, reallocation, ignored frames, stale seq, reset), observer-only URL check, lead-time PRESENT and delayed RAISE driven by recorded frames, disconnect, kiosk ECI-page hosting rules | 12 | passed |
| `test_api.py`: state shape, ECI not connected, operator required, idempotent commands, production blocked, maintenance rules, relay and views, fault endpoints, screen WebSocket and previews | 8 | passed |
| **Backend total** | **109** | **109 passed** (3 consecutive runs, no flakes) |
| Frontend: `ballMotion.test.ts`, `format.test.ts` | 8 | passed. Typecheck and production build clean |

The `test_eci_automation.py` tests use a **test-only** decoder for a made-up frame format to exercise the adapter in isolation. ECI compatibility is covered by `test_eci_show.py` (recorded frames, see §5); the visitors in those frames are harness test visitors, not exhibition data. The FakeController (tests/fakes.py) and the TCP test peer are test scaffolding only. They are not part of the application.

**Live check (laptop, no hardware):**
- The app runs on port 7000.
- ECI shows NOT CONNECTED when ECI is not running, CONNECTED with live station data when it is (see §5 live test).
- All 5 robots show OFFLINE, because they can't reach 192.168.20.11–15:49152.
- PRODUCTION is blocked, with its reasons listed.
- Kiosk `/screen/R3` shows "Phase 3 · Robot not available" and "NEBULA ECI connection unavailable".
- The dashboard asks for an operator name before any action.

## 9. Outstanding dependencies and open items

1. **NEBULA ECI on the exhibition setup** (§5 "Still to do"): live-tested on the laptop; still needs the laptop's LAN IP for `display_url`, a check on CPUs A/B/C, and the decision to retire the separate ECI display PCs for Phases 1–5.
2. **Kawasaki integrator**: agree and implement the AS-side protocol (§6). Confirm:
   - controller generation and installed options (TCP/IP socket, Cubic-S)
   - the port
   - the timeouts
   - the taught programs: HOME, PRESENT, RAISE, THROW, CATCH
3. **Physical validation, not started:**
   - commissioning tests per robot at reduced speed
   - measured ACK, keyframe and DONE timing
   - the 240 fps sync check of RELEASE/CATCH against the screen
   - E-stop, link-loss and power-loss drills
   - an 8-hour soak test
4. **Security:** the dashboard and API have no authentication. Operator names are self-declared. Before production, restrict access to the laptop and staff, for example with a login or by network binding.
5. **Network:** robot VLAN 20 must be reachable from the laptop. Allow inbound TCP 7000 on the laptop for the CPUs.
6. **Log retention:** `events.jsonl` and the SQLite tables grow without limit. A rotation/archive policy is needed.
7. **Kiosk start-up fallback:** if port 7000 is down when a CPU boots, the kiosk can't load. Decide on a launcher behaviour (the ECI display URL pattern is now known: `/display/phase-k` on port 5173).
8. **Phase 1 data:** the old simulated-run log is kept as `backend/data/events-phase1-simulated.jsonl` for reference only.

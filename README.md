# NEBULA Ball & Robot

This app runs on the master laptop, separate from NEBULA ECI. ECI keeps ports 5173/8000 and none of its files are touched.

- The laptop decides **what** and **when** by sending only HOME, PRESENT, RAISE, THROW or CATCH to each Kawasaki controller. The controller decides **how**, using its taught programs.
- **Status, architecture, schema, integration contracts, test results and open items:** see [PROJECT_STATUS.md](PROJECT_STATUS.md).

> Not yet validated with real robots. The ECI link is live-tested on the laptop only.
> - ECI is read from its show socket (`ws://127.0.0.1:8000/api/v1/show/ws?role=ball-robot`) and shows **NOT CONNECTED** whenever ECI isn't running. Live-tested against the running ECI app on this laptop (PROJECT_STATUS.md §5); not yet on the exhibition network.
> - R1–R5 show ECI Phases 1–5. Set `[eci] display_url` to the laptop's LAN address so the robot screens can show ECI's phase page.
> - Robots show **OFFLINE** until their controllers answer the protocol in PROJECT_STATUS.md §6.

## Run

```powershell
.\start.ps1
```

| What | URL |
|---|---|
| Supervisor dashboard | http://localhost:7000/ |
| Robot kiosk screen (one per monitor) | http://<laptop-ip>:7000/screen/R1 … R5 (add `?debug` for an overlay) |

Screen PCs:
- CPU A opens R1 + R2
- CPU B opens R3 + R4
- CPU C opens R5

Settings are in `backend/config.toml`. Data (SQLite + JSONL log) goes to `backend/data/`.

The app starts in COMMISSIONING mode on first run. After that, it starts in whatever mode was last stored. Every action in the dashboard needs an operator name.

## Tests

```powershell
cd backend; .\.venv\Scripts\python.exe -m pytest -q
```

```powershell
cd frontend; npm run typecheck; npm test; npm run build
```

These are software tests. Controllers are replaced by test-only doubles (controlled fault injection) and the TCP driver by a local test peer. Passing them says nothing about physical validation.

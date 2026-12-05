import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ReconnectingSocket, type LinkStatus } from "../lib/socket";
import type { CommandName, IoTrigger, LogEvent, Loop, ModeName, Relay, Robot, ScreenInfo, Snapshot, Station, VideoFile } from "../lib/types";
import { STATE_COLORS, STATE_LABELS, ago, clock, relayText } from "../lib/format";

type Notify = (text: string, ok?: boolean) => void;
type Post = (path: string, body?: Record<string, unknown>, opts?: { confirm?: string }) => Promise<any>;

function newRequestId(): string {
  return (crypto as any).randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function Dashboard() {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [link, setLink] = useState<LinkStatus>("connecting");
  const [rtt, setRtt] = useState<number | null>(null);
  const [selected, setSelected] = useState("R1");
  const [events, setEvents] = useState<LogEvent[]>([]);
  const [logRobot, setLogRobot] = useState("all");
  const [logLevel, setLogLevel] = useState("all");
  const [operator, setOperator] = useState(() => localStorage.getItem("ballrobot.operator") ?? "");
  const [toast, setToast] = useState<{ text: string; ok: boolean } | null>(null);
  // in-page confirmation (browser confirm() pop-ups are suppressed in kiosk / embedded browsers)
  const [ask, setAsk] = useState<{ text: string; resolve: (yes: boolean) => void } | null>(null);
  const confirmInPage = useCallback((text: string) => new Promise<boolean>((resolve) => {
    setAsk({ text, resolve: (yes) => { setAsk(null); resolve(yes); } });
  }), []);
  const [now, setNow] = useState(Date.now() / 1000);
  const [previews, setPreviews] = useState(false);
  const sockRef = useRef<ReconnectingSocket | null>(null);
  const toastTimer = useRef<number>();

  useEffect(() => { localStorage.setItem("ballrobot.operator", operator); }, [operator]);

  useEffect(() => {
    const sock = new ReconnectingSocket({
      path: "/ws/dashboard",
      onMessage: (m) => {
        if (m.type === "state") setSnap(m as Snapshot);
        if (m.type === "pong") setRtt(sock.rttMs);
      },
      onStatus: setLink,
    });
    sockRef.current = sock;
    return () => sock.close();
  }, []);

  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now() / 1000 + (sockRef.current?.offset ?? 0)), 250);
    return () => window.clearInterval(id);
  }, []);

  useEffect(() => {
    let stop = false;
    const load = async () => {
      try {
        const res = await fetch("/api/events?limit=300");
        if (res.ok && !stop) {
          const data = await res.json();
          setEvents(Array.isArray(data) ? data : []);
        }
      } catch { /* offline: keep last list */ }
    };
    load();
    const id = window.setInterval(load, 1500);
    return () => { stop = true; window.clearInterval(id); };
  }, []);

  const notify: Notify = useCallback((text, ok = false) => {
    setToast({ text, ok });
    window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 4000);
  }, []);

  const post: Post = useCallback(async (path, body = {}, opts = {}) => {
    const name = operator.trim();
    if (!name) { notify("Enter your operator / technician name first (top right)"); return null; }
    if (opts.confirm && !(await confirmInPage(`${opts.confirm}\n\nApproved by: ${name}`))) return null;
    try {
      const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...body, operator: name }) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.ok === false) {
        const err = typeof data.detail === "string" ? data.detail : data.error ?? `HTTP ${res.status}`;
        notify(err);
        return null;
      }
      return data;
    } catch {
      notify("Ball & Robot server unreachable");
      return null;
    }
  }, [operator, notify, confirmInPage]);

  const robots = snap?.robots ?? [];
  const sel = robots.find((r) => r.id === selected) ?? null;
  const filtered = useMemo(() => events.filter((e) =>
    (logRobot === "all" || e.robot === logRobot) && (logLevel === "all" || e.level === logLevel)), [events, logRobot, logLevel]);
  const linkDot = link === "connected" ? "good" : link === "connecting" ? "warn" : "bad";

  return (
    <div className="dash">
      <header className="top">
        <h1>NEBULA · Ball &amp; Robot Supervisor<small>Master laptop · port 7000 · v{snap?.version ?? "…"}</small></h1>
        <div className="pills">
          <span className="pill"><span className={`dot ${linkDot}`} />Server {link}{rtt != null && link === "connected" ? ` · ${rtt} ms` : ""}</span>
          {snap && <span className={`pill mode-${snap.mode.mode.toLowerCase()}`}>{snap.mode.mode}{snap.mode.armed ? " · ARMED" : ""}</span>}
          {snap && <span className={`pill ${snap.eci.ready ? "" : "bad"}`}>
            <span className={`dot ${snap.eci.ready ? "good" : "bad"}`} />ECI {snap.eci.ready ? "CONNECTED" : "NOT CONNECTED"}</span>}
          <label className="operator">Operator
            <input value={operator} onChange={(e) => setOperator(e.target.value)} placeholder="your name" maxLength={64} />
          </label>
        </div>
      </header>

      {!snap ? <div className="card hint">Waiting for the Ball &amp; Robot server on port 7000…</div> : (
        <>
          {snap.loop && <LoopPanel loop={snap.loop} snap={snap} now={now} post={post} notify={notify} />}
          {snap.triggers.length > 0 && (
            <div className={`trigger-grid ${snap.triggers.length > 1 ? "multi" : ""}`}>
              {snap.triggers.map((t) => <TriggerPanel key={t.robot} t={t} mode={snap.mode.mode} now={now} post={post} />)}
            </div>)}
          {snap.stations && <SetupPanel stations={snap.stations} post={post} notify={notify} />}
          <ScreensPanel snap={snap} post={post} notify={notify} />
          <section className="row0">
            <ModePanel snap={snap} post={post} />
            <EciPanel snap={snap} now={now} />
          </section>

          <section className="row1">
            <RelayPanel snap={snap} relay={snap.relay} robots={robots} now={now} post={post} notify={notify} />
            <div className="card">
              <h2>Screen PCs &amp; kiosk screens</h2>
              <div className="cpus">
                {snap.cpus.map((c) => (
                  <div className="cpu" key={c.cpu}>
                    <div className="name">
                      <span>CPU {c.cpu}</span>
                      <span className={`dot ${c.status === "online" ? "good" : c.status === "partial" ? "warn" : "bad"}`} title={c.status} />
                    </div>
                    {c.screens.map((s) => (
                      <div className="scr" key={s.robot}>
                        <span><span className={`dot inline ${s.connected ? "good" : "bad"}`} />{s.robot} · {snap.views[s.robot]?.view ?? "?"}</span>
                        <a href={`/screen/${s.robot}`} target="_blank" rel="noreferrer">open</a>
                      </div>
                    ))}
                    <div className="addr">{c.connected}/{c.expected} · {c.addresses.join(", ") || "no client"}</div>
                  </div>
                ))}
              </div>
              <p className="hint" style={{ marginBottom: 0 }}>Each CPU opens <code>/screen/R#</code> in kiosk mode. A robot with no connected screen is skipped by the relay.</p>
            </div>
          </section>

          <section className="robots">
            {robots.map((r) => (
              <RobotCard key={r.id} r={r} now={now} mode={snap.mode.mode} selected={r.id === selected}
                onSelect={() => setSelected(r.id)} post={post} />
            ))}
          </section>

          <section className="row3">
            <div className="card detail">
              <h2>Robot detail · {selected}</h2>
              {sel && <RobotDetail r={sel} now={now} mode={snap.mode.mode} post={post} events={events} />}
            </div>
            <div className="card">
              <h2>Event &amp; error log</h2>
              <div className="log-tools">
                <select value={logRobot} onChange={(e) => setLogRobot(e.target.value)}>
                  <option value="all">All robots</option>
                  {robots.map((r) => <option key={r.id} value={r.id}>{r.id}</option>)}
                </select>
                <select value={logLevel} onChange={(e) => setLogLevel(e.target.value)}>
                  <option value="all">All levels</option>
                  <option value="info">Info</option>
                  <option value="warn">Warnings</option>
                  <option value="error">Errors</option>
                </select>
                <span className="hint">{filtered.length} events</span>
              </div>
              <LogList events={filtered} />
            </div>
          </section>

          <section className="card previews">
            <div className="relay-head">
              <h2>Kiosk previews</h2>
              <button className="ghost" onClick={() => setPreviews(!previews)}>{previews ? "Hide" : "Show"} previews</button>
            </div>
            {previews ? (
              <div className="preview-grid">
                {robots.map((r) => (
                  <div key={r.id} className="preview">
                    <iframe title={`screen ${r.id}`} src={`/screen/${r.id}?preview=1`} />
                    <span>{r.id} · {snap.views[r.id]?.view}</span>
                  </div>
                ))}
              </div>
            ) : <p className="hint">Live previews of the five kiosk pages (they do not count as connected screens).</p>}
          </section>
        </>
      )}
      {toast && <div className={`toast ${toast.ok ? "ok" : ""}`}>{toast.text}</div>}
      {ask && (
        <div className="confirm-backdrop" onClick={() => ask.resolve(false)}>
          <div className="confirm-box" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => { if (e.key === "Escape") ask.resolve(false); }}>
            <p>{ask.text}</p>
            <div className="actions">
              <button className="ghost" onClick={() => ask.resolve(false)}>Cancel</button>
              <button className="primary" autoFocus onClick={() => ask.resolve(true)}>Confirm</button>
            </div>
          </div>
        </div>)}
    </div>
  );
}

const TRIGGER_PHASE: Record<IoTrigger["phase"], string> = {
  idle: "Ready", scheduled: "Starting…", entering: "Ball entering", grasping: "Ball held",
  exiting: "Ball leaving", playing: "Video playing", robot: "Video done · robot finishing", stopping: "Stopping",
};

function TriggerPanel({ t, mode, now, post }: { t: IoTrigger; mode: ModeName; now: number; post: Post }) {
  const l = t.link;
  const up = l.state === "CONNECTED";
  const rs = l.robot_status;
  const robotReady = !t.program || !!rs?.ready;
  const outOn = t.output ? l.outputs[String(t.output)] : null;
  const commissioning = mode === "COMMISSIONING";
  const total = t.durations_ms.total / 1000;
  const elapsed = t.running && t.t0 ? Math.max(0, now - t.t0) : 0;
  const pct = t.running && t.t0 ? Math.min(100, (elapsed / total) * 100) : 0;
  const last = t.last;
  const lamps = Array.from({ length: 16 }, (_, i) => i + 1);
  const show = t.video ? `${t.video.name} plays on ${t.robot}'s screen` : `the ball plays on ${t.robot}'s screen`;
  const robotSide = [
    t.program ? `the robot runs program ${t.program} (${t.program_cycles} cycle${t.program_cycles > 1 ? "s" : ""}) — THE ARM WILL MOVE` : "",
    t.output ? `output ${t.output} is ON for ${total.toFixed(1)} s` : "",
  ].filter(Boolean).join(" and ");
  const blocked = t.loop_running ? "The run loop is running" : !up ? "Robot IO not connected" : !commissioning ? "Switch to COMMISSIONING"
    : !robotReady ? `Robot not ready: ${rs?.why ?? "status not read yet"}` : "";
  const inName = t.input ? (t.input_name ?? `signal ${t.input}`) : "";
  const watchIn = t.input != null && t.input >= 1001 && t.input <= 1960;
  const inOn = t.input_state;
  const title = [t.robot, inName ? `${inName} → start` : "", t.program ? `program ${t.program}` : "",
    t.output ? `output ${t.output}` : ""].filter(Boolean).join(" · ");
  return (
    <section className="card trigger">
      <div className="relay-head">
        <div>
          <h2>Robot trigger · {title}</h2>
          <div className={`relay-status ${t.running ? "" : "off"}`}>
            {t.running
              ? t.phase === "robot" ? TRIGGER_PHASE.robot
                : `${TRIGGER_PHASE[t.phase]} · ${Math.max(0, total - elapsed).toFixed(1)} s left`
              : TRIGGER_PHASE.idle}
          </div>
        </div>
        <div className="trigger-btns">
          {t.input != null && (
            <button className={t.input_armed ? "ghost" : "danger"} disabled={t.running}
              title={t.input_armed ? `Robot ${inName} ON starts the show. Click to switch this off.` : `Robot ${inName} is ignored. Click to switch it on.`}
              onClick={() => post("/api/trigger/input", { robot: t.robot, armed: !t.input_armed }, t.input_armed ? {} : {
                confirm: `Switch the ${inName} trigger ON: whenever robot ${inName} turns ON, ${show}${robotSide ? ` and ${robotSide}` : ""}.`,
              })}>
              {t.input_armed ? `Auto on ${inName}: ON` : `Auto on ${inName}: OFF`}
            </button>)}
          {t.running
            ? <button className="danger big" onClick={() => post("/api/trigger/stop", { robot: t.robot })}>{t.program ? "Stop (hold robot)" : "Stop"}</button>
            : <button className="primary big" disabled={!!blocked} title={blocked}
                onClick={() => post("/api/trigger/start", { robot: t.robot }, {
                  confirm: `Trigger start: ${show}${robotSide ? ` and ${robotSide}` : ""} (${l.endpoint}).`,
                })}>Trigger start</button>}
        </div>
      </div>
      <div className="trigger-bar"><div style={{ width: `${pct}%` }} /></div>
      <div className="kv">
        <div><b><span className={`dot inline ${up ? "good" : l.state === "CONNECTING" ? "warn" : "bad"}`} />{up ? "Connected" : l.state === "CONNECTING" ? "Connecting" : "Not connected"}</b>
          <span>Robot · {l.endpoint}{l.terminal ? ` · ${l.terminal}` : ""}</span></div>
        {t.program
          ? <div><b className={rs?.ready ? "on-text" : rs ? "warn-text" : ""}>
              {!rs ? "?" : rs.running ? `Running ${rs.program ?? ""}` : rs.ready ? "Ready" : "Not ready"}</b>
              <span>{rs ? `${rs.mode ?? "?"} mode · motor ${rs.motor_on ? "ON" : "OFF"}` : "Robot status"}</span></div>
          : t.output ? <div><b className={outOn ? "on-text" : ""}>{outOn == null ? "?" : outOn ? "ON" : "OFF"}</b><span>Output {t.output} (read back)</span></div> : null}
        {t.input != null && (
          <div className={inOn ? "input-on" : ""}><b className={inOn ? "on-text" : ""}>{inOn == null ? "?" : inOn ? "ON" : "OFF"}</b>
            <span>Robot {inName} (operator){t.input_armed ? " · starts the show" : " · auto trigger OFF"}</span></div>)}
        <div><b>{t.screens}</b><span>{t.robot} screens connected</span></div>
        <div><b>{t.runs}</b><span>Triggers this session</span></div>
      </div>
      {watchIn && (
        <div className="lamps" title="Inputs 1–16 (signals 1001–1016), read from the controller">
          <small className="lamps-label">IN</small>
          {lamps.map((n) => {
            const v = l.inputs[String(1000 + n)];
            return <span key={n} className={`lamp ${v ? "on" : v === false ? "" : "unknown"} ${1000 + n === t.input ? "mine" : ""}`}>{n}</span>;
          })}
        </div>)}
      <div className="lamps" title="Outputs 1–16, read back from the controller">
        {watchIn && <small className="lamps-label">OUT</small>}
        {lamps.map((n) => {
          const v = l.outputs[String(n)];
          return <span key={n} className={`lamp ${v ? "on" : v === false ? "" : "unknown"} ${n === t.output || n === t.input ? "mine" : ""}`}>{n}</span>;
        })}
      </div>
      <p className="hint" style={{ marginBottom: 0 }}>
        {!up && <span className="warn-text">{l.detail}. </span>}
        {!commissioning && <span className="warn-text">Trigger works in COMMISSIONING mode only. </span>}
        {up && t.program && rs && !rs.ready && !t.running && <span className="warn-text">Robot not ready: {rs.why}. </span>}
        {t.video
          ? <>Video {t.video.name} shows for <b>{(t.video.show_ms / 1000).toFixed(1)} s</b>{t.video.show_ms !== t.video.duration_ms
              ? t.video.fit === "stretch"
                ? ` (its ${(t.video.duration_ms / 1000).toFixed(1)} s played at ${t.video.rate.toFixed(2)}× speed)`
                : t.video.show_ms < t.video.duration_ms
                  ? ` (cut from ${(t.video.duration_ms / 1000).toFixed(1)} s)`
                  : ` (${(t.video.duration_ms / 1000).toFixed(1)} s, then the last frame is held)`
              : ""}, starts on the trigger.</>
          : <>Ball: enter {t.durations_ms.enter} ms · held {t.durations_ms.grasp} ms · exit {t.durations_ms.exit} ms.</>}
        {t.input != null && <> {t.input_armed
          ? <>Robot <b>{inName}</b> turning ON starts the show automatically (once per press; it must go OFF before the next).</>
          : <span className="warn-text">Robot {inName} trigger is switched off: only the button starts the show.</span>}</>}
        {t.program && <> Robot program {t.program} starts at the same moment (needs REPEAT, motor ON, nothing running).</>}
        {t.output > 0 && <> Output {t.output} is ON for the whole show.</>}
        {" "}<a href={`/screen/${t.robot}`} target="_blank" rel="noreferrer">Open {t.robot} screen</a>
        {last && <><br />Last trigger #{last.run} by {last.by}{last.reaction_ms != null ? ` (show started ${last.reaction_ms} ms after the input)` : ""}: {last.error
          ? <span className="warn-text">{last.error}{last.program_held ? " · robot program held" : ""}</span>
          : last.warning
            ? <span className="warn-text">screen show played, robot side not confirmed: {last.warning}</span>
            : last.ok
              ? <>OK{last.program_sent_ms != null && <> · {last.program} started {last.program_sent_ms.toFixed(0)} ms from the show start{last.program_ms != null && <>, ran {(last.program_ms / 1000).toFixed(1)} s</>}</>}
                  {last.on_sent_ms != null && <> · output ON sent {last.on_sent_ms.toFixed(0)} ms from the show start, confirmed ON at {last.on_confirmed_ms?.toFixed(0)} ms, then OFF</>}</>
              : "running"}</>}
      </p>
    </section>
  );
}

function ModePanel({ snap, post }: { snap: Snapshot; post: Post }) {
  const m = snap.mode;
  const setMode = (mode: ModeName) =>
    post("/api/mode", { mode }, { confirm: `Switch operating mode to ${mode}? The relay stops and production is disarmed.` });
  return (
    <div className="card">
      <h2>Operating mode</h2>
      <div className="modes">
        {(["PRODUCTION", "COMMISSIONING", "MAINTENANCE"] as ModeName[]).map((mode) => (
          <button key={mode} className={m.mode === mode ? "primary" : "ghost"} disabled={m.mode === mode}
            onClick={() => setMode(mode)}>{mode}</button>
        ))}
      </div>
      <p className="hint">Set by {m.changed_by} · {clock(m.changed_at)}</p>
      {m.mode === "PRODUCTION" && (
        <div className="actions">
          {m.armed
            ? <button className="danger" onClick={() => post("/api/production/disarm", {}, { confirm: "Disarm production? Relay stops; robots hold their position." })}>Disarm</button>
            : <button className="primary" disabled={snap.production_blockers.length > 0}
                onClick={() => post("/api/production/arm", {}, { confirm: "Arm production: visitor-driven robot movement and the relay start." })}>Arm production</button>}
        </div>
      )}
      {snap.production_blockers.length > 0 && (
        <div className="blockers">
          <b>Production not possible:</b>
          <ul>{snap.production_blockers.map((b) => <li key={b}>{b}</li>)}</ul>
        </div>
      )}
      <p className="hint" style={{ marginBottom: 0 }}>
        {m.mode === "COMMISSIONING" && "Technician-approved robot tests. No visitor events are used."}
        {m.mode === "MAINTENANCE" && "Movement only for robots in MAINTENANCE state. Relay and automation off."}
        {m.mode === "PRODUCTION" && "Robot movement only from ECI phase events and the relay, after arming."}
      </p>
    </div>
  );
}

function EciPanel({ snap, now }: { snap: Snapshot; now: number }) {
  const e = snap.eci;
  return (
    <div className="card">
      <h2>NEBULA ECI integration</h2>
      <div className={`eci-state ${e.ready ? "ok" : "off"}`}>{e.ready ? "CONNECTED" : "NOT CONNECTED"}</div>
      <dl className="kvlist">
        <dt>Link</dt><dd>{e.state}{e.connected_since ? ` · since ${ago(e.connected_since, now)}` : ""}</dd>
        <dt>Detail</dt><dd>{e.detail}</dd>
        <dt>Protocol</dt><dd>{e.protocol_verified ? `${e.decoder} (from ECI source; live test pending)` : `not verified (${e.decoder})`}</dd>
        <dt>Endpoint</dt><dd>{e.url || "not configured"}</dd>
        <dt>Frames</dt><dd>{e.frames}{e.last_frame_at ? ` · last ${ago(e.last_frame_at, now)} ago` : ""}</dd>
        <dt>Automation</dt><dd>{snap.automation.active ? "active" : "inactive"} · idle delay {snap.automation.idle_delay_s}s · lower {snap.automation.present_lead_s}s ahead</dd>
      </dl>
      {e.ready && <table className="eci-phases">
        <thead><tr><th>Phase</th><th>ECI station</th><th>Visitor on it</th><th>Waiting</th><th>Next due</th></tr></thead>
        <tbody>{Object.values(e.phases).sort((a, b) => a.phase - b.phase).map((p) => (
          <tr key={p.phase}><td>{p.phase}</td><td>{p.station_state ?? "?"}{p.screen_online === false ? " (display offline)" : ""}</td>
            <td>{p.busy ? "yes" : "no"}</td><td>{p.next_pending ? "yes" : "no"}</td>
            <td>{p.next_due_at ? `${Math.max(0, Math.round(p.next_due_at - now))}s` : "–"}</td></tr>))}</tbody>
      </table>}
      {!e.ready && <p className="hint" style={{ marginBottom: 0 }}>Visitor-driven presenting and PRODUCTION stay inactive
        until the ECI show socket is connected. No visitor data is generated.</p>}
    </div>
  );
}

function RelayPanel({ snap, relay, robots, now, post, notify }: {
  snap: Snapshot; relay: Relay; robots: Robot[]; now: number; post: Post; notify: Notify;
}) {
  const [grasp, setGrasp] = useState(String(relay.settings.grasp_ms));
  const [idle, setIdle] = useState(String(snap.automation.idle_delay_s));
  useEffect(() => setGrasp(String(relay.settings.grasp_ms)), [relay.settings.grasp_ms]);
  useEffect(() => setIdle(String(snap.automation.idle_delay_s)), [snap.automation.idle_delay_s]);
  const commissioning = snap.mode.mode === "COMMISSIONING";

  const save = async () => {
    const g = Number(grasp), i = Number(idle);
    if (!Number.isFinite(g) || !Number.isFinite(i)) return notify("Settings must be numbers");
    const r = await post("/api/relay/settings", { grasp_ms: Math.round(g), idle_delay_s: i });
    if (r) notify("Settings saved", true);
  };

  return (
    <div className="card">
      <div className="relay-head">
        <div>
          <h2>Ball relay</h2>
          <div className={`relay-status ${relay.enabled ? "" : "off"}`}>{relayText(relay, now)}</div>
        </div>
        {commissioning && (relay.enabled
          ? <button className="danger" onClick={() => post("/api/relay/stop")}>Stop relay</button>
          : <button className="primary" onClick={() => post("/api/relay/start", {}, { confirm: "Start the ball relay test? Robots in HOME will perform THROW / CATCH programs." })}>Start relay</button>)}
      </div>
      <div className="kv">
        <div><b>{relay.owner ?? "–"}</b><span>Owner</span></div>
        <div><b>{relay.passes}</b><span>Confirmed passes</span></div>
        <div><b>{relay.aborted}</b><span>Aborted</span></div>
        <div><b>{relay.eligible.length}/{robots.length}</b><span>Available</span></div>
      </div>
      <div className="lane">
        {robots.map((r) => {
          const free = relay.eligible.includes(r.id);
          const bad = ["FAULT", "OFFLINE", "COMMUNICATION_LOST"].includes(r.state);
          const cls = free ? "free" : bad ? "bad" : r.state === "RELAY" ? "" : "busy";
          return (
            <div key={r.id} className={`slot ${cls}`} title={STATE_LABELS[r.state]}>
              {r.id}{relay.owner === r.id && <span className="ball" />}
            </div>
          );
        })}
      </div>
      <div className="settings">
        <span>Grasp (ms)</span>
        <input value={grasp} onChange={(e) => setGrasp(e.target.value)} />
        <span>Idle delay (s)</span>
        <input value={idle} onChange={(e) => setIdle(e.target.value)} />
        <button className="ghost" onClick={save}>Apply</button>
      </div>
      {relay.last_abort && <p className="hint warn-text">Last abort: {relay.last_abort}</p>}
      {relay.last_pass && <p className="hint">Last confirmed pass {relay.last_pass.from} → {relay.last_pass.to}
        {relay.last_pass.skipped.length ? ` (skipped ${relay.last_pass.skipped.join(", ")})` : ""}</p>}
    </div>
  );
}

function Badge({ state }: { state: Robot["state"] }) {
  return <span className="badge" style={{ background: STATE_COLORS[state] }}>{STATE_LABELS[state].toUpperCase()}</span>;
}

function sendCommand(post: Post, r: Robot, command: CommandName) {
  return post(`/api/robots/${r.id}/command`, { command, request_id: newRequestId() },
    { confirm: `Send ${command} to ${r.id} (${r.endpoint})?\nThe controller runs its taught ${command} program.` });
}

function RobotCard({ r, now, mode, selected, onSelect, post }: {
  r: Robot; now: number; mode: ModeName; selected: boolean; onSelect: () => void; post: Post;
}) {
  const manual = mode === "COMMISSIONING";
  return (
    <div className={`card robot ${selected ? "sel" : ""}`} onClick={onSelect}>
      <div className="rh"><b>{r.id}</b><span>Phase {r.phase} · CPU {r.cpu}</span></div>
      <div><Badge state={r.state} /> {r.has_ball && <span title="Owns the ball">●</span>}</div>
      <div className="act">{r.verifying ? "Verifying controller status…" : r.in_flight
        ? `${r.in_flight.command} ${r.in_flight.status.toLowerCase()}` : r.activity}</div>
      <div className="meta">
        <span><span className={`dot inline ${r.link_up ? "good" : "bad"}`} />{r.link_up ? "Link up" : "No link"}</span>
        <span>{ago(r.since, now)}</span>
      </div>
      {manual && (
        <div className="btns" onClick={(e) => e.stopPropagation()}>
          <button className="orange" disabled={!r.link_up || !!r.in_flight || !["HOME", "RELAY"].includes(r.state)}
            onClick={() => sendCommand(post, r, "PRESENT")}>Present</button>
          <button disabled={!r.link_up || !!r.in_flight || r.state !== "PRESENTING"}
            onClick={() => sendCommand(post, r, "RAISE")}>Raise</button>
        </div>
      )}
    </div>
  );
}

type Tab = "events" | "history" | "commands" | "faults";

function RobotDetail({ r, now, mode, post, events }: { r: Robot; now: number; mode: ModeName; post: Post; events: LogEvent[] }) {
  const [tab, setTab] = useState<Tab>("events");
  const [rows, setRows] = useState<any[]>([]);
  useEffect(() => {
    if (tab === "events") return;
    let stop = false;
    const url = tab === "history" ? `/api/robots/${r.id}/history?limit=50`
      : tab === "commands" ? `/api/commands?robot=${r.id}&limit=50` : `/api/faults?robot=${r.id}&limit=50`;
    const load = () => fetch(url).then((x) => x.json()).then((d) => { if (!stop) setRows(Array.isArray(d) ? d : []); }).catch(() => {});
    load();
    const id = window.setInterval(load, 2000);
    return () => { stop = true; window.clearInterval(id); };
  }, [tab, r.id]);

  const canCommand = (mode === "COMMISSIONING") || (mode === "MAINTENANCE" && r.state === "MAINTENANCE");
  const commands: CommandName[] = mode === "MAINTENANCE" ? ["HOME", "PRESENT", "RAISE"] : ["HOME", "PRESENT", "RAISE", "THROW", "CATCH"];
  const st = r.last_status;
  return (
    <>
      <dl>
        <dt>State</dt><dd><Badge state={r.state} /> for {ago(r.since, now)}</dd>
        <dt>Reason</dt><dd>{r.reason}</dd>
        <dt>Activity</dt><dd>{r.activity}</dd>
        <dt>Controller</dt><dd>{r.endpoint} · {r.link_up ? `link up (session ${r.session})` : "no link"}</dd>
        <dt>Last status</dt><dd>{st ? `pose ${st.pose} · busy ${st.busy_command_id ?? "-"} · error ${st.error ?? "-"} · mode ${st.mode ?? "?"} · e-stop ${st.estop ?? "?"} (${ago(r.status_read_at, now)} ago)` : "never read"}</dd>
        <dt>Open command</dt><dd>{r.in_flight ? `${r.in_flight.command} ${r.in_flight.status} (${r.in_flight.command_id.slice(0, 8)}, ${r.in_flight.source})` : "–"}</dd>
        <dt>Fault</dt><dd style={{ color: r.fault ? "var(--bad)" : undefined }}>{r.fault ?? "–"}</dd>
        {r.last_known && <><dt>Before restart</dt><dd>{r.last_known.state} ({r.last_known.reason ?? ""}) · not trusted until verified</dd></>}
        <dt>Counts</dt><dd>{r.counts.commands} commands · {r.counts.throws} releases · {r.counts.catches} catches · {r.counts.faults} faults · {r.counts.rejected_events} rejected events</dd>
      </dl>
      {canCommand && <>
        <div className="actions-label">{mode === "MAINTENANCE" ? "Maintenance operations" : "Commissioning commands"} (technician approval)</div>
        <div className="actions">
          {commands.map((c) => <button key={c} className={c === "PRESENT" ? "orange" : ""}
            disabled={!r.link_up || !!r.in_flight} onClick={() => sendCommand(post, r, c)}>{c}</button>)}
        </div>
      </>}
      <div className="actions-label">Status &amp; service (no movement)</div>
      <div className="actions">
        <button className="ghost" disabled={!r.link_up || !!r.in_flight} onClick={() => post(`/api/robots/${r.id}/verify`)}>Read status</button>
        <button disabled={r.state !== "FAULT"} onClick={() => post(`/api/robots/${r.id}/clear_fault`, {}, { confirm: `Clear the fault on ${r.id}? The controller status is read; the arm is not moved.` })}>Clear fault</button>
        {r.state === "MAINTENANCE"
          ? <button onClick={() => post(`/api/robots/${r.id}/maintenance`, { action: "exit" }, { confirm: `Return ${r.id} to service? Its status is verified first.` })}>Exit maintenance</button>
          : <button onClick={() => {
              const reason = window.prompt(`Reason for taking ${r.id} into maintenance:`);
              if (reason) post(`/api/robots/${r.id}/maintenance`, { action: "enter", reason });
            }}>Enter maintenance</button>}
      </div>
      <div className="tabs">
        {(["events", "history", "commands", "faults"] as Tab[]).map((t) =>
          <button key={t} className={tab === t ? "primary" : "ghost"} onClick={() => setTab(t)}>{t}</button>)}
      </div>
      {tab === "events" && <LogList events={events.filter((e) => e.robot === r.id).slice(0, 30)} compact />}
      {tab === "history" && <Table rows={rows} cols={[["at", "time"], ["old_state", "from"], ["new_state", "to"], ["actor", "by"], ["reason", "reason"]]} />}
      {tab === "commands" && <Table rows={rows} cols={[["created_at", "time"], ["name", "cmd"], ["status", "status"], ["source", "source"], ["actor", "by"], ["detail", "detail"]]} />}
      {tab === "faults" && <Table rows={rows} cols={[["raised_at", "raised"], ["source", "source"], ["message", "message"], ["cleared_by", "cleared by"]]} />}
    </>
  );
}

function Table({ rows, cols }: { rows: any[]; cols: [string, string][] }) {
  if (!rows.length) return <p className="hint">Nothing recorded.</p>;
  return (
    <div className="table-wrap">
      <table>
        <thead><tr>{cols.map(([, h]) => <th key={h}>{h}</th>)}</tr></thead>
        <tbody>{rows.map((row, i) => (
          <tr key={i}>{cols.map(([k]) => <td key={k}>{k.endsWith("_at") && row[k] ? clock(row[k]) : String(row[k] ?? "–")}</td>)}</tr>
        ))}</tbody>
      </table>
    </div>
  );
}

function LogList({ events, compact }: { events: LogEvent[]; compact?: boolean }) {
  if (!events.length) return <p className="hint">No events yet.</p>;
  return (
    <ul className="log" style={compact ? { maxHeight: 220 } : undefined}>
      {events.map((e) => (
        <li key={e.event_id} className={e.level}>
          <time>{clock(e.t)}</time>
          <span className="k">{e.robot ?? "—"}</span>
          <span className="k">{e.kind}</span>
          <span className="m">{e.message}</span>
        </li>
      ))}
    </ul>
  );
}

// ---------------------------------------------------------------------- robot setup (editable, saved on the server)
type Kind = "none" | "output" | "input" | "internal";

function splitSignal(n: number): [Kind, string] {
  if (!n) return ["none", ""];
  if (n >= 1001 && n <= 1960) return ["input", String(n - 1000)];
  if (n >= 2001) return ["internal", String(n)];
  return ["output", String(n)];
}

function joinSignal(kind: Kind, num: string): number | null {
  if (kind === "none") return 0;
  const n = Math.round(Number(num));
  if (!num.trim() || !Number.isFinite(n) || n <= 0) return null;
  return kind === "input" ? 1000 + n : n;
}

interface Draft {
  enabled: boolean; host: string; port: string; kind: Kind; num: string; video: string;
  length: string; fit: "stretch" | "cut"; output: string; lead: string;
}

function toDraft(st: Station): Draft {
  const [kind, num] = splitSignal(st.input);
  return {
    enabled: st.enabled, host: st.host, port: String(st.port), kind, num, video: st.video,
    length: st.video_length_s ? String(st.video_length_s) : "", fit: st.video_fit,
    output: String(st.output), lead: String(st.lead_ms),
  };
}

function SetupPanel({ stations, post, notify }: { stations: Station[]; post: Post; notify: Notify }) {
  const [videos, setVideos] = useState<VideoFile[]>([]);
  const [open, setOpen] = useState(() => localStorage.getItem("ballrobot.setup") !== "closed");
  const loadVideos = useCallback(() => {
    fetch("/api/videos").then((r) => r.json()).then((d) => setVideos(Array.isArray(d) ? d : [])).catch(() => {});
  }, []);
  useEffect(loadVideos, [loadVideos]);
  useEffect(() => { localStorage.setItem("ballrobot.setup", open ? "open" : "closed"); }, [open]);
  const on = stations.filter((s) => s.enabled).length;
  return (
    <section className="card setup">
      <div className="relay-head">
        <div>
          <h2>Robot setup · {on} of {stations.length} robot triggers on</h2>
          <div className="hint">Controller IP, trigger signal, video and video length for each robot. Saved on this laptop and kept after a restart.</div>
        </div>
        <button className="ghost" onClick={() => setOpen(!open)}>{open ? "Hide" : "Edit robots"}</button>
      </div>
      {open && <>
        <datalist id="video-files">{videos.map((v) => <option key={v.path} value={v.path}>{v.name}{v.duration_ms ? ` · ${(v.duration_ms / 1000).toFixed(1)} s` : ""}</option>)}</datalist>
        <div className="stations">
          {stations.map((st) => <StationRow key={st.robot} st={st} post={post} notify={notify} onSaved={loadVideos} />)}
        </div>
        <p className="hint" style={{ marginBottom: 0 }}>
          <b>Trigger signal</b>: the robot signal whose OFF→ON starts the video. The operator's "input 6" on robot 1 arrives as
          <b> output 6</b>. <b>Length</b>: empty = the video's own length. <b>Stretch</b> plays the whole video slower/faster
          to fill the length; <b>Cut</b> plays at normal speed and stops at the length (or holds the last frame if the video is shorter).
          <b> Start output</b>: the signal the app switches ON for the length of the video to start the robot (e.g. 1); the
          Run loop uses it to start each robot in turn. 0 = none (the robot runs its own cycle, only the video plays).
          Switching a robot on only reads its signals; nothing is changed on the robot.
        </p>
      </>}
    </section>
  );
}

function StationRow({ st, post, notify, onSaved }: { st: Station; post: Post; notify: Notify; onSaved: () => void }) {
  const [d, setD] = useState<Draft>(() => toDraft(st));
  const [saving, setSaving] = useState(false);
  const base = useMemo(() => toDraft(st), [st]);
  const dirty = JSON.stringify(d) !== JSON.stringify(base);
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;
  useEffect(() => { if (!dirtyRef.current) setD(base); }, [base]);
  const set = <K extends keyof Draft>(k: K, v: Draft[K]) => setD((x) => ({ ...x, [k]: v }));
  const natural = st.video === d.video ? st.video_ms : null;
  const lenNum = d.length.trim() ? Number(d.length) : 0;
  const rate = natural && lenNum > 0 && d.fit === "stretch" ? natural / 1000 / lenNum : null;

  const save = async () => {
    const input = joinSignal(d.kind, d.num);
    if (input === null) return notify(`${st.robot}: enter the trigger signal number`);
    const port = Number(d.port), output = Number(d.output || 0), lead = Number(d.lead);
    if (!Number.isFinite(lenNum) || lenNum < 0) return notify(`${st.robot}: length must be a number of seconds`);
    if (![port, output, lead].every(Number.isFinite)) return notify(`${st.robot}: port, output and lead must be numbers`);
    const body = { enabled: d.enabled, host: d.host.trim(), port: Math.round(port), input, output: Math.round(output),
      video: d.video.trim(), video_length_s: lenNum, video_fit: d.fit, lead_ms: Math.round(lead) };
    const risky = d.enabled && output > 0 && (output !== st.output || !st.enabled);
    setSaving(true);
    const r = await post(`/api/stations/${st.robot}`, body, risky ? {
      confirm: `${st.robot}: the app will switch robot output ${output} ON for the length of every video.`,
    } : {});
    setSaving(false);
    if (r) { notify(`${st.robot} settings saved`, true); onSaved(); setD(toDraft(r.stations.find((x: Station) => x.robot === st.robot) ?? st)); }
  };

  const linkDot = !st.enabled ? "" : st.link === "CONNECTED" ? "good" : st.link === "CONNECTING" ? "warn" : "bad";
  return (
    <div className={`station ${d.enabled ? "" : "off"} ${dirty ? "dirty" : ""}`}>
      <div className="station-head">
        <b>{st.robot}</b>
        <label className="switch"><input type="checkbox" checked={d.enabled} onChange={(e) => set("enabled", e.target.checked)} /> Trigger on</label>
        {st.enabled && <span className="hint"><span className={`dot inline ${linkDot}`} />{st.link === "CONNECTED" ? "connected" : (st.link ?? "off").toLowerCase()}</span>}
        {st.running && <span className="warn-text">show running</span>}
      </div>
      <div className="fields">
        <label>Controller IP<input className="w-ip" value={d.host} onChange={(e) => set("host", e.target.value)} placeholder="192.168.0.1" /></label>
        <label>Port<input className="w-xs" value={d.port} onChange={(e) => set("port", e.target.value)} /></label>
        <label>Trigger signal
          <span className="pair">
            <select value={d.kind} onChange={(e) => set("kind", e.target.value as Kind)}>
              <option value="output">Output</option><option value="input">Input</option>
              <option value="internal">Internal</option><option value="none">None (button only)</option>
            </select>
            {d.kind !== "none" && <input className="w-xs" value={d.num} onChange={(e) => set("num", e.target.value)} placeholder="6" />}
          </span>
        </label>
        <label className="grow">Video file (full path)
          <input list="video-files" className="w-path" value={d.video} onChange={(e) => set("video", e.target.value)}
            placeholder="D:\videos\ball.mp4 (empty = 3D ball)" />
        </label>
        <label>Length (s)
          <input className="w-sm" value={d.length} onChange={(e) => set("length", e.target.value)}
            placeholder={natural ? (natural / 1000).toFixed(1) : "full"} />
        </label>
        <label>Fit
          <select value={d.fit} onChange={(e) => set("fit", e.target.value as "stretch" | "cut")}>
            <option value="stretch">Stretch to length</option><option value="cut">Cut / hold</option>
          </select>
        </label>
        <label>Start output<input className="w-xs" value={d.output} onChange={(e) => set("output", e.target.value)} title="switched ON for the length of the video to start the robot; 0 = none" /></label>
        <label>Lead (ms)<input className="w-sm" value={d.lead} onChange={(e) => set("lead", e.target.value)} title="time from the trigger to the video start (screens get the message first)" /></label>
        <div className="station-btns">
          <button className="primary" disabled={!dirty || saving || st.running} onClick={save}>{saving ? "Saving…" : "Save"}</button>
          <button className="ghost" disabled={!dirty || saving} onClick={() => setD(base)}>Undo</button>
        </div>
      </div>
      <div className="hint station-note">
        {natural ? <>Video {(natural / 1000).toFixed(1)} s{lenNum > 0
          ? d.fit === "stretch" ? <> → shown over {lenNum} s at {rate!.toFixed(2)}× speed</> : <> → shown for {lenNum} s at normal speed</>
          : " (shown at its own length)"}.</> : d.video ? "Save to check the video file." : "No video: the 3D ball is shown."}
        {st.program && <> Robot program {st.program} starts with the video (set in the config file).</>}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------- kiosk screens (assign each screen to a robot)
function ScreensPanel({ snap, post, notify }: { snap: Snapshot; post: Post; notify: Notify }) {
  const [newName, setNewName] = useState("");
  const robots = snap.robots.map((r) => r.id);
  const hosts = snap.server_addresses.length ? snap.server_addresses : [location.hostname];
  const url = (name: string, host = hosts[0]) => `http://${host}:${snap.server_port}/screen/${encodeURIComponent(name)}`;
  const validName = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$/.test(newName.trim());
  const copy = (text: string) => {
    navigator.clipboard?.writeText(text).then(() => notify("Link copied", true), () => notify(text, true));
  };
  const assign = (s: ScreenInfo, robot: string) =>
    post(`/api/screens/${encodeURIComponent(s.name)}`, { robot: robot || null }).then((r) => r && notify(`Screen ${s.name} → ${robot || "not assigned"}`, true));
  const add = async () => {
    const name = newName.trim();
    if (!validName) return notify("Screen names use letters, digits, - _ . (up to 32)");
    const r = await post(`/api/screens/${encodeURIComponent(name)}`, { robot: robots.includes(name.toUpperCase()) ? name.toUpperCase() : null });
    if (r) { setNewName(""); copy(url(name)); }
  };
  return (
    <section className="card screens-card">
      <div className="relay-head">
        <div>
          <h2>Screens · {snap.screens.filter((s) => s.clients > 0).length} connected</h2>
          <div className="hint">Open a screen link on each display (full screen / kiosk mode), then choose which robot it shows here. Changes apply instantly.</div>
        </div>
      </div>
      {snap.screens.length === 0 ? <p className="hint">No screens yet. Add one below and open its link on the display.</p> : (
        <div className="table-wrap screens-table">
          <table>
            <thead><tr><th>Screen</th><th>Status</th><th>Shows robot</th><th>Link</th><th></th></tr></thead>
            <tbody>{snap.screens.map((s) => (
              <tr key={s.name}>
                <td><b>{s.name}</b></td>
                <td><span className={`dot inline ${s.clients ? "good" : "bad"}`} />{s.clients ? `connected · ${s.addresses.join(", ")}${s.clients > 1 ? ` (${s.clients} pages)` : ""}` : "not connected"}</td>
                <td>
                  <select value={s.robot ?? ""} onChange={(e) => assign(s, e.target.value)}>
                    <option value="">— not assigned —</option>
                    {robots.map((r) => <option key={r} value={r}>{r}</option>)}
                  </select>
                </td>
                <td><a href={`/screen/${encodeURIComponent(s.name)}`} target="_blank" rel="noreferrer">open</a>
                  {" · "}<a href="#" onClick={(e) => { e.preventDefault(); copy(url(s.name)); }}>copy link</a></td>
                <td className="row-btns">
                  <button className="ghost" disabled={!s.clients} title="Shows the screen's name on that display for 6 s"
                    onClick={() => fetch(`/api/screens/${encodeURIComponent(s.name)}/identify`, { method: "POST" })}>Identify</button>
                  {!s.clients && s.assigned && <button className="ghost" onClick={() => post(`/api/screens/${encodeURIComponent(s.name)}/forget`)}>Remove</button>}
                </td>
              </tr>))}</tbody>
          </table>
        </div>)}
      <div className="settings">
        <span>Add a screen</span>
        <input className="w-path" value={newName} onChange={(e) => setNewName(e.target.value)} placeholder="name, e.g. R2 or Display-3"
          onKeyDown={(e) => { if (e.key === "Enter") add(); }} />
        <button className="ghost" disabled={!validName} onClick={add}>Add &amp; copy link</button>
        {validName && <code className="url">{url(newName.trim())}</code>}
      </div>
      <p className="hint" style={{ marginBottom: 0 }}>
        Display PCs reach this laptop at {hosts.map((h) => <code key={h}>{h}:{snap.server_port}</code>).reduce<React.ReactNode[]>((a, x, i) => i ? [...a, ", ", x] : [x], [])}.
        A screen named R1 … R5 shows that robot until you pick another.
      </p>
    </section>
  );
}

// ---------------------------------------------------------------------- run loop (ticked robots one after another)
const LOOP_PHASE: Record<Loop["phase"], string> = {
  stopped: "Stopped", starting: "Starting", show: "Video playing · robot started", waiting: "Waiting for the robot to finish",
  gap: "Pause before the next robot",
};

function LoopPanel({ loop, snap, now, post, notify }: { loop: Loop; snap: Snapshot; now: number; post: Post; notify: Notify }) {
  const st = loop.settings;
  const [rounds, setRounds] = useState(String(st.rounds));
  const [gap, setGap] = useState(String(st.gap_s));
  const [maxStep, setMaxStep] = useState(String(st.max_step_s));
  const [total, setTotal] = useState(st.total_s ? String(st.total_s) : "");
  useEffect(() => { setRounds(String(st.rounds)); setGap(String(st.gap_s)); setMaxStep(String(st.max_step_s)); },
    [st.rounds, st.gap_s, st.max_step_s]);
  useEffect(() => { setTotal(st.total_s ? String(st.total_s) : ""); }, [st.total_s]);
  const totalNum = total.trim() ? Number(total) : 0;
  const dirty = rounds !== String(st.rounds) || gap !== String(st.gap_s) || maxStep !== String(st.max_step_s)
    || totalNum !== st.total_s;
  const n = loop.order.length;
  const previewShare = totalNum > 0 && n ? totalNum / n : null;
  const commissioning = snap.mode.mode === "COMMISSIONING";
  const allRobots = snap.robots.map((r) => r.id);
  const trig = Object.fromEntries(snap.triggers.map((t) => [t.robot, t]));
  const noStart = loop.order.filter((r) => !loop.start_outputs[r]);
  const moving = loop.order.filter((r) => loop.start_outputs[r]);
  const blocked = !commissioning ? "Switch to COMMISSIONING" : !loop.order.length ? "Tick at least one robot's trigger in Robot setup"
    : snap.triggers.some((t) => t.running) ? "A show is running"
    : !snap.triggers.some((t) => t.link.state === "CONNECTED") ? "No ticked robot is connected" : "";

  const saveSettings = async () => {
    const r = Number(rounds), g = Number(gap), m = Number(maxStep);
    if (![r, g, m, totalNum].every(Number.isFinite)) return notify("Loop settings must be numbers");
    const res = await post("/api/loop/settings", { rounds: Math.round(r), gap_s: g, max_step_s: m, total_s: totalNum });
    if (res) notify("Loop settings saved", true);
  };
  const start = () => post("/api/loop/start", {}, {
    confirm: `Start the run loop: ${loop.order.join(" → ")}${st.rounds ? `, ${st.rounds} round(s)` : ", repeating until Stop"}.\n`
      + (moving.length ? `Each robot is started by switching its start output ON (${moving.map((r) => `${r}: output ${loop.start_outputs[r]}`).join(", ")}) — THE ARMS WILL MOVE, one after another.\n` : "")
      + (noStart.length ? `${noStart.join(", ")}: no start output set, only the video plays.\n` : "")
      + `Unticked robots are skipped. The next robot starts when the previous one's trigger signal is OFF again.`,
  });

  const chip = (rid: string) => {
    const ticked = loop.order.includes(rid);
    const t = trig[rid];
    let cls = "off", note = "not ticked";
    if (ticked) {
      cls = ""; note = t?.link.state === "CONNECTED" ? "ready" : "not connected";
      if (t && t.link.state !== "CONNECTED") cls = "bad";
      if (loop.running) {
        if (loop.current === rid && loop.phase !== "gap") { cls = "now"; note = LOOP_PHASE[loop.phase]; }
        else if (loop.round_skipped[rid]) { cls = "bad"; note = `skipped: ${loop.round_skipped[rid]}`; }
        else if (loop.round_done.includes(rid)) { cls = "done"; note = "done this round"; }
        else note = "waiting its turn";
      }
    }
    return (
      <div key={rid} className={`loop-chip ${cls}`} title={note}>
        <b>{rid}</b><span>{note}</span>
        {ticked && <small>{loop.start_outputs[rid] ? `start: output ${loop.start_outputs[rid]}` : "video only"}
          {loop.video_ms[rid] ? ` · video ${(loop.video_ms[rid] / 1000).toFixed(1)} s${loop.video_rate[rid] && Math.abs(loop.video_rate[rid] - 1) > 0.005 ? ` (${loop.video_rate[rid].toFixed(2)}×)` : ""}` : ""}</small>}
      </div>
    );
  };

  return (
    <section className="card loop">
      <div className="relay-head">
        <div>
          <h2>Run loop · {loop.order.length ? loop.order.join(" → ") : "no robot ticked"}</h2>
          <div className={`relay-status ${loop.running ? "" : "off"}`}>
            {loop.running
              ? <>Round {loop.round}{st.rounds ? ` of ${st.rounds}` : ""} · {loop.current || "—"} · {LOOP_PHASE[loop.phase]}
                  {loop.phase_since ? ` · ${Math.max(0, now - loop.phase_since).toFixed(0)} s` : ""}</>
              : loop.stop_reason ? `Stopped: ${loop.stop_reason}` : "Not running"}
          </div>
        </div>
        <div className="trigger-btns">
          {loop.running
            ? <button className="danger big" onClick={() => post("/api/loop/stop")}>Stop loop</button>
            : <button className="primary big" disabled={!!blocked} title={blocked} onClick={start}>Run loop</button>}
        </div>
      </div>
      <div className="loop-chips">{allRobots.map(chip)}</div>
      <div className="settings loop-total">
        <span><b>Total video time (s)</b></span>
        <input className="w-sm" value={total} onChange={(e) => setTotal(e.target.value)} placeholder="off" />
        <span className="hint">{previewShare
          ? <>split equally: {n} robot{n > 1 ? "s" : ""} × <b>{previewShare.toFixed(2)} s</b> each</>
          : <>empty = each robot uses its own video length from Robot setup</>}</span>
        {dirty && <button className="primary" onClick={saveSettings}>Apply</button>}
      </div>
      <div className="settings">
        <span>Rounds (0 = until Stop)</span><input className="w-xs" value={rounds} onChange={(e) => setRounds(e.target.value)} />
        <span>Pause between robots (s)</span><input className="w-xs" value={gap} onChange={(e) => setGap(e.target.value)} />
        <span>Max per robot (s)</span><input className="w-xs" value={maxStep} onChange={(e) => setMaxStep(e.target.value)} />
        <label className="switch" title="Wait until the robot's trigger signal (e.g. output 6) is OFF before starting the next robot">
          <input type="checkbox" checked={st.wait_done} onChange={(e) => post("/api/loop/settings", { wait_done: e.target.checked })} />
          Wait for robot to finish</label>
        <button className="ghost" disabled={!dirty} onClick={saveSettings}>Apply</button>
      </div>
      {loop.history.length > 0 && (
        <p className="hint" style={{ marginBottom: 0 }}>
          Last runs: {loop.history.slice(0, 6).map((h, i) => (
            <span key={`${h.started_at}-${i}`} className={h.result && h.result !== "done" ? "warn-text" : ""}>
              {i ? " · " : ""}R{h.round} {h.robot} {h.result === "done" ? `✓ ${((h.robot_ms ?? 0) / 1000).toFixed(1)} s` : h.result ?? "running"}
            </span>))}
        </p>)}
      <p className="hint" style={{ marginBottom: 0 }}>
        Runs the ticked robots one after another and skips the rest (untick a robot in Robot setup to leave it out, e.g. while it is presenting).
        Each robot: its start output goes ON and its video plays{loop.share_ms
          ? <> for <b>{(loop.share_ms / 1000).toFixed(2)} s</b> ({st.total_s} s total ÷ {n} ticked robots; each robot's own length in Robot setup is kept for when the total is empty)</>
          : " for its own video length"}; the next robot starts {st.gap_s} s after this robot's trigger signal is OFF again
        {st.wait_done ? "" : " (waiting is off: right after its video)"}. While the loop runs, robot signals don't start shows on their own.
      </p>
    </section>
  );
}

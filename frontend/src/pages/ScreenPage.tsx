import { useEffect, useRef, useState } from "react";
import * as THREE from "three";
import { ReconnectingSocket, type LinkStatus } from "../lib/socket";
import { BALL_RADIUS, NO_MOTION, poseAt, type Motion } from "../lib/ballMotion";
import type { BallMessage, KioskView } from "../lib/types";

// Kiosk page for one screen, named by its address (/screen/<name>); it shows the robot the dashboard assigned
// to that name (R1 … R5 show that robot until reassigned). Presentation only: it shows what the server's kiosk view says
// and never decides anything about robots. ECI's own display page (/display/phase-k) is loaded only
// when the server supplies eci_display_url, and stays loaded (hidden) while it does, so ECI counts
// this display station as online; it is made visible only in the eci_video view. Preview mode
// (dashboard thumbnails) never loads it: a preview must not register as an ECI display.

const HALF_H = 7;

function ballTexture(): THREE.CanvasTexture {
  const c = document.createElement("canvas");
  c.width = 512; c.height = 256;
  const g = c.getContext("2d")!;
  const grad = g.createLinearGradient(0, 0, 0, 256);
  grad.addColorStop(0, "#b9a6ff"); grad.addColorStop(1, "#5b3df5");
  g.fillStyle = grad; g.fillRect(0, 0, 512, 256);
  g.fillStyle = "#ffffff";
  for (let i = 0; i < 4; i++) g.fillRect(i * 128 + 50, 0, 18, 256);
  g.fillStyle = "#ff9f43"; g.fillRect(0, 116, 512, 24);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

export function ScreenPage({ name }: { name: string }) {
  const params = new URLSearchParams(location.search);
  const debug = params.has("debug");
  const preview = params.has("preview");
  const mountRef = useRef<HTMLDivElement>(null);
  const edgeRef = useRef<HTMLDivElement>(null);
  const graspRef = useRef<HTMLDivElement>(null);
  const motionRef = useRef<Motion>(NO_MOTION);
  const sockRef = useRef<ReconnectingSocket | null>(null);
  const [view, setView] = useState<KioskView | null>(null);
  const [link, setLink] = useState<LinkStatus>("connecting");
  const [debugText, setDebugText] = useState("");
  const videoRef = useRef<HTMLVideoElement>(null);
  const videoTimer = useRef<number | undefined>(undefined);
  const lastRobot = useRef<string | null | undefined>(undefined);
  const [videoOn, setVideoOn] = useState(false);
  const lastView = useRef<string | undefined>(undefined);
  const [identify, setIdentify] = useState<{ robot: string | null } | null>(null);
  const identifyTimer = useRef<number | undefined>(undefined);

  useEffect(() => {
    const sock = new ReconnectingSocket({
      path: preview ? `/ws/screen?robot=${encodeURIComponent(name)}&preview=1` : `/ws/screen?screen=${encodeURIComponent(name)}`,
      onStatus: setLink,
      onMessage: (m) => {
        if (m.type === "hello") {
          // the app was updated since this page loaded: reload so the kiosk runs the new page
          const mine = document.querySelector('script[type="module"][src*="/assets/"]')?.getAttribute("src");
          if (typeof m.build === "string" && mine && m.build !== mine) {
            location.reload();
            return;
          }
          motionRef.current = NO_MOTION; // fresh link (or assigned to another robot): forget any stale ball
          if (m.robot !== lastRobot.current) { videoRef.current?.pause(); setVideoOn(false); }
          lastRobot.current = m.robot as string | null;
          lastView.current = m.view as string;
          setView(m as KioskView);
        } else if (m.type === "view") {
          setView(m as KioskView);
          if (m.view !== "ball") motionRef.current = NO_MOTION;
          // trigger show over (a cut video ends here): stop the video
          if (lastView.current === "trigger_video" && m.view !== "trigger_video") {
            window.clearTimeout(videoTimer.current);
            videoRef.current?.pause();
            setVideoOn(false);
          }
          lastView.current = m.view as string;
        } else if (m.type === "identify") {
          setIdentify({ robot: (m.robot as string | null) ?? null });
          window.clearTimeout(identifyTimer.current);
          identifyTimer.current = window.setTimeout(() => setIdentify(null), 6000);
        } else if (m.type === "video") {
          // trigger video: start from frame 0 at server_time (late start → seek to where it should be)
          const el = videoRef.current;
          window.clearTimeout(videoTimer.current);
          if (!el) return;
          if (m.action === "play") {
            // rate < 1 stretches the whole video over the set length, > 1 shortens it; "cut" plays at 1x
            const rate = typeof m.rate === "number" && m.rate > 0 ? m.rate : 1;
            const startMs = sock.serverToLocalMs(m.server_time as number);
            el.pause();
            el.currentTime = 0;
            el.defaultPlaybackRate = rate;
            el.playbackRate = rate;
            setVideoOn(true);
            videoTimer.current = window.setTimeout(() => {
              el.currentTime = Math.max(0, ((Date.now() - startMs) / 1000) * rate);
              el.playbackRate = rate;
              void el.play().catch(() => { /* autoplay refused: the video is muted, so this should not happen */ });
            }, Math.max(0, startMs - Date.now()));
          } else {
            el.pause();
            setVideoOn(false);
          }
        } else if (m.type === "ball") {
          const b = m as BallMessage;
          const startMs = sock.serverToLocalMs(b.server_time);
          const current = poseAt(motionRef.current, startMs);
          motionRef.current = { action: b.action, startMs, durationMs: b.duration_ms, fromU: current.u };
        }
      },
    });
    sockRef.current = sock;
    return () => sock.close();
  }, [name, preview]);

  // three.js ball scene
  useEffect(() => {
    const mount = mountRef.current!;
    const renderer = new THREE.WebGLRenderer({ antialias: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    mount.appendChild(renderer.domElement);
    const scene = new THREE.Scene();
    scene.background = new THREE.Color("#070a12");
    const camera = new THREE.OrthographicCamera(-HALF_H, HALF_H, HALF_H, -HALF_H, 0.1, 100);
    camera.position.set(0, 0, 20);
    scene.add(new THREE.AmbientLight(0xffffff, 0.55));
    const key = new THREE.DirectionalLight(0xffffff, 1.6);
    key.position.set(-4, 6, 10);
    scene.add(key);
    const grid = new THREE.GridHelper(80, 40, 0x2a2350, 0x161b2e);
    grid.rotation.x = Math.PI / 2;
    grid.position.z = -2;
    scene.add(grid);
    const tex = ballTexture();
    const ballMat = new THREE.MeshStandardMaterial({ map: tex, roughness: 0.35, metalness: 0.1, transparent: true });
    const ball = new THREE.Mesh(new THREE.SphereGeometry(1, 48, 32), ballMat);
    scene.add(ball);
    const shadowMat = new THREE.MeshBasicMaterial({ color: 0x000000, transparent: true, opacity: 0.35 });
    const shadow = new THREE.Mesh(new THREE.CircleGeometry(1, 40), shadowMat);
    shadow.position.z = -1.5;
    scene.add(shadow);

    let halfW = HALF_H;
    const resize = () => {
      const w = mount.clientWidth, h = mount.clientHeight;
      renderer.setSize(w, h);
      halfW = HALF_H * (w / Math.max(1, h));
      camera.left = -halfW; camera.right = halfW;
      camera.updateProjectionMatrix();
      const r = BALL_RADIUS * halfW;
      ball.scale.setScalar(r);
      shadow.scale.set(r * 1.05, r * 0.35, 1);
    };
    resize();
    window.addEventListener("resize", resize);

    let raf = 0;
    let lastDebug = 0;
    const loop = () => {
      raf = requestAnimationFrame(loop);
      const now = Date.now();
      const m = motionRef.current;
      const p = poseAt(m, now);
      ball.visible = shadow.visible = p.visible;
      ball.position.set(p.u * halfW, 0, 0);
      ball.rotation.z = p.spin;
      ballMat.opacity = p.opacity;
      shadow.position.x = ball.position.x + 0.3;
      shadow.position.y = -BALL_RADIUS * halfW * 1.05;
      shadowMat.opacity = 0.35 * p.opacity;
      if (edgeRef.current) edgeRef.current.style.opacity = m.action === "enter" && p.progress < 1 ? String(1 - p.progress) : "0";
      if (graspRef.current) {
        const holding = m.action === "grasp" && p.progress < 1;
        graspRef.current.style.opacity = holding ? "1" : "0";
        graspRef.current.style.transform = `scaleY(${holding ? 1 - p.progress : 0})`;
      }
      renderer.render(scene, camera);
      if (debug && now - lastDebug > 200) {
        lastDebug = now;
        const s = sockRef.current;
        setDebugText(`${m.action} ${(p.progress * 100).toFixed(0)}%  u=${p.u.toFixed(2)}\nrtt ${s?.rttMs ?? "–"} ms`);
      }
    };
    loop();
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", resize);
      renderer.dispose();
      tex.dispose();
      mount.removeChild(renderer.domElement);
    };
  }, [debug]);

  const v = view?.view;
  const phase = view?.phase ?? "";
  const robotId = view?.robot ?? name;
  const serverLost = link !== "connected";
  const card = (() => {
    if (!view || serverLost) return null;
    switch (v) {
      case "presenting": return { cls: "present", title: `Phase ${phase}`, text: view.message };
      case "standby": return { cls: "standby", title: `Phase ${phase}`, text: view.eci.ready ? "" : view.eci.message };
      case "unavailable": return { cls: "unavail", title: `Phase ${phase}`, text: view.message, eci: true };
      case "maintenance": return { cls: "maint", title: `Phase ${phase}`, text: "Maintenance", eci: true };
      case "unassigned": return { cls: "standby", title: `Screen ${name}`, text: view.message };
      default: return null;
    }
  })();

  return (
    <div className={`screen ${preview ? "preview" : ""}`}>
      <div ref={mountRef} className="layer" style={{ visibility: v === "ball" && !serverLost ? "visible" : "hidden" }} />
      {view?.trigger_video_url && !preview && (
        <video ref={videoRef} className="layer trigger-video" src={view.trigger_video_url} muted playsInline
          preload="auto" onEnded={() => setVideoOn(false)}
          style={{ visibility: (videoOn || v === "trigger_video") && !serverLost ? "visible" : "hidden" }} />)}
      {v === "trigger_video" && preview && !serverLost &&
        <div className="card-layer present"><b>Trigger video playing</b></div>}
      <div ref={edgeRef} className="edge-in" />
      <div ref={graspRef} className="grasp" />

      {view?.eci_display_url && !preview && (
        <iframe className="eci-frame" src={view.eci_display_url} title={`ECI phase ${phase}`}
          allow="autoplay; fullscreen" style={{ visibility: v === "eci_video" && !serverLost ? "visible" : "hidden" }} />)}
      {v === "eci_video" && preview && !serverLost &&
        <div className="card-layer present"><b>ECI phase display</b><span>{view?.eci_station ?? ""}</span></div>}

      {card && <div className={`card-layer ${card.cls}`}><b>{card.title}</b>{card.text && <span>{card.text}</span>}
        {"eci" in card && !view?.eci.ready && <small className="eci-line">{view?.eci.message}</small>}</div>}

      {serverLost && <div className="card-layer unavail"><b>Ball &amp; Robot server unavailable</b>
        <span>Reconnecting… (screen {name})</span></div>}

      {!serverLost && view && !view.eci.ready && (v === "ball" || v === "presenting" || v === "eci_video") && (
        <div className="eci-banner">{view.eci.message}</div>
      )}
      {!serverLost && view?.mode === "COMMISSIONING" && <div className="mode-tag">COMMISSIONING</div>}
      {identify && !preview && <div className="identify"><b>{name}</b>
        <span>{identify.robot ? `shows ${identify.robot}` : "not assigned to a robot"}</span></div>}
      {debug && <div className="corner">{`screen ${name} · ${robotId} · Phase ${phase} · CPU ${view?.cpu ?? "?"}\nview ${v ?? "?"} · robot ${view?.robot_state ?? "?"} · link ${link}\neci ${view?.eci_display_url ? "loaded" : "not loaded"} · station ${view?.eci_station ?? "?"}
${debugText}`}</div>}
    </div>
  );
}

import type { Relay, RobotStateName } from "./types";

export const STATE_COLORS: Record<RobotStateName, string> = {
  OFFLINE: "#5b6478",
  COMMUNICATION_LOST: "#c77dff",
  HOME: "#8d98b3",
  RELAY: "#7c5cff",
  PREPARING: "#f5b942",
  PRESENTING: "#ff9f43",
  RETURNING: "#4cc9f0",
  FAULT: "#ff5d6c",
  MAINTENANCE: "#2ec4b6",
};

export const STATE_LABELS: Record<RobotStateName, string> = {
  OFFLINE: "Offline",
  COMMUNICATION_LOST: "Comm. lost",
  HOME: "Home",
  RELAY: "Relay",
  PREPARING: "Preparing",
  PRESENTING: "Presenting",
  RETURNING: "Returning",
  FAULT: "Fault",
  MAINTENANCE: "Maintenance",
};

export function ago(epochSeconds: number | null | undefined, nowSeconds: number): string {
  if (!epochSeconds) return "–";
  const s = Math.max(0, Math.round(nowSeconds - epochSeconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function clock(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleTimeString([], { hour12: false });
}

export function relayText(r: Relay, nowSeconds: number): string {
  if (!r.enabled) return r.stop_reason ? `Stopped · ${r.stop_reason}` : "Stopped";
  switch (r.phase) {
    case "idle": return "Waiting: no available robots";
    case "entering": return `Ball ${r.ball_id} entering ${r.owner}`;
    case "grasping": {
      const left = r.grasp_ends_at ? Math.max(0, r.grasp_ends_at - nowSeconds) : 0;
      return `Ball ${r.ball_id} held on ${r.owner} · ${left.toFixed(1)} s`;
    }
    case "throwing": return `${r.owner} throwing${r.target ? ` → ${r.target}` : " out of the tunnel"} · awaiting RELEASE`;
    case "flight": return `In flight → ${r.target} · awaiting CATCH`;
    case "respawn": return "Ball left the tunnel · new ball soon";
    default: return r.phase;
  }
}

// Pure ball motion for one robot screen, in normalized screen units:
// u = -1 is the left edge, u = +1 the right edge. The ball always enters from the left
// and leaves through the right; during the grasp it can never leave the screen.

import type { BallAction } from "./types";

export const BALL_RADIUS = 0.09; // in u units
export const REST_U = -0.4;      // where the ball settles after entering
export const START_U = -1 - BALL_RADIUS * 1.4; // fully off-screen left
export const END_U = 1 + BALL_RADIUS * 1.6;    // fully off-screen right
const MIN_U = -1 + BALL_RADIUS;
const MAX_U = 1 - BALL_RADIUS;

export interface Motion {
  action: BallAction | "none";
  startMs: number;    // local time when the action starts
  durationMs: number;
  fromU: number;      // position when the action started
}

export interface BallPose {
  u: number;
  opacity: number;
  visible: boolean;
  spin: number;       // rolling angle in radians
  progress: number;   // 0..1 through the current action
}

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));
const easeOutCubic = (t: number) => 1 - Math.pow(1 - t, 3);
const easeInQuad = (t: number) => t * t;

export const NO_MOTION: Motion = { action: "none", startMs: 0, durationMs: 0, fromU: START_U };

export function poseAt(m: Motion, nowMs: number): BallPose {
  const elapsed = Math.max(0, nowMs - m.startMs);
  const p = m.durationMs > 0 ? clamp(elapsed / m.durationMs, 0, 1) : 1;
  let u = START_U;
  let opacity = 1;
  let visible = true;

  switch (m.action) {
    case "enter":
      u = START_U + (REST_U - START_U) * easeOutCubic(p);
      break;
    case "grasp": {
      // The robot pulls back and wobbles; the ball rolls with it but is held on screen.
      const t = elapsed / 1000;
      const pullBack = -0.22 * Math.sin(Math.PI * p);
      const wobble = 0.06 * Math.sin(2 * Math.PI * t / 0.9) * (1 - 0.5 * p);
      u = clamp(m.fromU + pullBack + wobble, MIN_U, MAX_U);
      break;
    }
    case "exit":
      u = m.fromU + (END_U - m.fromU) * easeInQuad(p);
      visible = p < 1;
      break;
    case "fade":
      u = m.fromU;
      opacity = 1 - p;
      visible = p < 1;
      break;
    case "clear":
    case "none":
      visible = false;
      break;
  }
  return { u, opacity, visible, spin: -u / BALL_RADIUS, progress: p };
}

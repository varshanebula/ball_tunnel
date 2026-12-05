import { describe, expect, it } from "vitest";
import { BALL_RADIUS, END_U, NO_MOTION, REST_U, START_U, poseAt, type Motion } from "./ballMotion";

const m = (action: Motion["action"], durationMs: number, fromU = REST_U): Motion =>
  ({ action, startMs: 1000, durationMs, fromU });

describe("ball motion", () => {
  it("enters from off-screen left and settles at rest", () => {
    expect(poseAt(m("enter", 1000), 1000).u).toBeCloseTo(START_U);
    expect(poseAt(m("enter", 1000), 1000).u).toBeLessThan(-1);
    expect(poseAt(m("enter", 1000), 2000).u).toBeCloseTo(REST_U);
    // moves monotonically to the right
    let last = -Infinity;
    for (let t = 1000; t <= 2000; t += 50) {
      const u = poseAt(m("enter", 1000), t).u;
      expect(u).toBeGreaterThanOrEqual(last);
      last = u;
    }
  });

  it("never leaves the screen during the grasp", () => {
    for (let t = 1000; t <= 6000; t += 17) {
      const u = poseAt(m("grasp", 4500, 0.95), t).u;
      expect(u).toBeGreaterThanOrEqual(-1 + BALL_RADIUS);
      expect(u).toBeLessThanOrEqual(1 - BALL_RADIUS);
    }
  });

  it("exits through the right edge and disappears", () => {
    const end = poseAt(m("exit", 450), 1450);
    expect(end.u).toBeCloseTo(END_U);
    expect(end.u).toBeGreaterThan(1);
    expect(end.visible).toBe(false);
    expect(poseAt(m("exit", 450), 1200).u).toBeGreaterThan(REST_U);
  });

  it("fades in place", () => {
    expect(poseAt(m("fade", 400, 0.1), 1200).opacity).toBeCloseTo(0.5);
    expect(poseAt(m("fade", 400, 0.1), 1200).u).toBe(0.1);
    expect(poseAt(m("fade", 400), 1400).visible).toBe(false);
  });

  it("shows nothing without a ball", () => {
    expect(poseAt(NO_MOTION, 5000).visible).toBe(false);
  });
});

import { describe, expect, it } from "vitest";
import { ago, relayText, STATE_COLORS, STATE_LABELS } from "./format";
import type { Relay } from "./types";

const relay = (over: Partial<Relay>): Relay => ({
  enabled: true, phase: "idle", owner: null, target: null, ball_id: 1, pass_id: null, passes: 0, balls: 1,
  aborted: 0, grasp_ends_at: null, flight_ends_at: null, last_pass: null, last_abort: null, eligible: [],
  started_by: "tech", stop_reason: null, release_requests: [],
  settings: { grasp_ms: 4500, enter_ms: 1000, exit_ms: 450, flight_min_ms: 600, flight_max_ms: 1000,
    flight_per_skip_ms: 200, respawn_ms: 2000, require_screen: true },
  ...over,
});

describe("format", () => {
  it("covers all nine robot states", () => {
    const states = ["OFFLINE", "COMMUNICATION_LOST", "HOME", "RELAY", "PREPARING", "PRESENTING", "RETURNING",
      "FAULT", "MAINTENANCE"];
    expect(Object.keys(STATE_COLORS).sort()).toEqual([...states].sort());
    expect(Object.keys(STATE_LABELS).sort()).toEqual([...states].sort());
  });

  it("formats durations", () => {
    expect(ago(100, 105)).toBe("5s");
    expect(ago(100, 230)).toBe("2m 10s");
    expect(ago(null, 5)).toBe("–");
  });

  it("describes the relay, including what it is waiting for", () => {
    expect(relayText(relay({ enabled: false }), 0)).toBe("Stopped");
    expect(relayText(relay({ enabled: false, stop_reason: "ECI link lost" }), 0)).toContain("ECI link lost");
    expect(relayText(relay({ phase: "grasping", owner: "R2", grasp_ends_at: 12.5 }), 10)).toBe("Ball 1 held on R2 · 2.5 s");
    expect(relayText(relay({ phase: "throwing", owner: "R5" }), 0)).toContain("awaiting RELEASE");
    expect(relayText(relay({ phase: "flight", target: "R3" }), 0)).toContain("awaiting CATCH");
  });
});

export type RobotStateName =
  | "OFFLINE" | "COMMUNICATION_LOST" | "HOME" | "RELAY" | "PREPARING" | "PRESENTING" | "RETURNING"
  | "FAULT" | "MAINTENANCE";

export type ModeName = "PRODUCTION" | "COMMISSIONING" | "MAINTENANCE";
export type CommandName = "HOME" | "PRESENT" | "RAISE" | "THROW" | "CATCH";

export interface ControllerStatus {
  pose: string;
  busy_command_id: string | null;
  error: string | null;
  mode: string | null;
  estop: boolean | null;
}

export interface Robot {
  id: string;
  phase: number;
  cpu: string;
  ip: string;
  endpoint: string;
  state: RobotStateName;
  since: number;
  reason: string;
  activity: string;
  link_up: boolean;
  session: string | null;
  pose: string;
  fault: string | null;
  maintenance: boolean;
  verifying: boolean;
  last_status: ControllerStatus | null;
  status_read_at: number | null;
  last_known: { state: string; since: number; reason: string | null; pose: string | null; fault: string | null } | null;
  has_ball: boolean;
  counts: { commands: number; throws: number; catches: number; faults: number; rejected_events: number };
  in_flight: { command_id: string; command: CommandName; status: string; source: string } | null;
}

export interface RelaySettings {
  grasp_ms: number;
  enter_ms: number;
  exit_ms: number;
  flight_min_ms: number;
  flight_max_ms: number;
  flight_per_skip_ms: number;
  respawn_ms: number;
  require_screen: boolean;
}

export interface Relay {
  enabled: boolean;
  phase: "stopped" | "idle" | "entering" | "grasping" | "throwing" | "flight" | "respawn";
  owner: string | null;
  target: string | null;
  ball_id: number;
  pass_id: string | null;
  passes: number;
  balls: number;
  aborted: number;
  grasp_ends_at: number | null;
  flight_ends_at: number | null;
  last_pass: { pass_id: string; from: string; to: string; skipped: string[]; flight_ms: number; t: number } | null;
  last_abort: string | null;
  eligible: string[];
  started_by: string | null;
  stop_reason: string | null;
  release_requests: string[];
  settings: RelaySettings;
}

export interface CpuScreen {
  robot: string;
  connected: boolean;
  clients: number;
  address: string | null;
  last_seen: number | null;
}

export interface Cpu {
  cpu: string;
  status: "online" | "partial" | "offline";
  screens: CpuScreen[];
  connected: number;
  expected: number;
  addresses: string[];
}

export interface Eci {
  state: "NOT_CONNECTED" | "CONNECTING" | "CONNECTED";
  enabled: boolean;
  decoder: string;
  protocol_verified: boolean;
  url: string;
  detail: string;
  connected_since: number | null;
  last_frame_at: number | null;
  frames: number;
  connects: number;
  ready: boolean;
  phases: Record<string, EciPhase>;
}

/** What ECI's own snapshot says about one display station (station k = Phase k). */
export interface EciPhase {
  phase: number;
  busy: boolean | null;
  next_pending: boolean | null;
  screen_online: boolean | null;
  video_url: string | null;
  next_due_at: number | null;
  station_state: string | null;
  updated_at: number;
}

export type ViewName = "ball" | "eci_video" | "trigger_video" | "presenting" | "standby" | "unavailable" | "maintenance"
  | "unassigned";

export interface KioskView {
  /** null: this screen is not assigned to a robot */
  robot: string | null;
  screen?: string;
  phase: number | null;
  cpu: string | null;
  view: ViewName;
  message: string;
  video_url: string | null;
  /** ECI's own display page for this phase; kept loaded (hidden) while set, so ECI sees the station online */
  eci_display_url: string | null;
  eci_station: string | null;
  /** trigger video (single-robot trial); kept loaded so it starts on the exact frame */
  trigger_video_url?: string | null;
  robot_state: RobotStateName | null;
  mode: ModeName;
  eci: { state: string; ready: boolean; message: string };
}

export interface Snapshot {
  server_time: number;
  started_at: number;
  version: string;
  mode: { mode: ModeName; changed_at: number; changed_by: string; armed: boolean; armed_by: string | null };
  production_blockers: string[];
  automation: { active: boolean; idle_delay_s: number; present_lead_s: number };
  eci: Eci;
  robots: Robot[];
  relay: Relay;
  cpus: Cpu[];
  views: Record<string, KioskView>;
  dashboards: number;
  controller_driver: string;
  /** the first robot trigger; null when none is on */
  io_trigger: IoTrigger | null;
  /** every robot trigger that is switched on */
  triggers: IoTrigger[];
  /** per robot trigger settings (editable); null when [io_trigger] enabled = false */
  stations: Station[] | null;
  /** run loop over the ticked robots; null when robot triggers are off */
  loop: Loop | null;
  screens: ScreenInfo[];
  server_addresses: string[];
  server_port: number;
}

export interface Station {
  robot: string;
  enabled: boolean;
  /** link + trigger running for this robot */
  active: boolean;
  running: boolean;
  host: string;
  port: number;
  /** 0 = button only; 1-960 output, 1001+ input, 2001+ internal */
  input: number;
  input_name: string | null;
  output: number;
  video: string;
  video_name: string | null;
  video_ms: number | null;
  /** 0 = the video's own length */
  video_length_s: number;
  video_fit: "stretch" | "cut";
  lead_ms: number;
  program: string | null;
  link: IoLinkStatus["state"] | null;
}

export interface ScreenInfo {
  name: string;
  robot: string | null;
  clients: number;
  addresses: string[];
  connected_at: number | null;
  last_seen: number | null;
  /** assigned on the dashboard (otherwise: name = robot id) */
  assigned: boolean;
}

export interface VideoFile {
  path: string;
  name: string;
  duration_ms: number | null;
}

export interface IoLinkStatus {
  state: "DISCONNECTED" | "CONNECTING" | "CONNECTED";
  detail: string;
  endpoint: string;
  terminal: string | null;
  connected_since: number | null;
  last_poll_at: number | null;
  writes: number;
  /** signal number → ON / OFF / unread */
  outputs: Record<string, boolean | null>;
  /** robot STATUS (only when a trigger program is configured) */
  robot_status: RobotStatus | null;
  status_at: number | null;
  /** robot inputs 1001-1016 (only when an input trigger is configured) */
  inputs: Record<string, boolean | null>;
  inputs_at: number | null;
}

export interface RobotStatus {
  mode: "REPEAT" | "TEACH" | null;
  motor_on: boolean;
  running: boolean;
  program: string | null;
  ready: boolean;
  why: string | null;
}

export interface TriggerResult {
  run: number;
  by: string;
  pressed_at: number;
  t0: number;
  screens: number;
  output: number;
  program: string | null;
  video: string | null;
  ok: boolean;
  error: string | null;
  /** robot IO not confirmed (the ball still played) */
  warning?: string | null;
  /** when SIGNAL n was sent, relative to the ball start (ms) */
  on_sent_ms?: number;
  on_confirmed_ms?: number;
  on_readback?: boolean | null;
  off_sent_ms?: number;
  off_readback?: boolean | null;
  program_sent_ms?: number;
  program_ms?: number;
  program_held?: boolean;
  /** "button" or "robot input 1" */
  source?: string;
  input_at?: number;
  /** robot input ON → show start (ms) */
  reaction_ms?: number;
}

export interface IoTrigger {
  enabled: boolean;
  robot: string;
  /** 0 = no output */
  output: number;
  program: string | null;
  program_cycles: number;
  video: { url: string; name: string; path: string; duration_ms: number; show_ms: number; rate: number;
    fit: "stretch" | "cut" } | null;
  host: string;
  lead_ms: number;
  durations_ms: { enter: number; grasp: number; exit: number; total: number };
  running: boolean;
  phase: "idle" | "scheduled" | "entering" | "grasping" | "exiting" | "playing" | "robot" | "stopping";
  runs: number;
  started_by: string | null;
  t0: number | null;
  ends_at: number | null;
  timeline: Record<string, number>;
  screens: number;
  last: TriggerResult | null;
  link: IoLinkStatus;
  /** robot input that starts the show on OFF→ON (1001 = input 1); null = button only */
  input: number | null;
  input_armed: boolean;
  input_state: boolean | null;
  input_name: string | null;
  /** the run loop owns this robot's shows */
  loop_running: boolean;
}

export interface LogEvent {
  event_id: string;
  seq: number;
  t: number;
  level: "info" | "warn" | "error";
  kind: string;
  robot: string | null;
  message: string;
}

export type BallAction = "enter" | "grasp" | "exit" | "fade" | "clear";

export interface BallMessage {
  type: "ball";
  action: BallAction;
  robot: string;
  ball: number;
  duration_ms: number;
  server_time: number;
}

export interface LoopSettings {
  /** 0 = until Stop */
  rounds: number;
  gap_s: number;
  wait_done: boolean;
  grace_s: number;
  max_step_s: number;
  /** whole sequence's video time, split equally over the ticked robots; 0 = each robot's own length */
  total_s: number;
}

export interface Loop {
  running: boolean;
  phase: "stopped" | "starting" | "show" | "waiting" | "gap";
  phase_since: number | null;
  current: string | null;
  round: number;
  steps: number;
  started_by: string | null;
  started_at: number | null;
  /** ticked robots, in loop order */
  order: string[];
  round_done: string[];
  round_skipped: Record<string, string>;
  history: { round: number; robot: string; started_at: number; result: string | null; robot_ms: number | null }[];
  stop_reason: string | null;
  settings: LoopSettings;
  /** robot → start output (0 = none: only its video plays) */
  start_outputs: Record<string, number>;
  /** total ÷ ticked robots (ms); null when no total is set */
  share_ms: number | null;
  /** robot → its video time in the loop (ms) and playback speed */
  video_ms: Record<string, number>;
  video_rate: Record<string, number>;
}

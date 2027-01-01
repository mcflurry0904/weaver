export type Mode = "step_by_step" | "hitl_assisted" | "autonomous";
export type RunMode = "standby" | "cruise" | "autopilot";
export const modes: { value: Mode; label: string }[] = [
  { value: "step_by_step", label: "单步" },
  { value: "hitl_assisted", label: "半托管" },
  { value: "autonomous", label: "全托管" },
];
export type PowerMode = "auto" | "force_on" | "force_off";
export const powerModeLabel = (mode?: PowerMode) =>
  ({
    auto: "自动",
    force_on: "强充",
    force_off: "停充",
  })[mode ?? "auto"] || "自动";
export interface Power {
  battery_pct: number | null;
  temp_c: number | null;
  charging: boolean;
  ts_ms: number;
}
export interface Slot extends Power {
  slot_id: string;
  display_label: string;
  state: string;
  power_mode?: PowerMode;
  max_concurrent_charging?: number;
  charging_count?: number;
  target_kind: string;
  cartridge_id: string;
  paused: boolean;
  hot: boolean;
  faulted: boolean;
  drift: boolean;
  completed: number;
  failures: number;
  calibration_failures: number;
  default_execution_mode: Mode;
  control_mode: "patrol" | "macro";
  cloth_provider_id?: string | null;
  cloth_route?: string | null;
  cloth_seed?: number | null;
  cloth_params: Record<string, string>;
  carrier_changed_ms?: number | null;
}
export interface Gantry {
  x?: number;
  y?: number;
  z_is_down?: boolean;
}
export interface Rack {
  rack_id: string;
  gateway_url: string;
  connected: boolean;
  paused: boolean;
  auto_cruise_enabled: boolean;
  run_mode?: RunMode;
  standby: boolean;
  breaker: string;
  ready: boolean;
  gantry: Gantry;
  running: string | null;
  running_slot: string | null;
  active: string[];
  charging_limit?: number;
  max_concurrent_charging?: number;
  charging_count?: number;
  power_supported?: boolean | null;
  temp_high_c?: number;
  manual_charge_cutoff_pct?: number;
  jobs?: Run[];
  stopping: boolean;
}
export interface Step {
  trace_id: string;
  description: string;
  phase: string;
  intent?: {
    type: string;
    pixel_xy?: number[];
    start_px?: number[];
    end_px?: number[];
  };
  overlay_url?: string;
  error?: string;
}
export interface Run {
  run_id: string;
  slot_id: string;
  status: string;
  source: string;
  completed: number;
  total: number;
  label: string;
  execution_mode: Mode;
  step?: Step;
  position: number;
}
export interface Frame {
  step_id: string;
  trace_id: string;
  macro_run_id?: string;
  label: string;
  action_type: string;
  status: string;
  duration_ms: number;
  ts_ms: number;
  overlay_url?: string;
  before_url?: string;
  raw_url?: string;
  after_url?: string;
  error?: string;
  verification?: { signal: string; hit: boolean };
  survey?: { delta_mm?: number; yaw_deg?: number };
}
export interface Goal {
  skill: string;
  params: Record<string, string | number | boolean>;
}
export interface Template {
  skill: string;
  label: string;
  parameters: Schema;
  unavailable_reason?: string;
}
export interface Schema {
  properties?: Record<
    string,
    {
      title?: string;
      default?: number | boolean | string;
      type?: string;
      enum?: string[];
      maximum?: number;
      minimum?: number;
      maxLength?: number;
    }
  >;
  required?: string[];
}
export interface Cloth {
  provider_id: string;
  provider_name: string;
  slot_bindings: string[];
  cloth_id: string;
  label: string;
  description?: string;
  routes: string[];
  default_route: string;
  params_schema: Schema;
  skills: Template[];
  internal?: boolean;
}
export interface Provider {
  provider_id: string;
  name: string;
  base_url: string;
  slot_bindings: string[];
  online: boolean;
  ttl_sec: number;
  cloths: Pick<Cloth, "cloth_id" | "label" | "internal">[];
}
export type Point = [number, number];
export interface Projection {
  slot_id: string;
  quad_px: Point[];
  occluded: boolean;
  diff_score: number | null;
  changed: boolean;
  delta_mm: number | null;
  yaw_deg: number | null;
  drift: boolean;
  state: string;
}
export interface Sentry {
  online: boolean;
  frame_id: number | null;
  ts_ms: number | null;
  width: number;
  height: number;
  fps: number;
  gantry_mm: Point | null;
  gantry_px: Point | null;
  beam: { quad_px: Point[]; quad_mm: Point[] } | null;
  slots: Projection[];
}
export interface Segment {
  slot_id: string;
  trace_id: string;
  start_ms: number;
  end_ms: number;
  macro_run_id?: string;
}
export interface MissionSpec {
  title: string;
  slots: string[];
  duration_min: number;
  allowed_cloths: string[];
  max_arena_score?: number | null;
  notes: string;
}
export interface Mission {
  mission_id: string;
  rack_id: string;
  status: "ACTIVE" | "COMPLETED" | "STOPPED";
  created_ms: number;
  updated_ms: number;
  expires_ms: number;
  spec: MissionSpec;
  stopped_reason?: string | null;
}
export interface BrainSummary {
  mode: "shadow" | "autopilot";
  configured: boolean;
  vision_configured?: boolean;
  pending_proposals?: number;
  yielded_slots?: Record<string, number>;
  eval_count: number;
  skip_count: number;
  decision_count: number;
  error_count: number;
  last_eval_ms: number | null;
  last_digest: string | null;
  last_summary: string;
  last_skip_reason: string | null;
  last_error: string | null;
}
export interface BrainProposal {
  proposal_id: string;
  ts_ms: number;
  rack_id: string;
  slot_id: string | null;
  status: "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED" | "FAILED";
  kind: "mount_cloth" | "unmount_cloth" | "stop_mission" | "resume_slot";
  summary: string;
  reason: string;
  data?: Record<string, unknown>;
}
export interface VlmReviewResult {
  run_id: string;
  slot_id: string;
  verdict: "ok" | "warn" | "uncertain";
  note: string;
  provider?: string;
  model?: string;
  latency_ms?: number;
}
export interface BrainDecision {
  id?: number;
  ts_ms: number;
  rack_id: string;
  slot_id: string | null;
  mission_id: string | null;
  kind: string;
  action: string;
  reason: string;
  shadow: boolean;
  data?: Record<string, unknown>;
}
export interface ParseResult {
  kind: "macro" | "mission";
  macro?: {
    slot_id: string;
    skill: string;
    params: Record<string, string | number | boolean>;
    execution_mode?: Mode | null;
    summary: string;
  } | null;
  mission?: {
    spec: MissionSpec;
    summary: string;
  } | null;
  provider?: string;
  model?: string;
  latency_ms?: number;
}
export interface TuningExperiment {
  exp_id: string;
  ts_ms?: number;
  rack_id: string;
  status: "KEPT" | "ROLLED_BACK" | "APPLIED";
  baseline_score: number | null;
  candidate_score: number | null;
  delta_score: number | null;
  data?: {
    rationale?: string;
    verdict?: string;
    patch?: Record<string, unknown>;
    clamp_notes?: string[];
  };
}
export interface TuningStatus {
  arena_configured: boolean;
  arena_url?: string | null;
  scheduler: {
    burst_min: number;
    burst_max: number;
    cooldown_ms: number;
    cooldown_max_ms: number | null;
    switch_floor_ms: number;
    jitter_ms: number;
    intra_burst_median_ms: number;
    intra_burst_sigma: number;
    intra_burst_min_ms: number;
    intra_burst_max_ms: number;
    motion_profile: string | null;
  };
  latest?: TuningExperiment | null;
}
export interface Snapshot {
  rack: Rack;
  slots: Slot[];
  macros: Run[];
  sentry?: Sentry;
  mission?: Mission | null;
  brain?: BrainSummary;
  proposals?: BrainProposal[];
  tuning?: TuningStatus;
}
export const explicit = (m: Run) => m.source === "macro_manual";
export const pending = (m?: Run) => m?.status === "AWAITING_APPROVAL";
export const kind = (s: Slot) =>
  s.target_kind.replace("magic_cloth", "magic-cloth");
export const clock = (ts: number) =>
  new Date(ts).toLocaleTimeString("zh-CN", { hour12: false });
export const label = (s: Slot) => s.display_label || s.slot_id;
export const cartridge = (s: Slot) =>
  ({
    target_grid: "靶心网格",
    feed_scroll: "信息流",
  })[s.cartridge_id] || s.cartridge_id;
export const status = (s: Slot, standby = false) =>
  ({
    ACTIVE_SESSION: "会话中",
    IDLE: standby ? "待命" : "空闲",
    PAUSED: "已暂停",
    COOLDOWN: "冷却中",
    FAULTED: "故障",
    THERMAL_THROTTLE: "过热",
    CALIBRATION_DRIFT: "漂移",
  })[s.state] || s.state;

export type Mode = "step_by_step" | "hitl_assisted" | "autonomous";
export const modes: { value: Mode; label: string }[] = [
  { value: "step_by_step", label: "单步确认" },
  { value: "hitl_assisted", label: "HITL 半托管" },
  { value: "autonomous", label: "全托管" },
];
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
  breaker: string;
  ready: boolean;
  eval_owner?: string;
  draining: boolean;
  gantry: Gantry;
  running_slot?: string;
  active: string[];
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
  mock: boolean;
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
  parameters: {
    properties: Record<
      string,
      {
        title: string;
        default?: number | boolean;
        type: string;
        maximum?: number;
        minimum?: number;
        maxLength?: number;
      }
    >;
    required?: string[];
  };
}
export interface Segment {
  slot_id: string;
  trace_id: string;
  start_ms: number;
  end_ms: number;
  macro_run_id?: string;
}
export type Eco = Record<string, { online: boolean; url: string }>;
export interface Snapshot {
  rack: Rack;
  slots: Slot[];
  macros: Run[];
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
    qq: "QQ",
    keyboard_dojo: "键盘训练",
  })[s.cartridge_id] || s.cartridge_id;
export const status = (s: Slot) =>
  ({
    ACTIVE_SESSION: "会话中",
    IDLE: "空闲",
    PAUSED: "已暂停",
    COOLDOWN: "冷却中",
    FAULTED: "故障",
    THERMAL_THROTTLE: "过热",
    CALIBRATION_DRIFT: "漂移",
  })[s.state] || s.state;

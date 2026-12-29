import { useEffect, useState, useRef } from "react";
import { App } from "antd";
import {
  explicit,
  type Snapshot,
  type Run,
  type Slot,
  type Frame,
  type Power,
  type Eco,
} from "./types";

export async function request<T>(
  path: string,
  body?: unknown,
  method = body ? "POST" : "GET",
): Promise<T> {
  const response = await fetch("/api/v1" + path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json();
  if (!response.ok)
    throw new Error(
      typeof data.detail === "string"
        ? data.detail
        : "请求未通过校验，请核对输入",
    );
  return data;
}

export function useCommand() {
  const { message } = App.useApp();
  return async function send<T = unknown>(
    path: string,
    body: unknown = {},
    method = "POST",
    success?: string,
  ) {
    try {
      const data = await request<T>(path, body, method);
      if (success) message.success(success);
      return data;
    } catch (e) {
      message.error((e as Error).message);
      return undefined;
    }
  };
}
export const events = [
  "snapshot",
  "rack.updated",
  "slot.updated",
  "slot.telemetry",
  "gantry.updated",
  "macro.updated",
  "hitl.pending",
  "hitl.resolved",
  "trace.step",
  "alarm.triggered",
  "eval.handoff",
];
export function useCockpit(rackId: string, current: string) {
  const selected = useRef(current);
  selected.current = current;
  const [state, set] = useState<Snapshot>();
  const [live, online] = useState(false);
  const [frames, film] = useState<Frame[]>([]);
  const [history, plot] = useState<Power[]>([]);
  const [eco, services] = useState<Eco>({});
  const [epoch, refresh] = useState(0);
  const { message } = App.useApp();
  useEffect(() => {
    if (!rackId) return;
    const sse = new EventSource(
      "/api/v1/events/stream?rack_id=" + encodeURIComponent(rackId),
    );
    sse.onerror = () => online(false);
    const consume = (event: MessageEvent) => {
      const { type, slot_id, payload: p, ts_ms } = JSON.parse(event.data);
      if (type === "snapshot") {
        online(true);
        set(p);
        refresh((i) => i + 1);
        return;
      }
      if (type === "alarm.triggered") message.error(p.reason || "网关告警");
      if (slot_id === selected.current) {
        if (type === "trace.step" || type === "hitl.pending")
          refresh((i) => i + 1);
        if (type === "slot.telemetry")
          plot((old) => [...old.slice(-119), { ...p, ts_ms }]);
      }
      set((prev) => {
        if (!prev) return prev;
        if (type === "rack.updated")
          return {
            ...prev,
            rack: p,
            slots: prev.slots.filter((s) => s.slot_id in p.slot_policies),
            macros: [...prev.macros.filter(explicit), ...p.jobs],
          };
        if (type === "gantry.updated")
          return { ...prev, rack: { ...prev.rack, gantry: p } };
        if (type === "slot.updated" || type === "slot.telemetry") {
          const slots: Slot[] = prev.slots.filter((s) => s.slot_id !== slot_id);
          return {
            ...prev,
            slots: [...slots, p].sort((a, b) =>
              a.slot_id.localeCompare(b.slot_id),
            ),
          };
        }
        if (type === "macro.updated") {
          const macros: Run[] = prev.macros.filter(
            (m) => m.run_id !== p.run_id,
          );
          if (
            ["AWAITING_APPROVAL", "RUNNING", "QUEUED", "APPROVED"].includes(
              p.status,
            )
          )
            macros.push(p);
          return {
            ...prev,
            macros: macros.sort(
              (a, b) => (a.position ?? Infinity) - (b.position ?? Infinity),
            ),
          };
        }
        return prev;
      });
    };
    events.forEach((type) =>
      sse.addEventListener(type, consume as EventListener),
    );
    return () => {
      sse.close();
      online(false);
    };
  }, [rackId, message]);
  const path = "/racks/" + rackId + "/slots/" + current;
  useEffect(() => {
    if (!current || !live) return;
    let ignore = false;
    request<Frame[]>(path + "/timeline")
      .then((data) => {
        if (!ignore) film(data);
      })
      .catch(() => message.warning("时间轴加载失败"));
    return () => {
      ignore = true;
    };
  }, [epoch, path, current, live, message]);
  useEffect(() => {
    let ignore = false;
    film([]);
    plot([]);
    if (current && live)
      request<Power[]>(path + "/telemetry-history")
        .then((data) => {
          if (!ignore) plot(data);
        })
        .catch(() => {});
    return () => {
      ignore = true;
    };
  }, [current, path, live]);
  useEffect(() => {
    const probe = () =>
      request<Eco>("/ecosystem/status")
        .then(services)
        .catch(() => services({}));
    probe();
    const timer = window.setInterval(probe, 30000);
    return () => clearInterval(timer);
  }, []);
  return { state, live, frames, history, eco, path, refresh };
}

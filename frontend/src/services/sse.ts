import { useEffect, useState, useRef } from "react";
import { App } from "antd";
import {
  explicit,
  type Snapshot,
  type Run,
  type Slot,
  type Frame,
  type Cloth,
  type Provider,
  type Sentry,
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
  let data: { detail?: unknown } | undefined;
  try {
    data = await response.json();
  } catch {
    data = undefined;
  }
  if (!response.ok)
    throw new Error(
      typeof data?.detail === "string"
        ? data.detail
        : `请求失败（HTTP ${response.status}）`,
    );
  return data as T;
}

export function useCommand() {
  const { message } = App.useApp();
  return async function send<T = unknown>(
    path: string,
    body: unknown = {},
    method = "POST",
  ) {
    try {
      return await request<T>(path, body, method);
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
  "cloth.catalog.updated",
  "sentry.updated",
  "mission.updated",
  "brain.decision",
  "brain.updated",
  "brain.proposal",
  "brain.tuning",
];

function useCatalog(version: number) {
  const [catalog, update] = useState<{
    providers: Provider[];
    cloths: Cloth[];
  }>({ providers: [], cloths: [] });
  const [failed, fail] = useState(false);
  useEffect(() => {
    let closed = false;
    let timer: number;
    const load = async () => {
      try {
        const [providers, cloths] = await Promise.all([
          request<Provider[]>("/cloths/providers"),
          request<Cloth[]>("/cloths/catalog"),
        ]);
        if (closed) return;
        update({ providers, cloths });
        fail(false);
      } catch {
        if (closed) return;
        update({ providers: [], cloths: [] });
        fail(true);
        timer = window.setTimeout(load, 5000);
      }
    };
    load();
    return () => {
      closed = true;
      clearTimeout(timer);
    };
  }, [version]);
  return { ...catalog, catalogFailed: failed };
}

export function useCockpit(rackId: string, current: string) {
  const selected = useRef(current);
  selected.current = current;
  const [state, set] = useState<Snapshot>();
  const [live, online] = useState(false);
  const [timeline, film] = useState<{ path: string; frames: Frame[] }>();
  const [version, sync] = useState(0);
  const catalog = useCatalog(version);
  const [sentry, observe] = useState<Sentry>();
  const hasSentry = useRef(false);
  hasSentry.current = Boolean(sentry);
  const [epoch, refresh] = useState(0);
  const [brainSeq, bumpBrain] = useState(0);
  const [tuningSeq, bumpTuning] = useState(0);
  const { message } = App.useApp();
  useEffect(() => {
    if (!rackId) return;
    set(undefined);
    observe(undefined);
    const sse = new EventSource(
      "/api/v1/events/stream?rack_id=" + encodeURIComponent(rackId),
    );
    sse.onerror = () => online(false);
    const consume = (event: MessageEvent) => {
      let parsed: { type: string; slot_id?: string; payload: any };
      try {
        parsed = JSON.parse(event.data);
      } catch {
        return;
      }
      const { type, slot_id, payload: p } = parsed;
      if (type === "snapshot") {
        online(true);
        set(p);
        observe(p.sentry);
        sync((i) => i + 1);
        refresh((i) => i + 1);
        return;
      }
      if (type === "sentry.updated") {
        observe(p);
        return;
      }
      if (type === "cloth.catalog.updated") {
        sync((i) => i + 1);
        return;
      }
      if (type === "brain.decision") {
        bumpBrain((i) => i + 1);
        return;
      }
      if (type === "brain.updated") {
        set((prev) => (prev ? { ...prev, brain: p } : prev));
        return;
      }
      if (type === "brain.tuning") {
        if (p?.tuning) {
          set((prev) => (prev ? { ...prev, tuning: p.tuning } : prev));
        }
        bumpTuning((i) => i + 1);
        return;
      }
      if (type === "brain.proposal") {
        set((prev) => {
          if (!prev || !p?.proposal) return prev;
          const prop = p.proposal;
          const rest = (prev.proposals ?? []).filter(
            (x) => x.proposal_id !== prop.proposal_id,
          );
          if (prop.status === "PENDING") rest.unshift(prop);
          return { ...prev, proposals: rest };
        });
        return;
      }
      if (type === "mission.updated") {
        set((prev) => {
          if (!prev) return prev;
          const m = p?.mission;
          return {
            ...prev,
            mission: m && m.status === "ACTIVE" ? m : null,
          };
        });
        return;
      }
      if (type === "alarm.triggered") message.error(p.reason || "网关告警");
      if (slot_id === selected.current) {
        if (type === "trace.step" || type === "hitl.pending")
          refresh((i) => i + 1);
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
        if (!ignore) film({ path, frames: data });
      })
      .catch(() => {
        if (!ignore) message.warning("分镜记录加载失败");
      });
    return () => {
      ignore = true;
    };
  }, [epoch, path, current, live, message]);
  // 断帧后主动核对在线态。更新事件优先，避免旧响应覆盖新帧。
  useEffect(() => {
    if (!rackId || !live) return;
    let closed = false;
    let timer: number;
    const poll = (delayMs: number) => {
      timer = window.setTimeout(() => {
        request<Sentry>("/racks/" + rackId + "/sentry/state")
          .then((data) => {
            if (!closed) {
              observe(data);
              poll(4000);
            }
          })
          .catch(() => {
            if (!closed) {
              observe(undefined);
              poll(4000);
            }
          });
      }, delayMs);
    };
    poll(hasSentry.current ? 4000 : 0);
    return () => {
      closed = true;
      clearTimeout(timer);
    };
  }, [rackId, live]);
  const frames = timeline?.path === path ? timeline.frames : [];
  return { state, live, frames, ...catalog, sentry, path, brainSeq, tuningSeq };
}

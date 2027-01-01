import { createRoot } from "react-dom/client";
import { Component, useState, useEffect, useRef, type ErrorInfo, type ReactNode } from "react";
import {
  App,
  Button,
  ConfigProvider,
  Empty,
  Input,
  Menu,
  Modal,
  Segmented,
  Select,
  Tooltip,
  Alert,
} from "antd";
import zhCN from "antd/locale/zh_CN";
import {
  CaretRightOutlined,
  CloseOutlined,
  ClusterOutlined,
  ExclamationCircleFilled,
  ExperimentOutlined,
  MoreOutlined,
  PauseOutlined,
  SlidersOutlined,
  StopFilled,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { request, useCockpit, useCommand } from "./services/sse";
import {
  cartridge,
  label,
  status,
  pending,
  explicit,
  type Mission,
  type Rack,
  type Run,
  type RunMode,
  type Slot,
  type Snapshot,
  type Sentry,
} from "./services/types";
import { CommandBar } from "./CommandBar";
import { Stage } from "./Stage";
import { Tools } from "./Tools";
import { QueueButton, QueueModal, Swimlane } from "./Queue";
import { SentryView, Providers, SentryEntry, sentryRate } from "./Sentry";
import { TuningModal } from "./Tuning";
import "./style.css";

function urlPort(url?: string | null): string {
  if (!url) return "";
  try {
    return new URL(url).port;
  } catch {
    return "";
  }
}

class ErrorBoundary extends Component<
  { children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("Cockpit render error:", error, info);
  }

  render() {
    if (this.state.error) {
      return (
        <div
          style={{
            height: "100dvh",
            display: "grid",
            placeItems: "center",
            padding: 24,
            background: "#eff3f8",
          }}
        >
          <div style={{ maxWidth: 460, width: "100%" }}>
            <Alert
              type="error"
              showIcon
              message="界面渲染异常"
              description={this.state.error.message || "发生了未预期的界面错误"}
              action={
                <Button
                  size="small"
                  type="primary"
                  onClick={() => window.location.reload()}
                >
                  重新加载
                </Button>
              }
            />
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

function rackHealth(
  rack: Rack | undefined,
  live: boolean,
  jobs: Run[],
): [string, string] {
  if (!rack || !live) return ["同步中", "waiting"];
  if (rack.breaker !== "CLOSED") return ["告警锁定", "locked"];
  if (rack.paused) return ["已软暂停", "waiting"];
  if (!rack.connected) return ["网关离线", "waiting"];
  if (!rack.ready) return ["未就绪", "waiting"];
  if (rack.running) {
    const task = jobs.find((j) => j.run_id === rack.running);
    if (task?.source === "scheduler_auto") return ["巡航收尾", "waiting"];
    return [rack.running_slot ? "执行中" : "巡检中", "active"];
  }
  if (jobs.some(pending)) return ["待放行", "waiting"];
  return ["正常", "standby"];
}

function MissionPill({ mission, root }: { mission: Mission; root: string }) {
  const send = useCommand();
  const [tick, setTick] = useState(Date.now);
  useEffect(() => {
    const id = window.setInterval(() => setTick(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  const remainSec = Math.max(0, Math.floor((mission.expires_ms - tick) / 1000));
  const mm = String(Math.floor(remainSec / 60)).padStart(2, "0");
  const ss = String(remainSec % 60).padStart(2, "0");
  const tip = [
    mission.spec.title,
    `槽位: ${mission.spec.slots.join(", ") || "全部"}`,
    mission.spec.allowed_cloths.length
      ? `允许载体: ${mission.spec.allowed_cloths.join(", ")}`
      : "",
    mission.spec.max_arena_score != null
      ? `分值上限: ${mission.spec.max_arena_score}`
      : "",
    mission.spec.notes,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <Tooltip title={tip}>
      <span className="missionPill" data-testid="mission-pill">
        <i className="dot blue" />
        <span>
          Mission · {mission.spec.slots.length} 槽 · 剩 {mm}:{ss}
        </span>
        <button
          type="button"
          aria-label="停止 Mission"
          data-testid="mission-stop-btn"
          onClick={() =>
            void send(`${root}/missions/${mission.mission_id}/stop`, {})
          }
        >
          <CloseOutlined />
        </button>
      </span>
    </Tooltip>
  );
}

function Safety({
  root,
  rack,
  live,
  brainConfigured,
}: {
  root: string;
  rack: Rack;
  live: boolean;
  brainConfigured: boolean;
}) {
  const send = useCommand();
  const [modal, set] = useState("");
  const [reason, write] = useState("操作员手动急停");
  const [working, wait] = useState(false);
  const [estopError, setEstopError] = useState("");
  const [updating, update] = useState(false);
  const [menuOpen, showMenu] = useState(false);
  const menu = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!menuOpen) return;
    const dismiss = (e: Event) => {
      if (!menu.current?.contains(e.target as Node)) showMenu(false);
    };
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("focusin", dismiss);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("focusin", dismiss);
    };
  }, [menuOpen]);

  const stop = modal === "estop";
  const alarm = rack.breaker !== "CLOSED";
  const currentMode: RunMode =
    rack.run_mode ?? (rack.auto_cruise_enabled ? "cruise" : "standby");
  const switchMode = async (mode: RunMode) => {
    if (mode === currentMode || updating) return;
    update(true);
    await send(root + "/mode", { mode });
    update(false);
  };
  const control = async (command: "pause" | "resume") => {
    update(true);
    await send(root + "/" + command, {});
    update(false);
  };
  const confirm = async () => {
    wait(true);
    setEstopError("");
    const ok = await send(
      root + "/" + modal,
      stop ? { reason, confirmed: true } : { reset: true },
    );
    wait(false);
    if (ok) {
      setEstopError("");
      set("");
    } else if (stop) {
      setEstopError("硬件急停请求未能送达，请检查连接后重试");
    }
  };
  return (
    <div className="safety row">
      <Segmented<RunMode>
        size="small"
        data-testid="rack-mode-switch"
        aria-label="整柜运行模式"
        disabled={!live || updating || alarm || rack.paused || !rack.connected}
        value={currentMode}
        onChange={(m) => void switchMode(m)}
        options={[
          { value: "standby", label: "待命" },
          {
            value: "cruise",
            label: "巡航",
            disabled: !rack.ready && currentMode !== "cruise",
          },
          {
            value: "autopilot",
            label: (
              <Tooltip
                title={
                  !brainConfigured && currentMode !== "autopilot"
                    ? "未配置大模型，请先配置 WEAVER_LLM_* 或 weaver.yaml"
                    : undefined
                }
              >
                <span>托管</span>
              </Tooltip>
            ),
            disabled:
              currentMode !== "autopilot" && (!rack.ready || !brainConfigured),
          },
        ]}
      />
      {alarm ? (
        <Button
          danger
          size="small"
          disabled={!live || rack.stopping || rack.breaker !== "CIRCUIT_OPEN"}
          onClick={() => {
            setEstopError("");
            set("reset-breaker");
          }}
        >
          复位熔断
        </Button>
      ) : rack.paused ? (
        <Button
          size="small"
          disabled={!live || updating || !rack.connected}
          onClick={() => void control("resume")}
          icon={<CaretRightOutlined />}
        >
          恢复调度
        </Button>
      ) : null}
      <Button
        danger
        type="primary"
        className="stop"
        icon={<StopFilled />}
        onClick={() => {
          setEstopError("");
          set("estop");
        }}
      >
        硬件急停 E-STOP
      </Button>
      <div
        ref={menu}
        className="safetyMenu"
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            showMenu(false);
            menu.current?.querySelector("button")?.focus();
          }
        }}
      >
        <Button
          type="text"
          size="small"
          aria-label="安全菜单"
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          icon={<MoreOutlined />}
          onClick={() => showMenu(!menuOpen)}
        />
        {menuOpen && (
          <Menu
            selectable={false}
            onClick={({ key }) => {
              showMenu(false);
              if (key === "pause") void control("pause");
            }}
            items={[
              {
                key: "pause",
                label: "软暂停（全部调度）",
                icon: <PauseOutlined />,
                disabled: !live || updating || alarm || rack.paused,
              },
            ]}
          />
        )}
      </div>
      <Modal
        open={!!modal}
        centered
        maskClosable={false}
        onCancel={() => {
          setEstopError("");
          set("");
        }}
        confirmLoading={working}
        okButtonProps={{ danger: stop, disabled: stop && !reason.trim() }}
        onOk={confirm}
        okText={stop ? "确认硬件急停" : "确认复位并解除"}
        cancelText="取消"
        title={
          <span className="modalTitle">
            <ExclamationCircleFilled />{" "}
            {stop ? "确认硬件急停？" : "确认现场安全并复位？"}
          </span>
        }
      >
        <p>
          {rack.rack_id} ·{" "}
          {stop
            ? "立即冻结全柜派发和待审操作，向网关发送急停。恢复前必须人工复位。"
            : "请先检查现场和压头。网关返回空闲且已抬笔后，允许继续派发。"}
        </p>
        {stop && (
          <Input
            maxLength={256}
            aria-label="急停原因"
            value={reason}
            onChange={(e) => write(e.target.value)}
          />
        )}
        {stop && estopError && (
          <Alert
            type="error"
            showIcon
            style={{ marginTop: 10 }}
            message={estopError}
          />
        )}
      </Modal>
    </div>
  );
}

function Radar({
  state,
  selected,
  focus,
  sentry,
}: {
  state: Snapshot;
  selected: string;
  sentry?: Sentry;
  focus: (id: string) => void;
}) {
  return (
    <aside className="radar">
      <SentryEntry s={sentry} active={!selected} open={() => focus("")} />
      <div className="slots">
        {state.slots.map((s) => {
          const m = state.macros.find(
            (r) => explicit(r) && r.slot_id === s.slot_id,
          );
          const running = state.rack.running_slot === s.slot_id;
          const tone =
            s.hot || s.faulted || s.drift
              ? "bad"
              : pending(m)
                ? "wait"
                : s.paused
                  ? "neutral"
                  : running
                    ? "blue"
                    : "ok";
          return (
            <button
              key={s.slot_id}
              aria-pressed={s.slot_id === selected}
              className={"slot " + (s.slot_id === selected ? "selected" : "")}
              onClick={() => focus(s.slot_id)}
            >
              <span className="row">
                <i className={"dot " + tone} />
                <b className="ellipsis">{label(s)}</b>
                <span className="grow" />
                <span className={"state " + tone}>
                  {pending(m)
                    ? "待审"
                    : running
                      ? "执行中"
                      : status(s, state.rack.standby)}
                </span>
              </span>
              <span className="row slotSub">
                <span className="ellipsis">
                  {m
                    ? `${m.label} ${m.completed}/${m.total}`
                    : cartridge(s)}
                </span>
                <span className="grow" />
                <span className="slotVitals">
                  <ThunderboltOutlined className={s.charging ? "ok" : undefined} />
                  {s.battery_pct ?? "—"}%
                  <ExperimentOutlined />
                  {s.temp_c?.toFixed(1) ?? "—"}°
                </span>
              </span>
            </button>
          );
        })}
      </div>
    </aside>
  );
}

function Focus(props: {
  s: Slot;
  data: ReturnType<typeof useCockpit>;
  disabled: boolean;
  state: Snapshot;
}) {
  const { s, data, disabled, state } = props;
  const run = state.macros.find((r) => r.slot_id === s.slot_id && explicit(r));
  const running = state.rack.running_slot === s.slot_id;
  const shared = {
    s,
    disabled,
    path: data.path,
    frames: data.frames,
    run,
    ready: state.rack.ready,
    autoCruise: state.rack.auto_cruise_enabled,
  };
  return (
    <>
      <Stage
        {...shared}
        rack={state.rack}
        rackRoot={"/racks/" + state.rack.rack_id}
        standby={state.rack.standby}
        work={state.macros.find(
          (r) => r.slot_id === s.slot_id && r.run_id === state.rack.running,
        )}
        sentry={data.sentry}
        running={running}
        brain={state.brain}
      />
      <Tools
        {...shared}
        busy={!!run || running}
        cloths={data.cloths}
        failed={data.catalogFailed}
      />
    </>
  );
}

function Cockpit() {
  const [racks, list] = useState<Rack[]>([]);
  const [id, switchRack] = useState("");
  const [slot, focus] = useState<string>();
  const [services, view] = useState(false);
  const [queueOpen, setQueueOpen] = useState(false);
  const [swimlaneOpen, setSwimlaneOpen] = useState(false);
  const [tuningOpen, setTuningOpen] = useState(false);
  const data = useCockpit(id, slot || "");
  const { state, live, providers, sentry } = data;
  useEffect(() => {
    let cancel = false,
      timer: number;
    const load = () =>
      request<Rack[]>("/racks")
        .then((items) => {
          if (!cancel) {
            list(items);
            switchRack(items[0]?.rack_id);
          }
        })
        .catch(() => {
          if (!cancel) timer = window.setTimeout(load, 3000);
        });
    load();
    return () => {
      cancel = true;
      clearTimeout(timer);
    };
  }, []);
  const selected =
    state?.slots.find((s) => s.slot_id === slot) || state?.slots[0];
  useEffect(() => {
    if (selected && slot !== "" && selected.slot_id !== slot)
      focus(selected.slot_id);
  }, [selected?.slot_id, slot]);
  const rack = state?.rack || racks.find((r) => r.rack_id === id);
  const root = "/racks/" + id;
  const alarm = !!rack && rack.breaker !== "CLOSED";
  const [modeText, tone] = rackHealth(rack, live, state?.macros ?? []);
  const disabled = !live || alarm || !rack?.connected;
  const g = rack?.gantry;
  const warning =
    rack &&
    (alarm
      ? "告警锁定 · 派发与审批已冻结，请核查现场及网关状态"
      : rack.paused
        ? rack.auto_cruise_enabled
          ? "全部调度已暂停。恢复调度将同时恢复巡航与指令"
          : "全部调度已暂停。恢复后仅执行下达的指令"
        : !live
          ? "实时通道重连中，等待状态同步"
          : !rack.connected
            ? "Gateway 未连接，正在尝试恢复"
            : "");
  const unhealthy: string[] = [];
  if (!live) unhealthy.push("SSE 重连中");
  if (!rack?.connected) unhealthy.push("网关离线");
  if (!sentry?.online) unhealthy.push("哨兵离线");
  const gwPort = urlPort(rack?.gateway_url);
  const linkTip = `SSE ${live ? "已连接" : "重连中"} · Gateway ${gwPort ? ":" + gwPort : "—"} ${rack?.connected ? "在线" : "离线"} · 高空哨兵 ${sentryRate(sentry)}`;

  return (
    <div className="shell">
      <header>
        <div className="brand">
          <svg
            width="28"
            height="28"
            viewBox="0 0 36 36"
            fill="none"
            aria-hidden="true"
          >
            <rect x="1" y="1" width="34" height="34" rx="9" fill="#1763dc" />
            <path
              d="M7 11l6 15 6-15m-2 9 3 6 8-16M22 10l-2 5"
              stroke="white"
              strokeWidth="3.1"
              strokeLinejoin="round"
              strokeLinecap="round"
            />
          </svg>
          Weaver
        </div>
        {racks.length > 1 ? (
          <Select
            aria-label="机柜"
            size="small"
            prefix={<ClusterOutlined />}
            style={{ minWidth: 118 }}
            value={id || undefined}
            options={racks.map((r) => ({ value: r.rack_id, label: r.rack_id }))}
            onChange={(v) => {
              focus(undefined);
              switchRack(v);
            }}
          />
        ) : (
          <span className="rackTag row">
            <ClusterOutlined />
            {id || "rack"}
          </span>
        )}
        <span
          role="status"
          data-testid="rack-mode"
          data-mode={tone}
          className="rackMode row"
        >
          <i className="dot" />
          {modeText}
        </span>
        <span className="health">
          {state?.slots.filter((s) => !s.faulted && !s.hot && !s.drift)
            .length || 0}
          /{state?.slots.length || 0}
        </span>
        {state && (
          <CommandBar
            state={state}
            root={root}
            selected={slot === "" ? undefined : selected}
            disabled={disabled}
            focus={focus}
            openQueue={() => setQueueOpen(true)}
            openSwimlane={() => setSwimlaneOpen(true)}
            openTuning={() => setTuningOpen(true)}
          />
        )}
        {state?.mission?.status === "ACTIVE" && (
          <MissionPill mission={state.mission} root={root} />
        )}
        <span className="grow" />
        {state && (
          <QueueButton state={state} onClick={() => setQueueOpen(true)} />
        )}
        {rack && (
          <Safety
            root={root}
            rack={rack}
            live={live}
            brainConfigured={Boolean(state?.brain?.configured)}
          />
        )}
      </header>
      {warning && (
        <Alert type={alarm ? "error" : "warning"} banner message={warning} />
      )}
      <div className="body">
        {state && selected && (slot === "" || slot === selected.slot_id) ? (
          <>
            <Radar
              state={state}
              selected={slot ?? selected.slot_id}
              focus={focus}
              sentry={sentry}
            />
            {slot === "" ? (
              <SentryView
                root={root}
                s={sentry}
                state={state}
                disabled={disabled}
                enter={focus}
              />
            ) : (
              <Focus
                key={JSON.stringify([
                  id,
                  slot,
                  selected.target_kind,
                  selected.cloth_provider_id,
                  selected.cartridge_id,
                  selected.cloth_route,
                  selected.cloth_seed,
                  selected.cloth_params,
                  selected.carrier_changed_ms,
                ])}
                s={selected}
                data={data}
                disabled={disabled}
                state={state}
              />
            )}
            <QueueModal
              open={queueOpen}
              onClose={() => setQueueOpen(false)}
              state={state}
              root={root}
              slot={slot ?? selected.slot_id}
              focus={focus}
              disabled={disabled}
            />
          </>
        ) : (
          <div className="waiting">
            <Empty
              description={rack ? "等待网关公告机位" : "正在连接 Weaver …"}
            />
          </div>
        )}
      </div>
      <footer>
        <Tooltip title={linkTip}>
          <span className="row linkHealth" data-testid="link-health">
            <i className={"dot " + (unhealthy.length ? "wait" : "ok")} />
            {unhealthy.length ? unhealthy.join(" · ") : "链路正常"}
          </span>
        </Tooltip>
        <span className="axes">
          龙门　X {g?.x?.toFixed(2) ?? "—"}　Y {g?.y?.toFixed(2) ?? "—"} mm　Z{" "}
          {g?.z_is_down === undefined ? "—" : g.z_is_down ? "落下" : "抬起"}
        </span>
        <button className="row showProviders" onClick={() => view(true)}>
          <i
            className={
              "dot " + (providers.some((p) => p.online) ? "ok" : "neutral")
            }
          />
          魔法布服务{" "}
          {data.catalogFailed
            ? "暂不可用"
            : providers.filter((p) => p.online).length +
              " 在线 · " +
              data.cloths.length +
              " 块可用"}
        </button>
        {state?.tuning?.arena_configured && (
          <button
            type="button"
            className="row showProviders"
            data-testid="tuning-modal-btn"
            onClick={() => setTuningOpen(true)}
          >
            <SlidersOutlined />
            闭环调优
          </button>
        )}
        <span className="grow" />
        <Modal
          centered
          title="已注册魔法布服务"
          open={services}
          onCancel={() => view(false)}
          footer={null}
        >
          <Providers providers={providers} failed={data.catalogFailed} />
        </Modal>
        <TuningModal
          open={tuningOpen}
          onClose={() => setTuningOpen(false)}
          root={root}
          tuning={state?.tuning}
          tuningSeq={data.tuningSeq}
        />
        {state && (
          <Swimlane
            state={state}
            root={root}
            open={swimlaneOpen}
            setOpen={setSwimlaneOpen}
            brainSeq={data.brainSeq}
          />
        )}
      </footer>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <ConfigProvider
    locale={zhCN}
    button={{ autoInsertSpace: false }}
    theme={{
      token: {
        motion: !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
        colorPrimary: "#1763dc",
        colorError: "#d93540",
        borderRadius: 7,
        colorText: "#172744",
        colorTextSecondary: "#64748b",
        fontFamily:
          '"Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif',
      },
      components: {
        Form: { itemMarginBottom: 12 },
        Segmented: { itemSelectedColor: "#1558c0" },
      },
    }}
  >
    <App>
      <ErrorBoundary>
        <Cockpit />
      </ErrorBoundary>
    </App>
  </ConfigProvider>,
);

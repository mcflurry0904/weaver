import { createRoot } from "react-dom/client";
import { useState, useEffect, useRef } from "react";
import {
  App,
  ConfigProvider,
  Button,
  Menu,
  Input,
  Modal,
  Select,
  Alert,
  Empty,
} from "antd";
import zhCN from "antd/locale/zh_CN";
import {
  ApiOutlined,
  PauseOutlined,
  CaretRightOutlined,
  ExclamationCircleFilled,
  LockOutlined,
  MoreOutlined,
  StopFilled,
  ClusterOutlined,
  AppstoreOutlined,
  ThunderboltOutlined,
  ExperimentOutlined,
} from "@ant-design/icons";
import { request, useCockpit, useCommand } from "./services/sse";
import {
  cartridge,
  label,
  status,
  kind,
  pending,
  explicit,
  type Rack,
  type Run,
  type Slot,
  type Snapshot,
  type Sentry,
} from "./services/types";
import { Stage } from "./Stage";
import { Tools } from "./Tools";
import { Queue, Swimlane } from "./Queue";
import { SentryView, Providers, SentryEntry, sentryRate } from "./Sentry";
import "./style.css";

function rackMode(
  rack: Rack | undefined,
  live: boolean,
  jobs: Run[],
): [string, string] {
  if (!rack || !live) return ["同步中", "waiting"];
  if (rack.breaker !== "CLOSED") return ["告警锁定", "locked"];
  if (rack.paused) return ["已软暂停", "waiting"];
  if (!rack.connected) return ["网关未连接", "waiting"];
  if (!rack.ready) return ["机柜未就绪", "waiting"];
  if (rack.auto_cruise_enabled) return ["自动巡航中", "active"];
  if (rack.running) {
    const task = jobs.find((j) => j.run_id === rack.running);
    if (task?.source === "scheduler_auto") return ["巡航收尾中", "waiting"];
    return [rack.running_slot ? "执行指令中" : "全景巡检中", "active"];
  }
  if (jobs.some(pending)) return ["等待放行", "waiting"];
  if (rack.standby && !jobs.length) return ["待命 · 等待指令", "standby"];
  return ["指令排队中", "active"];
}

function Safety({
  root,
  rack,
  live,
}: {
  root: string;
  rack: Rack;
  live: boolean;
}) {
  const send = useCommand();
  const [modal, set] = useState("");
  const [reason, write] = useState("操作员手动急停");
  const [working, wait] = useState(false);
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
  const cruise = rack.auto_cruise_enabled;
  const control = async (command: "auto-cruise" | "pause" | "resume") => {
    update(true);
    await send(
      root + "/" + command,
      command === "auto-cruise" ? { enabled: !cruise } : {},
    );
    update(false);
  };
  const confirm = async () => {
    wait(true);
    const ok = await send(
      root + "/" + modal,
      stop ? { reason, confirmed: true } : { reset: true },
    );
    wait(false);
    if (ok || stop) set("");
  };
  return (
    <div className="safety row">
      {(cruise || (!alarm && !rack.paused)) && (
        <Button
          data-testid="auto-cruise"
          disabled={!live || updating || (!cruise && !rack.ready)}
          onClick={() => control("auto-cruise")}
          icon={cruise ? <PauseOutlined /> : <CaretRightOutlined />}
          title={
            cruise
              ? "当前动作收尾后停止巡航，手动指令继续执行"
              : "允许参与巡航的机位自动执行任务"
          }
        >
          {cruise ? "停止自动巡航" : "启动自动巡航"}
        </Button>
      )}
      {alarm ? (
        <Button
          danger
          disabled={!live || rack.stopping || rack.breaker !== "CIRCUIT_OPEN"}
          onClick={() => set("reset-breaker")}
        >
          复位熔断
        </Button>
      ) : rack.paused ? (
        <Button
          disabled={!live || updating || !rack.connected}
          onClick={() => control("resume")}
          icon={<CaretRightOutlined />}
        >
          恢复调度
        </Button>
      ) : null}
      <Button
        danger
        type="primary"
        size="large"
        className="stop"
        icon={<StopFilled />}
        onClick={() => set("estop")}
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
              { type: "divider" },
              {
                key: "locked",
                label: "一键自毁（预留接口 · 未装配）",
                icon: <LockOutlined />,
                danger: true,
                disabled: true,
              },
            ]}
          />
        )}
      </div>
      <Modal
        open={!!modal}
        centered
        maskClosable={false}
        onCancel={() => set("")}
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
      <div className="row radarHead">
        <AppstoreOutlined />
        <strong>机位总览</strong>
        <span className="grow" />
        <small>{state.slots.length} 个机位</small>
      </div>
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
              <span className="metadata">
                <span>{kind(s)}</span>{" "}
                {m ? m.label + " " + m.completed + "/" + m.total : cartridge(s)}
              </span>
              <span className="row energy">
                <ThunderboltOutlined className={s.charging ? "ok" : undefined} />
                {s.battery_pct ?? "—"}%
                {s.power_mode === "force_on" && (
                  <span className="powerTag on">强充</span>
                )}
                {s.power_mode === "force_off" && (
                  <span className="powerTag off">禁充</span>
                )}
                <span className="meter">
                  <i style={{ width: (s.battery_pct || 0) + "%" }} />
                </span>
                <ExperimentOutlined />
                {s.temp_c?.toFixed(1) ?? "—"} °C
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
        standby={state.rack.standby}
        work={state.macros.find(
          (r) => r.slot_id === s.slot_id && r.run_id === state.rack.running,
        )}
        sentry={data.sentry}
        history={data.history}
        running={running}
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
  const [mode, tone] = rackMode(rack, live, state?.macros ?? []);
  const disabled = !live || alarm || !rack?.connected;
  const g = rack?.gantry;
  const warning =
    rack &&
    (alarm
      ? "告警锁定 · 派发与审批已冻结，请核查现场及网关状态"
      : rack.paused
        ? rack.auto_cruise_enabled
          ? "全部调度已暂停。恢复调度将同时恢复自动巡航与手动指令"
          : "全部调度已暂停。恢复后仅执行下达的指令"
        : !live
          ? "实时通道重连中，等待状态同步"
          : !rack.connected
            ? "Gateway 未连接，正在尝试恢复"
            : "");
  return (
    <div className="shell">
      <header>
        <div className="brand">
          <svg
            width="34"
            height="34"
            viewBox="0 0 36 36"
            fill="none"
            aria-hidden="true"
          >
            <rect x="1" y="1" width="34" height="34" rx="10" fill="#1763dc" />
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
        <Select
          aria-label="机柜"
          prefix={<ClusterOutlined />}
          style={{ minWidth: 138 }}
          value={id || undefined}
          options={racks.map((r) => ({ value: r.rack_id, label: r.rack_id }))}
          onChange={(v) => {
            focus(undefined);
            switchRack(v);
          }}
        />
        <span
          role="status"
          data-testid="rack-mode"
          data-mode={tone}
          className="rackMode row"
        >
          <i className="dot" />
          {mode}
        </span>
        <span className="health row">
          {state?.slots.filter((s) => !s.faulted && !s.hot && !s.drift)
            .length || 0}
          /{state?.slots.length || 0} 正常
        </span>
        <span className="grow" />
        {rack && <Safety root={root} rack={rack} live={live} />}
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
                providers={providers}
                failed={data.catalogFailed}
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
            <Queue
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
        <span>
          <i className={"dot " + (live ? "ok" : "wait")} />
          SSE {live ? "已连接" : "重连中"}
        </span>
        <span>
          <ApiOutlined />
          Gateway{" "}
          {rack &&
            new URL(rack.gateway_url).port &&
            ":" + new URL(rack.gateway_url).port}{" "}
          <i className={"dot " + (rack?.connected ? "ok" : "neutral")} />
        </span>
        <span className="axes">
          龙门　X {g?.x?.toFixed(2) ?? "—"}　Y {g?.y?.toFixed(2) ?? "—"} mm　Z{" "}
          {g?.z_is_down === undefined ? "—" : g.z_is_down ? "落下" : "抬起"}
        </span>
        <span>
          <i className={"dot " + (sentry?.online ? "ok" : "neutral")} />
          高空哨兵 {sentryRate(sentry)}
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
        {state && <Swimlane state={state} root={root} />}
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
        Form: { itemMarginBottom: 15 },
        Segmented: { itemSelectedColor: "#1558c0" },
      },
    }}
  >
    <App>
      <Cockpit />
    </App>
  </ConfigProvider>,
);

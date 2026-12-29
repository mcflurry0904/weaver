import { createRoot } from "react-dom/client";
import { useState, useEffect } from "react";
import {
  App,
  ConfigProvider,
  Button,
  Dropdown,
  Input,
  Modal,
  Select,
  Switch,
  Tooltip,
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
  type Slot,
  type Snapshot,
  type Mode,
} from "./services/types";
import { Stage } from "./Stage";
import { Tools } from "./Tools";
import { Queue, Swimlane } from "./Queue";
import "./style.css";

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
  const [owner, select] = useState("loom-eval");
  const stop = modal === "estop";
  const alarm = rack.breaker !== "CLOSED";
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
      <label className="row">
        Eval 让路
        <Switch
          aria-label="Eval 让路模式"
          checked={!!rack.eval_owner}
          disabled={!live}
          loading={working && !modal}
          onChange={async (enabled) => {
            wait(true);
            await send(root + "/eval-handoff", {
              enabled,
              owner: rack.eval_owner || owner,
            });
            wait(false);
          }}
        />
      </label>
      <Dropdown
        trigger={["click"]}
        menu={{
          selectedKeys: [rack.eval_owner || owner],
          items: ["loom-eval", "loom-arena"].map((key) => ({
            key,
            label: key,
            disabled: !!rack.eval_owner,
          })),
          onClick: ({ key }) => select(key),
        }}
      >
        <Button size="small" type="text">
          {rack.eval_owner || owner} ▾
        </Button>
      </Dropdown>
      {alarm ? (
        <Button
          danger
          disabled={
            !live ||
            !!rack.eval_owner ||
            rack.stopping ||
            rack.breaker !== "CIRCUIT_OPEN"
          }
          onClick={() => set("reset-breaker")}
        >
          复位熔断
        </Button>
      ) : (
        <Button
          disabled={!live || !!rack.eval_owner}
          onClick={() => send(root + (rack.paused ? "/resume" : "/pause"))}
          icon={rack.paused ? <CaretRightOutlined /> : <PauseOutlined />}
        >
          {rack.paused ? "恢复调度" : "软暂停"}
        </Button>
      )}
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
      <Dropdown
        trigger={["click"]}
        menu={{
          items: [
            {
              key: "locked",
              label: "一键自毁（预留接口 · 未装配）",
              icon: <LockOutlined />,
              danger: true,
              disabled: true,
            },
          ],
        }}
      >
        <Button type="text" aria-label="安全菜单" icon={<MoreOutlined />} />
      </Dropdown>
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
}: {
  state: Snapshot;
  selected: string;
  focus: (id: string) => void;
}) {
  return (
    <aside className="radar">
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
              className={"slot " + (s.slot_id === selected ? "selected" : "")}
              onClick={() => focus(s.slot_id)}
            >
              <span className="row">
                <i className={"dot " + tone} />
                <b className="ellipsis">{label(s)}</b>
                <span className="grow" />
                <span className={"state " + tone}>
                  {pending(m) ? "待审" : running ? "执行中" : status(s)}
                </span>
              </span>
              <span className="metadata">
                <span>{kind(s)}</span>{" "}
                {m ? m.label + " " + m.completed + "/" + m.total : cartridge(s)}
              </span>
              <span className="row energy">
                <ThunderboltOutlined />
                {s.battery_pct ?? "—"}%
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
  const [mode, change] = useState<Mode>(s.default_execution_mode);
  useEffect(() => change(s.default_execution_mode), [s.default_execution_mode]);
  const run = state.macros.find((r) => r.slot_id === s.slot_id && explicit(r));
  const running = state.rack.running_slot === s.slot_id;
  const shared = {
    s,
    disabled,
    path: data.path,
    frames: data.frames,
    mode,
    ready: state.rack.ready,
  };
  return (
    <>
      <Stage
        {...shared}
        run={run}
        history={data.history}
        setMode={change}
        running={running}
      />
      <Tools
        {...shared}
        busy={!!run || running}
        owner={state.rack.eval_owner}
      />
    </>
  );
}

function Cockpit() {
  const [racks, list] = useState<Rack[]>([]);
  const [id, switchRack] = useState("");
  const [slot, focus] = useState("");
  const data = useCockpit(id, slot);
  const { state, live, eco } = data;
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
    if (selected && selected.slot_id !== slot) focus(selected.slot_id);
  }, [selected?.slot_id, slot]);
  const rack = state?.rack || racks.find((r) => r.rack_id === id);
  const root = "/racks/" + id;
  const alarm = rack?.breaker !== "CLOSED";
  const disabled = !live || alarm || !rack?.connected || !!rack?.eval_owner;
  const g = rack?.gantry;
  const warning =
    rack &&
    (alarm
      ? "告警锁定 · 派发与审批已冻结，请核查现场及网关状态"
      : rack.eval_owner
        ? rack.draining
          ? "等待当前动作收尾，请暂缓启动评测"
          : "评测让路中 · " + rack.eval_owner + " 接管，Weaver 只读"
        : rack.paused
          ? "机柜已软暂停，恢复后继续派发"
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
            focus("");
            switchRack(v);
          }}
        />
        <span className="health row">
          <i className={"dot " + (rack?.ready ? "ok" : "wait")} />
          {rack?.ready ? "机柜就绪" : alarm ? "已锁定" : "待命"} ·{" "}
          {state?.slots.filter((s) => !s.faulted && !s.hot).length || 0}/
          {state?.slots.length || 0} 正常
        </span>
        <span className="grow" />
        {rack && <Safety root={root} rack={rack} live={live} />}
      </header>
      {warning && (
        <Alert type={alarm ? "error" : "warning"} banner message={warning} />
      )}
      <div className="body">
        {state && selected ? (
          <>
            <Radar state={state} selected={slot} focus={focus} />
            <Focus
              key={id + slot + selected.target_kind + selected.cartridge_id}
              s={selected}
              data={data}
              disabled={disabled}
              state={state}
            />
            <Queue
              state={state}
              root={root}
              slot={slot}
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
        <span className="grow" />
        {Object.entries(eco).map(([k, v]) => (
          <Tooltip key={k} title={v.online ? "在线" : "离线"}>
            <a href={v.url} target="_blank" rel="noreferrer">
              <i className={"dot " + (v.online ? "ok" : "neutral")} />
              loom-{k} ↗
            </a>
          </Tooltip>
        ))}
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

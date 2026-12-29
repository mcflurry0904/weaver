import { useState, useEffect } from "react";
import { Button, Empty, Segmented, Tooltip, Tag, Progress } from "antd";
import {
  AimOutlined,
  CheckOutlined,
  CloseOutlined,
  CameraOutlined,
  HistoryOutlined,
  ReloadOutlined,
  ClockCircleOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  LeftOutlined,
  RightOutlined,
  ThunderboltOutlined,
  ExperimentOutlined,
} from "@ant-design/icons";
import {
  cartridge,
  clock,
  kind,
  label,
  modes,
  pending,
  status,
  type Frame,
  type Mode,
  type Power,
  type Run,
  type Slot,
} from "./services/types";
import { useCommand } from "./services/sse";
import { useRef } from "react";

function Trend({
  data,
  metric,
}: {
  data: Power[];
  metric: "battery_pct" | "temp_c";
}) {
  const values = data
    .map((d) => d[metric])
    .filter((n): n is number => n !== null);
  const low = Math.min(...values),
    range = Math.max(1, Math.max(...values) - low);
  const coords = values
    .map((n, i) =>
      [
        (i / (values.length - 1 || 1)) * 128,
        24 - (19 * (n - low)) / range,
      ].join(","),
    )
    .join(" ");
  return (
    <svg viewBox="0 0 128 30" className="trend" aria-label={metric}>
      {values.length > 1 && (
        <>
          <polygon
            points={"0,30 " + coords + " 128,30"}
            fill="currentColor"
            opacity=".08"
          />
          <polyline
            points={coords}
            fill="none"
            stroke="currentColor"
            strokeWidth="1.7"
            strokeLinejoin="round"
          />
        </>
      )}
      {values.length === 1 && (
        <circle cx="3" cy="17" r="2.5" fill="currentColor" />
      )}
    </svg>
  );
}

function Timeline({
  frames,
  selected,
  onChoose,
}: {
  frames: Frame[];
  selected?: string;
  onChoose: (f?: Frame) => void;
}) {
  const track = useRef<HTMLDivElement>(null);
  const move = (dir: number) =>
    track.current?.scrollBy({ left: dir * 325, behavior: "smooth" });
  return (
    <section className="timeline">
      <div className="row">
        <HistoryOutlined className="blue" />
        <strong>视觉时间轴</strong>
        <span className="muted">最近 {frames.length} 个节点</span>
        <span className="grow" />
        <Button
          type="text"
          size="small"
          disabled={!selected}
          onClick={() => onChoose()}
        >
          回到实时
        </Button>
        <Button
          aria-label="较新"
          size="small"
          icon={<LeftOutlined />}
          onClick={() => move(-1)}
        />
        <Button
          aria-label="更早"
          size="small"
          icon={<RightOutlined />}
          onClick={() => move(1)}
        />
      </div>
      <div className="film" ref={track}>
        {frames.map((f, i) => {
          const image = f.overlay_url || f.before_url;
          return (
            <button
              key={f.trace_id}
              className={
                "node " +
                ((selected ? selected === f.trace_id : !i) ? "chosen" : "")
              }
              onClick={() => onChoose(f)}
              title={f.error || f.label}
            >
              <div className="thumb">
                {image ? (
                  <img alt={f.label} loading="lazy" src={image} />
                ) : (
                  <ClockCircleOutlined />
                )}
                <span
                  className={
                    "dot " +
                    (f.status === "completed"
                      ? "ok"
                      : f.status === "awaiting_approval"
                        ? "wait"
                        : "neutral")
                  }
                />
              </div>
              <b>{f.label}</b>
              <small>
                {clock(f.ts_ms)}
                <span>{f.duration_ms} ms</span>
              </small>
            </button>
          );
        })}
        {!frames.length && (
          <div className="waiting">暂无动作记录，完成取景后将显示分镜</div>
        )}
      </div>
    </section>
  );
}

type Props = {
  s: Slot;
  path: string;
  frames: Frame[];
  history: Power[];
  run?: Run;
  disabled: boolean;
  running: boolean;
  ready: boolean;
  mode: Mode;
  setMode: (m: Mode) => void;
};
export function Stage({
  s,
  path,
  frames,
  history,
  run,
  disabled,
  running,
  ready,
  mode,
  setMode,
}: Props) {
  const [selected, choose] = useState<Frame>();
  const [view, show] = useState("叠图");
  const send = useCommand();
  const review = pending(run),
    step = run?.step;
  useEffect(() => {
    if (review) {
      choose(undefined);
      show("叠图");
    }
  }, [review, step?.trace_id]);
  const current =
    selected || frames.find((f) => f.overlay_url || f.before_url) || frames[0];
  const waiting = review && !selected;
  const before = current?.before_url,
    after = current?.after_url;
  const overlay = waiting ? step?.overlay_url : current?.overlay_url;
  const image = view === "原图" ? before || after : overlay || after || before;
  const change = (value: Mode) => {
    if (run)
      send(
        "/macros/" + run.run_id + "/mode",
        { execution_mode: value },
        "PATCH",
        "执行模式已更新，待审步骤仍需确认",
      );
    else setMode(value);
  };
  const decision = (action: string) =>
    send("/macros/" + run?.run_id + "/" + action, { trace_id: step?.trace_id });
  const coords = step?.intent?.pixel_xy || step?.intent?.start_px;
  return (
    <main>
      <section className="focus">
        <div className="focusHead row">
          <span className="deviceIndex">{s.slot_id.split("_").pop()}</span>
          <h2>{label(s)}</h2>
          <span className="muted">
            {kind(s)} / {cartridge(s)}
          </span>
          <Tag
            bordered={false}
            color={s.hot || s.faulted ? "red" : s.paused ? "default" : "green"}
          >
            {status(s)}
          </Tag>
          <span className="grow" />
          <Button
            disabled={disabled}
            icon={s.paused ? <PlayCircleOutlined /> : <PauseCircleOutlined />}
            onClick={() => send(path + (s.paused ? "/resume" : "/pause"))}
          >
            {s.paused ? "恢复机位" : "暂停机位"}
          </Button>
        </div>
        <div className="workspace">
          <div className="viewer">
            <div className="row">
              <CameraOutlined />
              <strong>{selected ? "历史回看" : "实时视口"}</strong>
              <span className="grow" />
              <Segmented
                size="small"
                options={["叠图", "原图", "前后对比"]}
                value={view}
                onChange={show}
              />
            </div>
            <div className={"canvas " + (waiting ? "review" : "")}>
              <span className="camLabel">
                <i
                  className={
                    "dot " + (waiting ? "wait" : selected ? "neutral" : "ok")
                  }
                />
                {waiting
                  ? "待审预览"
                  : selected
                    ? "回看"
                    : running
                      ? "取景中"
                      : "最近一帧"}
              </span>
              {waiting && step?.mock ? (
                <div className="sim">
                  <AimOutlined />
                  <h3>{step.description}</h3>模拟流程，不发送真实请求
                </div>
              ) : view === "前后对比" ? (
                <div className="pair">
                  {[before, after].map((src, i) => (
                    <div key={i}>
                      {src ? (
                        <img alt={i ? "操作后" : "操作前"} src={src} />
                      ) : (
                        <span>等待画面</span>
                      )}
                      <small>{i ? "操作后" : "操作前"}</small>
                    </div>
                  ))}
                </div>
              ) : image ? (
                <img
                  className="photo"
                  alt={waiting ? "拟执行目标" : "机位画面"}
                  src={image}
                />
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={step?.error || "等待相机取景"}
                />
              )}
              <small className="frameTime">
                {current && clock(current.ts_ms)}
              </small>
            </div>
            <div className="row imageNote">
              <AimOutlined />
              <span className="ellipsis">
                {waiting ? step?.description : current?.label || "暂无视觉动作"}
              </span>
              <span className="grow" />
              {coords && waiting ? (
                <b>{coords.map(Math.round).join(", ")} px</b>
              ) : (
                <small>{current?.duration_ms ?? "—"} ms</small>
              )}
            </div>
          </div>
          <div className="metrics">
            <div className="row">
              <strong>执行模式</strong>
              <span className="grow" />
              <small>{run ? "当前宏" : "新宏"}</small>
            </div>
            <Segmented
              block
              value={run?.execution_mode || mode}
              disabled={disabled}
              size="small"
              options={modes}
              onChange={change}
            />
            <div className="sectionRule" />
            <div className="row">
              <strong>{run?.label || "调度器巡航"}</strong>
              <span className="grow" />
              <span className={review ? "amber" : "blue"}>
                {review
                  ? "等待放行"
                  : run
                    ? {
                        QUEUED: "排队中",
                        RUNNING: "执行中",
                        APPROVED: "已放行",
                      }[run.status]
                    : running
                      ? "执行中"
                      : "待命"}
              </span>
            </div>
            {run ? (
              <div className="progress">
                <div className="row">
                  <span>
                    已完成 {run.completed} / {run.total} 步
                  </span>
                  <span className="grow" />
                  {Math.round((run.completed / run.total) * 100)}%
                </div>
                <Progress
                  percent={(run.completed / run.total) * 100}
                  showInfo={false}
                />
                <p>{step?.description}</p>
              </div>
            ) : (
              <div className="counts">
                <div>
                  <span>已验收动作</span>
                  <b>{s.completed}</b>
                </div>
                <div>
                  <span>连续失败</span>
                  <b>{s.failures}</b>
                </div>
              </div>
            )}
            {review && (
              <div className="approval" role="region" aria-label="单步审批">
                <b>{step?.error || "请核对拟执行目标"}</b>
                {selected ? (
                  <Button
                    block
                    onClick={() => {
                      choose(undefined);
                      show("叠图");
                    }}
                  >
                    返回待审画面
                  </Button>
                ) : (
                  <div className="row">
                    <Button
                      type="primary"
                      disabled={
                        !ready || disabled || !step?.intent || s.paused || s.hot
                      }
                      icon={<CheckOutlined />}
                      onClick={() => decision("approve")}
                    >
                      放行
                    </Button>
                    <Tooltip title="重拍重算">
                      <Button
                        disabled={disabled}
                        icon={<ReloadOutlined />}
                        onClick={() => decision("replan")}
                      >
                        重算
                      </Button>
                    </Tooltip>
                    <Button
                      danger
                      disabled={disabled}
                      icon={<CloseOutlined />}
                      onClick={() => decision("reject")}
                    >
                      中止
                    </Button>
                  </div>
                )}
              </div>
            )}
            {selected && (
              <div className="record">
                {selected.error ||
                  selected.verification?.signal ||
                  selected.status}
                <small>{selected.trace_id}</small>
              </div>
            )}
            <div className="vitals">
              <div className="vital">
                <span>
                  <ThunderboltOutlined /> 电量 {s.charging ? "· 充电中" : ""}
                </span>
                <b>
                  {s.battery_pct ?? "—"}
                  <small> %</small>
                </b>
                <Trend data={history} metric="battery_pct" />
              </div>
              <div className="vital heat">
                <span>
                  <ExperimentOutlined /> 温度
                </span>
                <b>
                  {s.temp_c?.toFixed(1) ?? "—"}
                  <small> °C</small>
                </b>
                <Trend data={history} metric="temp_c" />
              </div>
            </div>
          </div>
        </div>
      </section>
      <Timeline
        frames={frames}
        selected={selected?.trace_id}
        onChoose={choose}
      />
    </main>
  );
}

import { useState, useEffect } from "react";
import { App, Button, Empty, Segmented, Tooltip, Tag, Progress } from "antd";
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
  pending,
  powerModeLabel,
  status,
  type Frame,
  type PowerMode,
  type Rack,
  type Sentry,
  type Power,
  type Run,
  type Slot,
} from "./services/types";
import { request, useCommand } from "./services/sse";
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
  active,
  onChoose,
}: {
  frames: Frame[];
  selected?: string;
  active?: string;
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
        {frames.map((f) => {
          const image = f.overlay_url || f.before_url || f.raw_url;
          return (
            <button
              key={f.trace_id}
              className={"node " + (active === f.trace_id ? "chosen" : "")}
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
  rack: Rack;
  path: string;
  frames: Frame[];
  history: Power[];
  run?: Run;
  disabled: boolean;
  running: boolean;
  ready: boolean;
  autoCruise: boolean;
  standby: boolean;
  work?: Run;
  sentry?: Sentry;
};
export function Stage({
  s,
  rack,
  path,
  frames,
  history,
  run,
  disabled,
  running,
  ready,
  autoCruise,
  standby,
  work,
  sentry,
}: Props) {
  const [selected, choose] = useState<Frame>();
  const [preferredView, show] = useState<string>();
  const [loaded, markLoaded] = useState<string>();
  const [failure, markFailure] = useState<string>();
  const [powerBusy, setPowerBusy] = useState(false);
  const [powerError, setPowerError] = useState("");
  const send = useCommand();
  const { message } = App.useApp();
  const powerMode: PowerMode = s.power_mode ?? "auto";
  const maxCharging =
    rack.max_concurrent_charging ??
    rack.charging_limit ??
    s.max_concurrent_charging;
  const chargingCount = rack.charging_count ?? s.charging_count ?? 0;
  const thermalLocked =
    s.hot ||
    s.state === "THERMAL_THROTTLE" ||
    (s.temp_c != null && rack.temp_high_c != null && s.temp_c >= rack.temp_high_c);
  useEffect(() => {
    setPowerError("");
  }, [s.slot_id, s.power_mode]);
  const switchPower = async (nextMode: PowerMode) => {
    if (disabled || powerBusy || nextMode === powerMode) return;
    setPowerBusy(true);
    setPowerError("");
    try {
      await request<Slot>(path + "/power", { mode: nextMode }, "PATCH");
      message.success(`电源模式已切换为${powerModeLabel(nextMode)}`);
    } catch (e) {
      const msg = (e as Error).message || "电源控制请求失败，请稍后重试";
      setPowerError(msg);
      message.error(msg);
    } finally {
      setPowerBusy(false);
    }
  };
  const review = pending(run),
    step = run?.step;
  useEffect(() => {
    if (review) {
      choose(undefined);
      show("叠图");
    }
  }, [review, step?.trace_id]);
  // 历史分镜始终可回看。实时模式下禁止沿用上一块布匹的手眼帧。
  const changed = s.carrier_changed_ms ?? 0;
  const recent = frames.filter((f) => f.ts_ms >= changed);
  const view =
    preferredView ||
    ((changed || !autoCruise) && !review && !recent.some((f) => f.overlay_url)
      ? "哨兵视角"
      : "叠图");
  const compare = view === "前后对比";
  const overhead = view === "哨兵视角";
  const waiting = review && !selected && !compare && !overhead;
  const current =
    selected ||
    recent.find((f) => {
      if (compare) return f.before_url && f.after_url;
      if (waiting) return f.trace_id === step?.trace_id;
      if (view === "原图") return f.raw_url || f.before_url;
      return f.overlay_url;
    });
  const before = current?.before_url,
    after = current?.after_url;
  const canCompare = compare && before && after;
  const projection = sentry?.slots.find((p) => p.slot_id === s.slot_id);
  const image = overhead
    ? sentry?.online &&
      sentry.frame_id != null &&
      (sentry.ts_ms ?? 0) >= changed &&
      projection?.quad_px.length
      ? "/api/v1" + path + "/sentry-crop.jpg?frame_id=" + sentry.frame_id
      : undefined
    : view === "原图"
      ? current?.raw_url || before
      : waiting
        ? step?.overlay_url
        : current?.overlay_url;
  const missing = compare
    ? selected
      ? "此节点没有完整的动作前后帧，请选择已执行的动作"
      : "还没有完整的动作前后帧"
    : overhead
      ? "等待哨兵取景或标定"
      : step?.error || (selected ? "此节点没有对应画面" : "等待相机取景");
  const reading = frames.find((f) => f.survey)?.survey;
  const verified = recent.find((f) => f.verification)?.verification;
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
            {review ? "待审" : running ? "执行中" : status(s, standby)}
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
                options={["叠图", "原图", "前后对比", "哨兵视角"]}
                value={view}
                onChange={(v) => {
                  show(v);
                  if (v === "哨兵视角") choose(undefined);
                }}
              />
            </div>
            <div className={"canvas " + (waiting ? "review" : "")}>
              <span className="camLabel">
                <i
                  className={
                    "dot " + (waiting ? "wait" : selected ? "neutral" : "ok")
                  }
                />
                {overhead
                  ? projection?.occluded
                    ? "哨兵 · 有遮挡"
                    : "高空哨兵"
                  : waiting
                    ? "待审预览"
                    : selected
                      ? "回看"
                      : compare
                        ? "最近完整动作"
                        : running
                          ? "取景中"
                          : "最近一帧"}
              </span>
              {canCompare ? (
                <div className="pair">
                  {[before, after].map((src, i) => (
                    <div key={i}>
                      <img alt={i ? "操作后" : "操作前"} src={src} />
                      <small>{i ? "操作后" : "操作前"}</small>
                    </div>
                  ))}
                </div>
              ) : !compare && image && failure !== image ? (
                <img
                  className="photo"
                  alt={
                    overhead
                      ? "单机位哨兵俯视"
                      : waiting
                        ? "拟执行目标"
                        : "机位画面"
                  }
                  src={image}
                  onLoad={() => markLoaded(image)}
                  onError={() => markFailure(image)}
                />
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={
                    !compare && image && failure === image
                      ? "图像读取失败，请重新取景"
                      : missing
                  }
                />
              )}
              <small className="frameTime">
                {overhead
                  ? sentry?.ts_ms && clock(sentry.ts_ms)
                  : current && clock(current.ts_ms)}
              </small>
            </div>
            <div className="row imageNote">
              <AimOutlined />
              <span className="ellipsis">
                {overhead
                  ? "台面透视裁切"
                  : waiting
                    ? step?.description
                    : current?.label || "暂无视觉动作"}
              </span>
              <span className="grow" />
              {overhead ? (
                <small>#{sentry?.frame_id ?? "—"}</small>
              ) : coords && waiting ? (
                <b>{coords.map(Math.round).join(", ")} px</b>
              ) : (
                <small>{current?.duration_ms ?? "—"} ms</small>
              )}
            </div>
          </div>
          <div className="metrics">
            <div className="row">
              <strong>
                {run?.label ||
                  work?.label ||
                  (autoCruise && s.control_mode === "patrol"
                    ? "自动巡航"
                    : "机位任务")}
              </strong>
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
                      : ready
                        ? status(s, standby)
                        : "未就绪"}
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
                {!waiting || view !== "叠图" ? (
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
                        !ready ||
                        disabled ||
                        !step?.intent ||
                        !image ||
                        image !== loaded ||
                        image === failure ||
                        s.paused ||
                        s.hot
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
            <dl className="readings">
              <dt>最近验收</dt>
              <dd
                className={verified?.hit ? "ok" : verified ? "bad" : undefined}
              >
                {verified ? (verified.hit ? "通过" : "未通过") : "—"}
              </dd>
              <dt>中心偏移</dt>
              <dd>
                {(projection?.delta_mm ?? reading?.delta_mm)?.toFixed(2) ?? "—"}{" "}
                mm
              </dd>
              <dt>角度偏差</dt>
              <dd>
                {(projection?.yaw_deg ?? reading?.yaw_deg)?.toFixed(2) ?? "—"}°
              </dd>
              <dt>横梁遮挡</dt>
              <dd className={projection?.occluded ? "amber" : undefined}>
                {sentry?.online && projection
                  ? projection.occluded
                    ? "有遮挡"
                    : "无遮挡"
                  : "—"}
              </dd>
            </dl>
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
            <div className="powerPanel">
              <div className="row">
                <ThunderboltOutlined className="blue" />
                <strong>电源托管</strong>
                <span className="grow" />
                <Tag
                  bordered={false}
                  data-testid="power-mode-badge"
                  color={
                    powerMode === "force_on"
                      ? "green"
                      : powerMode === "force_off"
                        ? "orange"
                        : "blue"
                  }
                >
                  {powerModeLabel(powerMode)}
                </Tag>
              </div>
              <div className="row powerMeta">
                <span>
                  <i className={"dot " + (s.charging ? "ok" : "neutral")} />{" "}
                  {s.charging ? "充电中" : "未充电"}
                </span>
                <span className="grow" />
                {maxCharging != null && (
                  <span>
                    并发 {chargingCount}/{maxCharging}
                  </span>
                )}
              </div>
              <div
                className="powerSwitch"
                role="group"
                aria-label="电源控制模式"
              >
                <button
                  type="button"
                  data-testid="power-mode-auto"
                  aria-pressed={powerMode === "auto"}
                  disabled={disabled || powerBusy}
                  onClick={() => void switchPower("auto")}
                >
                  自动
                </button>
                <Tooltip
                  title={
                    thermalLocked ? "当前处于高温降载状态，禁止强制充电" : undefined
                  }
                >
                  <span className="powerTipWrap">
                    <button
                      type="button"
                      data-testid="power-mode-force_on"
                      aria-pressed={powerMode === "force_on"}
                      disabled={disabled || powerBusy || thermalLocked}
                      onClick={() => void switchPower("force_on")}
                    >
                      强制充电
                    </button>
                  </span>
                </Tooltip>
                <button
                  type="button"
                  data-testid="power-mode-force_off"
                  aria-pressed={powerMode === "force_off"}
                  disabled={disabled || powerBusy}
                  onClick={() => void switchPower("force_off")}
                >
                  停止充电
                </button>
              </div>
              {rack.power_supported === false && (
                <small className="powerNote">当前网关硬件不支持可控电源</small>
              )}
              {powerError && (
                <div className="powerError" role="alert">
                  {powerError}
                </div>
              )}
            </div>
          </div>
        </div>
      </section>
      <Timeline
        frames={frames}
        selected={selected?.trace_id}
        active={overhead ? undefined : current?.trace_id}
        onChoose={(f) => {
          choose(f);
          if (overhead || (!f && review)) show("叠图");
        }}
      />
    </main>
  );
}

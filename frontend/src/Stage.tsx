import { useState, useEffect } from "react";
import {
  App,
  Button,
  Drawer,
  Empty,
  Progress,
  Segmented,
  Tag,
  Tooltip,
} from "antd";
import {
  AimOutlined,
  CameraOutlined,
  CheckOutlined,
  CloseOutlined,
  DownOutlined,
  ExperimentOutlined,
  HistoryOutlined,
  LeftOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  RightOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import {
  clock,
  label,
  pending,
  status,
  type BrainSummary,
  type Frame,
  type PowerMode,
  type Rack,
  type Sentry,
  type Run,
  type Slot,
  type VlmReviewResult,
} from "./services/types";
import { request, useCommand } from "./services/sse";
import { LiveVideo } from "./LiveVideo";

type Props = {
  s: Slot;
  rack: Rack;
  rackRoot: string;
  path: string;
  frames: Frame[];
  run?: Run;
  disabled: boolean;
  running: boolean;
  ready: boolean;
  autoCruise: boolean;
  standby: boolean;
  work?: Run;
  sentry?: Sentry;
  brain?: BrainSummary;
};

export function Stage({
  s,
  rack,
  rackRoot,
  path,
  frames,
  run,
  disabled,
  running,
  ready,
  autoCruise,
  standby,
  work,
  sentry,
  brain,
}: Props) {
  const [selected, choose] = useState<Frame>();
  const [preferredView, show] = useState<string>();
  const [loaded, markLoaded] = useState<string>();
  const [failure, markFailure] = useState<string>();
  const [powerBusy, setPowerBusy] = useState(false);
  const [powerError, setPowerError] = useState("");
  const [reviewOpen, setReviewOpen] = useState(false);
  const [diagOpen, setDiagOpen] = useState(false);
  const [vlmBusy, setVlmBusy] = useState(false);
  const [vlmResult, setVlmResult] = useState<VlmReviewResult | null>(null);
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
    (s.temp_c != null &&
      rack.temp_high_c != null &&
      s.temp_c >= rack.temp_high_c);
  const quotaFull =
    !s.charging &&
    powerMode !== "force_on" &&
    maxCharging != null &&
    chargingCount >= maxCharging;

  useEffect(() => {
    setPowerError("");
  }, [s.slot_id, s.power_mode]);

  const switchPower = async (nextMode: PowerMode) => {
    if (disabled || powerBusy || nextMode === powerMode) return;
    setPowerBusy(true);
    setPowerError("");
    try {
      await request<Slot>(path + "/power", { mode: nextMode }, "PATCH");
    } catch (e) {
      const msg = (e as Error).message || "电源控制请求失败";
      setPowerError(msg);
      message.error(msg);
    } finally {
      setPowerBusy(false);
    }
  };

  const review = pending(run),
    step = run?.step;
  useEffect(() => {
    setVlmResult(null);
    if (review) {
      choose(undefined);
      show("叠图");
    }
  }, [review, step?.trace_id]);

  const requestVlmReview = async () => {
    if (!run || vlmBusy) return;
    setVlmBusy(true);
    try {
      const res = await request<VlmReviewResult>(
        `${rackRoot}/brain/macros/${run.run_id}/review`,
        {},
        "POST",
      );
      setVlmResult(res);
    } catch (e) {
      message.error((e as Error).message || "画面复核失败");
    } finally {
      setVlmBusy(false);
    }
  };

  // 历史分镜始终可回看。实时模式下禁止沿用上一块布匹的手眼帧。
  const changed = s.carrier_changed_ms ?? 0;
  const recent = frames.filter((f) => f.ts_ms >= changed);
  const view =
    preferredView ||
    (review ? "叠图" : "实时流");
  const compare = view === "前后对比";
  const liveStream = view === "实时流";
  const handStream = view === "手眼流";
  const isVideo = liveStream || handStream;
  const waiting = review && !selected && !compare && !isVideo;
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
  const image = isVideo
    ? undefined
    : view === "原图"
      ? current?.raw_url || before
      : waiting
        ? step?.overlay_url
        : current?.overlay_url;
  const missing = compare
    ? selected
      ? "此节点没有完整的动作前后帧"
      : "还没有完整的动作前后帧"
    : step?.error || (selected ? "此节点没有对应画面" : "等待相机取景");
  const reading = frames.find((f) => f.survey)?.survey;
  const verified = recent.find((f) => f.verification)?.verification;
  const diagIssue =
    Boolean(s.faulted) ||
    Boolean(verified && !verified.hit) ||
    Boolean(s.drift || projection?.drift) ||
    Boolean(projection?.occluded);
  const showDiag = diagIssue || diagOpen;
  const decision = (action: string) =>
    send("/macros/" + run?.run_id + "/" + action, { trace_id: step?.trace_id });
  const coords = step?.intent?.pixel_xy || step?.intent?.start_px;

  const selectedIndex = selected
    ? frames.findIndex((f) => f.trace_id === selected.trace_id)
    : -1;
  const stepFrame = (delta: number) => {
    if (!frames.length) return;
    const nextIdx =
      selectedIndex < 0 ? 0 : selectedIndex + delta;
    if (nextIdx >= 0 && nextIdx < frames.length) {
      choose(frames[nextIdx]);
      if (isVideo) show("叠图");
    }
  };

  return (
    <main>
      <section className="focus">
        <div className="focusHead row">
          <h2>{label(s)}</h2>
          <Tag
            bordered={false}
            color={
              s.hot || s.faulted || s.drift
                ? "red"
                : review
                  ? "orange"
                  : s.paused
                    ? "default"
                    : "green"
            }
          >
            {review ? "待审" : running ? "执行中" : status(s, standby)}
          </Tag>
          <span className="grow" />
          <Button
            size="small"
            disabled={disabled}
            icon={s.paused ? <PlayCircleOutlined /> : <PauseCircleOutlined />}
            onClick={() => send(path + (s.paused ? "/resume" : "/pause"))}
          >
            {s.paused ? "恢复机位" : "暂停机位"}
          </Button>
        </div>
        <div className="workspace">
          <div className="viewer">
            <div className="row viewerBar">
              <CameraOutlined />
              <strong>{selected ? "历史回看" : "视口"}</strong>
              {selected && (
                <div className="row reviewNav">
                  <Button
                    size="small"
                    aria-label="较新"
                    icon={<LeftOutlined />}
                    disabled={selectedIndex <= 0}
                    onClick={() => stepFrame(-1)}
                  />
                  <Button
                    size="small"
                    aria-label="更早"
                    icon={<RightOutlined />}
                    disabled={
                      selectedIndex < 0 || selectedIndex >= frames.length - 1
                    }
                    onClick={() => stepFrame(1)}
                  />
                  <Button
                    size="small"
                    type="link"
                    onClick={() => {
                      choose(undefined);
                      if (review) show("叠图");
                      else show("实时流");
                    }}
                  >
                    回到实时
                  </Button>
                </div>
              )}
              <span className="grow" />
              <Segmented
                size="small"
                options={["实时流", "手眼流", "叠图", "原图", "前后对比"]}
                value={view}
                onChange={(v) => {
                  show(v);
                  if (v === "实时流" || v === "手眼流") choose(undefined);
                }}
              />
              <Button
                size="small"
                data-testid="review-drawer-btn"
                icon={<HistoryOutlined />}
                onClick={() => setReviewOpen(true)}
              >
                回看 ({frames.length})
              </Button>
            </div>
            <div className={"canvas " + (waiting ? "review" : "")}>
              {canCompare ? (
                <div className="pair">
                  {[before, after].map((src, i) => (
                    <div key={i}>
                      <img alt={i ? "操作后" : "操作前"} src={src} />
                      <small>{i ? "操作后" : "操作前"}</small>
                    </div>
                  ))}
                </div>
              ) : liveStream ? (
                <LiveVideo
                  key={"slot-" + s.slot_id}
                  rackRoot={rackRoot}
                  source="slot"
                  slotId={s.slot_id}
                  className="photo"
                  alt="单机位实时视频流"
                  testId="slot-live-video"
                />
              ) : handStream ? (
                <LiveVideo
                  key="hand"
                  rackRoot={rackRoot}
                  source="hand"
                  className="photo handPhoto"
                  alt="眼在手上实时视频流"
                  testId="hand-live-video"
                />
              ) : !compare && image && failure !== image ? (
                <img
                  className="photo"
                  alt={
                    liveStream
                      ? "单机位实时视频流"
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
            </div>
            <div className="row imageNote">
              <AimOutlined />
              <span className="ellipsis">
                {liveStream
                  ? projection?.occluded
                    ? "实时流 · 横梁遮挡"
                    : "实时流 · 间隔采样判别"
                  : handStream
                    ? "手眼流 · 眼在手上高清直连"
                    : waiting
                      ? `待审预览 · ${step?.description ?? ""}`
                      : selected
                        ? `回看 · ${selected.label}`
                        : current?.label || "暂无视觉动作"}
              </span>
              <span className="grow" />
              {liveStream ? (
                <small>
                  #{sentry?.frame_id ?? "—"}
                  {sentry?.ts_ms ? ` · ${clock(sentry.ts_ms)}` : ""}
                </small>
              ) : handStream ? (
                <small>eye_in_hand</small>
              ) : coords && waiting ? (
                <b>{coords.map(Math.round).join(", ")} px</b>
              ) : (
                <small>
                  {current
                    ? `${clock(current.ts_ms)} · ${current.duration_ms} ms`
                    : "—"}
                </small>
              )}
            </div>
          </div>

          <div className="metrics">
            <div className="row metricHead">
              <strong>
                {run?.label ||
                  work?.label ||
                  (autoCruise && s.control_mode === "patrol"
                    ? "自动巡航"
                    : "机位状态")}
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
              <div className="inlineStats row">
                <span>
                  已验收 <b>{s.completed}</b>
                </span>
                <span className="statSep">·</span>
                <span>
                  连续失败{" "}
                  <b className={s.failures > 0 ? "bad" : undefined}>
                    {s.failures}
                  </b>
                </span>
              </div>
            )}

            {s.faulted && !run && (
              <div className="faultBox" role="alert">
                <span>连续失败已隔离</span>
                <Button
                  size="small"
                  type="primary"
                  danger
                  icon={<AimOutlined />}
                  data-testid="fault-recalibrate-btn"
                  disabled={!ready || disabled || running || s.paused || s.hot}
                  onClick={() =>
                    void send(path + "/tasks", { kind: "recalibrate" }, "POST")
                  }
                >
                  视觉重标定并恢复
                </Button>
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
                      size="small"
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
                        size="small"
                        disabled={!ready || disabled || s.paused || s.hot}
                        icon={<ReloadOutlined />}
                        onClick={() => decision("replan")}
                      >
                        重算
                      </Button>
                    </Tooltip>
                    <Button
                      size="small"
                      danger
                      disabled={disabled}
                      icon={<CloseOutlined />}
                      onClick={() => decision("reject")}
                    >
                      中止
                    </Button>
                  </div>
                )}
                {waiting && view === "叠图" && (
                  <div className="row vlmRow">
                    <Button
                      size="small"
                      data-testid="vlm-review-btn"
                      loading={vlmBusy}
                      disabled={disabled || !brain?.vision_configured}
                      onClick={() => void requestVlmReview()}
                    >
                      画面复核
                    </Button>
                    {vlmResult && (
                      <span
                        className="vlmNote ellipsis"
                        data-testid="vlm-review-note"
                        title={vlmResult.note}
                      >
                        [{vlmResult.verdict}] {vlmResult.note}
                      </span>
                    )}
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

            <div className={"diagBox" + (diagIssue ? " warn" : "")}>
              <button
                type="button"
                className="diagToggle row"
                aria-expanded={showDiag}
                onClick={() => setDiagOpen(!diagOpen)}
              >
                <i className={"dot " + (diagIssue ? "wait" : "ok")} />
                <span>
                  {s.faulted
                    ? "机位已隔离 · 需重标定恢复"
                    : diagIssue
                      ? "视觉 / 标定存在异常"
                      : "标定正常 · 无遮挡"}
                </span>
                <span className="grow" />
                {showDiag ? <DownOutlined /> : <RightOutlined />}
              </button>
              {showDiag && (
                <dl className="readings">
                  <dt>最近验收</dt>
                  <dd
                    className={
                      verified?.hit ? "ok" : verified ? "bad" : undefined
                    }
                  >
                    {verified ? (verified.hit ? "通过" : "未通过") : "—"}
                  </dd>
                  <dt>中心偏移</dt>
                  <dd>
                    {(projection?.delta_mm ?? reading?.delta_mm)?.toFixed(2) ??
                      "—"}{" "}
                    mm
                  </dd>
                  <dt>角度偏差</dt>
                  <dd>
                    {(projection?.yaw_deg ?? reading?.yaw_deg)?.toFixed(2) ??
                      "—"}
                    °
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
              )}
            </div>

            <div className="powerRow">
              <div className="row powerTitle">
                <strong>电源</strong>
                <span className="powerNums">
                  <ThunderboltOutlined className={s.charging ? "ok" : undefined} />
                  {s.battery_pct ?? "—"}% ·{" "}
                  <ExperimentOutlined />
                  {s.temp_c?.toFixed(1) ?? "—"} °C
                </span>
                <span className="grow" />
                {maxCharging != null && (
                  <small>
                    并发 {chargingCount}/{maxCharging}
                  </small>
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
                    thermalLocked
                      ? "当前处于高温降载状态，禁止强制充电"
                      : quotaFull
                        ? `当前并发充电已达上限（${chargingCount}/${maxCharging}），请先对其余充电中机位点「停充」`
                        : undefined
                  }
                >
                  <span className="powerTipWrap">
                    <button
                      type="button"
                      data-testid="power-mode-force_on"
                      aria-pressed={powerMode === "force_on"}
                      disabled={disabled || powerBusy || thermalLocked || quotaFull}
                      onClick={() => void switchPower("force_on")}
                    >
                      强充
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
                  停充
                </button>
              </div>
              {rack.power_supported === false && (
                <small className="powerNote">当前网关不支持可控电源</small>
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

      <Drawer
        title={`分镜回看 · ${label(s)}（${frames.length}）`}
        open={reviewOpen}
        onClose={() => setReviewOpen(false)}
        width={380}
      >
        {!frames.length ? (
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description="暂无动作记录，完成取景后将显示分镜"
          />
        ) : (
          <div className="reviewList">
            {frames.map((f) => {
              const thumb = f.overlay_url || f.before_url || f.raw_url;
              const isChosen = selected?.trace_id === f.trace_id;
              return (
                <button
                  key={f.trace_id}
                  type="button"
                  className={"reviewItem" + (isChosen ? " chosen" : "")}
                  onClick={() => {
                    choose(f);
                    if (isVideo) show("叠图");
                    setReviewOpen(false);
                  }}
                >
                  <div className="reviewThumb">
                    {thumb ? (
                      <img alt={f.label} loading="lazy" src={thumb} />
                    ) : (
                      <HistoryOutlined />
                    )}
                  </div>
                  <div className="reviewMeta">
                    <span className="row">
                      <i
                        className={
                          "dot " +
                          (f.status === "completed"
                            ? "ok"
                            : f.status === "awaiting_approval"
                              ? "wait"
                              : "neutral")
                        }
                      />
                      <b className="ellipsis">{f.label}</b>
                    </span>
                    <small>
                      {clock(f.ts_ms)} · {f.duration_ms} ms
                    </small>
                    {f.error && <small className="bad ellipsis">{f.error}</small>}
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </Drawer>
    </main>
  );
}

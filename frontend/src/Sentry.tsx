import { useState } from "react";
import { Button, Empty, Switch, Tag } from "antd";
import {
  AimOutlined,
  ArrowRightOutlined,
  CheckCircleFilled,
  CloudServerOutlined,
  BorderOutlined,
  HeatMapOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  RadarChartOutlined,
  ScanOutlined,
  SlidersOutlined,
  SwapOutlined,
} from "@ant-design/icons";
import { useCommand } from "./services/sse";
import {
  cartridge,
  clock,
  explicit,
  label,
  status,
  type Provider,
  type Projection,
  type Sentry,
  type Snapshot,
  type Point,
} from "./services/types";

export function Providers({
  providers,
  failed,
}: {
  providers: Provider[];
  failed: boolean;
}) {
  return (
    <div className="providers">
      {providers.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={
            failed
              ? "服务目录暂不可用，正在重试"
              : "启动 magic-cloth 服务即可接入"
          }
        />
      ) : (
        providers.map((p) => (
          <section key={p.provider_id}>
            <div className="row">
              <CloudServerOutlined />
              <b className="ellipsis">{p.name}</b>
              <span className="grow" />
              <span className={p.online ? "ok" : "muted"}>
                {p.online ? "在线" : "离线"}
              </span>
            </div>
            <small>
              {p.provider_id} · TTL {p.ttl_sec} s
            </small>
            <small>{p.base_url}</small>
            {!!p.slot_bindings.length && (
              <small>机位 {p.slot_bindings.join(" / ")}</small>
            )}
            <div>
              {p.cloths.map((c) => (
                <Tag key={c.cloth_id}>
                  {c.label}
                  {c.internal && "（内部）"}
                </Tag>
              ))}
            </div>
          </section>
        ))
      )}
    </div>
  );
}

export function sentryRate(s?: Sentry) {
  return s?.online ? s.fps.toFixed(1) + " FPS" : "离线";
}

export function SentryEntry({
  s,
  active,
  open,
}: {
  s?: Sentry;
  active: boolean;
  open: () => void;
}) {
  return (
    <button
      type="button"
      className="sentryEntry"
      data-testid="sentry-entry"
      aria-pressed={active}
      onClick={open}
    >
      <span className="row">
        <RadarChartOutlined />
        <strong>高空哨兵 · 全局台面</strong>
      </span>
      <span className="row">
        <i className={"dot " + (s?.online ? "ok" : "neutral")} />
        {sentryRate(s)}
        <span className="grow" />
        漂移 {s?.slots.filter((x) => x.drift).length ?? "—"}　遮挡{" "}
        {s?.slots.filter((x) => x.occluded).length ?? "—"}
      </span>
    </button>
  );
}

const num = (v?: number | null) => v?.toFixed(2) ?? "—";
const points = (quad: Point[]) => quad.map((pt) => pt.join(",")).join(" ");
const layers = [
  {
    id: "quads",
    name: "机位标定四点框",
    info: "机位编号、偏移与角度",
    icon: <BorderOutlined />,
  },
  {
    id: "beam",
    name: "龙门与横梁",
    info: "压头位置与横梁遮挡带",
    icon: <SwapOutlined />,
  },
  {
    id: "diff",
    name: "Tier 0 画面变化",
    info: "高亮相邻帧出现变化的机位",
    icon: <HeatMapOutlined />,
  },
] as const;
type Layers = Record<(typeof layers)[number]["id"], boolean>;

function Phone({
  p,
  active,
  choose,
  show,
  unit,
}: {
  p: Projection;
  active: boolean;
  choose: () => void;
  show: Layers;
  unit: number;
}) {
  const quad = p.quad_px;
  if (quad.length !== 4) return null;
  const x = quad.reduce((n, a) => n + a[0] / 4, 0);
  const top = (quad[0][1] + quad[1][1]) / 2;
  const bottom = (quad[2][1] + quad[3][1]) / 2;
  const u = Math.min(
    unit,
    Math.hypot(quad[1][0] - quad[0][0], quad[1][1] - quad[0][1]) / 9,
  );
  const change = show.diff && p.changed;
  const color =
    p.drift || p.state === "FAULTED"
      ? "#dd3548"
      : p.occluded
        ? "#ce7a05"
        : "#048675";
  return (
    <g
      role="button"
      tabIndex={0}
      aria-label={p.slot_id}
      aria-pressed={active}
      data-sentry-slot={p.slot_id}
      data-testid={"sentry-slot-" + p.slot_id}
      onClick={choose}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          choose();
        }
      }}
    >
      {change && (
        <polygon
          points={points(quad)}
          fill="#26b2f52e"
          stroke="#22bff3"
          strokeWidth={u * 0.6}
        />
      )}
      <polygon
        className="slotOutline"
        points={points(quad)}
        fill={active && show.quads ? "#1877ff1c" : "transparent"}
        stroke={!show.quads ? "transparent" : active ? "#2370ff" : color}
        strokeWidth={active ? u * 0.33 : u * 0.17}
      />
      {show.quads && (
        <g pointerEvents="none" fill="white" fontSize={u} textAnchor="middle">
          {quad.map(([cx, cy], i) => (
            <circle
              key={i}
              cx={cx}
              cy={cy}
              r={u * 0.21}
              stroke={active ? "#1668ff" : color}
              strokeWidth={u * 0.14}
            />
          ))}
          <g transform={`translate(${x} ${top + 1.2 * u})`}>
            <rect
              x={-3 * u}
              y={-0.85 * u}
              width={6 * u}
              height={1.55 * u}
              rx={0.32 * u}
              fill={color}
            />
            <text y={0.24 * u} fontWeight={600}>
              {p.slot_id}
            </text>
          </g>
          <g transform={`translate(${x} ${bottom - 1.2 * u})`}>
            <rect
              x={-4.2 * u}
              y={-0.8 * u}
              width={8.4 * u}
              height={1.55 * u}
              rx={0.3 * u}
              fill="#142942"
              opacity={0.9}
            />
            <text y={0.3 * u} fontSize={0.91 * u}>
              Δ {num(p.delta_mm)} mm / {num(p.yaw_deg)}°
            </text>
          </g>
        </g>
      )}
    </g>
  );
}

function Panorama({
  s,
  root,
  show,
  chosen,
  choose,
}: {
  s: Sentry;
  root: string;
  show: Layers;
  chosen: string;
  choose: (id: string) => void;
}) {
  const [displayed, display] = useState<Sentry>();
  const [failed, fail] = useState(false);
  // 图像就绪后再切换对应帧的投影，避免把新横梁画到上一张图。
  const frame = displayed ?? s;
  const u = Math.max(frame.width, frame.height) / 54;
  const head = frame.gantry_px;
  return (
    <div className="tableView">
      <img
        alt="高空哨兵俯视画面"
        data-testid="sentry-frame"
        src={"/api/v1" + root + "/sentry/frame.jpg?frame_id=" + s.frame_id}
        onLoad={() => {
          display(s);
          fail(false);
        }}
        onError={() => fail(true)}
      />
      {!failed && displayed && (
        <svg
          viewBox={`0 0 ${frame.width} ${frame.height}`}
          aria-label="台面投影"
        >
          {show.beam && (
            <g pointerEvents="none">
              <defs>
                <pattern
                  id="bar"
                  patternUnits="userSpaceOnUse"
                  width={u}
                  height={u}
                  patternTransform="rotate(35)"
                >
                  <rect width={u} height={u} fill="#ffb428" opacity=".22" />
                  <rect
                    width={u * 0.17}
                    height={u}
                    fill="#f09d11"
                    opacity=".56"
                  />
                </pattern>
              </defs>
              {frame.beam && (
                <polygon
                  data-testid="sentry-beam"
                  points={points(frame.beam.quad_px)}
                  fill="url(#bar)"
                  stroke="#e4990d"
                  strokeWidth={u * 0.12}
                />
              )}
              {head && (
                <g
                  transform={`translate(${head.join(" ")})`}
                  stroke="#f06e00"
                  strokeWidth={u * 0.16}
                  fill="none"
                >
                  <circle r={u * 1.25} fill="#ffaa1230" />
                  <circle r={u * 0.33} fill="white" />
                  <path
                    d={`M ${-2 * u},0 H ${-u * 0.66} M ${u * 0.66},0 H ${2 * u} M0,${-2 * u} V ${-u * 0.66} M0,${u * 0.66} V ${2 * u}`}
                  />
                </g>
              )}
            </g>
          )}
          {frame.slots.map((p) => (
            <Phone
              key={p.slot_id}
              p={p}
              unit={u}
              active={p.slot_id === chosen}
              show={show}
              choose={() => choose(p.slot_id)}
            />
          ))}
        </svg>
      )}
      {failed && <span className="camLabel">图像暂不可用</span>}
      <span className="frameTime">
        #{frame.frame_id}　{frame.ts_ms && clock(frame.ts_ms)}
      </span>
    </div>
  );
}

export function SentryView({
  s,
  root,
  state,
  providers,
  failed,
  disabled,
  enter,
}: {
  s?: Sentry;
  root: string;
  state: Snapshot;
  providers: Provider[];
  failed: boolean;
  disabled: boolean;
  enter: (id: string) => void;
}) {
  const [show, change] = useState<Layers>({
    quads: true,
    beam: true,
    diff: true,
  });
  const [chosen, choose] = useState("");
  const [working, wait] = useState(false);
  const send = useCommand();
  const projection = s?.slots.find((p) => p.slot_id === chosen);
  const slot = state.slots.find((p) => p.slot_id === chosen);
  const path = root + "/slots/" + chosen;
  const reserved = state.macros.some(
    (m) => m.slot_id === chosen && explicit(m),
  );
  const sweep = async () => {
    wait(true);
    await send(root + "/sentry/sweep", {}, "POST", "全景巡检已完成");
    wait(false);
  };
  return (
    <>
      <main>
        <section className="focus panorama">
          <div className="focusHead row">
            <RadarChartOutlined className="blue" />
            <h2>高空哨兵</h2>
            <span className="muted">
              {s?.width ? s.width + " × " + s.height : "全局台面"}
            </span>
            <span className="grow" />
            <Button
              type="primary"
              data-testid="sentry-sweep"
              icon={<ScanOutlined />}
              loading={working}
              disabled={disabled || !state.rack.ready}
              onClick={sweep}
            >
              避障巡检（归位拍全景）
            </Button>
          </div>
          {s?.online && s.frame_id != null ? (
            <Panorama
              root={root}
              show={show}
              s={s}
              choose={choose}
              chosen={chosen}
            />
          ) : (
            <div className="waiting">
              <Empty description="等待高空哨兵取景" />
            </div>
          )}
          <div className="row legend">
            <span>
              <i className="dot ok" /> 正常
            </span>
            <span>
              <i className="dot wait" /> 遮挡
            </span>
            <span>
              <i className="dot bad" /> 漂移 / 故障
            </span>
            <span>
              <i className="dot changed" /> 变化
            </span>
            <span className="grow" />
            <span>
              龙门 X {num(s?.gantry_mm?.[0])}　Y {num(s?.gantry_mm?.[1])} mm
            </span>
          </div>
          {slot && projection && s?.online ? (
            <div className="sentryDetail row" data-testid="sentry-detail">
              <div>
                <strong>{label(slot)}</strong>　{status(slot)}
                <small>
                  {cartridge(slot)}{" "}
                  {slot.cloth_route &&
                    " / " + slot.cloth_route + " · seed " + slot.cloth_seed}
                </small>
              </div>
              <div>
                Δ {num(projection.delta_mm)} mm　{num(projection.yaw_deg)}°
                <small>
                  {projection.occluded ? "已遮挡" : "无遮挡"} · 差分{" "}
                  {num(projection.diff_score)}
                </small>
              </div>
              <span className="grow" />
              <Button
                icon={<AimOutlined />}
                disabled={
                  disabled ||
                  !state.rack.ready ||
                  slot.paused ||
                  slot.hot ||
                  reserved
                }
                onClick={() =>
                  send(
                    path + "/tasks",
                    { kind: "recalibrate" },
                    "POST",
                    "已申请视觉重标定",
                  )
                }
              >
                视觉重标定
              </Button>
              <Button
                disabled={disabled}
                icon={
                  slot.paused ? <PlayCircleOutlined /> : <PauseCircleOutlined />
                }
                onClick={() =>
                  send(path + (slot.paused ? "/resume" : "/pause"))
                }
              >
                {slot.paused ? "恢复机位" : "暂停机位"}
              </Button>
              <Button
                type="primary"
                icon={<ArrowRightOutlined />}
                iconPosition="end"
                onClick={() => enter(chosen)}
              >
                进入单机位操控台
              </Button>
            </div>
          ) : (
            <div className="sentryHint">
              {!s?.slots.some((p) => p.quad_px.length)
                ? "等待工作台标定，可发起避障巡检"
                : "点击台面上的手机框，查看偏移、遮挡与当前布匹"}
            </div>
          )}
        </section>
      </main>
      <aside className="tools">
        <div className="row sectionTitle">
          <SlidersOutlined />
          <strong>哨兵图层</strong>
        </div>
        {layers.map((l) => (
          <label className="row layer" key={l.id}>
            {l.icon}
            <span>
              {l.name}
              <small>{l.info}</small>
            </span>
            <span className="grow" />
            <Switch
              aria-label={l.name}
              checked={show[l.id]}
              onChange={(v) => change({ ...show, [l.id]: v })}
            />
          </label>
        ))}
        <div className="sectionRule" />
        <div className="row sectionTitle">
          <CheckCircleFilled />
          <strong>已注册魔法布服务</strong>
        </div>
        <Providers providers={providers} failed={failed} />
      </aside>
    </>
  );
}

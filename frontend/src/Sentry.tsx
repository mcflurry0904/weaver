import { useState } from "react";
import { Button, Empty, Switch, Tag } from "antd";
import {
  AimOutlined,
  ArrowRightOutlined,
  CloudServerOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  RadarChartOutlined,
  ScanOutlined,
} from "@ant-design/icons";
import { useCommand } from "./services/sse";
import { LiveVideo } from "./LiveVideo";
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
  const drift = s?.slots.filter((x) => x.drift).length ?? 0;
  const occluded = s?.slots.filter((x) => x.occluded).length ?? 0;
  return (
    <button
      type="button"
      className="sentryEntry"
      data-testid="sentry-entry"
      aria-pressed={active}
      onClick={open}
    >
      <RadarChartOutlined className="blue" />
      <strong>全景台面</strong>
      <span className="grow" />
      {drift > 0 && <Tag color="red" bordered={false}>漂移 {drift}</Tag>}
      {occluded > 0 && <Tag color="orange" bordered={false}>遮挡 {occluded}</Tag>}
      <i className={"dot " + (s?.online ? "ok" : "neutral")} />
    </button>
  );
}

const num = (v?: number | null) => v?.toFixed(2) ?? "—";
const points = (quad: Point[]) => quad.map((pt) => pt.join(",")).join(" ");
const layers = [
  { id: "quads", name: "标定框" },
  { id: "beam", name: "龙门横梁" },
  { id: "diff", name: "画面变化" },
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
  s?: Sentry;
  root: string;
  show: Layers;
  chosen: string;
  choose: (id: string) => void;
}) {
  const [frameSize, setFrameSize] = useState({ width: 0, height: 0 });
  const w = s?.width || frameSize.width;
  const h = s?.height || frameSize.height;
  const u = Math.max(w || 1, h || 1) / 54;
  const head = s?.gantry_px;
  return (
    <div className="tableView">
      <div
        className="tableStage"
        style={{
          aspectRatio: w > 0 && h > 0 ? `${w} / ${h}` : "16 / 9",
        }}
      >
        <LiveVideo
          rackRoot={root}
          source="sentry"
          alt="高空哨兵实时俯视流"
          testId="sentry-frame"
          onFrame={({ width, height }) => {
            if (width !== frameSize.width || height !== frameSize.height) {
              setFrameSize({ width, height });
            }
          }}
        />
        {w > 0 && h > 0 && s && (
          <svg viewBox={`0 0 ${w} ${h}`} aria-label="台面投影">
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
                {s.beam && (
                  <polygon
                    data-testid="sentry-beam"
                    points={points(s.beam.quad_px)}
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
            {s.slots.map((p) => (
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
      </div>
      <span className="frameTime">
        #{s?.frame_id ?? "—"}
        {s?.ts_ms ? `　${clock(s.ts_ms)}` : ""}
      </span>
    </div>
  );
}

export function SentryView({
  s,
  root,
  state,
  disabled,
  enter,
}: {
  s?: Sentry;
  root: string;
  state: Snapshot;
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
    await send(root + "/sentry/sweep", {});
    wait(false);
  };
  return (
    <main className="panoramaMain">
      <section className="focus panorama">
        <div className="focusHead row">
          <RadarChartOutlined className="blue" />
          <h2>全景台面</h2>
          <span className="muted">
            {s?.width ? `${s.width} × ${s.height}` : "等待取景"}
          </span>
          <span className="grow" />
          <div className="layerBar row">
            {layers.map((l) => (
              <label className="layerChip row" key={l.id}>
                <Switch
                  size="small"
                  aria-label={l.name}
                  checked={show[l.id]}
                  onChange={(v) => change({ ...show, [l.id]: v })}
                />
                <span>{l.name}</span>
              </label>
            ))}
          </div>
          <Button
            type="primary"
            size="small"
            data-testid="sentry-sweep"
            icon={<ScanOutlined />}
            loading={working}
            disabled={disabled || !state.rack.ready}
            onClick={sweep}
          >
            避障巡检
          </Button>
        </div>
        <Panorama
          root={root}
          show={show}
          s={s}
          choose={choose}
          chosen={chosen}
        />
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
          <span className="muted">
            {slot && projection
              ? ""
              : !s?.slots.some((p) => p.quad_px.length)
                ? "等待工作台标定，可发起避障巡检"
                : "点击手机框查看偏移与控制"}
          </span>
        </div>
        {slot && projection && s?.online && (
          <div className="sentryDetail row" data-testid="sentry-detail">
            <div>
              <strong>{label(slot)}</strong>　{status(slot)}
              <small>
                {cartridge(slot)}
                {slot.cloth_route &&
                  ` / ${slot.cloth_route} · seed ${slot.cloth_seed}`}
              </small>
            </div>
            <div>
              Δ {num(projection.delta_mm)} mm　{num(projection.yaw_deg)}°
              <small>
                {projection.occluded ? "有遮挡" : "无遮挡"} · 差分{" "}
                {num(projection.diff_score)}
              </small>
            </div>
            <span className="grow" />
            <Button
              size="small"
              icon={<AimOutlined />}
              disabled={
                disabled ||
                !state.rack.ready ||
                slot.paused ||
                slot.hot ||
                reserved
              }
              onClick={() =>
                void send(path + "/tasks", { kind: "recalibrate" })
              }
            >
              视觉重标定
            </Button>
            <Button
              size="small"
              disabled={disabled}
              icon={
                slot.paused ? <PlayCircleOutlined /> : <PauseCircleOutlined />
              }
              onClick={() =>
                void send(path + (slot.paused ? "/resume" : "/pause"))
              }
            >
              {slot.paused ? "恢复机位" : "暂停机位"}
            </Button>
            <Button
              size="small"
              type="primary"
              icon={<ArrowRightOutlined />}
              iconPosition="end"
              onClick={() => enter(chosen)}
            >
              进入单机位
            </Button>
          </div>
        )}
      </section>
    </main>
  );
}

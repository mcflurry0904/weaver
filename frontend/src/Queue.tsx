import { useEffect, useState } from "react";
import {
  Badge,
  Button,
  Drawer,
  Modal,
  Popconfirm,
  Segmented,
  Tag,
  Tooltip,
} from "antd";
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  PartitionOutlined,
  UnorderedListOutlined,
} from "@ant-design/icons";
import { request, useCommand } from "./services/sse";
import {
  explicit,
  clock,
  pending,
  type BrainDecision,
  type Segment,
  type Snapshot,
} from "./services/types";

export function QueueButton({
  state,
  onClick,
}: {
  state: Snapshot;
  onClick: () => void;
}) {
  const queue = state.macros;
  const pendingProps = state.proposals?.length ?? 0;
  const waiting =
    queue.filter((m) => explicit(m) && pending(m)).length + pendingProps;
  return (
    <Badge
      count={waiting || queue.length}
      color={waiting ? "#d67c00" : "#1763dc"}
      size="small"
    >
      <Button
        data-testid="queue-button"
        icon={<UnorderedListOutlined />}
        onClick={onClick}
      >
        {waiting ? `待审` : `队列`}
      </Button>
    </Badge>
  );
}

export function QueueModal({
  open,
  onClose,
  state,
  root,
  slot,
  focus,
  disabled,
}: {
  open: boolean;
  onClose: () => void;
  state: Snapshot;
  root: string;
  slot: string;
  focus: (key: string) => void;
  disabled: boolean;
}) {
  const [scope, filter] = useState("全机柜队列");
  const send = useCommand();
  const queue = state.macros;
  const manual = queue.filter(explicit);
  const visible = queue.filter(
    (m) => !slot || scope === "全机柜队列" || m.slot_id === slot,
  );
  const visibleProposals = (state.proposals ?? []).filter(
    (p) => !slot || scope === "全机柜队列" || !p.slot_id || p.slot_id === slot,
  );
  const move = (index: number, d: number) => {
    const ids = manual.map((m) => m.run_id);
    [ids[index], ids[index + d]] = [ids[index + d], ids[index]];
    void send(root + "/macros/reorder", { run_ids: ids });
  };
  return (
    <Modal
      open={open}
      centered
      width={560}
      title="任务队列"
      footer={null}
      onCancel={onClose}
      className="queueModal"
    >
      <Segmented
        block
        options={slot ? ["当前机位", "全机柜队列"] : ["全机柜队列"]}
        value={slot ? scope : "全机柜队列"}
        onChange={filter}
      />
      <div className="jobs">
        {visibleProposals.map((p) => (
          <div key={p.proposal_id} className="job proposalJob" data-testid="proposal-item">
            <button
              type="button"
              onClick={() => {
                if (p.slot_id) {
                  focus(p.slot_id);
                  onClose();
                }
              }}
            >
              <span className="row">
                <Tag color="orange" bordered={false}>
                  提案
                </Tag>
                <b>
                  {p.slot_id ?? "整柜"} · {p.summary}
                </b>
              </span>
              <small>{p.reason}</small>
            </button>
            <Button
              size="small"
              type="primary"
              data-testid="proposal-approve-btn"
              disabled={disabled}
              onClick={() =>
                void send(`${root}/brain/proposals/${p.proposal_id}/approve`, {})
              }
            >
              批准
            </Button>
            <Button
              size="small"
              danger
              type="text"
              data-testid="proposal-reject-btn"
              disabled={disabled}
              onClick={() =>
                void send(`${root}/brain/proposals/${p.proposal_id}/reject`, {})
              }
            >
              驳回
            </Button>
          </div>
        ))}
        {visible.map((m) => {
          const i = manual.indexOf(m);
          return (
            <div key={m.run_id} className="job">
              <button
                type="button"
                onClick={() => {
                  focus(m.slot_id);
                  onClose();
                }}
              >
                <b>
                  {m.slot_id} · {m.label}
                </b>
                <small>
                  {explicit(m)
                    ? "显式宏任务"
                    : m.source === "scheduler_auto"
                      ? "自动巡航"
                      : "手控调试"}{" "}
                  ·{" "}
                  {pending(m)
                    ? "待审"
                    : m.status === "RUNNING"
                      ? "运行中"
                      : "排队中"}{" "}
                  {explicit(m) && m.completed + "/" + m.total}
                </small>
              </button>
              {explicit(m) && (
                <>
                  <Button
                    size="small"
                    aria-label="上移"
                    type="text"
                    icon={<ArrowUpOutlined />}
                    disabled={disabled || !i}
                    onClick={() => move(i, -1)}
                  />
                  <Button
                    size="small"
                    aria-label="下移"
                    type="text"
                    icon={<ArrowDownOutlined />}
                    disabled={disabled || i === manual.length - 1}
                    onClick={() => move(i, 1)}
                  />
                  <Popconfirm
                    title="取消这条宏指令？"
                    onConfirm={() => void send("/macros/" + m.run_id + "/cancel")}
                  >
                    <Button
                      size="small"
                      danger
                      type="text"
                      disabled={disabled}
                    >
                      取消
                    </Button>
                  </Popconfirm>
                </>
              )}
            </div>
          );
        })}
        {!visible.length && !visibleProposals.length && (
          <p className="hint queueEmpty">暂无排队任务</p>
        )}
      </div>
    </Modal>
  );
}

export function Swimlane({
  state,
  root,
  open,
  setOpen,
  brainSeq = 0,
}: {
  state: Snapshot;
  root: string;
  open: boolean;
  setOpen: (v: boolean) => void;
  brainSeq?: number;
}) {
  const [list, set] = useState<Segment[]>([]);
  const [decisions, setDecisions] = useState<BrainDecision[]>([]);
  const [selectedDecision, setSelectedDecision] =
    useState<BrainDecision | null>(null);
  const [now, time] = useState(Date.now);
  useEffect(() => {
    if (!open) return;
    let valid = true;
    const stamp = Date.now();
    Promise.all([
      request<Segment[]>(root + "/swimlane").catch(() => []),
      request<BrainDecision[]>(
        root + "/brain/decisions?seconds=300&limit=100",
      ).catch(() => []),
    ]).then(([segs, decs]) => {
      if (!valid) return;
      set(segs);
      setDecisions(decs);
      time(stamp);
    });
    return () => {
      valid = false;
    };
  }, [open, root, state.rack.running_slot, brainSeq]);
  return (
    <>
      <Button
        icon={<PartitionOutlined />}
        size="small"
        type="text"
        onClick={() => setOpen(true)}
      >
        多机时间泳道
      </Button>
      <Drawer
        title="多机时间泳道 · 近 5 分钟"
        placement="bottom"
        open={open}
        onClose={() => {
          setSelectedDecision(null);
          setOpen(false);
        }}
        height="min(75vh,470px)"
      >
        <div className="row laneLegend">
          <span>蓝色为显式宏或影子决策，青色为托管已执行，绿色为巡航或手控</span>
          <span className="grow" />
          {clock(now - 300000)} 至 {clock(now)}
        </div>
        <div className="lane brainLane" data-testid="brain-swimlane-row">
          <span>大脑决策</span>
          <div>
            {[...decisions]
              .sort((a, b) => a.ts_ms - b.ts_ms)
              .map((d, idx) => {
                const left = Math.min(
                  99,
                  Math.max(0.5, 100 - (now - d.ts_ms) / 3000),
                );
                const active =
                  selectedDecision &&
                  (selectedDecision.id ?? selectedDecision.ts_ms) ===
                    (d.id ?? d.ts_ms);
                return (
                  <button
                    type="button"
                    key={d.id ?? `${d.ts_ms}-${idx}`}
                    data-testid="brain-decision-marker"
                    className={
                      "decisionDot" +
                      (!d.shadow ? " executed" : "") +
                      (active ? " active" : "")
                    }
                    style={{
                      left: `${left}%`,
                      zIndex: active ? 200 : !d.shadow ? 100 + idx : idx + 1,
                    }}
                    aria-label={`${clock(d.ts_ms)} ${d.action}`}
                    onClick={() => setSelectedDecision(d)}
                  />
                );
              })}
          </div>
        </div>
        {selectedDecision && (
          <div className="decisionDetail" data-testid="decision-detail">
            [{selectedDecision.shadow ? "影子" : "已执行"}]{" "}
            {clock(selectedDecision.ts_ms)} ·{" "}
            {selectedDecision.slot_id ?? "整柜"} · {selectedDecision.kind} ·{" "}
            <b>{selectedDecision.action}</b> — {selectedDecision.reason}
          </div>
        )}
        {state.slots.map((s) => (
          <div className="lane" key={s.slot_id}>
            <span>{s.slot_id}</span>
            <div>
              {list
                .filter((item) => item.slot_id === s.slot_id)
                .map((item) => (
                  <Tooltip
                    key={item.trace_id}
                    title={
                      clock(item.start_ms) +
                      " · " +
                      (item.end_ms - item.start_ms) +
                      " ms"
                    }
                  >
                    <i
                      style={{
                        left: 100 - (now - item.start_ms) / 3000 + "%",
                        width: (item.end_ms - item.start_ms) / 3000 + "%",
                        background: item.macro_run_id ? "#246bea" : "#21a489",
                      }}
                    />
                  </Tooltip>
                ))}
            </div>
          </div>
        ))}
      </Drawer>
    </>
  );
}

import { useEffect, useState } from "react";
import { Badge, Button, Drawer, Segmented, Tooltip, Popconfirm } from "antd";
import {
  ArrowUpOutlined,
  CloseOutlined,
  PartitionOutlined,
  UnorderedListOutlined,
  ArrowDownOutlined,
} from "@ant-design/icons";
import { request, useCommand } from "./services/sse";
import {
  explicit,
  clock,
  pending,
  type Segment,
  type Snapshot,
} from "./services/types";

type Props = {
  state: Snapshot;
  root: string;
  slot: string;
  focus: (key: string) => void;
  disabled: boolean;
};
export function Queue({ state, root, slot, focus, disabled }: Props) {
  const [open, toggle] = useState(false);
  const [scope, filter] = useState("全机柜队列");
  const send = useCommand();
  const queue = state.macros;
  const manual = queue.filter(explicit);
  const waiting = manual.filter(pending).length;
  const visible = queue.filter(
    (m) => !slot || scope === "全机柜队列" || m.slot_id === slot,
  );
  const move = (index: number, d: number) => {
    const ids = manual.map((m) => m.run_id);
    [ids[index], ids[index + d]] = [ids[index + d], ids[index]];
    send(root + "/macros/reorder", { run_ids: ids });
  };
  return (
    <div className="floating">
      {open && (
        <section className="queue">
          <div className="row">
            <UnorderedListOutlined />
            <strong>任务队列</strong>
            <span className="grow" />
            <Button
              aria-label="收起队列"
              type="text"
              icon={<CloseOutlined />}
              onClick={() => toggle(false)}
            />
          </div>
          <Segmented
            block
            options={slot ? ["当前机位", "全机柜队列"] : ["全机柜队列"]}
            value={slot ? scope : "全机柜队列"}
            onChange={filter}
          />
          <div className="jobs">
            {visible.map((m) => {
              const i = manual.indexOf(m);
              return (
                <div key={m.run_id} className="job">
                  <button
                    onClick={() => {
                      focus(m.slot_id);
                      toggle(false);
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
                        onConfirm={() =>
                          send("/macros/" + m.run_id + "/cancel")
                        }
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
            {!visible.length && <p className="hint">暂无排队任务</p>}
          </div>
        </section>
      )}
      <Badge
        count={queue.length}
        color={waiting ? "#d67c00" : "#185bd0"}
        showZero
      >
        <button
          aria-expanded={open}
          aria-label="任务队列"
          className={"bubble " + (waiting ? "attention" : "")}
          onClick={() => toggle(!open)}
        >
          <span className="bot">
            <i />
            <i />
          </span>
          <span>
            任务队列
            <small>
              {waiting
                ? waiting + " 项待审"
                : queue.some((m) => m.status === "RUNNING")
                  ? "运行中"
                  : queue.length
                    ? "排队中"
                    : "空闲"}
            </small>
          </span>
        </button>
      </Badge>
    </div>
  );
}

export function Swimlane({ state, root }: { state: Snapshot; root: string }) {
  const [open, toggle] = useState(false);
  const [list, set] = useState<Segment[]>([]);
  const [now, time] = useState(Date.now);
  useEffect(() => {
    if (!open) return;
    let valid = true;
    request<Segment[]>(root + "/swimlane")
      .then((data) => {
        if (valid) {
          set(data);
          time(Date.now());
        }
      })
      .catch(() => set([]));
    return () => {
      valid = false;
    };
  }, [open, root, state.rack.running_slot]);
  return (
    <>
      <Button
        icon={<PartitionOutlined />}
        size="small"
        type="text"
        onClick={() => toggle(true)}
      >
        多机时间泳道
      </Button>
      <Drawer
        title="多机时间泳道 · 近 5 分钟"
        placement="bottom"
        open={open}
        onClose={() => toggle(false)}
        height="min(75vh,450px)"
      >
        <div className="row">
          <span>蓝色为显式宏，绿色为巡航或手控</span>
          <span className="grow" />
          {clock(now - 300000)} 至 {clock(now)}
        </div>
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

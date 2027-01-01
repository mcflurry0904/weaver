import { useEffect, useState } from "react";
import { Button, Modal, Tag } from "antd";
import { RollbackOutlined } from "@ant-design/icons";
import { request, useCommand } from "./services/sse";
import {
  clock,
  type TuningExperiment,
  type TuningStatus,
} from "./services/types";

const statusLabel = (s: TuningExperiment["status"]) =>
  ({ KEPT: "已保留", ROLLED_BACK: "已回滚", APPLIED: "已应用" })[s] || s;

const statusColor = (s: TuningExperiment["status"]) =>
  ({ KEPT: "green", ROLLED_BACK: "default", APPLIED: "blue" })[s] || "default";

export function TuningModal({
  open,
  onClose,
  root,
  tuning,
  tuningSeq,
}: {
  open: boolean;
  onClose: () => void;
  root: string;
  tuning?: TuningStatus;
  tuningSeq: number;
}) {
  const [list, setList] = useState<TuningExperiment[]>([]);
  const [rollingBackId, setRollingBackId] = useState<string | null>(null);
  const send = useCommand();

  const handleRollback = async (expId: string) => {
    if (rollingBackId !== null) return;
    setRollingBackId(expId);
    try {
      await send(`${root}/brain/tuning/experiments/${expId}/rollback`, {});
    } finally {
      setRollingBackId(null);
    }
  };

  useEffect(() => {
    if (!open) return;
    let alive = true;
    request<TuningExperiment[]>(`${root}/brain/tuning/experiments?limit=20`)
      .then((rows) => {
        if (alive) setList(rows);
      })
      .catch(() => {
        if (alive) setList([]);
      });
    return () => {
      alive = false;
    };
  }, [open, root, tuningSeq]);

  const sc = tuning?.scheduler;
  return (
    <Modal
      open={open}
      centered
      width={600}
      title="闭环调优"
      footer={null}
      onCancel={onClose}
      className="tuningModal"
      data-testid="tuning-modal"
    >
      {sc && (
        <div className="tuningSummary">
          <span>
            连击 <b>{sc.burst_min}-{sc.burst_max}</b>
          </span>
          <span>
            冷却 <b>{sc.cooldown_ms}-{sc.cooldown_max_ms ?? "—"} ms</b>
          </span>
          <span>
            抖动 <b>{sc.jitter_ms} ms</b>
          </span>
          <span>
            档案 <b>{sc.motion_profile || "默认"}</b>
          </span>
        </div>
      )}
      <div className="tuningList">
        {list.map((exp) => (
          <div className="tuningRow" key={exp.exp_id} data-testid="tuning-row">
            <div className="tuningMeta">
              <span className="row">
                <Tag color={statusColor(exp.status)} bordered={false}>
                  {statusLabel(exp.status)}
                </Tag>
                <b>{exp.exp_id}</b>
                {exp.ts_ms ? <small>{clock(exp.ts_ms)}</small> : null}
              </span>
              <small>
                基线 {exp.baseline_score ?? "—"} · 候选{" "}
                {exp.candidate_score ?? "—"} · Δ{" "}
                {exp.delta_score !== null && exp.delta_score !== undefined
                  ? exp.delta_score > 0
                    ? `+${exp.delta_score}`
                    : exp.delta_score
                  : "—"}
                {exp.data?.rationale ? ` · ${exp.data.rationale}` : ""}
              </small>
            </div>
            {(exp.status === "KEPT" || exp.status === "APPLIED") && (
              <Button
                size="small"
                icon={<RollbackOutlined />}
                data-testid="tuning-rollback-btn"
                loading={rollingBackId === exp.exp_id}
                disabled={rollingBackId !== null}
                onClick={() => void handleRollback(exp.exp_id)}
              >
                回滚
              </Button>
            )}
          </div>
        ))}
        {!list.length && <p className="hint queueEmpty">暂无调优实验记录</p>}
      </div>
    </Modal>
  );
}

from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import httpx

from ..clients.arena import ArenaClient
from ..clients.llm import LLMMessage, LLMRequest
from ..config import SchedulerConfig
from .models import clean_ops_text

if TYPE_CHECKING:
    from ..runtime.orchestrator import MultiSlotOrchestrator

INT_BOUNDS: dict[str, tuple[int, int]] = {
    "burst_min": (2, 8),
    "burst_max": (3, 12),
    "cooldown_ms": (2000, 30000),
    "cooldown_max_ms": (4000, 60000),
    "switch_floor_ms": (200, 3000),
    "jitter_ms": (500, 12000),
}
FLOAT_BOUNDS: dict[str, tuple[float, float]] = {
    "intra_burst_median_ms": (250.0, 2000.0),
    "intra_burst_sigma": (0.15, 1.2),
    "intra_burst_min_ms": (120.0, 1000.0),
    "intra_burst_max_ms": (600.0, 4000.0),
}
PROFILE_RE = re.compile(r"^[\w-]+$")


def tunable_snapshot(cfg: SchedulerConfig) -> dict[str, Any]:
    return {
        "burst_min": cfg.burst_min,
        "burst_max": cfg.burst_max,
        "cooldown_ms": cfg.cooldown_ms,
        "cooldown_max_ms": cfg.cooldown_max_ms,
        "switch_floor_ms": cfg.switch_floor_ms,
        "jitter_ms": cfg.jitter_ms,
        "intra_burst_median_ms": cfg.intra_burst_median_ms,
        "intra_burst_sigma": cfg.intra_burst_sigma,
        "intra_burst_min_ms": cfg.intra_burst_min_ms,
        "intra_burst_max_ms": cfg.intra_burst_max_ms,
        "motion_profile": cfg.motion_profile,
    }


def clamp_scheduler_patch(
    current: SchedulerConfig, patch: dict[str, Any]
) -> tuple[SchedulerConfig, dict[str, Any], list[str]]:
    """对热调优参数执行硬边界钳位与关系校验，忽略未知字段。"""
    updates: dict[str, Any] = {}
    notes: list[str] = []

    for key, (lo, hi) in INT_BOUNDS.items():
        if key not in patch:
            continue
        raw = patch[key]
        if raw is None and key == "cooldown_max_ms":
            updates[key] = None
            continue
        try:
            val = int(round(float(raw)))
        except (TypeError, ValueError):
            notes.append(f"{key} 非法已忽略")
            continue
        clamped = max(lo, min(hi, val))
        if clamped != val:
            notes.append(f"{key} 钳位 {val}->{clamped}")
        updates[key] = clamped

    for key, (lo_f, hi_f) in FLOAT_BOUNDS.items():
        if key not in patch:
            continue
        try:
            val_f = float(patch[key])
        except (TypeError, ValueError):
            notes.append(f"{key} 非法已忽略")
            continue
        clamped_f = round(max(lo_f, min(hi_f, val_f)), 3)
        if clamped_f != val_f:
            notes.append(f"{key} 钳位 {val_f}->{clamped_f}")
        updates[key] = clamped_f

    if "motion_profile" in patch:
        prof = patch["motion_profile"]
        if prof is None or str(prof).strip() == "":
            updates["motion_profile"] = None
        else:
            sprof = str(prof).strip()
            if PROFILE_RE.fullmatch(sprof):
                updates["motion_profile"] = sprof
            else:
                notes.append("motion_profile 非法已忽略")

    # 强制关系约束
    merged = current.model_dump()
    merged.update(updates)
    if merged["burst_min"] > merged["burst_max"]:
        merged["burst_max"] = merged["burst_min"]
        updates["burst_max"] = merged["burst_max"]
        notes.append("burst_max 已对齐 burst_min")
    if merged["cooldown_max_ms"] is not None and merged["cooldown_max_ms"] < merged["cooldown_ms"]:
        merged["cooldown_max_ms"] = merged["cooldown_ms"]
        updates["cooldown_max_ms"] = merged["cooldown_max_ms"]
        notes.append("cooldown_max_ms 已对齐 cooldown_ms")
    if merged["intra_burst_min_ms"] > merged["intra_burst_max_ms"]:
        merged["intra_burst_max_ms"] = merged["intra_burst_min_ms"]
        updates["intra_burst_max_ms"] = merged["intra_burst_max_ms"]
        notes.append("intra_burst_max_ms 已对齐 intra_burst_min_ms")

    next_cfg = SchedulerConfig.model_validate(merged)
    return next_cfg, updates, notes


class TuningController:
    """闭环考场调优器：硬边界钳位、热更新、自动回滚与实验入库。"""

    def __init__(self, rt: MultiSlotOrchestrator):
        self._rt = rt
        self._latest: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    async def restore(self) -> None:
        rows = await self._rt.store.tuning_experiments(self._rt.rack, limit=1)
        if rows:
            self._latest = rows[0]

    async def _latest_baseline_and_report(self) -> tuple[float | None, dict[str, Any]]:
        rows = await self._rt.store.tuning_experiments(self._rt.rack, limit=30)
        fallback_score: float | None = None
        latest_report: dict[str, Any] = {}
        for row in rows:
            status = str(row.get("status") or "")
            cand = row.get("candidate_score")
            if fallback_score is None and status in ("KEPT", "APPLIED") and cand is not None:
                fallback_score = float(cand)
            if not latest_report:
                raw_data = row.get("data")
                data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                rep = data.get("report_summary")
                if isinstance(rep, dict) and (
                    rep.get("total_score") is not None or rep.get("verdict")
                ):
                    latest_report = rep
                elif cand is not None or data.get("verdict"):
                    latest_report = {
                        "total_score": cand,
                        "verdict": data.get("verdict"),
                        "weights": data.get("weights"),
                        "layers": data.get("layers"),
                    }
            if fallback_score is not None and latest_report:
                break
        return fallback_score, latest_report

    def _arena(self) -> ArenaClient:
        url = self._rt.cfg.arena_url
        if not url:
            raise RuntimeError("当前运行模式未配置考场服务地址")
        return ArenaClient(url, self._rt.http)

    def apply_scheduler_config(self, next_cfg: SchedulerConfig) -> None:
        prev_profile = self._rt.cfg.scheduler.motion_profile
        self._rt.cfg = self._rt.cfg.model_copy(update={"scheduler": next_cfg})
        self._rt.scheduler.cfg = next_cfg
        if next_cfg.motion_profile != prev_profile:
            # 清理 runner 缓存，确保下次 gw.action() 立即透传新的 motion_profile。
            self._rt.runners.clear()

    def status(self) -> dict[str, Any]:
        return {
            "arena_configured": bool(self._rt.cfg.arena_url),
            "arena_url": self._rt.cfg.arena_url,
            "scheduler": tunable_snapshot(self._rt.cfg.scheduler),
            "latest": self._latest,
        }

    async def propose_patch(
        self, report: dict[str, Any], current: SchedulerConfig | None = None
    ) -> tuple[dict[str, Any], str]:
        cfg = current or self._rt.cfg.scheduler
        bounds = {**INT_BOUNDS, **FLOAT_BOUNDS}
        sys_prompt = (
            "你是织布机调度参数调优器，根据考场风险报告给出保守的 SchedulerConfig 调整建议。\n"
            "注意：total_score 为风险分，数值越小越优。\n"
            '只输出严格 JSON：{"patch":{...},"rationale":"简短中文运维说明"}。\n'
            "禁止第一人称、表情符号、置信度百分比或推理链。"
        )
        user_prompt = json.dumps(
            {
                "current": tunable_snapshot(cfg),
                "bounds": bounds,
                "report_summary": {
                    "total_score": report.get("total_score"),
                    "verdict": report.get("verdict"),
                    "weights": report.get("weights"),
                    "layers": report.get("layers"),
                },
            },
            ensure_ascii=False,
        )
        resp = await self._rt.llm.complete(
            "planner",
            LLMRequest(
                messages=[
                    LLMMessage(role="system", content=sys_prompt),
                    LLMMessage(role="user", content=user_prompt),
                ],
                response_schema={"type": "object", "properties": {"patch": {"type": "object"}, "rationale": {"type": "string"}}},
                max_tokens=300,
                temperature=0.0,
            ),
        )
        parsed = resp.parsed_json if isinstance(resp.parsed_json, dict) else {}
        raw_patch = parsed.get("patch")
        patch: dict[str, Any] = raw_patch if isinstance(raw_patch, dict) else {}
        rationale = clean_ops_text(
            str(parsed.get("rationale") or "基于考场风险分微调调度节奏"),
            max_len=120,
            fallback="基于考场风险分微调调度节奏",
        )
        return patch, rationale

    async def apply_direct(
        self, patch: dict[str, Any], *, rationale: str = "手动热调优"
    ) -> dict[str, Any]:
        async with self._lock:
            before_cfg = self._rt.cfg.scheduler
            next_cfg, applied, notes = clamp_scheduler_patch(before_cfg, patch)
            self.apply_scheduler_config(next_cfg)
            exp_id = f"tx_{uuid.uuid4().hex[:12]}"
            data = {
                "before": tunable_snapshot(before_cfg),
                "after": tunable_snapshot(next_cfg),
                "patch": applied,
                "clamp_notes": notes,
                "rationale": clean_ops_text(rationale, max_len=120, fallback="手动热调优"),
            }
            await self._rt.store.save_tuning_experiment(
                self._rt.rack, exp_id, "APPLIED", None, None, None, data
            )
            record = {
                "exp_id": exp_id,
                "rack_id": self._rt.rack,
                "status": "APPLIED",
                "baseline_score": None,
                "candidate_score": None,
                "delta_score": None,
                "data": data,
            }
            self._latest = record
            self._rt.hub.emit("brain.tuning", None, {"tuning": self.status(), "experiment": record})
            return record

    async def run_experiment(
        self,
        *,
        patch: dict[str, Any] | None = None,
        baseline_run_id: str | None = None,
        baseline_score: float | None = None,
        candidate_run_id: str | None = None,
        duration_s: int = 20,
        max_arena_score: float | None = None,
        rationale: str = "",
    ) -> dict[str, Any]:
        async with self._lock:
            arena = self._arena()
            before_cfg = self._rt.cfg.scheduler
            lib = await arena.library()
            base_id = baseline_run_id or str(lib.get("default") or "")
            if not base_id:
                raise ValueError("考场缺少默认基线参考卷")

            fallback_baseline, latest_report = await self._latest_baseline_and_report()
            effective_baseline = (
                float(baseline_score) if baseline_score is not None else fallback_baseline
            )

            raw_patch = patch
            why = rationale
            if raw_patch is None:
                base_report = (
                    await arena.report_json(candidate_run_id, base_id)
                    if candidate_run_id
                    else latest_report
                )
                raw_patch, why = await self.propose_patch(base_report, before_cfg)

            next_cfg, applied, notes = clamp_scheduler_patch(before_cfg, raw_patch or {})
            self.apply_scheduler_config(next_cfg)

            job_id = ""
            cand_id = candidate_run_id
            try:
                if not cand_id:
                    try:
                        job = await arena.start_capture(
                            baseline=base_id,
                            duration_s=duration_s,
                            weaver_port=self._rt.cfg.api.port,
                            name=f"weaver_tune_{uuid.uuid4().hex[:6]}",
                        )
                        job_id = str(job.get("id") or "")
                        finished = await arena.wait_job(
                            job_id, timeout_s=max(30.0, duration_s + 45.0)
                        )
                        cand_id = str(finished.get("candidate") or "")
                    except (TimeoutError, asyncio.CancelledError):
                        if job_id:
                            with suppress(BaseException):
                                await arena.stop_job(job_id)
                        raise
                    except Exception as exc:
                        detail = ""
                        if isinstance(exc, httpx.HTTPStatusError):
                            try:
                                detail = str(exc.response.json().get("detail") or "")
                            except Exception:
                                detail = exc.response.text[:160]
                        raise RuntimeError(f"考场采集失败: {detail or exc}") from exc
                    if not cand_id:
                        raise RuntimeError("考场采集未生成候选卷")

                report = await arena.report_json(cand_id, base_id)
                cand_score_raw = report.get("total_score")
                cand_score = float(cand_score_raw) if cand_score_raw is not None else None
                verdict = str(report.get("verdict") or "")
                delta = (
                    round(cand_score - effective_baseline, 3)
                    if cand_score is not None and effective_baseline is not None
                    else None
                )

                keep = (
                    cand_score is not None
                    and effective_baseline is not None
                    and cand_score <= effective_baseline
                    and (max_arena_score is None or cand_score <= max_arena_score)
                    and verdict != "HIGH_RISK"
                )
                status = "KEPT" if keep else "ROLLED_BACK"
                if not keep:
                    self.apply_scheduler_config(before_cfg)

                default_why = (
                    "缺少基线对照分，已回滚"
                    if effective_baseline is None
                    else ("风险分改善，已保留" if keep else "风险分未改善，已回滚")
                )
                exp_id = f"tx_{uuid.uuid4().hex[:12]}"
                report_summary = {
                    "total_score": cand_score,
                    "verdict": verdict,
                    "weights": report.get("weights"),
                    "layers": report.get("layers"),
                }
                data = {
                    "baseline_run_id": base_id,
                    "candidate_run_id": cand_id,
                    "verdict": verdict,
                    "report_summary": report_summary,
                    "before": tunable_snapshot(before_cfg),
                    "after": tunable_snapshot(next_cfg),
                    "patch": applied,
                    "clamp_notes": notes,
                    "rationale": clean_ops_text(why or default_why, max_len=120),
                    "max_arena_score": max_arena_score,
                }
                await self._rt.store.save_tuning_experiment(
                    self._rt.rack, exp_id, status, effective_baseline, cand_score, delta, data
                )
                record = {
                    "exp_id": exp_id,
                    "rack_id": self._rt.rack,
                    "status": status,
                    "baseline_score": effective_baseline,
                    "candidate_score": cand_score,
                    "delta_score": delta,
                    "data": data,
                }
                self._latest = record
                self._rt.hub.emit(
                    "brain.tuning", None, {"tuning": self.status(), "experiment": record}
                )
                return record
            except BaseException:
                self.apply_scheduler_config(before_cfg)
                raise

    async def rollback(self, exp_id: str) -> dict[str, Any]:
        async with self._lock:
            exp = await self._rt.store.get_tuning_experiment(self._rt.rack, exp_id)
            if exp is None:
                raise KeyError(f"未找到调优实验: {exp_id}")
            data = dict(exp.get("data") or {})
            before_raw = data.get("before")
            if not isinstance(before_raw, dict):
                raise ValueError("实验缺少回滚前参数快照")
            restored, _, _ = clamp_scheduler_patch(self._rt.cfg.scheduler, before_raw)
            self.apply_scheduler_config(restored)
            await self._rt.store.save_tuning_experiment(
                self._rt.rack,
                exp_id,
                "ROLLED_BACK",
                exp.get("baseline_score"),
                exp.get("candidate_score"),
                exp.get("delta_score"),
                data,
            )
            updated = {**exp, "status": "ROLLED_BACK", "data": data}
            self._latest = updated
            self._rt.hub.emit("brain.tuning", None, {"tuning": self.status(), "experiment": updated})
            return updated

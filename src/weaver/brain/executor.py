from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING, Any, Literal

import httpx

from ..clients.camera import now_ms
from ..clients.llm import (
    ImagePart,
    LLMMessage,
    LLMNotConfiguredError,
    LLMRequest,
    LLMRouter,
)
from ..cloths import proxy
from ..cloths.models import MountChoice
from ..macros.engine import Conflict
from ..macros.models import MacroGoal
from ..models import PowerControlMode
from ..scheduler.arbiter import trace_id
from .models import InspectResult, Mission, ShadowDecisionItem, VlmReviewResult, clean_ops_text

if TYPE_CHECKING:
    from ..runtime.orchestrator import MultiSlotOrchestrator

TIER1_KINDS = frozenset(
    {"recommend_macro", "recommend_charge", "recommend_pause", "recommend_recalibrate"}
)
TIER2_KIND_MAP: dict[str, str] = {
    "propose_mount_cloth": "mount_cloth",
    "propose_resume_slot": "resume_slot",
    "propose_stop_mission": "stop_mission",
    "recommend_stop_mission": "stop_mission",
}


def _has_vision_model(llm: LLMRouter) -> bool:
    info = llm.describe()
    models = info.get("models") or {}
    routing = info.get("routing") or {}
    chain = routing.get("vision") or []
    for alias in chain:
        entry = models.get(alias)
        if isinstance(entry, dict) and entry.get("configured"):
            caps = entry.get("capabilities") or {}
            if caps.get("vision"):
                return True
    return False


class BrainExecutor:
    """隔离的执行桥：仅在托管模式、高危提案批准、或只读巡检/复核时调用。"""

    def __init__(self, rt: MultiSlotOrchestrator):
        self._rt = rt

    def _slot_image_part(self, slot_id: str) -> tuple[ImagePart | None, str]:
        view = self._rt.sentry.get()
        if view is not None:
            cropped = view.crop(slot_id)
            if cropped:
                return (
                    ImagePart(
                        data_b64=base64.b64encode(cropped).decode("ascii"),
                        media_type="image/jpeg",
                    ),
                    "sentry_crop",
                )
        return None, "telemetry"

    async def _load_artifact_image(self, trace: str, filename: str) -> ImagePart | None:
        if not re.fullmatch(r"tr_[0-9a-f]{24}", trace) or not re.fullmatch(
            r"[0-9]+-[a-z_]+\.png", filename
        ):
            return None
        base = self._rt.cfg.artifacts.resolve()
        path = base / trace / filename
        if (
            not path.is_file()
            or path.resolve() != path
            or path.is_symlink()
            or path.parent.is_symlink()
        ):
            return None
        rows = await self._rt.store.events(trace, rack=self._rt.rack)
        if not any(r["event"] == "snapshot" and r["payload"].get("file") == filename for r in rows):
            return None
        raw = path.read_bytes()
        return ImagePart(data_b64=base64.b64encode(raw).decode("ascii"), media_type="image/png")

    async def inspect_slot(self, slot_id: str, llm: LLMRouter) -> InspectResult:
        if slot_id not in self._rt.slots:
            raise KeyError(f"未知机位: {slot_id}")
        s = self._rt.slots[slot_id].data
        telemetry = (
            f"{slot_id} 状态={s.state.value} 电量={s.battery_pct if s.battery_pct is not None else '—'}% "
            f"温度={s.temp_c if s.temp_c is not None else '—'}°C 载体={s.cartridge_id}"
        )
        img, source = self._slot_image_part(slot_id)
        if img is None:
            ref = await self._rt.store.latest_overlay(slot_id, rack=self._rt.rack)
            if ref is not None:
                img = await self._load_artifact_image(ref[0], ref[1])
                if img is not None:
                    source = "latest_overlay"
        if img is None or not _has_vision_model(llm):
            return InspectResult(
                slot_id=slot_id,
                vision_used=False,
                summary=clean_ops_text(telemetry, max_len=120, fallback=slot_id),
                frame_source=source if img is not None else "telemetry",
            )
        req = LLMRequest(
            messages=[
                LLMMessage(
                    role="system",
                    content=(
                        "你是织布机只读视觉巡检器，用一句简短中文运维日志描述当前画面状态。"
                        "禁止第一人称、表情符号、置信度百分比或控制指令。"
                    ),
                ),
                LLMMessage(
                    role="user",
                    content=[
                        img,
                        {"type": "text", "text": f"遥测参考：{telemetry}"},  # type: ignore[list-item]
                    ],
                ),
            ],
            max_tokens=160,
            temperature=0.0,
        )
        resp = await llm.complete("vision", req)
        return InspectResult(
            slot_id=slot_id,
            vision_used=True,
            summary=clean_ops_text(resp.text, max_len=120, fallback=telemetry),
            frame_source=source,
            provider=resp.provider,
            model=resp.model,
            latency_ms=resp.latency_ms,
        )

    async def review_macro_step(self, run_id: str, llm: LLMRouter) -> VlmReviewResult:
        run = self._rt.macros.get(run_id)
        if run.status != "AWAITING_APPROVAL":
            raise Conflict("当前宏不处于待审状态")
        if not _has_vision_model(llm):
            raise LLMNotConfiguredError("未配置支持视觉复核的模型")
        step = run.current
        img: ImagePart | None = None
        if step.overlay_url and step.trace_id:
            filename = step.overlay_url.rsplit("/", 1)[-1]
            img = await self._load_artifact_image(step.trace_id, filename)
        if img is None:
            img, _ = self._slot_image_part(run.slot_id)
        if img is None:
            raise ValueError("当前待审步骤无可用预览图像")

        req = LLMRequest(
            messages=[
                LLMMessage(
                    role="system",
                    content=(
                        "你是织布机待审动作的辅助视觉复核器，仅给出参考建议，不能替操作员放行。\n"
                        '只输出严格 JSON：{"verdict":"ok|warn|uncertain","note":"简短中文运维说明"}。\n'
                        "禁止第一人称、表情符号、置信度百分比或推理链。"
                    ),
                ),
                LLMMessage(
                    role="user",
                    content=[
                        img,
                        {  # type: ignore[list-item]
                            "type": "text",
                            "text": f"机位={run.slot_id} 技能={run.goal.skill} 步骤={step.description}",
                        },
                    ],
                ),
            ],
            response_schema={
                "type": "object",
                "required": ["verdict", "note"],
                "properties": {
                    "verdict": {"type": "string", "enum": ["ok", "warn", "uncertain"]},
                    "note": {"type": "string"},
                },
            },
            max_tokens=180,
            temperature=0.0,
        )
        resp = await llm.complete("vision", req)
        payload = resp.parsed_json if isinstance(resp.parsed_json, dict) else {}
        verdict_raw = str(payload.get("verdict") or "uncertain")
        verdict: Literal["ok", "warn", "uncertain"] = (
            verdict_raw if verdict_raw in ("ok", "warn", "uncertain") else "uncertain"  # type: ignore[assignment]
        )
        note = clean_ops_text(
            str(payload.get("note") or resp.text),
            max_len=120,
            fallback="建议人工核对目标位置后决定",
        )
        return VlmReviewResult(
            run_id=run.run_id,
            slot_id=run.slot_id,
            verdict=verdict,
            note=note,
            provider=resp.provider,
            model=resp.model,
            latency_ms=resp.latency_ms,
        )

    async def execute_tier1(
        self,
        item: ShadowDecisionItem,
        active_mission: Mission | None,
    ) -> tuple[bool, str, dict[str, Any]]:
        """执行低风险 Tier 1 动作，严格遵守机柜就绪态、Mission 边界与硬件保护。"""
        rt = self._rt
        if not rt.ready or rt.breaker.paused or rt.gw.stopped.is_set():
            return False, "机柜未就绪或已暂停", {}
        slot_id = item.slot_id
        if not slot_id or slot_id not in rt.slots:
            return False, "缺少有效机位", {}
        if active_mission is not None and active_mission.spec.slots:
            if slot_id not in active_mission.spec.slots:
                return False, "超出 Mission 允许槽位", {}
        fsm = rt.slots[slot_id]
        s = fsm.data

        if item.kind == "recommend_pause":
            if s.paused:
                return False, "机位已暂停", {}
            fsm.pause(True, now_ms())
            await rt.store.save_slot(rt.rack, s)
            await rt.store.log(rt.rack, slot_id, trace_id(), "brain.pause")
            rt.slot_event(slot_id)
            return True, "已暂停单槽", {"slot_paused": True}

        if item.kind == "recommend_charge":
            raw_mode = str(item.params.get("power_mode") or "force_on")
            target_mode = (
                PowerControlMode.AUTO if raw_mode == "auto" else PowerControlMode.FORCE_ON
            )
            try:
                await rt.set_slot_power_mode(slot_id, target_mode)
                return True, f"已切换电源模式为 {target_mode.value}", {"power_mode": target_mode.value}
            except Exception as exc:
                return False, clean_ops_text(str(exc), max_len=80, fallback="电源切换受限"), {}

        if item.kind == "recommend_recalibrate":
            if rt.busy(slot_id) or s.paused or s.hot:
                return False, "机位忙或已暂停，跳过重标定", {}
            run = await rt.macros.enqueue(s, MacroGoal(skill="recalibrate_slot", params={}), "autonomous")
            rt.arb.changed.set()
            rt.broadcast()
            return True, f"已入队重标定 ({run.run_id[:8]})", {"run_id": run.run_id}

        if item.kind == "recommend_macro":
            if rt.busy(slot_id) or s.paused or s.hot or s.faulted or s.drift:
                return False, "机位当前状态不允许入队宏", {}
            if active_mission is not None and active_mission.spec.allowed_cloths:
                if s.cartridge_id not in active_mission.spec.allowed_cloths:
                    return False, "超出 Mission 允许载体", {}
            skill = str(item.params.get("skill") or "").strip()
            if not skill:
                return False, "缺少宏技能名", {}
            if skill not in {"cloth_explore", "recalibrate_slot"}:
                catalog = rt.macros.catalog(s.target_kind, s.cartridge_id, s.cloth_provider_id)
                entry = next((c for c in catalog if c.get("skill") == skill), None)
                if entry is None or entry.get("unavailable_reason"):
                    return False, f"技能不可用: {skill}", {}
            raw_params = item.params.get("params")
            params = dict(raw_params) if isinstance(raw_params, dict) else {}
            if skill == "play_whack":
                params.setdefault("rounds", 3)
            elif skill in {"swipe_cards", "browse_feed"}:
                params.setdefault("count", 3)
            elif skill == "draw_canvas":
                params.setdefault("strokes", 3)
            elif skill == "cloth_explore":
                params.setdefault("steps", 3)
            elif skill == "send_message":
                params.setdefault("target", "林同学")
                params.setdefault("text", "状态正常，继续联调")
            elif skill == "like_latest_post":
                params.setdefault("target", "林同学")
            try:
                run = await rt.macros.enqueue(
                    s, MacroGoal(skill=skill, params=params), "autonomous"
                )
            except ValueError as exc:
                return False, clean_ops_text(str(exc), max_len=80, fallback="宏参数校验失败"), {}
            rt.arb.changed.set()
            rt.broadcast()
            return True, f"已入队 {skill} ({run.run_id[:8]})", {"run_id": run.run_id}

        return False, "不支持的 Tier 1 动作", {}

    async def execute_proposal(self, proposal: dict[str, Any]) -> dict[str, Any]:
        """执行人工批准后的 Tier 2 高危提案。"""
        rt = self._rt
        kind = str(proposal.get("kind") or "")
        slot_id = proposal.get("slot_id")
        raw_data = proposal.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}

        if kind == "stop_mission":
            mission_id = str(data.get("mission_id") or "")
            if not mission_id and rt.brain.active_mission is not None:
                mission_id = rt.brain.active_mission.mission_id
            if not mission_id:
                raise ValueError("当前无活跃 Mission 可停止")
            mission = await rt.brain.stop_mission(mission_id, reason="proposal_approved")
            return {"mission_id": mission.mission_id, "status": mission.status}

        if not isinstance(slot_id, str) or slot_id not in rt.slots:
            raise ValueError(f"未知机位: {slot_id}")
        fsm = rt.slots[slot_id]
        s = fsm.data

        if kind == "resume_slot":
            if slot_id in rt.switching:
                raise RuntimeError("正在切换载体，请核对后再恢复")
            fsm.pause(False, now_ms())
            await rt.store.save_slot(rt.rack, s)
            await rt.store.log(rt.rack, slot_id, trace_id(), "proposal.resume_slot")
            rt.slot_event(slot_id)
            return {"slot_id": slot_id, "paused": False}

        if kind == "mount_cloth":
            if rt.busy(slot_id):
                raise RuntimeError("机位忙，无法挂载魔法布")
            provider_id = str(data.get("provider_id") or "")
            cloth_id = str(data.get("cloth_id") or "")
            route = data.get("route")
            provider = rt.cloths.get(provider_id)
            if provider is None:
                raise ValueError(f"魔法布服务未在线: {provider_id}")
            raw_params = data.get("params")
            params: dict[str, str] = (
                {str(k): str(v) for k, v in raw_params.items()}
                if isinstance(raw_params, dict)
                else {}
            )
            choice = MountChoice(
                provider_id=provider_id,
                cloth_id=cloth_id,
                route=str(route) if route else None,
                seed=int(data.get("seed") or 0),
                params=params,
            )
            rt.switching.add(slot_id)
            try:
                receipt = await proxy.mount(provider, slot_id, choice)
            except (httpx.HTTPError, ValueError) as exc:
                s.paused = True
                await rt.store.save_slot(rt.rack, s)
                rt.slot_event(slot_id)
                raise RuntimeError(f"挂载未确认，已暂停机位: {exc}") from exc
            finally:
                rt.switching.discard(slot_id)
                rt.arb.changed.set()
            s.target_kind = "magic_cloth"
            s.control_mode = "macro"
            s.cloth_provider_id = provider.provider_id
            s.cloth_backend = receipt.backend
            s.cartridge_id = receipt.cloth_id
            s.cloth_seed = receipt.seed
            s.cloth_route = receipt.route
            s.cloth_params = receipt.params
            s.carrier_changed_ms = now_ms()
            rt.invalidate_surveys()
            await rt.store.save_slot(rt.rack, s)
            rt.slot_event(slot_id)
            return {"slot_id": slot_id, "cloth_id": receipt.cloth_id, "route": receipt.route}

        if kind == "unmount_cloth":
            if s.target_kind != "magic_cloth":
                return {"slot_id": slot_id, "target_kind": s.target_kind}
            if rt.busy(slot_id):
                raise RuntimeError("机位忙，无法卸载魔法布")
            provider = rt.cloths.get(s.cloth_provider_id or "")
            confirmed = provider is not None and await proxy.unmount(provider, slot_id)
            s.target_kind = "web_mock"
            s.control_mode = "patrol"
            s.cartridge_id = rt.cfg.scheduler.policies.get(slot_id, rt.cfg.policy)
            s.cloth_provider_id = s.cloth_backend = s.cloth_seed = s.cloth_route = None
            s.cloth_params = {}
            s.carrier_changed_ms = now_ms()
            if not confirmed:
                s.paused = True
            rt.invalidate_surveys()
            await rt.store.save_slot(rt.rack, s)
            rt.slot_event(slot_id)
            return {"slot_id": slot_id, "target_kind": s.target_kind, "confirmed": confirmed}

        raise ValueError(f"不支持的提案类型: {kind}")

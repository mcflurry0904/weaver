from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from .models import Mission

if TYPE_CHECKING:
    from ..runtime.orchestrator import MultiSlotOrchestrator


def _bucket_battery(pct: float | None) -> int | None:
    if pct is None:
        return None
    # 屏蔽 ±1% 左右的小幅抖动，减少无意义 LLM 调用。
    return int(round(pct / 3.0) * 3)


def _bucket_temp(temp_c: float | None) -> int | None:
    if temp_c is None:
        return None
    # 屏蔽 ±0.3°C 左右的小幅传感器噪声。
    return int(round(temp_c))


class RackObserver:
    """只读机柜观察者：绝不暴露控制面写入句柄。"""

    def __init__(self, rt: MultiSlotOrchestrator):
        self._rt = rt

    @property
    def rack_id(self) -> str:
        return self._rt.rack

    def slot_ids(self) -> list[str]:
        return sorted(self._rt.slots.keys())

    def catalog(self, slot_id: str | None = None) -> list[dict[str, Any]]:
        if slot_id and slot_id in self._rt.slots:
            s = self._rt.slots[slot_id].data
            return self._rt.macros.catalog(s.target_kind, s.cartridge_id, s.cloth_provider_id)
        return self._rt.macros.catalog(None, None, None)

    def available_cloth_ids(self) -> list[str]:
        ids: set[str] = set()
        for fsm in self._rt.slots.values():
            if fsm.data.cartridge_id:
                ids.add(fsm.data.cartridge_id)
        for item in self.online_cloths():
            ids.add(item["cloth_id"])
        return sorted(ids)

    def online_cloths(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for provider in sorted(
            self._rt.cloths.providers(), key=lambda p: str(p.get("provider_id") or "")
        ):
            if not provider.get("online"):
                continue
            pid = str(provider.get("provider_id") or "")
            for cloth in sorted(
                provider.get("cloths") or [], key=lambda c: str(c.get("cloth_id") or "")
            ):
                if not isinstance(cloth, dict):
                    continue
                cid = str(cloth.get("cloth_id") or "")
                if not cid:
                    continue
                skills = [
                    str(sk.get("skill") or "")
                    for sk in (cloth.get("skills") or [])
                    if isinstance(sk, dict) and sk.get("skill")
                ]
                rows.append(
                    {
                        "provider_id": pid,
                        "cloth_id": cid,
                        "label": str(cloth.get("label") or cid),
                        "routes": [str(r) for r in (cloth.get("routes") or [])],
                        "skills": sorted(skills),
                    }
                )
        return rows

    def _slot_available_skills(self, slot_id: str, target_kind: str) -> list[dict[str, Any]]:
        skills: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in self.catalog(slot_id):
            if item.get("unavailable_reason"):
                continue
            name = str(item.get("skill") or "")
            if not name or name in seen:
                continue
            seen.add(name)
            params = item.get("parameters") or {}
            req = params.get("required") if isinstance(params, dict) else []
            skills.append(
                {
                    "skill": name,
                    "required": [str(k) for k in (req or [])],
                }
            )
        if target_kind == "magic_cloth" and "cloth_explore" not in seen:
            skills.append({"skill": "cloth_explore", "required": []})
        return skills

    def slot_summary(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for slot_id in sorted(self._rt.slots.keys()):
            s = self._rt.slots[slot_id].data
            rows.append(
                {
                    "slot_id": s.slot_id,
                    "state": s.state.value,
                    "battery_bucket": _bucket_battery(s.battery_pct),
                    "temp_bucket": _bucket_temp(s.temp_c),
                    "charging": bool(s.charging),
                    "power_mode": s.power_mode.value,
                    "hot": bool(s.hot),
                    "paused": bool(s.paused),
                    "drift": bool(s.drift),
                    "faulted": bool(s.faulted),
                    "target_kind": s.target_kind,
                    "cartridge_id": s.cartridge_id,
                    "cloth_backend": s.cloth_backend,
                    "cloth_route": s.cloth_route,
                    "busy": self._rt.busy(s.slot_id),
                    "failures": s.failures,
                    "recent_macro": self._rt.macros.last_run.get(s.slot_id),
                    "available_skills": self._slot_available_skills(s.slot_id, s.target_kind),
                    "patrol_enabled": bool(s.patrol_enabled),
                    "control_mode": s.control_mode,
                }
            )
        return rows

    def snapshot_digest(self, active_mission: Mission | None = None) -> tuple[dict[str, Any], str]:
        """生成稳定状态摘要与 SHA-256 指纹，剔除毫秒时间戳和传感器微抖动。"""
        current_slot = (
            self._rt.current.slot_id
            if self._rt.current is not None and self._rt.current.slot_id
            else None
        )
        current_kind = self._rt.current.kind if self._rt.current is not None else None
        payload: dict[str, Any] = {
            "rack_id": self._rt.rack,
            "run_mode": getattr(self._rt, "run_mode", "standby"),
            "connected": bool(self._rt.connected),
            "ready": bool(self._rt.ready),
            "standby": bool(self._rt.standby),
            "auto_cruise": bool(self._rt.auto_cruise_enabled),
            "breaker": str(self._rt.breaker.state),
            "paused": bool(self._rt.breaker.paused),
            "running_slot": current_slot,
            "running_kind": current_kind,
            "queue_len": len(self._rt.arb.queue),
            "macro_queue_len": len(self._rt.macros.queue),
            "charging_count": self._rt.charging_count(),
            "online_cloths": self.online_cloths(),
            "slots": self.slot_summary(),
            "mission": (
                {
                    "mission_id": active_mission.mission_id,
                    "status": active_mission.status,
                    "title": active_mission.spec.title,
                    "slots": sorted(active_mission.spec.slots),
                    "duration_min": active_mission.spec.duration_min,
                    "allowed_cloths": sorted(active_mission.spec.allowed_cloths),
                    "max_arena_score": active_mission.spec.max_arena_score,
                }
                if active_mission is not None
                else None
            ),
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return payload, digest

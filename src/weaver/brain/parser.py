from __future__ import annotations

import json
from typing import Any

from ..clients.llm import (
    LLMInvalidOutputError,
    LLMMessage,
    LLMNotConfiguredError,
    LLMRequest,
    LLMRouter,
)
from ..models import ExecutionMode
from .models import (
    MissionSpec,
    ParseMacroDraft,
    ParseMissionDraft,
    ParseResult,
    clean_ops_text,
)
from .observer import RackObserver

_MODE_ALIASES: dict[str, ExecutionMode] = {
    "step_by_step": "step_by_step",
    "hitl_assisted": "hitl_assisted",
    "autonomous": "autonomous",
    "step_approve": "step_by_step",
    "preview_approve": "hitl_assisted",
}

_PARSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["kind"],
    "properties": {
        "kind": {"type": "string", "enum": ["macro", "mission"]},
        "macro": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "skill": {"type": "string"},
                "params": {"type": "object"},
                "execution_mode": {
                    "type": "string",
                    "enum": ["step_by_step", "hitl_assisted", "autonomous"],
                },
                "summary": {"type": "string"},
            },
        },
        "mission": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "slots": {"type": "array", "items": {"type": "string"}},
                "duration_min": {"type": "integer", "minimum": 1, "maximum": 240},
                "allowed_cloths": {"type": "array", "items": {"type": "string"}},
                "max_arena_score": {"type": "number", "minimum": 0, "maximum": 100},
                "notes": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
    },
}


class CommandParser:
    """将自然语言运维指令解析为 Macro 或 Mission 草稿（无正则回退）。"""

    def __init__(self, observer: RackObserver, llm: LLMRouter):
        self.observer = observer
        self.llm = llm

    async def parse(self, text: str, *, default_slot_id: str | None = None) -> ParseResult:
        raw = text.strip()
        if not raw:
            raise ValueError("指令不能为空")
        if not self.llm.describe().get("configured"):
            raise LLMNotConfiguredError("未配置可用 LLM，无法解析自然语言指令")

        slots = self.observer.slot_ids()
        catalog = self.observer.catalog(default_slot_id)
        cloths = self.observer.available_cloth_ids()
        online_cloths = self.observer.online_cloths()
        compact_catalog = [
            {
                "skill": item.get("skill"),
                "label": item.get("label"),
                "available": bool(item.get("available", True)),
                "parameters": item.get("parameters", {}),
            }
            for item in catalog
        ]
        sys_prompt = (
            "你是织布机控制台的指令解析器，只返回严格 JSON 对象，不要输出解释。\n"
            "规则：\n"
            "1. 单机位立即执行的单步动作解析为 kind='macro'。\n"
            "2. 多槽位、带时长、周期巡航、分数阈值或约束条件的任务解析为 kind='mission'。\n"
            "3. macro.skill 必须来自目录中的可用技能；若用户请求不存在或不可用的技能，保留原技能名以便上层校验报错。\n"
            "4. summary 和 notes 使用简短中文运维语气，禁止第一人称、营销词、表情或百分比。\n"
            '输出格式（严格二选一，不要扁平化字段）：\n'
            '- {"kind":"macro","macro":{"slot_id":"phone_01","skill":"技能名","params":{},"summary":"简短说明"}}\n'
            '- {"kind":"mission","mission":{"title":"标题","slots":["phone_01"],"duration_min":30,"allowed_cloths":[],"max_arena_score":null,"notes":"","summary":"简短说明"}}\n'
            f"当前机位: {json.dumps(slots, ensure_ascii=False)}\n"
            f"默认机位: {default_slot_id or (slots[0] if slots else '')}\n"
            f"可用载体: {json.dumps(cloths, ensure_ascii=False)}\n"
            f"在线魔法布: {json.dumps(online_cloths, ensure_ascii=False)}\n"
            f"技能目录: {json.dumps(compact_catalog, ensure_ascii=False)}"
        )
        req = LLMRequest(
            messages=[
                LLMMessage(role="system", content=sys_prompt),
                LLMMessage(role="user", content=raw),
            ],
            response_schema=_PARSE_SCHEMA,
            max_tokens=512,
            temperature=0.0,
        )
        resp = await self.llm.complete("router", req)
        payload = resp.parsed_json
        if not isinstance(payload, dict):
            raise LLMInvalidOutputError("指令解析未返回有效 JSON 对象")

        kind = payload.get("kind")
        if kind == "macro":
            return self._validate_macro(payload.get("macro"), default_slot_id, slots, resp)
        if kind == "mission":
            return self._validate_mission(payload.get("mission"), default_slot_id, slots, resp)
        raise ValueError("无法识别指令类型（仅支持 macro 或 mission）")

    def _validate_macro(
        self,
        raw_macro: Any,
        default_slot_id: str | None,
        slots: list[str],
        resp: Any,
    ) -> ParseResult:
        if not isinstance(raw_macro, dict):
            raise ValueError("缺少 macro 解析字段")
        slot_id = str(raw_macro.get("slot_id") or default_slot_id or "").strip()
        if slots and slot_id not in slots:
            raise ValueError(f"未知机位: {slot_id}")
        skill = str(raw_macro.get("skill") or "").strip()
        if not skill:
            raise ValueError("缺少技能名")

        catalog = self.observer.catalog(slot_id or None)
        entry = next((item for item in catalog if item.get("skill") == skill), None)
        if entry is None:
            raise ValueError(f"技能不存在: {skill}")
        if not bool(entry.get("available", True)):
            reason = entry.get("unavailable_reason") or "当前环境不可用"
            raise ValueError(f"技能不可用: {skill}（{reason}）")

        params = raw_macro.get("params")
        if not isinstance(params, dict):
            params = {}
        mode_raw = raw_macro.get("execution_mode")
        execution_mode = (
            _MODE_ALIASES.get(str(mode_raw).strip()) if mode_raw is not None else None
        )
        summary = clean_ops_text(
            str(raw_macro.get("summary") or f"{slot_id} · {entry.get('label') or skill}"),
            max_len=80,
            fallback=f"{slot_id} · {skill}",
        )
        return ParseResult(
            kind="macro",
            macro=ParseMacroDraft(
                slot_id=slot_id,
                skill=skill,
                params=params,
                execution_mode=execution_mode,
                summary=summary,
            ),
            provider=resp.provider,
            model=resp.model,
            latency_ms=resp.latency_ms,
        )

    def _validate_mission(
        self,
        raw_mission: Any,
        default_slot_id: str | None,
        slots: list[str],
        resp: Any,
    ) -> ParseResult:
        if not isinstance(raw_mission, dict):
            raise ValueError("缺少 mission 解析字段")
        requested_slots = raw_mission.get("slots")
        if isinstance(requested_slots, list) and requested_slots:
            valid_slots = [str(s).strip() for s in requested_slots if str(s).strip()]
            unknown = [s for s in valid_slots if slots and s not in slots]
            if unknown:
                raise ValueError(f"包含未知机位: {', '.join(unknown)}")
        else:
            valid_slots = list(slots) if slots else ([default_slot_id] if default_slot_id else [])

        title = clean_ops_text(
            str(raw_mission.get("title") or "影子值守任务"),
            max_len=48,
            fallback="影子值守任务",
        )
        duration_raw = raw_mission.get("duration_min", 30)
        try:
            duration_min = max(1, min(240, int(duration_raw)))
        except (TypeError, ValueError):
            duration_min = 30
        cloths_raw = raw_mission.get("allowed_cloths")
        allowed_cloths = (
            [str(c).strip() for c in cloths_raw if str(c).strip()][:16]
            if isinstance(cloths_raw, list)
            else []
        )
        max_score_raw = raw_mission.get("max_arena_score")
        max_arena_score: float | None = None
        if max_score_raw is not None:
            try:
                val = float(max_score_raw)
                if 0.0 <= val <= 100.0:
                    max_arena_score = round(val, 2)
            except (TypeError, ValueError):
                max_arena_score = None
        notes = clean_ops_text(str(raw_mission.get("notes") or ""), max_len=140, fallback="")
        summary = clean_ops_text(
            str(raw_mission.get("summary") or f"{title} · {len(valid_slots)} 槽 · {duration_min} 分钟"),
            max_len=96,
            fallback=f"{title} · {duration_min} 分钟",
        )
        spec = MissionSpec(
            title=title,
            slots=valid_slots,
            duration_min=duration_min,
            allowed_cloths=allowed_cloths,
            max_arena_score=max_arena_score,
            notes=notes,
        )
        return ParseResult(
            kind="mission",
            mission=ParseMissionDraft(spec=spec, summary=summary),
            provider=resp.provider,
            model=resp.model,
            latency_ms=resp.latency_ms,
        )

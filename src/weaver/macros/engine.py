from collections.abc import Callable
from typing import Any

from ..cloths.models import Skill
from ..cloths.registry import ProviderRegistry
from ..models import ExecutionMode, SlotSnapshot
from ..scheduler.arbiter import Work
from ..scheduler.fsm import SlotStateMachine
from ..storage.store import StateStore
from .models import Decision, HitlDecision, MacroGoal, MacroRun
from .skills import VISUAL_SKILLS, cloth_steps, explore_cloth, explore_template, registry


class Conflict(ValueError):
    pass


class MacroEngine:
    """同一事件循环内先检查并转换，再异步持久化。等待人工时不占用龙门。"""

    def __init__(
        self,
        rack: str,
        store: StateStore,
        *,
        cloths: ProviderRegistry | None = None,
    ):
        self.cloths = cloths
        self.rack = rack
        self.store = store
        self.queue: dict[str, MacroRun] = {}
        self.last_run: dict[str, dict[str, str]] = {}
        self.emit: Callable[[str, str, dict[str, Any]], None] = lambda *_: None
        self.position = 0

    async def save(self, run: MacroRun, event: str | None = None) -> MacroRun:
        if not run.active:
            self.queue.pop(run.run_id, None)
        await self.store.save_runs([run])
        self.emit("macro.updated", run.slot_id, run.summary())
        if event:
            self.emit(event, run.slot_id, run.summary())
        return run

    async def restore(self, *, hold_queued: bool = False) -> None:
        for run in await self.store.macro_runs(self.rack):
            self.position = max(self.position, run.position)
            if any(step.mock for step in run.steps):
                run.current.error = "旧版模拟任务不可执行，请重新挂载后下发"
                run.transition("FAILED")
                await self.save(run)
            elif run.status == "RUNNING":
                run.current.error = "服务中断，动作结果未知，禁止重放"
                run.transition("FAILED")
                await self.save(run)
            else:
                self.queue[run.run_id] = run
                if hold_queued and run.status == "QUEUED":
                    # 重启前的排队任务不能在待命启动时自行取景或落笔。
                    run.current.intent = run.current.overlay_url = None
                    run.current.error = "待命启动已挂起上次指令，请重算或中止"
                    run.transition("AWAITING_APPROVAL")
                    await self.save(run)
                elif run.status == "APPROVED":
                    run.transition("AWAITING_APPROVAL")
                    await self.save(run)

    def catalog(
        self, kind: str | None, cartridge: str | None, provider: str | None
    ) -> list[dict[str, Any]]:
        items = [s.template() for s in registry.skills.values() if s.matches(kind, cartridge)]
        if self.cloths and kind == "magic_cloth" and cartridge:
            for service, cloth in self.cloths.available(provider, cartridge):
                if cloth.skills:
                    for skill in cloth.skills:
                        item = skill.model_dump() | dict(
                            provider_id=service.provider_id,
                            target_kind=kind,
                            cartridge_ids=[cartridge],
                        )
                        if skill.skill not in VISUAL_SKILLS:
                            item["unavailable_reason"] = "尚未装配该技能的本地视觉策略"
                        items.append(item)
                else:
                    items.append(
                        explore_template()
                        | dict(
                            provider_id=service.provider_id,
                            target_kind=kind,
                            cartridge_ids=[cartridge],
                        )
                    )
        return items

    def cloth_skill(self, name: str, cartridge: str | None, provider: str | None) -> Skill:
        if not self.cloths or not cartridge:
            raise ValueError("未指定已注册的布匹")
        matches = [
            skill
            for _, cloth in self.cloths.available(provider, cartridge)
            for skill in cloth.skills
            if skill.skill == name
        ]
        if len(matches) != 1:
            raise ValueError("请确认服务在线，并指定唯一的服务、布匹和技能")
        return matches[0]

    async def enqueue(
        self, slot: SlotSnapshot, goal: MacroGoal, mode: ExecutionMode | None = None
    ) -> MacroRun:
        if slot.target_kind == "magic_cloth":
            if goal.skill == "recalibrate_slot":
                skill = registry.validate(goal, "web_mock", None)
                label = skill.label
                steps = skill.expand(goal.params)
            elif goal.skill == "cloth_explore":
                label = "自由探索互动"
                steps = explore_cloth(
                    goal.params,
                    cloth_id=slot.cartridge_id,
                    route=slot.cloth_route or "",
                )
            else:
                if not slot.cloth_provider_id:
                    raise ValueError("请先挂载魔法布")
                advertised = self.cloth_skill(goal.skill, slot.cartridge_id, slot.cloth_provider_id)
                label = advertised.label
                steps = cloth_steps(
                    advertised,
                    goal,
                    cloth_id=slot.cartridge_id,
                    route=slot.cloth_route or "",
                )
        else:
            skill = registry.validate(goal, slot.target_kind, slot.cartridge_id)
            label = skill.label
            steps = skill.expand(goal.params)
        self.position += 1
        run = MacroRun(
            rack_id=self.rack,
            slot_id=slot.slot_id,
            goal=goal,
            label=label,
            steps=steps,
            execution_mode=mode or slot.default_execution_mode,
            position=self.position,
        )
        self.queue[run.run_id] = run
        self.last_run[run.slot_id] = {"skill": run.goal.skill, "status": run.status}
        return await self.save(run)

    def reserved(self) -> set[str]:
        return {run.slot_id for run in self.queue.values()}

    def next(self, slots: dict[str, SlotStateMachine], now: int) -> Work | None:
        seen = set()
        for run in self.queue.values():
            key = run.slot_id
            if key in seen or key not in slots:
                continue
            seen.add(key)
            if run.status not in {"APPROVED", "QUEUED"}:
                continue
            step = run.current
            s = slots[key].data
            cal = step.phase == "recalibrate"
            if s.paused or s.hot or (not cal and (s.faulted or s.drift)):
                continue
            return Work(
                key,
                kind="recalibrate" if cal else "run_once",
                policy=step.policy,
                source="macro_manual",
                run_id=run.run_id,
            )
        return None

    async def reorder(self, ids: list[str]) -> None:
        if set(ids) != self.queue.keys() or len(ids) != len(self.queue):
            raise Conflict("队列已变化，请刷新")
        ordered = {i: self.queue[i] for i in ids}
        for run in self.queue.values():
            if (
                run.status != "QUEUED"
                and next(r for r in ordered.values() if r.slot_id == run.slot_id) != run
            ):
                raise Conflict("不可插队至已开始的步骤之前")
        self.queue = ordered
        for index, r in enumerate(self.queue.values(), 1):
            r.position = index
        await self.store.save_runs(list(ordered.values()))
        for r in ordered.values():
            self.emit("macro.updated", r.slot_id, r.summary())

    def get(self, key: str) -> MacroRun:
        if key not in self.queue:
            raise Conflict("宏已结束或不存在")
        return self.queue[key]

    async def mode(self, key: str, mode: ExecutionMode) -> MacroRun:
        run = self.get(key)
        run.execution_mode = mode
        return await self.save(run)

    async def decide(self, key: str, action: Decision, trace: str | None = None) -> MacroRun:
        run = self.get(key)
        step = run.current
        pending = run.status == "AWAITING_APPROVAL"
        if not pending and action != "cancel" or trace and trace != step.trace_id:
            raise Conflict("审批已失效")
        if action == "approve" and step.intent is None:
            raise Conflict("没有安全意图，请重算或中止")
        run.decisions.append(
            HitlDecision(decision=action, step_id=step.step_id, trace_id=step.trace_id)
        )
        if action == "approve":
            run.transition("APPROVED")
        elif action == "replan":
            step.intent = step.overlay_url = step.error = None
            run.transition("QUEUED")
        else:
            run.transition("CANCELLED" if action == "cancel" else "REJECTED")
            for later in run.steps[run.completed + 1 :]:
                later.status = "CANCELLED"
        return await self.save(run, "hitl.resolved" if pending else None)

    async def finish(
        self, run: MacroRun, ok: bool, reason: str, review: bool, duration: int
    ) -> None:
        if not run.active:
            return
        step = run.current
        step.duration_ms += duration
        step.error = reason or None
        if review:
            run.transition("AWAITING_APPROVAL")
        elif ok:
            run.transition("COMPLETED")
            run.completed += 1
            if run.completed < len(run.steps):
                run.status = "QUEUED"
        else:
            run.transition("FAILED")
        self.last_run[run.slot_id] = {"skill": run.goal.skill, "status": run.status}
        await self.save(run, "hitl.pending" if review else None)

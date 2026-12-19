"""分层决策只选动作类型，网关参数取自最新的视觉观测。"""

import asyncio
import math
import secrets
from dataclasses import asdict, replace
from functools import partial
from time import perf_counter

import cv2
import numpy as np

from ..artifacts import Artifacts
from ..clients.ark import ArkClient, Change, Page, Plan, Recovery
from ..clients.gateway import Busy
from ..models import ActionIntent, Image, Point, ScreenObservation, Slot, Tap, Verification
from ..vision.locator import TemplateLocator, VisionLocator
from .runner import SeeDecideActRunner, StaleFrame


def close_button(image: Image) -> Point | None:
    """只认白色叉号的橙色方形关闭键。多个候选时拒绝点击。"""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (5, 135, 135), (25, 255, 255))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    found = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (
            32 <= w <= 68
            and 32 <= h <= 68
            and abs(w - h) < 8
            and 18 < x < image.shape[1] - w - 18
            and 70 < y < 650
        ):
            continue
        roi = cv2.resize(image[y : y + h, x : x + w], (40, 40))
        white = np.all(roi > 185, axis=2)
        if (
            all(np.mean(np.diag(a)[10:30]) > 0.60 for a in (white, white[:, ::-1]))
            and mask[y : y + h, x : x + w].mean() > 130
        ):
            found.append((x + w / 2, y + h / 2))
    return found[0] if len(found) == 1 else None


def evidence(obs: ScreenObservation, kind: str) -> Image:
    if kind == "tap":
        return np.asarray(
            cv2.resize(obs.image[:78], (720, 156), interpolation=cv2.INTER_CUBIC), dtype=np.uint8
        )
    return obs.image


class PopupAppeared(RuntimeError):
    pass


class WeaverBrain:
    def __init__(
        self, runner: SeeDecideActRunner, ark: ArkClient, locator: VisionLocator | None = None
    ):
        if runner.cfg.busy_retries > 2:
            raise ValueError("忙时最多重试两次")
        self.io = runner
        self.ark = ark
        self.locator = locator or TemplateLocator()
        self.last: ScreenObservation | None = None
        self.out: Artifacts
        self.step = 0
        self.attempt = 0

    def state(self, name: str, **data: object) -> None:
        self.out.log("state", state=name, step=self.step, attempt=self.attempt, **data)

    async def look(self, slot: Slot, stage: str) -> ScreenObservation:
        obs = await self.io._look(slot, stage)
        self.last = obs
        if self.io.cfg.policy == "target_grid" and not close_button(obs.image):
            try:
                matches = await self.locator.locate(obs.image)
            except TimeoutError:
                self.out.log("locator_timeout", stage=stage)
                matches = None
            if matches and matches.elements:
                center = matches.elements[0].center
                if obs.target and math.dist(center, obs.target) <= 6:
                    obs = replace(obs, target=center)
        self.out.overlay("raw-" + stage, obs.image)
        self.out.log(
            "view",
            step=self.step,
            attempt=self.attempt,
            stage=stage,
            target=obs.target,
            cards=obs.cards,
            popup=close_button(obs.image),
        )
        return obs

    async def recover(self, reason: str, allowed: str) -> None:
        self.state("Recover", reason=reason, action=allowed)
        decision = await self.ark.ask(
            self.out,
            Recovery,
            f'故障 {reason}。安全恢复动作是 {allowed}，危险则 stop。返回 {{"action":"动作名"}}。',
        )
        if decision.action != allowed:
            raise RuntimeError("恢复动作不符合约束")

    async def act(
        self, slot: Slot, kind: str, expected: ScreenObservation, offset: int
    ) -> tuple[ScreenObservation, Point]:
        before = await self.look(slot, "before")
        popup = close_button(before.image)
        w, h = slot.screen_resolution
        intent: ActionIntent | None
        if kind == "close":
            old = close_button(expected.image)
            if not old or not popup or math.dist(old, popup) > 5:
                raise StaleFrame("关闭键变化")
            intent = Tap(
                phone_id=slot.slot_id,
                pixel_xy=(popup[0] * w / 360, popup[1] * h / 800),
                dwell_ms=self.io.cfg.tap_dwell_ms,
            )
        else:
            if popup:
                raise PopupAppeared
            if kind == "tap" and (
                not expected.target
                or not before.target
                or math.dist(before.target, expected.target) > 6
            ):
                raise StaleFrame("目标变化")
            intent = self.io.policy.decide(before, slot)
            if not intent or intent.type != kind:
                raise StaleFrame("动作不可用")
            if isinstance(intent, Tap) and offset:
                x, y = intent.pixel_xy
                intent = intent.model_copy(update={"pixel_xy": (x + offset * w / 360, y)})
        self.state("Act", kind=kind)
        start = perf_counter()
        landed = await self.io.execute_intent(slot, before, intent)
        self.out.log(
            "motion",
            step=self.step,
            kind=kind,
            ms=(perf_counter() - start) * 1000,
            canvas=[landed[0] * 360 / w, landed[1] * 800 / h],
        )
        return before, (landed[0] * 360 / w, landed[1] * 800 / h)

    async def verify(
        self, slot: Slot, kind: str, before: ScreenObservation, landed: Point
    ) -> Verification:
        self.state("Verify", kind=kind)
        after = await self.io._retry(lambda: self.look(slot, "after"))
        if kind == "close":
            button = close_button(before.image)
            local = Verification(
                bool(button and math.dist(button, landed) < 18 and not close_button(after.image)),
                "popup_closed",
            )
            signal = "橙色关闭键是否消失"
        else:
            check = self.io.policy.verify(before, after)
            if (
                kind == "tap"
                and isinstance(check, Verification)
                and check.signal == "unstable_target"
            ):
                # 画面不稳时先补拍，不能把看不清当成没有响应。
                self.out.log("recheck", step=self.step, reason=check.signal)
                after = await self.io._retry(lambda: self.look(slot, "after"))
                check = self.io.policy.verify(before, after)
                if isinstance(check, Verification) and check.signal == "unstable_target":
                    raise RuntimeError("补拍后仍无法核验")
            local = check if isinstance(check, Verification) else Verification(check, "policy")
            if kind == "tap" and before.target and math.dist(landed, before.target) > 30:
                local = Verification(False, "outside_target")
            signal = (
                "屏幕上方 taps 后面的计数数字是否变化，即使只变化一位也算变化"
                if kind == "tap"
                else "卡片是否上移"
            )
        reply = await self.ark.ask(
            self.out,
            Change,
            f'前后两张截图，判断{signal}。返回 {{"changed":布尔值}}。',
            evidence(before, kind),
            evidence(after, kind),
        )
        self.out.log("verified", **asdict(local), changed=reply.changed, kind=kind, step=self.step)
        if local.hit != reply.changed and local.signal != "outside_target":
            raise RuntimeError("本地与模型判断冲突，禁止重复执行")
        return local

    async def _step(self, kind: str) -> None:
        io = self.io
        closed = patched = force = False
        pending: ScreenObservation | None = None
        misses = busy = 0
        for self.attempt in range(1, 5):
            self.state("Observe")
            slot, updated = await io._retry(partial(io._survey, force))
            force = False
            if updated:
                self.state("Recover", reason="drift", action="calibrated")
                patched = True
            obs = await io._retry(partial(self.look, slot, "observe"))
            self.state("Decide", kind=kind)
            page = await self.ark.ask(
                self.out,
                Page,
                '识别屏幕，白色网格中心有浅色圆环（可无十字）是 target，卡片列表是 feed，带橙色关闭叉号的弹窗是 popup，其他 unknown。返回 {"page":"类别"}。',
                obs.image,
            )
            popup = close_button(obs.image)
            if popup or page.page == "popup":
                if closed or not popup or page.page != "popup":
                    raise RuntimeError("弹窗无法安全关闭")
                await self.recover("popup", "close")
                before, point = await io._retry(partial(self.act, slot, "close", obs, 0))
                if not await self.verify(slot, "close", before, point):
                    raise RuntimeError("弹窗仍在")
                closed = True
                continue
            if page.page != ("target" if kind == "tap" else "feed"):
                raise RuntimeError("页面与计划不符")
            if pending and io.policy.verify(pending, obs):
                self.out.log("late_change", step=self.step)
                raise RuntimeError("上次动作可能已生效，禁止重放")
            offset = 2 if misses and not patched else 0
            try:
                before, point = await self.act(slot, kind, obs, offset)
            except Busy:
                if busy >= io.cfg.busy_retries:
                    raise
                self.state("Recover", reason="busy", action="observe")
                await asyncio.sleep(io.cfg.backoff_ms * 2**busy / 1000)
                busy += 1
                continue
            except PopupAppeared:
                if closed:
                    raise
                self.state("Recover", reason="popup", action="observe")
                continue
            result = await self.verify(slot, kind, before, point)
            drift = kind == "tap" and io.cal.record_tap(slot.slot_id, result.hit)
            if result.hit:
                self.out.log("completed", step=self.step, kind=kind)
                return
            pending = None if result.signal == "outside_target" else before
            misses += 1
            if patched or misses >= 3:
                break
            force = drift or result.signal == "outside_target"
            await self.recover(result.signal, "calibrate" if force else "retry")
        raise RuntimeError("达到重试上限")

    async def _run(self, count: int) -> None:
        io = self.io
        io.cameras = await io._retry(lambda: io.gw.cameras(self.out.trace))
        self.state("Decide", goal=io.cfg.policy, count=count)
        plan = await self.ark.ask(
            self.out,
            Plan,
            f"把任务拆成 {count} 步。任务为"
            + ("逐次点击圆靶" if io.cfg.policy == "target_grid" else "逐次向上滑动卡片")
            + '。每步只能选 tap 或 swipe，返回 {"steps":["动作名",...]}。',
        )
        if plan.steps != ["tap" if io.cfg.policy == "target_grid" else "swipe"] * count:
            raise RuntimeError("计划与任务不符")
        for self.step, kind in enumerate(plan.steps, 1):
            self.attempt = 0
            await self._step(kind)

    async def run(self, count: int) -> bool:
        if not 1 <= count <= 8:
            raise ValueError("任务需要 1 到 8 步")
        self.last = None
        self.step = self.attempt = 0
        io = self.io
        self.out = io.out = Artifacts(io.cfg.artifacts, "tr_" + secrets.token_hex(12))
        self.out.log("start", slot=io.cfg.slot_id, policy=io.cfg.policy, count=count)
        start = perf_counter()
        success = False
        try:
            async with io.gw.monitor(self.out.trace):
                task = asyncio.create_task(self._run(count))
                stop = asyncio.create_task(io.gw.stopped.wait())
                try:
                    await asyncio.wait((task, stop), return_when=asyncio.FIRST_COMPLETED)
                    io.gw.check()
                    task.result()
                finally:
                    for job in (task, stop):
                        job.cancel()
                    await asyncio.gather(task, stop, return_exceptions=True)
            success = True
        except Exception as exc:
            self.state("Recover", action="stop", reason=type(exc).__name__)
            if self.last:
                self.out.overlay("stopped", self.last.image)
        finally:
            self.out.log("finish", success=success, ms=(perf_counter() - start) * 1000)
        return success

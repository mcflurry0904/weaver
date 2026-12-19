import asyncio
import secrets
from collections.abc import Awaitable, Callable
from typing import TypeVar

import numpy as np

from ..artifacts import Artifacts
from ..clients.camera import CameraClient, now_ms
from ..clients.gateway import Alarm, Busy, GatewayClient
from ..config import WeaverConfig
from ..models import Camera, Move, ScreenObservation, Slot, Tap
from ..policies.base import TaskPolicy
from ..policies.web_mock_feed import FeedPolicy
from ..policies.web_mock_target import TargetPolicy
from ..vision.analyzer import ScreenAnalyzer
from ..vision.calibrator import DriftCalibrator, UnsafeCalibration
from ..vision.geometry import project

T = TypeVar("T")


class StaleFrame(RuntimeError):
    pass


class SeeDecideActRunner:
    def __init__(
        self,
        config: WeaverConfig,
        gateway: GatewayClient,
        camera: CameraClient,
        policy: TaskPolicy | None = None,
    ):
        self.cfg = config
        self.gw = gateway
        self.camera = camera
        self.cal = DriftCalibrator(config)
        self.analyzer = ScreenAnalyzer(config)
        self.policy: TaskPolicy = policy or (
            TargetPolicy(config.hit_threshold, config.tap_dwell_ms)
            if config.policy == "target_grid"
            else FeedPolicy()
        )
        self.cameras: dict[str, Camera] = {}
        self.slots: dict[str, Slot] = {}
        self.out: Artifacts

    async def _retry(self, operation: Callable[[], Awaitable[T]]) -> T:
        # A retry starts with observation. Never wrap an already accepted action plus verification.
        for attempt in range(self.cfg.busy_retries + 1):
            self.gw.check()
            try:
                return await operation()
            except (Busy, StaleFrame) as exc:
                if attempt >= self.cfg.busy_retries:
                    raise
                self.out.log("backoff", attempt=attempt + 1, reason=str(exc))
                await asyncio.sleep(self.cfg.backoff_ms * 2**attempt / 1000)
        raise AssertionError("invalid retry budget")

    def _fresh(self, ts: int) -> None:
        if not self.camera.fresh(ts):
            raise StaleFrame(f"expired observation {ts}")

    async def _survey(self, force: bool = False) -> tuple[Slot, bool]:
        trace = self.out.trace
        status = await self.gw.status(trace)
        self.gw.check()
        if status["state"] == "busy":
            raise Busy("RACK_BUSY", trace, "rack occupied before survey")
        if status["state"] != "idle" or status["z_is_down"]:
            raise ValueError("unsafe initial rack state")
        slots = await self.gw.slots(trace)
        self.slots = slots
        slot = slots[self.cfg.slot_id]
        camera = self.cameras["overhead_sentry"]
        frame = await self.camera.wait(camera, now_ms(), trace)
        watcher = self.cal.watcher
        relevant = list(slots.values()) if self.cal.img_to_mm is None else [slot]
        if any(watcher.occluded(frame, s) for s in relevant):
            await self.gw.action(trace, Move(target_mm=self.cfg.park_mm))
            await asyncio.sleep(self.cfg.settle_ms / 1000)
            frame = await self.camera.wait(camera, now_ms(), trace)
        try:
            h = self.cal.initialize(frame, list(slots.values()))
            changes = watcher.update(frame, list(slots.values()), h)
            result = self.cal.measure(frame, slot)
        except UnsafeCalibration:
            self.out.overlay("rejected", frame.image)
            raise
        points = result.calibration.physical_mm
        self.out.overlay("sentry", frame.image, quad=project(np.linalg.inv(h), points))
        self.out.log(
            "CALIBRATION_DRIFT" if result.drifted else "survey",
            frame_id=frame.frame_id,
            delta_mm=result.center_shift_mm,
            yaw_deg=result.yaw_delta_deg,
            changes=changes,
        )
        if not (force or result.drifted):
            return slot, False
        if (await self.gw.slots(trace))[slot.slot_id] != slot:
            raise StaleFrame("slot changed during calibration")
        self._fresh(frame.timestamp_ms)
        updated = await self.cal.apply(self.gw, trace, slot, result)
        self.slots[slot.slot_id] = updated
        self.out.log("patched", slot=slot.slot_id, physical_mm=points)
        return updated, True

    async def _look(self, slot: Slot, stage: str) -> ScreenObservation:
        frame = await self.analyzer.capture(
            self.gw, self.camera, self.cameras["eye_in_hand"], slot, self.out.trace
        )
        obs = self.policy.observe(self.analyzer, frame, slot)
        self.out.overlay(stage, obs.image, target=obs.target, cards=obs.cards)
        self.out.log(
            "hand",
            stage=stage,
            frame_id=frame.frame_id,
            ts_frame=frame.timestamp_ms,
            gantry=frame.gantry_mm,
        )
        return obs

    async def _contact(self, slot: Slot) -> ScreenObservation | None:
        # Optional transient evidence during the tap dwell, after a settled hover.
        hand = self.cameras["eye_in_hand"]
        while True:
            frame = await self.camera.wait(hand, now_ms(), self.out.trace)
            if frame.z_down:
                await asyncio.sleep(self.cfg.settle_ms / 1000)
                frame = await self.camera.wait(hand, now_ms(), self.out.trace)
                if not frame.z_down:
                    return None
                return self.policy.observe(self.analyzer, frame, slot)

    async def _attempt(self, slot: Slot) -> tuple[ScreenObservation, bool, bool]:
        trace = self.out.trace
        before = await self._look(slot, "before")
        self._fresh(before.timestamp_ms)
        intent = self.policy.decide(before, slot)
        if intent is None:
            raise StaleFrame("no actionable target in settled view")
        if (await self.gw.slots(trace))[slot.slot_id] != slot:
            raise ValueError("slot changed, refusing stale intent")
        self.out.log("intent", intent=intent.model_dump(mode="json"))
        self._fresh(before.timestamp_ms)
        tap = isinstance(intent, Tap)
        contact = asyncio.create_task(self._contact(slot)) if tap and self.cfg.hand else None
        try:
            await self.gw.action(trace, intent)
        finally:
            if contact:
                contact.cancel()
                await asyncio.gather(contact, return_exceptions=True)
        evidence = False
        if contact and not contact.cancelled():
            if contact.exception() is not None:
                self.out.log("contact_unavailable", reason=str(contact.exception()))
            elif obs := contact.result():
                self.out.overlay("contact", obs.image, target=obs.target)
                evidence = self.policy.verify(before, obs)
        return before, tap, evidence

    async def _watch(self) -> None:
        h = self.cal.img_to_mm
        assert h is not None
        async for changes in self.cal.watcher.watch(
            self.camera,
            self.cameras["overhead_sentry"],
            list(self.slots.values()),
            h,
            self.out.trace,
        ):
            self.out.log("roi_changed", changes=changes)

    async def _business(self, slot: Slot) -> tuple[bool, bool]:
        watcher = asyncio.create_task(self._watch())
        try:
            before, tap, evidence = await self._retry(lambda: self._attempt(slot))
            after = await self._retry(lambda: self._look(slot, "after"))
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            if not watcher.cancelled() and watcher.exception():
                self.out.log("sentry_unavailable", reason=str(watcher.exception()))
        hit = self.policy.verify(before, after) or evidence
        self.out.log("verified", hit=hit, contact=evidence)
        if tap and self.cal.record_tap(slot.slot_id, hit):
            self.out.log("CALIBRATION_DRIFT", reason="repeated misses")
        return hit, tap

    async def _cycle(self, recalibrate: bool) -> bool:
        trace = self.out.trace
        self.cameras = await self._retry(lambda: self.gw.cameras(trace))
        slot, patched = await self._retry(lambda: self._survey(recalibrate))
        if recalibrate:
            return patched
        hit, tap = await self._business(slot)
        if not hit and tap and not patched:
            slot, patched = await self._retry(self._survey)
            if patched:
                self.out.log("retry_after_calibration")
                hit, _ = await self._business(slot)
        if patched and not hit:
            self.out.log("recovery_failed")
            self.cal.misses[slot.slot_id] = 0
        return hit

    async def _guarded(self, recalibrate: bool) -> bool:
        cycle = asyncio.create_task(self._cycle(recalibrate))
        stop = asyncio.create_task(self.gw.stopped.wait())
        try:
            await asyncio.wait((cycle, stop), return_when=asyncio.FIRST_COMPLETED)
            self.gw.check()
            return cycle.result()
        finally:
            for task in (cycle, stop):
                task.cancel()
            await asyncio.gather(cycle, stop, return_exceptions=True)

    async def run(self, count: int | None = None, *, recalibrate: bool = False) -> bool:
        self.out = Artifacts(self.cfg.artifacts, "tr_" + secrets.token_hex(12))
        try:
            async with self.gw.monitor(self.out.trace):
                i = 0
                while True:
                    self.out.log("start", slot=self.cfg.slot_id, policy=self.cfg.policy)
                    hit = await self._guarded(recalibrate)
                    self.out.log("finish", success=hit)
                    i += 1
                    if recalibrate or (count is not None and i >= count):
                        return hit
                    if not hit and self.cal.misses.get(self.cfg.slot_id, 0) == 0:
                        return False
                    try:
                        await asyncio.wait_for(self.gw.stopped.wait(), 1 / self.cfg.sentry_hz)
                        self.gw.check()
                    except TimeoutError:
                        pass
                    self.out = Artifacts(self.cfg.artifacts, "tr_" + secrets.token_hex(12))
        except Alarm as exc:
            self.out.log("alarm", alarm_trace_id=exc.trace_id, reason=str(exc))
            raise
        except Exception as exc:
            self.out.log("error", reason=str(exc))
            raise

    async def run_once(self) -> bool:
        return await self.run(1)

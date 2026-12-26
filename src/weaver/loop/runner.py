import asyncio
import math
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import TypeVar

import numpy as np

from ..artifacts import Artifacts
from ..clients.camera import CameraClient, now_ms
from ..clients.gateway import Alarm, Busy, GatewayClient
from ..config import WeaverConfig
from ..models import ActionIntent, Camera, Move, Point, ScreenObservation, Slot, Tap, Verification
from ..policies.base import TaskPolicy
from ..policies.web_mock_feed import FeedPolicy
from ..policies.web_mock_target import TargetPolicy
from ..vision.analyzer import ScreenAnalyzer
from ..vision.calibrator import DriftCalibrator, OrientationAnomaly, UnsafeCalibration
from ..vision.geometry import check_touch, homography, project

T = TypeVar("T")


class StaleFrame(RuntimeError):
    pass


class DriftDetected(RuntimeError):
    """Return the window to the rack before taking a calibration grant."""


class SeeDecideActRunner:
    def __init__(
        self,
        config: WeaverConfig,
        gateway: GatewayClient,
        camera: CameraClient,
        policy: TaskPolicy | None = None,
        calibrator: DriftCalibrator | None = None,
    ):
        self.cfg = config
        self.gw = gateway
        self.camera = camera
        self.cal = calibrator or DriftCalibrator(config)
        self.analyzer = ScreenAnalyzer(config)
        self.policy: TaskPolicy = policy or (
            TargetPolicy(config.hit_threshold, config.tap_dwell_ms)
            if config.policy == "target_grid"
            else FeedPolicy()
        )
        self.cameras: dict[str, Camera] = {}
        self.slots: dict[str, Slot] = {}
        self.out: Artifacts
        self.on_change: Callable[[dict[str, float]], None] | None = None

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
        relevant = list(slots.values()) if not self.cal.ready else [slot]
        if any(watcher.occluded(frame, s) for s in relevant):
            await self.gw.action(trace, Move(target_mm=watcher.park_point(relevant)))
            await asyncio.sleep(self.cfg.settle_ms / 1000)
            frame = await self.camera.wait(camera, now_ms(), trace)
        try:
            h = self.cal.initialize(frame, list(slots.values()))
            changes = watcher.update(frame, list(slots.values()), h)
            result = self.cal.measure(frame, slot)
        except UnsafeCalibration as exc:
            if isinstance(exc, OrientationAnomaly):
                self.out.log(
                    exc.code,
                    slot=exc.slot_id,
                    frame_id=frame.frame_id,
                    max_auto_yaw_deg=self.cfg.max_auto_yaw_deg,
                    reason=str(exc),
                )
            self.out.overlay("rejected", frame.image)
            raise
        points = result.calibration.physical_mm
        if self.on_change:
            self.on_change(changes)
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
        if self.on_change and not force:
            raise DriftDetected(slot.slot_id)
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

    async def _attempt(self, slot: Slot) -> tuple[ScreenObservation, ActionIntent, Point]:
        before = await self._look(slot, "before")
        self._fresh(before.timestamp_ms)
        intent = self.policy.decide(before, slot)
        if intent is None:
            raise StaleFrame("no actionable target in settled view")
        return before, intent, await self.execute_intent(slot, before, intent)

    async def execute_intent(
        self, slot: Slot, before: ScreenObservation, intent: ActionIntent
    ) -> Point:
        trace = self.out.trace
        if (await self.gw.slots(trace))[slot.slot_id] != slot:
            raise ValueError("slot changed, refusing stale intent")
        if not isinstance(intent, Move):
            check_touch(slot, intent)
        self.out.log("intent", intent=intent.model_dump(mode="json"))
        self._fresh(before.timestamp_ms)
        result = await self.gw.action(trace, intent)
        final = result["execution"]["final_gantry_mm"]
        cal = slot.calibration_points
        uv = project(homography(cal.physical_mm, cal.pixel), [final])[0]
        self.out.log("executed", final_mm=final, final_px=uv.tolist(), z_is_down=False)
        return float(uv[0]), float(uv[1])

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
            if self.on_change:
                self.on_change(changes)

    async def _business(self, slot: Slot) -> tuple[bool, bool]:
        watcher = asyncio.create_task(self._watch())
        try:
            before, intent, landed = await self._retry(lambda: self._attempt(slot))
            after = await self._retry(lambda: self._look(slot, "after"))
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            if not watcher.cancelled() and watcher.exception():
                self.out.log("sentry_unavailable", reason=str(watcher.exception()))
        tap = isinstance(intent, Tap)
        verification = self.policy.verify(before, after)
        if isinstance(verification, bool):
            verification = Verification(verification, "policy")
        # web_mock counts every lift, including taps outside the ring. Check the
        # gateway-reported endpoint independently against the observed target.
        canvas_point = before.from_screen(slot, landed)
        if tap and verification.hit and verification.signal == "tap_counter" and before.target:
            if math.dist(canvas_point, before.target) > 30:
                verification = Verification(
                    False, "outside_target", verification.roi, verification.changed_pixels
                )
        hit = verification.hit
        self.out.comparison(before, after, intent, verification, canvas_point)
        self.out.log("verified", **asdict(verification))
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

    async def run_managed(self, trace: str, recalibrate: bool) -> bool:
        """Use the runtime's persistent alarm subscription and supplied trace."""
        self.out = Artifacts(self.cfg.artifacts, trace)
        self.out.log("start", slot=self.cfg.slot_id, policy=self.cfg.policy)
        success = await self._guarded(recalibrate)
        self.out.log("finish", success=success)
        return success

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

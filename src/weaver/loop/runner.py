import asyncio
import math
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from ..macros.review import Review

import numpy as np

from ..artifacts import Artifacts
from ..clients.camera import CameraClient, now_ms
from ..clients.gateway import Alarm, Busy, GatewayClient
from ..config import WeaverConfig
from ..models import (
    ActionIntent,
    Camera,
    Move,
    Options,
    Point,
    ScreenObservation,
    Slot,
    Swipe,
    Tap,
    Verification,
)
from ..policies.base import TaskPolicy
from ..policies.web_mock_feed import FeedPolicy
from ..policies.web_mock_target import TargetPolicy
from ..vision.analyzer import ScreenAnalyzer
from ..vision.calibrator import DriftCalibrator, OrientationAnomaly, UnsafeCalibration
from ..vision.geometry import canvas_size, check_touch, homography, project, rectangle, rectify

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
        self.review: Review | None = None
        self.on_change: Callable[[dict[str, float]], None] | None = None
        self._survey_slot: Slot | None = None
        self._last_survey_mono: float | None = None

    def invalidate_survey(self) -> None:
        self._survey_slot = None
        self._last_survey_mono = None

    async def _retry(self, operation: Callable[[], Awaitable[T]], *, start_attempt: int = 0) -> T:
        # A retry starts with observation. Never wrap an already accepted action plus verification.
        for attempt in range(start_attempt, self.cfg.busy_retries + 1):
            self.gw.check()
            try:
                return await operation()
            except (Busy, StaleFrame) as exc:
                self.invalidate_survey()
                if attempt >= self.cfg.busy_retries:
                    raise
                self.out.log("backoff", attempt=attempt + 1, reason=str(exc))
                await asyncio.sleep(self.cfg.backoff_ms * 2**attempt / 1000)
        raise AssertionError("invalid retry budget")

    def _fresh(self, ts: int, *, max_age_ms: int | None = None) -> None:
        if self.camera.fresh(ts):
            return
        if max_age_ms is not None:
            limit = max(self.cfg.max_age_ms, max_age_ms)
            if -50 <= now_ms() - ts <= limit:
                return
        raise StaleFrame(f"expired observation {ts}")

    def _action_options(self) -> Options | None:
        profile = self.cfg.scheduler.motion_profile
        return Options(profile=profile) if profile else None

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
        watcher = self.cal.watcher
        all_slots = list(slots.values())
        relevant = all_slots if not self.cal.ready else [slot]
        near = self.analyzer.hover(slot) if self.cal.ready else None
        gantry_raw = status.get("gantry_mm")
        if isinstance(gantry_raw, list | tuple) and len(gantry_raw) >= 2:
            g_pt: Point = (float(gantry_raw[0]), float(gantry_raw[1]))
            if any(watcher.occluded_at(g_pt, s) for s in relevant):
                await self.gw.action(
                    trace,
                    Move(target_mm=watcher.park_point(all_slots, near_mm=near, from_mm=g_pt)),
                    options=self._action_options(),
                )
                await asyncio.sleep(self.cfg.settle_ms / 1000)
        frame = await self.camera.wait(camera, now_ms(), trace)
        if any(watcher.occluded(frame, s) for s in relevant):
            watcher.update(frame, all_slots, self.cal.img_to_mm)
            await self.gw.action(
                trace,
                Move(
                    target_mm=watcher.park_point(all_slots, near_mm=near, from_mm=frame.gantry_mm)
                ),
                options=self._action_options(),
            )
            await asyncio.sleep(self.cfg.settle_ms / 1000)
            frame = await self.camera.wait(camera, now_ms(), trace)
        try:
            h = self.cal.initialize(frame, all_slots)
            result = self.cal.measure(frame, slot)
            watcher.readings[slot.slot_id] = result
        except UnsafeCalibration as exc:
            watcher.readings.pop(slot.slot_id, None)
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
        finally:
            changes = watcher.update(frame, all_slots, self.cal.img_to_mm)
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
        size = canvas_size(slot.screen_resolution, 360)
        crop = rectify(frame.image, project(np.linalg.inv(h), points), size)
        self.out.overlay("observe", crop)
        self.out.overlay("preview", crop, quad=rectangle(size))
        if self.review:
            self.review.calibration(self.out, result.calibration)
        updated = await self.cal.apply(self.gw, trace, slot, result)
        watcher.readings.pop(slot.slot_id, None)
        self.slots[slot.slot_id] = updated
        self.out.log("patched", slot=slot.slot_id, physical_mm=points)
        return updated, True

    async def _look(self, slot: Slot, stage: str) -> ScreenObservation:
        frame = await self.analyzer.capture(
            self.gw, self.camera, self.cameras["eye_in_hand"], slot, self.out.trace
        )
        obs = self.policy.observe(self.analyzer, frame, slot)
        self.out.overlay(stage, obs.image)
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
        decide_async = getattr(self.policy, "decide_async", None)
        if callable(decide_async):
            intent = await decide_async(before, slot)
        else:
            intent = self.policy.decide(before, slot)
        if self.review:
            intent = self.review.plan(self.out, slot, before, intent)
        elif isinstance(intent, Tap | Swipe):
            self.out.preview(before, slot, intent)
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
        if self.review:
            # 核对槽位期间审批策略可能收紧，发给网关之前按最新策略复核。
            self.review.check(intent.model_dump(mode="json"), self.review.risk)
        self.out.log("intent", intent=intent.model_dump(mode="json"))
        policy_ttl = getattr(self.policy, "intent_max_age_ms", None)
        if policy_ttl is None:
            self._fresh(before.timestamp_ms)
        else:
            self._fresh(before.timestamp_ms, max_age_ms=policy_ttl)
        result = await self.gw.action(trace, intent, options=self._action_options())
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

    def _can_reuse_survey(self, recalibrate: bool, same_slot: bool) -> bool:
        return (
            not recalibrate
            and same_slot
            and self.cfg.sentry_recheck_ttl_sec > 0
            and self.cal.ready
            and self.cal.img_to_mm is not None
            and self._survey_slot is not None
            and self._last_survey_mono is not None
            and (time.monotonic() - self._last_survey_mono) <= self.cfg.sentry_recheck_ttl_sec
            and self.cal.misses.get(self.cfg.slot_id, 0) == 0
        )

    async def _fast_slot_check(self) -> Slot | None:
        trace = self.out.trace
        status = await self.gw.status(trace)
        self.gw.check()
        if status["state"] == "busy":
            raise Busy("RACK_BUSY", trace, "rack occupied before fast cycle")
        if status["state"] != "idle" or status["z_is_down"]:
            raise ValueError("unsafe initial rack state")
        slots = await self.gw.slots(trace)
        self.slots = slots
        slot = slots[self.cfg.slot_id]
        if slot != self._survey_slot:
            self.invalidate_survey()
            return None
        return slot

    async def _business(
        self, slot: Slot, *, abort_on_attempt_retry: bool = False
    ) -> tuple[bool, bool]:
        watcher = asyncio.create_task(self._watch())
        try:
            if abort_on_attempt_retry:
                before, intent, landed = await self._attempt(slot)
            else:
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

    async def _cycle(self, recalibrate: bool, *, same_slot: bool = False) -> bool:
        trace = self.out.trace
        if not self.cameras:
            self.cameras = await self._retry(lambda: self.gw.cameras(trace))
        slot: Slot | None = None
        surveyed = False
        patched = False
        backoff_used = False
        if self._can_reuse_survey(recalibrate, same_slot):
            try:
                slot = await self._fast_slot_check()
            except (Busy, StaleFrame) as exc:
                self.invalidate_survey()
                if self.cfg.busy_retries < 1:
                    raise
                self.out.log("backoff", attempt=1, reason=str(exc))
                await asyncio.sleep(self.cfg.backoff_ms / 1000)
                backoff_used = True
            if slot is not None and self._last_survey_mono is not None:
                self.out.log(
                    "survey_skipped",
                    slot=slot.slot_id,
                    age_s=round(time.monotonic() - self._last_survey_mono, 3),
                    ttl_s=self.cfg.sentry_recheck_ttl_sec,
                )
        if slot is None:
            slot, patched = await self._retry(
                lambda: self._survey(recalibrate),
                start_attempt=1 if backoff_used else 0,
            )
            surveyed = True
            if recalibrate:
                self.invalidate_survey()
                return patched
            self._survey_slot = slot
            self._last_survey_mono = time.monotonic()
        if not surveyed:
            try:
                hit, tap = await self._business(slot, abort_on_attempt_retry=True)
            except (Busy, StaleFrame) as exc:
                self.invalidate_survey()
                if self.cfg.busy_retries < 1:
                    raise
                self.out.log("backoff", attempt=1, reason=str(exc))
                await asyncio.sleep(self.cfg.backoff_ms / 1000)
                slot, patched = await self._retry(lambda: self._survey(False), start_attempt=1)
                surveyed = True
                self._survey_slot = slot
                self._last_survey_mono = time.monotonic()
                hit, tap = await self._business(slot)
        else:
            hit, tap = await self._business(slot)
        if not hit:
            self.invalidate_survey()
            if (tap or not surveyed) and not patched:
                slot, patched = await self._retry(self._survey)
                if patched:
                    self.out.log("retry_after_calibration")
                    hit, _ = await self._business(slot)
                    if hit:
                        self._survey_slot = slot
                        self._last_survey_mono = time.monotonic()
                    else:
                        self.invalidate_survey()
        if patched and not hit:
            self.out.log("recovery_failed")
            self.cal.misses[slot.slot_id] = 0
            self.invalidate_survey()
        return hit

    async def _guarded(self, recalibrate: bool, *, same_slot: bool = False) -> bool:
        cycle = asyncio.create_task(self._cycle(recalibrate, same_slot=same_slot))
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
        prev_active = self.cal.active_slot_id
        self.cal.active_slot_id = self.cfg.slot_id
        allow_same = prev_active == self.cfg.slot_id and not recalibrate
        self.out = Artifacts(self.cfg.artifacts, trace)
        self.out.log("start", slot=self.cfg.slot_id, policy=self.cfg.policy)
        try:
            success = await self._guarded(recalibrate, same_slot=allow_same)
        except Exception:
            self.invalidate_survey()
            raise
        self.out.log("finish", success=success)
        return success

    async def run(self, count: int | None = None, *, recalibrate: bool = False) -> bool:
        self.invalidate_survey()
        self.out = Artifacts(self.cfg.artifacts, "tr_" + secrets.token_hex(12))
        try:
            async with self.gw.monitor(self.out.trace):
                i = 0
                while True:
                    same_slot = i > 0 and self.cal.active_slot_id == self.cfg.slot_id
                    self.cal.active_slot_id = self.cfg.slot_id
                    self.out.log("start", slot=self.cfg.slot_id, policy=self.cfg.policy)
                    hit = await self._guarded(recalibrate, same_slot=same_slot)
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
            self.invalidate_survey()
            self.out.log("alarm", alarm_trace_id=exc.trace_id, reason=str(exc))
            raise
        except Exception as exc:
            self.invalidate_survey()
            self.out.log("error", reason=str(exc))
            raise

    async def run_once(self) -> bool:
        return await self.run(1)

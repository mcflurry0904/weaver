"""俯视图只取自网关公告的相机。观察不会提交标定或触发点击。"""

import asyncio
import logging
import math
import time
from collections import deque
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import cv2
import httpx
import numpy as np

from ..clients.camera import CameraClient, now_ms
from ..clients.gateway import Alarm, Busy
from ..macros.engine import Conflict
from ..models import CameraFrame, DriftResult, Move, Size, Slot
from ..scheduler.arbiter import Priority, RackArbiter, Work, trace_id
from ..vision.calibrator import DriftCalibrator, UnsafeCalibration, screen_passes
from ..vision.geometry import Matrix, canvas_size, project, rectify

if TYPE_CHECKING:
    from .orchestrator import MultiSlotOrchestrator

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Panorama:
    frame_id: int
    ts_ms: int
    jpeg: bytes
    metadata: dict[str, Any]
    sizes: dict[str, Size]

    def crop(self, key: str) -> bytes | None:
        for slot in self.metadata["slots"]:
            if slot["slot_id"] == key and slot["quad_px"]:
                image = cv2.imdecode(np.frombuffer(self.jpeg, np.uint8), cv2.IMREAD_COLOR)
                if image is None:
                    return None
                roi = rectify(
                    np.asarray(image, dtype=np.uint8),
                    slot["quad_px"],
                    canvas_size(self.sizes[key], 240),
                )
                return cv2.imencode(".jpg", roi)[1].tobytes()
        return None


def measure_table(
    cal: DriftCalibrator, frame: CameraFrame, slots: list[Slot]
) -> tuple[Matrix | None, dict[str, DriftResult]]:
    """同一张图只提取一次轮廓。遮挡、方向异常或无法辨认时保留空值。"""
    try:
        matrix = cal.initialize(frame, slots)
    except UnsafeCalibration:
        return None, {}
    measurements = {}
    passes = list(screen_passes(frame.image))
    for slot in slots:
        try:
            measurements[slot.slot_id] = cal.measure(frame, slot, passes=passes)
        except UnsafeCalibration:
            continue
    return matrix, measurements


class SentryMonitor:
    def __init__(self, rt: "MultiSlotOrchestrator"):
        self.rt = rt
        self.camera = CameraClient(rt.cfg, rt.http)
        self.interval = 1.0 / rt.cfg.sentry_hz
        self.last_event = -math.inf
        self.timestamps: deque[int] = deque(maxlen=8)
        # 保存短暂的取图窗口，防止 SSE 与取图请求之间换帧导致四角错位。
        self.views: deque[Panorama] = deque(maxlen=4)
        self.mjpeg_url: str | None = None
        rt.watcher.on_frame = self.capture

    async def overhead_mjpeg_url(self) -> str | None:
        if self.mjpeg_url:
            return self.mjpeg_url
        if not self.rt.connected:
            return None
        try:
            cameras = await self.rt.gw.cameras(trace_id())
            cam = cameras.get("overhead_sentry")
            if cam and cam.mjpeg_url:
                self.mjpeg_url = cam.mjpeg_url
                return cam.mjpeg_url
        except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TimeoutError):
            return None
        return None

    def get(self, frame_id: int | None = None) -> Panorama | None:
        return next((v for v in reversed(self.views) if frame_id in (None, v.frame_id)), None)

    def state(self) -> dict[str, Any]:
        view = self.get()
        if view is None:
            return dict(
                online=False,
                frame_id=None,
                ts_ms=None,
                width=0,
                height=0,
                fps=0,
                gantry_mm=None,
                gantry_px=None,
                beam=None,
                slots=[],
            )
        online = self.rt.connected and now_ms() - view.ts_ms < 6000
        times = self.timestamps
        fps = 1000 * (len(times) - 1) / (times[-1] - times[0]) if online and len(times) > 1 else 0
        slots = []
        for item in view.metadata["slots"]:
            fsm = self.rt.slots.get(item["slot_id"])
            if fsm is not None:
                data = fsm.data
                slots.append(item | {"state": data.state, "drift": item["drift"] or data.drift})
        return view.metadata | dict(
            online=online,
            frame_id=view.frame_id,
            ts_ms=view.ts_ms,
            fps=round(fps, 2),
            slots=slots,
        )

    def capture(
        self, frame: CameraFrame, slots: list[Slot], matrix: Matrix | None, force: bool
    ) -> None:
        ts = frame.timestamp_ms
        if self.timestamps:
            if ts <= self.timestamps[-1]:
                return
            if ts - self.timestamps[-1] > 2500:
                self.timestamps.clear()
        watcher = self.rt.watcher
        inverse = np.linalg.inv(matrix) if matrix is not None else None
        band = watcher.beam_band(frame.gantry_mm)
        entries = []
        for slot in slots:
            key = slot.slot_id
            covered = watcher.occluded(frame, slot)
            score = None if covered else watcher.scores.get(key)
            result = watcher.readings.get(key)
            entries.append(
                dict(
                    slot_id=key,
                    quad_px=project(inverse, slot.calibration_points.physical_mm).tolist()
                    if inverse is not None
                    else [],
                    occluded=covered,
                    diff_score=score,
                    changed=score is not None and score >= self.rt.cfg.diff_threshold,
                    delta_mm=result.center_shift_mm if result else None,
                    yaw_deg=result.yaw_delta_deg if result else None,
                    drift=result.drifted if result else False,
                )
            )
        metadata = dict(
            width=frame.image.shape[1],
            height=frame.image.shape[0],
            gantry_mm=frame.gantry_mm,
            gantry_px=project(inverse, [frame.gantry_mm])[0].tolist()
            if inverse is not None
            else None,
            beam=dict(
                quad_mm=band, quad_px=project(inverse, band).tolist() if inverse is not None else []
            ),
            slots=entries,
        )
        self.views.append(
            Panorama(
                frame.frame_id,
                ts,
                frame.jpeg or cv2.imencode(".jpg", frame.image)[1].tobytes(),
                metadata,
                {s.slot_id: s.screen_resolution for s in slots},
            )
        )
        self.timestamps.append(ts)
        now = time.monotonic()
        if force or now - self.last_event >= self.interval:
            self.last_event = now
            self.rt.hub.emit("sentry.updated", None, self.state())

    async def _observe(self, trace: str, slots: list[Slot], *, sweep: bool) -> None:
        rt = self.rt
        camera = (await rt.gw.cameras(trace))["overhead_sentry"]
        if camera.mjpeg_url:
            self.mjpeg_url = camera.mjpeg_url
        frame = await self.camera.wait(camera, now_ms(), trace)
        if sweep and (
            frame.z_down
            or math.dist(frame.gantry_mm, rt.cfg.park_mm) > 1
            or any(rt.watcher.occluded(frame, s) for s in slots)
        ):
            rt.watcher.update(frame, slots, rt.calibrator.img_to_mm)
            raise Conflict("哨兵帧未确认龙门已归位且视野无遮挡")
        # 观测用独立的标定副本，后台计算不能改变动作窗口的几何参考。
        cal = copy(rt.calibrator)
        cal.misses = cal.misses.copy()
        matrix, measured = await asyncio.to_thread(measure_table, cal, frame, slots)
        if not sweep and (
            rt.current or (self.timestamps and frame.timestamp_ms <= self.timestamps[-1])
        ):
            return
        if sweep:
            rt.gw.check()
            if not rt.ready:
                raise Conflict("巡检已中断")
        for slot in slots:
            if not rt.watcher.occluded(frame, slot):
                rt.watcher.readings.pop(slot.slot_id, None)
        rt.watcher.readings.update(measured)
        rt.watcher.update(frame, slots, matrix, reset=sweep and matrix is not None)
        if sweep and matrix is None:
            raise Conflict("未能从台面图建立可信的标定映射")

    async def poll(self) -> None:
        """手眼工作时复用编排器的哨兵帧，空闲和软暂停期间仍可观察。"""
        rt = self.rt
        stale = False
        while True:
            await asyncio.sleep(self.interval)
            if self.timestamps and (not rt.connected or now_ms() - self.timestamps[-1] >= 6000):
                if not stale:
                    rt.hub.emit("sentry.updated", None, self.state())
                stale = True
            else:
                stale = False
            if not rt.connected or rt.current or rt.gw.stopped.is_set() or not rt.geometry:
                continue
            if self.timestamps and now_ms() - self.timestamps[-1] < 1000 * self.interval:
                continue
            try:
                await self._observe(trace_id(), list(rt.geometry.values()), sweep=False)
            except Alarm as exc:
                rt.alarm(exc)
            except (
                httpx.HTTPError,
                RuntimeError,
                ValueError,
                KeyError,
                TimeoutError,
                cv2.error,
            ) as exc:
                logger.warning("高空哨兵暂时不可用：%s", exc)

    async def sweep(self) -> dict[str, Any]:
        rt = self.rt
        if not rt.ready or rt.switching:
            raise Conflict("机柜暂停、未就绪或正在切换魔法布")
        generation = rt.breaker.generation
        # 共享同柜的执行锁和优先级，独立入口不会取走普通任务。
        arb = RackArbiter(rt.rack)
        arb.submit(Work("", Priority.HIGH, "sweep", source="sentry"))
        async with asyncio.timeout(30) as timer, arb.window() as work:
            timer.reschedule(None)
            if not rt.ready or rt.switching or rt.breaker.generation != generation:
                raise Conflict("巡检等待期间机柜已暂停、告警或正在切换魔法布")
            rt.current = work
            rt.invalidate_surveys()
            rt.broadcast()
            trace = work.trace
            try:
                await rt.store.log(
                    rt.rack, None, trace, "sentry.sweep", priority=work.priority.name
                )
                status = await rt.gw.status(trace)
                rt.gw.check()
                if status["state"] != "idle" or status["z_is_down"]:
                    raise Conflict("机柜忙碌或未抬笔")
                slots = await rt.gw.slots(trace)
                if not slots or slots.keys() != rt.slots.keys():
                    raise Conflict("机位清单已改变，请重新连接网关")
                park = rt.cfg.park_mm
                if any(rt.watcher.occluded_at(park, s) for s in slots.values()):
                    raise Conflict("配置的停靠点会遮挡机位，请检查 park_mm")
                result = await rt.gw.action(trace, Move(target_mm=park))
                rt.update_gantry(result["execution"])
                await asyncio.sleep(rt.cfg.settle_ms / 1000)
                await self._observe(trace, list(slots.values()), sweep=True)
                rt.geometry = slots
                state = self.state()
                await rt.store.log(rt.rack, None, trace, "sentry.swept", frame_id=state["frame_id"])
                return state | dict(trace_id=trace)
            except Alarm as exc:
                rt.alarm(exc)
                raise Conflict("巡检遇到网关告警") from exc
            except Busy as exc:
                raise Conflict("机柜忙碌，未执行巡检") from exc
            finally:
                rt.current = None
                rt.broadcast()

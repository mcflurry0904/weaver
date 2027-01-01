"""共享上游相机视频流 Hub：每路相机最多保持一条上游连接，按订阅者丢旧帧分发。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Literal

import cv2
import httpx
import numpy as np

from ..scheduler.arbiter import trace_id
from ..vision.geometry import canvas_size, rectify

if TYPE_CHECKING:
    from .orchestrator import MultiSlotOrchestrator

logger = logging.getLogger(__name__)

VideoRole = Literal["overhead_sentry", "eye_in_hand"]
VideoItem = bytes | dict[str, Any]


def crop_slot_jpeg(
    jpeg_bytes: bytes, quad_px: list[list[float]], size: tuple[int, int]
) -> bytes | None:
    """从俯视帧透视拉正裁切出清晰单槽 JPEG。"""
    image = cv2.imdecode(np.frombuffer(jpeg_bytes, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return None
    roi = rectify(
        np.asarray(image, dtype=np.uint8),
        quad_px,
        canvas_size(size, 360),
    )
    ok, encoded = cv2.imencode(".jpg", roi, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return encoded.tobytes() if ok else None


async def iter_mjpeg_frames(http: httpx.AsyncClient, url: str) -> AsyncIterator[bytes]:
    """从上游 multipart/x-mixed-replace MJPEG 流提取完整 JPEG 帧。"""
    buf = bytearray()
    async with http.stream(
        "GET",
        url,
        timeout=httpx.Timeout(connect=3.0, read=12.0, write=3.0, pool=3.0),
    ) as resp:
        resp.raise_for_status()
        async for chunk in resp.aiter_bytes(chunk_size=16384):
            buf.extend(chunk)
            while True:
                start = buf.find(b"\xff\xd8")
                if start < 0:
                    if len(buf) > 4:
                        del buf[:-2]
                    break
                if start > 0:
                    del buf[:start]
                end = buf.find(b"\xff\xd9", 2)
                if end < 0:
                    if len(buf) > 6 * 1024 * 1024:
                        buf.clear()
                    break
                frame = bytes(buf[: end + 2])
                del buf[: end + 2]
                yield frame


def _put_latest(queue: asyncio.Queue[VideoItem], item: VideoItem) -> None:
    if queue.full():
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(item)


class VideoHub:
    """按相机角色复用单条上游 MJPEG 连接，避免浏览器多连接耗尽 HTTP/1.1 池。"""

    def __init__(self, rt: MultiSlotOrchestrator) -> None:
        self.rt = rt
        self._urls: dict[VideoRole, str] = {}
        self._latest: dict[VideoRole, bytes] = {}
        self._status: dict[VideoRole, dict[str, Any]] = {}
        self._subscribers: dict[VideoRole, set[asyncio.Queue[VideoItem]]] = {
            "overhead_sentry": set(),
            "eye_in_hand": set(),
        }
        self._tasks: dict[VideoRole, asyncio.Task[None]] = {}
        self._closed = False

    def _broadcast(self, role: VideoRole, item: VideoItem) -> None:
        if isinstance(item, bytes):
            self._latest[role] = item
        else:
            self._status[role] = item
        for q in list(self._subscribers[role]):
            _put_latest(q, item)

    async def resolve_url(self, role: VideoRole) -> str | None:
        if role == "overhead_sentry" and self.rt.sentry.mjpeg_url:
            self._urls[role] = self.rt.sentry.mjpeg_url
            return self.rt.sentry.mjpeg_url
        if cached := self._urls.get(role):
            return cached
        if not self.rt.connected:
            return None
        try:
            cameras = await self.rt.gw.cameras(trace_id())
            cam = cameras.get(role)
            if cam and cam.mjpeg_url and cam.mjpeg_url.startswith(("http://", "https://")):
                self._urls[role] = cam.mjpeg_url
                if role == "overhead_sentry":
                    self.rt.sentry.mjpeg_url = cam.mjpeg_url
                return cam.mjpeg_url
        except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TimeoutError):
            return None
        return None

    async def _run_reader(self, role: VideoRole) -> None:
        backoff = 0.5
        idle_since: float | None = None
        last_cached_id: int | None = None
        loop = asyncio.get_running_loop()
        try:
            while not self._closed:
                if not self._subscribers[role]:
                    if idle_since is None:
                        idle_since = loop.time()
                    elif loop.time() - idle_since >= 2.0:
                        return
                    await asyncio.sleep(0.2)
                    continue
                idle_since = None

                url = await self.resolve_url(role)
                if url:
                    try:
                        async with httpx.AsyncClient(trust_env=False) as client:
                            got_frame = False
                            async for raw in iter_mjpeg_frames(client, url):
                                if self._closed or not self._subscribers[role]:
                                    break
                                if not got_frame:
                                    got_frame = True
                                    backoff = 0.5
                                self._broadcast(role, raw)
                            if not got_frame:
                                self._urls.pop(role, None)
                        if not self._subscribers[role]:
                            continue
                        self._broadcast(
                            role,
                            {
                                "type": "status",
                                "state": "reconnecting",
                                "reason": "视频流中断，正在重连…",
                            },
                        )
                    except asyncio.CancelledError:
                        raise
                    except (httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
                        logger.debug("video reader %s interrupted: %s", role, exc)
                        self._urls.pop(role, None)
                        if role == "overhead_sentry":
                            # 上游 MJPEG 暂不可用时平滑回退到哨兵缓存帧。
                            view = self.rt.sentry.get()
                            if view is not None and view.frame_id != last_cached_id:
                                last_cached_id = view.frame_id
                                self._broadcast(role, view.jpeg)
                            else:
                                self._broadcast(
                                    role,
                                    {
                                        "type": "status",
                                        "state": "reconnecting",
                                        "reason": "视频流中断，正在重连…",
                                    },
                                )
                        else:
                            self._broadcast(
                                role,
                                {
                                    "type": "status",
                                    "state": "offline",
                                    "reason": "相机离线，等待恢复…",
                                },
                            )
                else:
                    if role == "overhead_sentry":
                        view = self.rt.sentry.get()
                        if view is not None and view.frame_id != last_cached_id:
                            last_cached_id = view.frame_id
                            self._broadcast(role, view.jpeg)
                        elif view is None:
                            self._broadcast(
                                role,
                                {
                                    "type": "status",
                                    "state": "offline",
                                    "reason": "等待高空哨兵上线…",
                                },
                            )
                    else:
                        self._broadcast(
                            role,
                            {
                                "type": "status",
                                "state": "offline",
                                "reason": "相机离线，等待恢复…",
                            },
                        )

                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 2.0)
        finally:
            self._tasks.pop(role, None)

    def _ensure_reader(self, role: VideoRole) -> None:
        task = self._tasks.get(role)
        if task is None or task.done():
            self._tasks[role] = asyncio.create_task(self._run_reader(role))

    async def subscribe(self, role: VideoRole) -> AsyncIterator[VideoItem]:
        queue: asyncio.Queue[VideoItem] = asyncio.Queue(maxsize=1)
        self._subscribers[role].add(queue)
        if latest := self._latest.get(role):
            _put_latest(queue, latest)
        elif status := self._status.get(role):
            _put_latest(queue, status)
        self._ensure_reader(role)
        try:
            while not self._closed:
                item = await queue.get()
                yield item
        finally:
            self._subscribers[role].discard(queue)

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

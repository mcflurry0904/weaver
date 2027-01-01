import asyncio
import math
import time

import cv2
import httpx
import numpy as np

from ..config import WeaverConfig
from ..models import Camera, CameraFrame


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class CameraClient:
    def __init__(self, config: WeaverConfig, http: httpx.AsyncClient):
        self.config = config
        self.http = http
        self.last: dict[str, tuple[int, int]] = {}

    def fresh(self, timestamp_ms: int) -> bool:
        return -50 <= now_ms() - timestamp_ms <= self.config.max_age_ms

    async def wait(self, camera: Camera, after_ms: int, trace: str) -> CameraFrame:
        url = camera.snapshot_url
        try:
            async with asyncio.timeout(self.config.frame_timeout_s):
                while True:
                    response = await self.http.get(url, headers={"X-Loom-Trace-Id": trace})
                    response.raise_for_status()
                    headers = response.headers
                    if headers.get("X-Loom-Frame-Placeholder") != "1":
                        ts = int(headers["X-Loom-Timestamp-Ms"])
                        fid = int(headers["X-Loom-Frame-Id"])
                        prev_ts, prev_id = self.last.get(url, (-1, -1))
                        if ts > max(after_ms, prev_ts) and fid != prev_id and self.fresh(ts):
                            x, y, z = headers["X-Loom-Gantry-Pos"].split(",")
                            position = (float(x), float(y))
                            if z not in ("0", "1") or not all(map(math.isfinite, position)):
                                raise ValueError("invalid gantry header")
                            image = cv2.imdecode(
                                np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR
                            )
                            if image is None or image.shape[1::-1] != camera.resolution:
                                raise ValueError("invalid snapshot or resolution")
                            self.last[url] = (ts, fid)
                            return CameraFrame(
                                np.asarray(image, dtype=np.uint8),
                                fid,
                                ts,
                                position,
                                z == "1",
                                response.content
                                if response.content.startswith(b"\xff\xd8")
                                else None,
                            )
                    await asyncio.sleep(self.config.poll_ms / 1000)
        except TimeoutError as exc:
            raise TimeoutError(
                f"{camera.cam_id}: no fresh non-placeholder frame after {after_ms}"
            ) from exc

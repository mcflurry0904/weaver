import asyncio
from typing import Any

import cv2
import httpx
from fastapi import FastAPI, HTTPException, Response

from ..macros.engine import Conflict
from ..runtime.orchestrator import MultiSlotOrchestrator


def sentry_routes(app: FastAPI, rt: MultiSlotOrchestrator) -> None:
    root = "/api/v1/racks/{rack_id}"

    def check(rack_id: str) -> None:
        if rack_id != rt.rack:
            raise HTTPException(404, "未知机柜")

    async def jpeg(frame_id: int | None, slot_id: str | None = None) -> Response:
        view = rt.sentry.get(frame_id)
        if view is None:
            raise HTTPException(404, "尚无哨兵帧或该帧已过期")
        data = view.jpeg if slot_id is None else await asyncio.to_thread(view.crop, slot_id)
        if not data:
            raise HTTPException(404, "该帧尚无机位投影")
        return Response(
            data,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Loom-Frame-Id": str(view.frame_id)},
        )

    @app.get(root + "/sentry/state")
    async def state(rack_id: str) -> dict[str, Any]:
        check(rack_id)
        return rt.sentry.state()

    @app.get(root + "/sentry/frame.jpg")
    async def frame(rack_id: str, frame_id: int | None = None) -> Response:
        check(rack_id)
        return await jpeg(frame_id)

    @app.get(root + "/slots/{slot_id}/sentry-crop.jpg")
    async def crop(rack_id: str, slot_id: str, frame_id: int | None = None) -> Response:
        check(rack_id)
        if slot_id not in rt.slots:
            raise HTTPException(404, "未知机位")
        return await jpeg(frame_id, slot_id)

    @app.post(root + "/sentry/sweep")
    async def sweep(rack_id: str) -> dict[str, Any]:
        check(rack_id)
        try:
            return await rt.sentry.sweep()
        except Conflict:
            raise
        except TimeoutError as exc:
            raise HTTPException(504, "等待机柜或哨兵帧超时") from exc
        except (httpx.HTTPError, RuntimeError, ValueError, KeyError, cv2.error) as exc:
            raise HTTPException(502, "巡检未完成，请检查网关与哨兵相机") from exc

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any, Literal

import cv2
import httpx
from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from ..macros.engine import Conflict
from ..runtime.orchestrator import MultiSlotOrchestrator
from ..runtime.video import crop_slot_jpeg, iter_mjpeg_frames

BOUNDARY = b"--frame\r\n"

__all__ = ["sentry_routes", "iter_mjpeg_frames", "_pack_mjpeg"]


def _pack_mjpeg(jpeg_bytes: bytes) -> bytes:
    header = (
        BOUNDARY
        + b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(jpeg_bytes)}\r\n\r\n".encode("ascii")
    )
    return header + jpeg_bytes + b"\r\n"


async def _transform_slot_frame(
    rt: MultiSlotOrchestrator, slot_id: str, raw: bytes
) -> bytes | None:
    view = rt.sentry.get()
    if view is None or slot_id not in view.sizes:
        return None
    entry = next((s for s in view.metadata["slots"] if s["slot_id"] == slot_id), None)
    if not entry or not entry["quad_px"]:
        return None
    return await asyncio.to_thread(crop_slot_jpeg, raw, entry["quad_px"], view.sizes[slot_id])


async def _stream_sentry(rt: MultiSlotOrchestrator, slot_id: str | None) -> AsyncIterator[bytes]:
    async for item in rt.video.subscribe("overhead_sentry"):
        if not isinstance(item, bytes):
            continue
        out = item if slot_id is None else await _transform_slot_frame(rt, slot_id, item)
        if out:
            yield _pack_mjpeg(out)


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

    @app.get(root + "/sentry/stream.mjpg")
    async def sentry_stream(rack_id: str) -> StreamingResponse:
        check(rack_id)
        if rt.sentry.get() is None and not await rt.video.resolve_url("overhead_sentry"):
            raise HTTPException(404, "尚无哨兵视频流")
        return StreamingResponse(
            _stream_sentry(rt, None),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get(root + "/slots/{slot_id}/sentry-crop.jpg")
    async def crop(rack_id: str, slot_id: str, frame_id: int | None = None) -> Response:
        check(rack_id)
        if slot_id not in rt.slots:
            raise HTTPException(404, "未知机位")
        return await jpeg(frame_id, slot_id)

    @app.get(root + "/slots/{slot_id}/stream.mjpg")
    async def slot_stream(rack_id: str, slot_id: str) -> StreamingResponse:
        check(rack_id)
        if slot_id not in rt.slots:
            raise HTTPException(404, "未知机位")
        view = rt.sentry.get()
        if view is None or not any(
            s["slot_id"] == slot_id and s["quad_px"] for s in view.metadata["slots"]
        ):
            raise HTTPException(404, "该机位尚无哨兵投影")
        return StreamingResponse(
            _stream_sentry(rt, slot_id),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.websocket(root + "/video/ws")
    async def video_ws(
        ws: WebSocket,
        rack_id: str,
        source: Literal["sentry", "slot", "hand"] = "sentry",
        slot_id: str | None = None,
    ) -> None:
        if rack_id != rt.rack or (source == "slot" and (not slot_id or slot_id not in rt.slots)):
            await ws.close(code=1008)
            return
        await ws.accept()
        await ws.send_json(
            {"type": "status", "state": "connecting", "reason": "正在连接视频流…"}
        )
        role: Literal["overhead_sentry", "eye_in_hand"] = (
            "eye_in_hand" if source == "hand" else "overhead_sentry"
        )
        sent_waiting = False
        try:
            async for item in rt.video.subscribe(role):
                if isinstance(item, dict):
                    sent_waiting = False
                    await ws.send_json(item)
                    continue
                if source == "slot":
                    assert slot_id is not None
                    out = await _transform_slot_frame(rt, slot_id, item)
                    if out is None:
                        if not sent_waiting:
                            sent_waiting = True
                            await ws.send_json(
                                {
                                    "type": "status",
                                    "state": "reconnecting",
                                    "reason": "等待机位标定…",
                                }
                            )
                        continue
                    sent_waiting = False
                    await ws.send_bytes(out)
                else:
                    sent_waiting = False
                    await ws.send_bytes(item)
        except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
            pass
        finally:
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await ws.close()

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

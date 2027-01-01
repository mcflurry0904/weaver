import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import StrictBool

from ..clients.camera import now_ms
from ..config import WeaverConfig
from ..models import Contract, PowerControlMode, RunMode, SlotSnapshot
from ..ops.circuit_breaker import CircuitState
from ..runtime.orchestrator import MultiSlotOrchestrator, PowerControlError
from ..scheduler.arbiter import Priority, Work, trace_id
from ..scheduler.fsm import SlotStateMachine
from .v2 import routes


class TaskRequest(Contract):
    kind: Literal["run_once", "recalibrate"] = "run_once"
    policy: Literal["target_grid", "feed_scroll"] | None = None


class Release(Contract):
    reset: bool = False


class Cruise(Contract):
    enabled: StrictBool


class PowerModeRequest(Contract):
    mode: PowerControlMode


class RackModeRequest(Contract):
    mode: RunMode


def create_app(config: WeaverConfig, runtime: MultiSlotOrchestrator | None = None) -> FastAPI:
    rt = runtime or MultiSlotOrchestrator(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await rt.start()
        try:
            yield
        finally:
            await rt.close()

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def same_origin(request: Request, call_next: Any) -> Any:
        origin = request.headers.get("origin")
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and (
            request.headers.get("sec-fetch-site") == "cross-site"
            or (origin is not None and origin != str(request.base_url).rstrip("/"))
        ):
            return JSONResponse({"detail": "拒绝跨站操作"}, status_code=403)
        return await call_next(request)

    routes(app, rt)
    root = "/api/v1/racks/{rack_id}"
    single = root + "/slots/{slot_id}"

    def rack(rack_id: str) -> None:
        if rack_id != rt.rack:
            raise HTTPException(404, "unknown rack")

    def slot(rack_id: str, slot_id: str) -> SlotStateMachine:
        rack(rack_id)
        if slot_id not in rt.slots:
            raise HTTPException(404, "unknown slot")
        return rt.slots[slot_id]

    dist = Path(__file__).resolve().parents[3] / "frontend" / "dist"
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
    index = dist / "index.html"
    document = (index if index.is_file() else Path(__file__).with_name("console.html")).read_text(
        encoding="utf8"
    )

    @app.get("/", response_class=HTMLResponse)
    async def console() -> HTMLResponse:
        return HTMLResponse(
            document,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        db = await rt.store.healthy()
        state = rt.breaker.state
        return dict(
            healthy=db and rt.connected and not rt.fatal,
            breaker="OPEN" if state == CircuitState.CIRCUIT_OPEN else state.value,
            database=db,
            connected=rt.connected,
            auto_cruise_enabled=rt.auto_cruise_enabled,
            run_mode=rt.run_mode,
            standby=rt.standby,
            paused=rt.breaker.paused,
            ready=rt.ready,
            fatal=rt.fatal,
            version=version("weaver"),
        )

    @app.get("/api/v1/racks")
    async def racks() -> list[dict[str, Any]]:
        return [rt.status()]

    @app.get(root)
    async def detail(rack_id: str) -> dict[str, Any]:
        rack(rack_id)
        return rt.status()

    @app.get(root + "/slots")
    async def slots(rack_id: str) -> list[dict[str, Any]]:
        rack(rack_id)
        return [rt.slot_payload(k) for k in rt.slots]

    @app.get(single)
    async def get_slot(rack_id: str, slot_id: str) -> dict[str, Any]:
        slot(rack_id, slot_id)
        return rt.slot_payload(slot_id)

    @app.patch(single + "/power")
    async def set_power_mode(
        rack_id: str, slot_id: str, body: PowerModeRequest
    ) -> dict[str, Any]:
        slot(rack_id, slot_id)
        try:
            res = await rt.set_slot_power_mode(slot_id, body.mode)
            rt.brain.mark_human_activity(slot_id, "power")
            return res
        except PowerControlError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc

    @app.post(root + "/reset-breaker")
    async def release(rack_id: str, body: Release | None = None) -> dict[str, Any]:
        rack(rack_id)
        if rt.stopping or not rt.connected or rt.breaker.state != CircuitState.CIRCUIT_OPEN:
            raise HTTPException(409, "requires connected open circuit")
        if not await rt.breaker.recover(manual=True, reset=bool(body and body.reset)):
            raise HTTPException(409, "unsafe rack")
        rt.telemetry.set()
        rt.broadcast()
        return rt.status()

    @app.post(single + "/tasks", status_code=202)
    async def enqueue(rack_id: str, slot_id: str, body: TaskRequest) -> dict[str, str]:
        s = slot(rack_id, slot_id).data
        if (
            slot_id in rt.switching
            or slot_id in rt.macros.reserved()
            or s.paused
            or s.hot
            or ((s.drift or s.faulted) and body.kind != "recalibrate")
            or not rt.ready
        ):
            raise HTTPException(409, "rack or slot inhibited")
        w = Work(slot_id, Priority.HIGH, body.kind, body.policy, "api")
        carrier = s.carrier_changed_ms
        await rt.store.log(rt.rack, slot_id, w.trace, "queued", **body.model_dump())
        if (
            not rt.ready
            or slot_id in rt.switching
            or slot_id in rt.macros.reserved()
            or slot(rack_id, slot_id).data is not s
            or s.carrier_changed_ms != carrier
        ):
            await rt.store.log(rt.rack, slot_id, w.trace, "skipped")
            raise HTTPException(409, "机位已切换或被宏接管，请重新核对画面")
        rt.arb.submit(w)
        rt.brain.mark_human_activity(slot_id, "task")
        rt.broadcast()
        return {"trace_id": w.trace}

    @app.post(root + "/auto-cruise")
    async def cruise(rack_id: str, body: Cruise) -> dict[str, Any]:
        rack(rack_id)
        if body.enabled and not rt.ready:
            raise HTTPException(409, "机柜暂停或未就绪，无法开启自动巡航")
        if rt.auto_cruise_enabled != body.enabled:
            rt.set_auto_cruise(body.enabled)
            await rt.store.log(rt.rack, None, trace_id(), "auto_cruise", enabled=body.enabled)
        return rt.status()

    @app.post(root + "/mode")
    async def set_mode(rack_id: str, body: RackModeRequest) -> dict[str, Any]:
        rack(rack_id)
        try:
            if rt.run_mode != body.mode:
                rt.set_run_mode(body.mode)
                await rt.store.log(
                    rt.rack,
                    None,
                    trace_id(),
                    "run_mode",
                    mode=body.mode,
                    enabled=rt.auto_cruise_enabled,
                )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return rt.status()

    @app.post(root + "/pause")
    async def pause(rack_id: str) -> dict[str, Any]:
        return await rack_control(rack_id, True)

    @app.post(root + "/resume")
    async def resume(rack_id: str) -> dict[str, Any]:
        return await rack_control(rack_id, False)

    async def rack_control(rack_id: str, paused: bool) -> dict[str, Any]:
        rack(rack_id)
        rt.breaker.paused = paused
        if paused:
            rt.invalidate_surveys()
        else:
            rt.telemetry.set()
        rt.arb.changed.set()
        await rt.breaker.persist()
        await rt.store.log(rt.rack, None, trace_id(), "pause" if paused else "resume")
        rt.broadcast()
        return rt.status()

    @app.post(single + "/{command}")
    async def slot_control(
        rack_id: str, slot_id: str, command: Literal["pause", "resume"]
    ) -> SlotSnapshot:
        f = slot(rack_id, slot_id)
        if command == "resume" and slot_id in rt.switching:
            raise HTTPException(409, "正在切换载体，请核对挂载结果后再恢复")
        f.pause(command == "pause", now_ms())
        rt.brain.mark_human_activity(slot_id, command)
        await rt.store.save_slot(rt.rack, f.data)
        await rt.store.log(rt.rack, slot_id, trace_id(), command)
        rt.slot_event(slot_id)
        return f.data

    @app.get("/api/v1/traces")
    async def traces(
        limit: int = Query(50, ge=1, le=500), slot_id: str | None = None
    ) -> list[dict[str, Any]]:
        return await rt.store.traces(limit, rack=rt.rack, slot=slot_id)

    @app.get("/api/v1/traces/{trace_id}")
    async def events(trace_id: str) -> dict[str, Any]:
        rows = await rt.store.events(trace_id, rack=rt.rack)
        if not rows:
            raise HTTPException(404, "unknown trace")
        return dict(trace_id=trace_id, events=rows)

    @app.get("/api/v1/traces/{trace_id}/artifacts/{filename}")
    async def png(trace_id: str, filename: str) -> FileResponse:
        missing = HTTPException(404, "unknown artifact")
        if not re.fullmatch("tr_[0-9a-f]{24}", trace_id) or not re.fullmatch(
            r"[0-9]+-[a-z_]+\.png", filename
        ):
            raise missing
        base = config.artifacts.resolve()
        path = base / trace_id / filename
        if (
            not path.is_file()
            or path.resolve() != path
            or path.is_symlink()
            or path.parent.is_symlink()
        ):
            raise missing
        rows = await rt.store.events(trace_id, rack=rt.rack)
        if not any(r["event"] == "snapshot" and r["payload"].get("file") == filename for r in rows):
            raise missing
        return FileResponse(
            path,
            media_type="image/png",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/v1/slots/{slot_id}/latest-overlay.png")
    async def latest(slot_id: str) -> FileResponse:
        slot(rt.rack, slot_id)
        ref = await rt.store.latest_overlay(slot_id, rack=rt.rack)
        if not ref:
            raise HTTPException(404, "no overlay")
        return await png(*ref)

    return app

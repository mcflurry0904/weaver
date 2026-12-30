import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..clients.camera import now_ms
from ..config import WeaverConfig
from ..models import Contract, SlotSnapshot
from ..ops.circuit_breaker import CircuitState
from ..runtime.orchestrator import MultiSlotOrchestrator
from ..scheduler.arbiter import Priority, Work, trace_id
from ..scheduler.fsm import SlotStateMachine
from .v2 import routes


class TaskRequest(Contract):
    kind: Literal["run_once", "recalibrate"] = "run_once"
    policy: Literal["target_grid", "feed_scroll"] | None = None


class Release(Contract):
    reset: bool = False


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
    async def slots(rack_id: str) -> list[SlotSnapshot]:
        rack(rack_id)
        return [f.data for f in rt.slots.values()]

    @app.get(single)
    async def get_slot(rack_id: str, slot_id: str) -> SlotSnapshot:
        return slot(rack_id, slot_id).data

    @app.post(root + "/reset-breaker")
    async def release(rack_id: str, body: Release | None = None) -> dict[str, Any]:
        rack(rack_id)
        if (
            rt.owner
            or rt.stopping
            or not rt.connected
            or rt.breaker.state != CircuitState.CIRCUIT_OPEN
        ):
            raise HTTPException(409, "requires connected open circuit")
        if not await rt.breaker.recover(manual=True, reset=bool(body and body.reset)):
            raise HTTPException(409, "unsafe rack")
        rt.broadcast()
        return rt.status()

    @app.post(single + "/tasks", status_code=202)
    async def enqueue(rack_id: str, slot_id: str, body: TaskRequest) -> dict[str, str]:
        s = slot(rack_id, slot_id).data
        if (
            slot_id in rt.macros.reserved()
            or s.paused
            or s.hot
            or ((s.drift or s.faulted) and body.kind != "recalibrate")
            or not rt.ready
        ):
            raise HTTPException(409, "rack or slot inhibited")
        w = Work(slot_id, Priority.HIGH, body.kind, body.policy, "api")
        await rt.store.log(rt.rack, slot_id, w.trace, "queued", **body.model_dump())
        rt.arb.submit(w)
        rt.broadcast()
        return {"trace_id": w.trace}

    @app.post(root + "/{command}")
    async def rack_control(rack_id: str, command: Literal["pause", "resume"]) -> dict[str, Any]:
        rack(rack_id)
        if rt.owner:
            raise HTTPException(409, "评测让路中")
        rt.breaker.paused = command == "pause"
        rt.arb.changed.set()
        await rt.breaker.persist()
        await rt.store.log(rt.rack, None, trace_id(), command)
        rt.broadcast()
        return rt.status()

    @app.post(single + "/{command}")
    async def slot_control(
        rack_id: str, slot_id: str, command: Literal["pause", "resume"]
    ) -> SlotSnapshot:
        f = slot(rack_id, slot_id)
        if rt.owner:
            raise HTTPException(409, "评测让路中")
        f.pause(command == "pause", now_ms())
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

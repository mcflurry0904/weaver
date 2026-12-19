import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

import httpx
from websockets.asyncio.client import ClientConnection, connect

from ..config import WeaverConfig
from ..models import ActionIntent, CalibrationPoints, Camera, Contract, Options, Slot


class Event(Contract):
    event_id: str
    rack_id: str
    trace_id: str
    ts_ms: int
    type: str
    payload: dict[str, Any]


class GatewayError(RuntimeError):
    def __init__(self, code: str, trace_id: str, message: str):
        self.code = code
        self.trace_id = trace_id
        super().__init__(f"{code} [{trace_id}] {message}")


class Busy(GatewayError):
    """Only a confirmed RACK_BUSY may be retried."""


class Alarm(GatewayError):
    """Latched until an operator intervenes."""


class GatewayClient:
    def __init__(self, config: WeaverConfig, http: httpx.AsyncClient):
        self.http = http
        self.rack = config.rack_id
        url = config.gateway_url.rstrip("/")
        self.base = f"{url}/api/v1/racks/{self.rack}"
        self.ws = f"{url.replace('http', 'ws', 1)}/ws/v1/racks/{self.rack}/events"
        self.alarm: Alarm | None = None
        self.stopped = asyncio.Event()

    def trip(self, exc: Alarm) -> None:
        if not self.alarm:
            self.alarm = exc
            self.stopped.set()

    def check(self) -> None:
        if self.alarm:
            raise self.alarm

    async def request(
        self, method: str, path: str, trace: str, body: object = None
    ) -> dict[str, Any]:
        if path not in {"estop", "reset", "status"}:
            self.check()
        response = await self.http.request(
            method, f"{self.base}/{path}", headers={"X-Loom-Trace-Id": trace}, json=body
        )
        data: dict[str, Any] = response.json()
        if response.is_error:
            error = data["error"]
            code = error["code"]
            args = (code, error["trace_id"], error["message"])
            if response.status_code == 409 and code == "RACK_BUSY":
                raise Busy(*args)
            if code in {"RACK_ALARMED", "HARDWARE_EXECUTION_ERROR"}:
                self.trip(Alarm(*args))
                self.check()
            raise GatewayError(*args)
        if data["trace_id"] != trace:
            raise ValueError("trace mismatch")
        if data.get("state") == "alarm":
            self.trip(Alarm("RACK_ALARMED", trace, str(data["last_alarm"])))
        return data

    async def status(self, trace: str) -> dict[str, Any]:
        return await self.request("GET", "status", trace)

    async def slots(self, trace: str) -> dict[str, Slot]:
        data = await self.request("GET", "slots", trace)
        return {item["slot_id"]: Slot.model_validate(item) for item in data["slots"]}

    async def cameras(self, trace: str) -> dict[str, Camera]:
        data = await self.request("GET", "cameras", trace)
        return {item["role"]: Camera.model_validate(item) for item in data["cameras"]}

    async def patch(self, trace: str, slot_id: str, points: CalibrationPoints) -> Slot:
        data = await self.request(
            "PATCH",
            "slots/" + quote(slot_id, safe=""),
            trace,
            {"calibration_points": points.model_dump(mode="json")},
        )
        return Slot.model_validate(data["slot"])

    async def action(
        self, trace: str, intent: ActionIntent, options: Options | None = None
    ) -> dict[str, Any]:
        opt = options or Options()
        data = await self.request(
            "POST",
            "actions",
            trace,
            {
                "intent": intent.model_dump(mode="json", exclude_none=True),
                "options": opt.model_dump(exclude_none=True),
            },
        )
        self.check()
        if (
            data["status"] != "completed"
            or data["dry_run"] != opt.dry_run
            or data["execution"]["z_is_down"]
        ):
            raise GatewayError("INCOMPLETE", trace, "unsafe action result")
        return data

    async def estop(self, trace: str, reason: str) -> dict[str, Any]:
        return await self.request("POST", "estop", trace, {"reason": reason})

    async def reset(self, trace: str, home: bool = False) -> dict[str, Any]:
        return await self.request("POST", "reset", trace, {"home": home})

    async def events(self, socket: ClientConnection) -> AsyncIterator[Event]:
        async for raw in socket:
            event = Event.model_validate_json(raw)
            if event.rack_id != self.rack:
                raise ValueError("unexpected rack")
            yield event

    async def _listen(self, socket: ClientConnection, trace: str) -> None:
        try:
            async for event in self.events(socket):
                if event.type == "hardware.alarm":
                    self.trip(Alarm(event.type, event.trace_id, str(event.payload)))
                    return
        except Exception as exc:
            self.trip(Alarm("WS_LOST", trace, str(exc)))
        else:
            self.trip(Alarm("WS_LOST", trace, "subscription closed"))

    @asynccontextmanager
    async def monitor(self, trace: str) -> AsyncIterator[None]:
        self.check()
        async with connect(
            self.ws, additional_headers={"X-Loom-Trace-Id": trace}, proxy=None, close_timeout=1
        ) as socket:
            listener = asyncio.create_task(self._listen(socket, trace))
            try:
                yield
                self.check()
            finally:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

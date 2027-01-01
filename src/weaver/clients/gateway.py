import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal
from urllib.parse import quote

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from ..config import WeaverConfig
from ..models import ActionIntent, CalibrationPoints, Camera, Contract, Options, PowerReading, Slot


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
        self.power_supported: bool | None = None
        self.local_stops: deque[str] = deque(maxlen=64)
        self.before_motion: Callable[[], None] | None = None

    def trip(self, exc: Alarm) -> None:
        if not self.alarm:
            self.alarm = exc
            self.stopped.set()

    def check(self) -> None:
        if self.alarm:
            raise self.alarm

    def rearm(self) -> None:
        self.alarm = None
        self.stopped.clear()

    async def request(
        self, method: str, path: str, trace: str, body: object = None
    ) -> dict[str, Any]:
        if path not in {"estop", "reset", "status", "slots"}:
            self.check()
        if self.before_motion and (path == "actions" or path.startswith("slots/")):
            self.before_motion()
        response = await self.http.request(
            method, f"{self.base}/{path}", headers={"X-Loom-Trace-Id": trace}, json=body
        )
        if path.split("/")[0] == "power" and response.status_code in {404, 405, 501}:
            self.power_supported = False
            logging.getLogger(__name__).warning(
                "%s power unavailable HTTP %d [%s]", self.rack, response.status_code, trace
            )
            return {}
        data: dict[str, Any] = response.json()
        if response.is_error:
            error = data["error"]
            code = error["code"]
            args = (code, error["trace_id"], error["message"])
            if response.status_code == 409 and code == "RACK_BUSY":
                raise Busy(*args)
            if code == "RACK_ALARMED" or (
                code == "HARDWARE_EXECUTION_ERROR" and path.split("/")[0] != "power"
            ):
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

    async def power(self, trace: str) -> dict[str, PowerReading] | None:
        data = await self.request("GET", "power", trace)
        if not data:
            return None
        self.power_supported = True
        return {k: PowerReading.model_validate(v) for k, v in data["slots"].items()}

    async def charge(self, trace: str, key: str, enabled: bool) -> PowerReading | None:
        data = await self.request(
            "PATCH", "power/" + quote(key, safe=""), trace, {"charging": enabled}
        )
        if not data:
            return None
        if data.pop("slot_id") != key or data["charging"] != enabled:
            raise ValueError("charging acknowledgement mismatch")
        self.power_supported = True
        data.pop("trace_id")
        return PowerReading.model_validate(data)

    async def stream(
        self, delay_ms: int
    ) -> AsyncGenerator[Event | Literal["connected", "disconnected"], None]:
        while True:
            try:
                async with connect(self.ws, proxy=None, close_timeout=1) as socket:
                    yield "connected"
                    async for event in self.events(socket):
                        if event.type == "hardware.alarm" and not self.stop_echo(event):
                            self.trip(Alarm(event.type, event.trace_id, str(event.payload)))
                        yield event
            except (WebSocketException, OSError, ValueError) as exc:
                logging.getLogger(__name__).warning("WS %s lost: %s", self.rack, exc)
            self.trip(Alarm("WS_LOST", "ws", "机柜事件连接中断"))
            yield "disconnected"
            await asyncio.sleep(delay_ms / 1000)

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

    def stop_echo(self, event: Event) -> bool:
        """本机已锁定的急停可能在人工复位后才收到同一 trace 的 WS 回声。"""
        return (
            event.type == "hardware.alarm"
            and event.payload.get("source") == "manual"
            and event.trace_id in self.local_stops
        )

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

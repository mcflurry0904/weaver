"""只在回环地址启动模拟网关、Weaver CLI 与本机无头 Chrome。"""

import asyncio
import json
import math
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import httpx
from aiohttp import web
from aiohttp.test_utils import TestServer

from weaver.clients.camera import now_ms
from weaver.models import CalibrationPoints, Slot, SlotSnapshot
from weaver.storage.store import StateStore
from weaver.vision.geometry import rectangle

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_phase2_multi_slot_e2e_mock import BASE, KEYS, Matrix, config  # noqa: E402


class Demo(Matrix):
    stopped = 0

    async def rest(self, req):
        path = req.match_info["path"]
        trace = req.headers["X-Loom-Trace-Id"]
        if path == "estop":
            reason = (await req.json())["reason"]
            self.alarmed = True
            self.stopped += 1
            await self.report(
                "hardware.alarm", trace, source="manual", reason=reason, estop_triggered=True
            )
            return web.json_response(
                dict(
                    trace_id=trace,
                    state="alarm",
                    gantry_mm=self.gantry,
                    z_is_down=False,
                    last_alarm=reason,
                )
            )
        response = await super().rest(req)
        if path == "actions" and response.status == 200:
            await self.report(
                "action.completed",
                trace,
                final_gantry_mm=self.gantry,
                z_is_down=False,
                executed_ms=12,
            )
        return response

    async def report(self, kind, trace, **payload):
        if not self.ws.closed:
            await self.ws.send_json(
                dict(
                    event_id="e",
                    type=kind,
                    trace_id=trace,
                    rack_id="rack_01",
                    payload=payload,
                    ts_ms=now_ms(),
                )
            )

    async def telemetry(self):
        i = 0
        while True:
            for j, k in enumerate(KEYS):
                self.power[k].update(
                    battery_pct=87 - j * 6 - (i // 12) % 5,
                    temp_c=round(32 + math.sin((i + 3 * j) / 6) + 0.5 * j, 1),
                )
            if hasattr(self, "ws") and not self.ws.closed:
                await self.emit()
            i += 1
            await asyncio.sleep(0.65)


async def exercise(gw, folder):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    cfg = gw.cfg = config(
        gateway_url=gw.url,
        artifacts=folder,
        storage=dict(path=folder / "state.db"),
        api=dict(port=port),
        scheduler=dict(
            seed=42,
            policies=dict.fromkeys(KEYS[1::2], "feed_scroll"),
            burst_min=6,
            burst_max=6,
            cooldown_ms=680,
            switch_floor_ms=10,
            jitter_ms=50,
            intra_burst_median_ms=160,
            intra_burst_min_ms=80,
            intra_burst_max_ms=270,
        ),
        settle_ms=8,
        frame_timeout_s=10,
        max_age_ms=2000,
        poll_ms=5,
        ecosystem=dict(eval_url=gw.url, arena_url="http://127.0.0.1:1"),
    )
    # 预置非运动类演示档案；所有动作、相机和审核记录由服务生成。
    store = StateStore(cfg.storage.path)
    await store.open()
    for slot in KEYS[-2:]:
        await store.save_slot(
            cfg.rack_id,
            SlotSnapshot(
                slot_id=slot,
                target_kind="magic_cloth",
                cartridge_id="qq" if slot == KEYS[-2] else "keyboard_dojo",
            ),
        )
    await store.close()
    config_file = folder / "ui.json"
    config_file.write_text(cfg.model_dump_json(), encoding="utf8")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LOOM_GATEWAY_URL", "WEAVER_API_PORT", "VOLCENGINE_API_KEY", "WEAVER_CONFIG"}
    }
    env["OPENCV_FOR_THREADS_NUM"] = "2"
    env["OPENBLAS_NUM_THREADS"] = "1"
    exe = shutil.which("weaver")
    assert exe
    service = await asyncio.create_subprocess_exec(
        exe,
        "serve",
        "--config",
        str(config_file),
        cwd=ROOT,
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
    )
    browser = None
    timer = asyncio.create_task(gw.telemetry())
    try:
        async with asyncio.timeout(360), httpx.AsyncClient(base_url=url, trust_env=False) as c:
            while True:
                try:
                    if (await c.get("/health")).json()["healthy"]:
                        break
                except httpx.ConnectError:
                    pass
                await asyncio.sleep(0.12)
            while not (await c.get(BASE)).json()["ready"]:
                await asyncio.sleep(0.1)
            for _ in range(4):
                (await c.post(BASE + "/slots/phone_01/tasks", json={})).raise_for_status()
            while gw.counts["phone_01"] < 4 or (await c.get(BASE)).json()["queue_length"] > 1:
                await asyncio.sleep(0.15)
            browser = await asyncio.create_subprocess_exec(
                "node", "e2e/cockpit.mjs", url, cwd=ROOT / "frontend", env=env
            )
            if await browser.wait():
                raise RuntimeError("浏览器验收失败")
            assert gw.stopped == gw.resets == 1 and not gw.collisions
            # 结束前先排空在途动作，避免子进程退出时重置模拟网关的连接。
            (
                await c.post(
                    BASE + "/eval-handoff", json={"enabled": True, "owner": "loom-eval"}, timeout=45
                )
            ).raise_for_status()
            await gw.ws.close()
            print(json.dumps(dict(estops=gw.stopped, resets=gw.resets, collisions=gw.collisions)))
    finally:
        if browser and browser.returncode is None:
            browser.terminate()
            await browser.wait()
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)
        if service.returncode is None:
            if sys.platform == "win32":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(service.pid),
                    "/T",
                    "/F",
                    stderr=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            else:
                service.terminate()
        await service.wait()


async def main():
    (ROOT / "artifacts").mkdir(exist_ok=True)
    slot = Slot(
        slot_id=KEYS[0],
        screen_resolution=(1080, 2400),
        safe_margin_mm=2,
        calibration_points=CalibrationPoints(
            pixel=rectangle((1080, 2400)), physical_mm=((20, 20), (92, 20), (92, 180), (20, 180))
        ),
    )
    gw = Demo(slot)
    app = web.Application()
    app.router.add_get("/ws/v1/racks/rack_01/events", gw.events)
    app.router.add_route("*", BASE + "/{path:.*}", gw.rest)
    app.router.add_get("/api/cameras/{name}/snapshot.jpg", gw.snapshot)
    async with TestServer(app) as server:
        gw.url = str(server.make_url("/")).rstrip("/")
        with tempfile.TemporaryDirectory(dir=ROOT / "artifacts") as folder:
            await exercise(gw, Path(folder))


if __name__ == "__main__":
    asyncio.run(main())

"""仅在回环地址联调八机模拟网关、Weaver CLI、真实魔法布服务与无头 Chrome。"""

import asyncio
import json
import math
import os
import shutil
import socket
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import cv2
import httpx
import numpy as np
import uvicorn
from aiohttp import web
from aiohttp.test_utils import TestServer

from weaver.clients.camera import now_ms
from weaver.models import CalibrationPoints, Slot
from weaver.vision.geometry import rectangle

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = "/api/v1/cloths/providers"
PHONE = "/slots/phone_01"
sys.path.insert(0, str(ROOT / "tests"))
from test_phase2_multi_slot_e2e_mock import BASE, KEYS, Matrix, config  # noqa: E402


@asynccontextmanager
async def cloth_service(client):
    # 只读载入同级仓库。绕开宿主机的 YAML 和环境变量，测试绝不能触碰真实设备。
    source = ROOT.parent / "magic-cloth"
    if not (source / "service" / "app.py").is_file():
        raise RuntimeError("UI 联调需要同级目录 ../magic-cloth/service")
    mc_py = source / "pipeline" / ".venv" / "Scripts" / "python.exe"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        mc_port = sock.getsockname()[1]
    if mc_py.is_file():
        cfg_file = Path(tempfile.gettempdir()) / f"weaver_ui_cloth_{mc_port}.yaml"
        cfg_file.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": mc_port,
                    "weaver_url": str(client.base_url),
                    "heartbeat_interval_s": 1,
                    "slot_bindings": {key: {"backend": "mock"} for key in KEYS},
                }
            ),
            encoding="utf8",
        )
        proc = await asyncio.create_subprocess_exec(
            str(mc_py),
            "-B",
            "-m",
            "service",
            "serve",
            "--config",
            str(cfg_file),
            cwd=source,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(25):
                while not (
                    providers := (await client.get(PROVIDERS)).raise_for_status().json()
                ):
                    if proc.returncode is not None:
                        raise RuntimeError("magic-cloth 提前退出")
                    await asyncio.sleep(0.15)
            assert len(providers) == 1 and providers[0]["online"]
            yield
            renewed = (await client.get(PROVIDERS)).raise_for_status().json()[0]
            assert renewed["online"] and renewed["expires_at_ms"] > providers[0]["expires_at_ms"]
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            cfg_file.unlink(missing_ok=True)
        print(json.dumps(dict(provider=providers[0]["provider_id"], heartbeat=True, mode="subprocess")))
        return
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    try:
        from service.app import create_app
        from service.config import ServiceConfig
    finally:
        sys.path.pop(0)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        cfg = ServiceConfig(
            port=sock.getsockname()[1],
            weaver_url=str(client.base_url),
            heartbeat_interval_s=1,
            slot_bindings={key: {"backend": "mock"} for key in KEYS},
        )
        app = create_app(cfg)
        calls = []

        @app.middleware("http")
        async def log_calls(request, call_next):
            result = await call_next(request)
            calls.append((request.method, request.url.path, result.status_code))
            return result

        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(20):
                while not server.started or not (
                    providers := (await client.get(PROVIDERS)).raise_for_status().json()
                ):
                    await asyncio.sleep(0.1)
            assert len(providers) == 1 and providers[0]["online"]
            assert providers[0]["provider_id"] == cfg.provider_id
            yield
            renewed = (await client.get(PROVIDERS)).raise_for_status().json()[0]
            assert renewed["online"] and renewed["expires_at_ms"] > providers[0]["expires_at_ms"]
            assert calls == [
                ("POST", "/api/v1" + PHONE + "/mount", 200),
                ("POST", "/api/v1" + PHONE + "/unmount", 200),
            ], calls
        finally:
            server.should_exit = True
            await task
        assert (await client.get(PROVIDERS)).raise_for_status().json() == []
        print(
            json.dumps(
                dict(provider=cfg.provider_id, heartbeat=True, requests=calls, deregistered=True)
            )
        )


class Demo(Matrix):
    stopped = 0

    def hand_image(self, k):
        image = super().hand_image(k)
        if k in KEYS[::2]:
            # 数字只随模拟网关实际收到的点击更新，便于肉眼核对前后帧。
            n = self.counts[k]
            ink = (191, 99, 19)
            cv2.circle(image, (180, 400), 40, (219, 128, 32), 3, cv2.LINE_AA)
            cv2.circle(image, (180, 400), 9, ink, -1, cv2.LINE_AA)
            cv2.putText(image, "TARGET", (20, 61), 0, 0.58, ink, 2, cv2.LINE_AA)
            cv2.putText(image, f"{n:02}", (135, 625), 0, 2.2, ink, 4, cv2.LINE_AA)
            for i in range(10):
                color = ink if i < n % 10 else (225, 218, 207)
                cv2.circle(image, (72 + i * 24, 680), 6, color, -1, cv2.LINE_AA)
        return image

    def sentry_image(self):
        # 同一机位的手眼图与俯视图使用同一画面，桌板和手机边框也进入相机 JPEG。
        image = np.full((1200, 1200, 3), (184, 171, 159), np.uint8)
        for key, corners in self.physical.items():
            (x, y), _, (r, b), _ = np.rint(corners * 3).astype(int)
            cv2.rectangle(image, (x - 10, y - 10), (r + 10, b + 10), (66, 56, 49), -1)
            cv2.rectangle(image, (x - 5, y - 5), (r + 5, b + 5), (32, 25, 22), -1)
            image[y : b + 1, x : r + 1] = cv2.resize(
                self.hand_image(key), (r - x + 1, b - y + 1), interpolation=cv2.INTER_AREA
            )
        return image

    async def mjpeg(self, req):
        name = req.match_info["name"]
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-store",
            },
        )
        await resp.prepare(req)
        try:
            while True:
                raw = self.sentry_image() if name == "sentry" else self.hand_image(KEYS[0])
                ok, jpg = cv2.imencode(".jpg", raw, [cv2.IMWRITE_JPEG_QUALITY, 80])
                if ok:
                    data = jpg.tobytes()
                    header = (
                        b"--frame\r\nContent-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                    )
                    await resp.write(header + data + b"\r\n")
                await asyncio.sleep(0.25)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    async def rest(self, req):
        path = req.match_info["path"]
        trace = req.headers["X-Loom-Trace-Id"]
        if path == "cameras":
            size = (960, 540) if self.cfg.hand else (360, 800)
            return web.json_response(
                dict(
                    trace_id=trace,
                    cameras=[
                        dict(
                            cam_id=name,
                            role=role,
                            resolution=res,
                            snapshot_url=self.cfg.gateway_url
                            + f"/api/cameras/{name}/snapshot.jpg",
                            mjpeg_url=self.cfg.gateway_url + f"/api/cameras/{name}/stream.mjpg",
                        )
                        for name, role, res in [
                            ("hand", "eye_in_hand", size),
                            ("sentry", "overhead_sentry", (1200, 1200)),
                        ]
                    ],
                )
            )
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

    async def mock_llm(self, req):
        body = await req.json()
        user_text = ""
        for msg in body.get("messages", []):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                user_text = content if isinstance(content, str) else str(content)
        sys_text = ""
        for msg in body.get("messages", []):
            if msg.get("role") == "system":
                content = msg.get("content", "")
                sys_text = content if isinstance(content, str) else str(content)
        if "辅助视觉复核器" in sys_text:
            payload = {
                "verdict": "ok",
                "note": "目标处于有效区域，无明显遮挡",
            }
        elif "指令解析器" in sys_text:
            payload = {
                "kind": "mission",
                "mission": {
                    "title": "全柜影子值守",
                    "slots": KEYS[:2],
                    "duration_min": 30,
                    "allowed_cloths": ["target_grid"],
                    "max_arena_score": 85,
                    "notes": "仅观察记录",
                    "summary": "全柜影子值守 · 30 分钟",
                },
            }
        elif "当前为托管模式" in sys_text:
            payload = {
                "summary": "托管模式：已记录检查并提交恢复提案",
                "decisions": [
                    {
                        "kind": "recommend_pause",
                        "slot_id": KEYS[7],
                        "action": "暂停 phone_08",
                        "reason": "托管演练低风险暂停",
                    },
                    {
                        "kind": "propose_resume_slot",
                        "slot_id": KEYS[7],
                        "action": "恢复 phone_08",
                        "reason": "高危恢复需人工确认",
                    },
                ],
            }
        else:
            payload = {
                "summary": "状态稳定，持续记录",
                "decisions": [
                    {
                        "kind": "observe",
                        "slot_id": KEYS[0],
                        "action": "记录槽位状态",
                        "reason": "电量与温度处于正常区间，无异常漂移",
                    }
                ],
            }
        return web.json_response(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(payload, ensure_ascii=False),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 24, "total_tokens": 36},
            }
        )

    async def arena_library(self, req):
        return web.json_response({"default": "run_base"})

    async def arena_report(self, req):
        return web.json_response(
            {
                "total_score": 24.0,
                "verdict": "PASS",
                "weights": {},
                "layers": {},
            }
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
        arena_url=gw.url,
        llm=dict(
            providers=dict(
                stub=dict(
                    protocol="openai_compatible",
                    base_url=gw.url + "/v1",
                    api_key_env=None,
                )
            ),
            models=dict(
                stub=dict(
                    provider="stub",
                    model="stub-shadow",
                    capabilities=dict(vision=True, tools=True, structured_output="json_object"),
                )
            ),
            routing=dict(router=["stub"], planner=["stub"], vision=["stub"]),
        ),
        brain=dict(debounce_s=0.5, heartbeat_s=120.0, min_interval_s=0.0, max_decisions_per_tick=3),
    )
    config_file = folder / "ui.json"
    config_file.write_text(cfg.model_dump_json(), encoding="utf8")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {
            "LOOM_GATEWAY_URL",
            "WEAVER_API_PORT",
            "WEAVER_AUTOSTART",
            "VOLCENGINE_API_KEY",
            "WEAVER_CONFIG",
        }
    }
    env["OPENCV_FOR_THREADS_NUM"] = "2"
    env["OPENBLAS_NUM_THREADS"] = "1"
    exe = shutil.which("weaver", path=str(Path(sys.executable).parent)) or shutil.which("weaver")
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
                if service.returncode is not None:
                    raise RuntimeError("Weaver 提前退出")
                try:
                    if (await c.get("/health")).json()["healthy"]:
                        break
                except httpx.ConnectError:
                    pass
                await asyncio.sleep(0.12)
            while not (await c.get(BASE)).json()["ready"]:
                await asyncio.sleep(0.1)
            async with cloth_service(c):
                # 实际 serve 进程已经接收遥测和 Provider 目录，尚未发过任何写请求。
                await asyncio.sleep(0.35)
                health = (await c.get("/health")).raise_for_status().json()
                assert health["standby"] and not health["auto_cruise_enabled"]
                assert not gw.writes and not gw.calls
                print(json.dumps(dict(standby=True, startup_writes=len(gw.writes))))
                browser = await asyncio.create_subprocess_exec(
                    "node", "e2e/cockpit.mjs", url, cwd=ROOT / "frontend", env=env
                )
                if await browser.wait():
                    raise RuntimeError("浏览器验收失败")
                assert gw.stopped == gw.resets == 1 and not gw.collisions
                # 结束前先软暂停并排空在途动作，再由 Provider 生命周期自动注销。
                (await c.post(BASE + "/pause", timeout=45)).raise_for_status()
                while (await c.get(BASE)).json()["running"]:
                    await asyncio.sleep(0.1)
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
    cv2.setNumThreads(2)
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
    app.router.add_get("/api/cameras/{name}/stream.mjpg", gw.mjpeg)
    app.router.add_post("/v1/chat/completions", gw.mock_llm)
    app.router.add_get("/api/v1/console/library", gw.arena_library)
    app.router.add_get("/api/v1/console/report.json", gw.arena_report)
    async with TestServer(app) as server:
        gw.url = str(server.make_url("/")).rstrip("/")
        with tempfile.TemporaryDirectory(dir=ROOT / "artifacts") as folder:
            await exercise(gw, Path(folder))


if __name__ == "__main__":
    asyncio.run(main())

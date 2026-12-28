import asyncio
import json
import math
import sys

import cv2
import httpx
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_analyzer_and_policies import feed, grid
from test_drift_calibrator_synthetic import config, rotated, table

from weaver.cli import execute, main
from weaver.clients.camera import CameraClient, now_ms
from weaver.clients.gateway import Alarm, Busy, GatewayClient
from weaver.config import load_config
from weaver.loop.runner import SeeDecideActRunner
from weaver.models import CameraFrame, Slot
from weaver.vision.analyzer import hand_projection
from weaver.vision.calibrator import UnsafeCalibration
from weaver.vision.geometry import homography, project, rectangle


class Rack:
    def __init__(self, slot):
        self.slot = slot
        self.truth = np.array(slot.calibration_points.physical_mm)
        self.gantry = (200, 385)
        self.down = False
        self.calls = []
        self.traces = []
        self.patches = []
        self.frame_id = 0
        self.center = (180, 400)
        self.hit = False
        self.count = 0
        self.exposed_down = False
        self.inject = False
        self.drop = False
        self.miss_mm = 0.0
        self.alarm = None
        self.busy = 0
        self.verify_busy = False
        self.occlude = False
        self.offset = 0
        self.last_move = 0
        self.settled = []
        self.stale = False

    async def events(self, req):
        self.ws = web.WebSocketResponse()
        await self.ws.prepare(req)
        async for _ in self.ws:
            pass
        return self.ws

    async def rest(self, req):
        trace = req.headers["X-Loom-Trace-Id"]
        self.traces.append(trace)
        path = req.match_info["path"]

        def ok(**data):
            return web.json_response(dict(trace_id=trace, **data))

        def error(code):
            return web.json_response(
                {"error": dict(code=code, trace_id=trace, message="stop", details={})}, status=409
            )

        if path == "status":
            return ok(
                rack_id="rack_01",
                driver="mock",
                state="idle",
                gantry_mm=self.gantry,
                z_is_down=False,
                last_alarm=None,
                active_trace_id=None,
            )
        if path == "slots":
            return ok(slots=[self.slot.model_dump()])
        if path == "cameras":
            size = (960, 540) if self.cfg.hand else (360, 800)
            return ok(
                cameras=[
                    dict(
                        cam_id=name,
                        role=role,
                        resolution=res,
                        snapshot_url=self.cfg.gateway_url + f"/api/cameras/{name}/snapshot.jpg",
                        mjpeg_url="unused",
                    )
                    for name, role, res in [
                        ("hand", "eye_in_hand", size),
                        ("sentry", "overhead_sentry", (1200, 1200)),
                    ]
                ]
            )
        body = await req.json()
        if path == "slots/phone_01":
            assert req.method == "PATCH"
            self.patches.append(body)
            self.slot = Slot.model_validate(self.slot.model_dump() | body)
            return ok(slot=self.slot.model_dump())
        assert path == "actions"
        intent = body["intent"]
        self.calls.append(intent)
        if self.alarm == "ws":
            await self.ws.send_json(
                dict(
                    type="hardware.alarm",
                    payload={"reason": "stop"},
                    rack_id="rack_01",
                    ts_ms=now_ms(),
                    event_id="evt_1",
                    trace_id="emergency",
                )
            )
            await asyncio.sleep(0.25)
            return error("RACK_ALARMED")
        if self.alarm == "rest":
            return error("RACK_ALARMED")
        if intent["type"] == "move":
            if self.verify_busy and self.hit:
                self.verify_busy = False
                return error("RACK_BUSY")
            self.last_move = now_ms()
            self.gantry = intent["target_mm"]
            self.stale = True
        elif intent["type"] == "swipe":
            self.offset += 240
        else:
            if self.busy:
                self.busy -= 1
                self.center = (156, 419)
                return error("RACK_BUSY")
            if self.inject:
                self.truth = rotated(self.slot)
                self.inject = False
            mapping = self.slot.calibration_points
            self.gantry = project(
                homography(mapping.pixel, mapping.physical_mm), [intent["pixel_xy"]]
            )[0].tolist()
            self.gantry[0] += self.miss_mm
            actual = project(homography(self.truth, rectangle((360, 800))), [self.gantry])[0]
            self.hit = not self.drop and math.dist(actual, self.center) < 18
            self.down = True
            await asyncio.sleep((intent.get("dwell_ms") or 5) / 1000)
            self.down = False
            if self.hit or self.miss_mm:
                self.count += 1
        return ok(
            status="completed",
            dry_run=False,
            execution=dict(z_is_down=False, final_gantry_mm=self.gantry),
        )

    async def snapshot(self, req):
        self.frame_id += 1
        ts = now_ms()
        if req.match_info["name"] == "sentry":
            image = table(self.truth).image
            if self.occlude:
                image[100:180] = 0
        else:
            if self.stale:
                ts = self.last_move
                self.stale = False
            elif not self.down:
                self.settled.append(ts - self.last_move)
            self.exposed_down |= self.down
            image = (
                feed(self.offset)
                if self.cfg.policy == "feed_scroll"
                else grid(self.center, self.count)
            )
            if self.cfg.hand:
                f = CameraFrame(np.zeros((540, 960, 3), np.uint8), 1, ts, self.gantry, self.down)
                corners = hand_projection(f, self.slot, self.cfg.hand)
                image = cv2.warpPerspective(
                    image, homography(rectangle((360, 800)), corners), (960, 540)
                )
        x, y = self.gantry
        return web.Response(
            body=cv2.imencode(".jpg", image)[1].tobytes(),
            content_type="image/jpeg",
            headers={
                "X-Loom-Frame-Id": str(self.frame_id),
                "X-Loom-Timestamp-Ms": str(ts),
                "X-Loom-Gantry-Pos": f"{x},{y},{int(self.down)}",
            },
        )

    @property
    def taps(self):
        return [c["pixel_xy"] for c in self.calls if c["type"] == "tap"]

    def logs(self):
        return [
            json.loads(line)
            for path in self.cfg.artifacts.glob("*/events.jsonl")
            for line in path.read_text().splitlines()
        ]


@pytest.fixture
async def rack(slot, tmp_path):
    rack = Rack(slot)
    app = web.Application()
    app.router.add_get("/ws/v1/racks/rack_01/events", rack.events)
    app.router.add_route("*", "/api/v1/racks/rack_01/{path:.*}", rack.rest)
    app.router.add_get("/api/cameras/{name}/snapshot.jpg", rack.snapshot)
    async with TestServer(app) as server, httpx.AsyncClient(trust_env=False) as http:
        rack.cfg = config(
            gateway_url=str(server.make_url("/")).rstrip("/"),
            artifacts=tmp_path,
            settle_ms=5,
            backoff_ms=1,
            poll_ms=4,
            max_age_ms=3000,
        )
        rack.runner = SeeDecideActRunner(
            rack.cfg, GatewayClient(rack.cfg, http), CameraClient(rack.cfg, http)
        )
        yield rack


async def test_loop_drift(rack):
    assert await rack.runner.run_once()
    rack.hit = False
    rack.inject = True
    assert await rack.runner.run_once()
    assert len(rack.taps) == 3 and len(rack.patches) == 1
    assert np.max(np.linalg.norm(rack.slot.calibration_points.physical_mm - rack.truth, axis=1)) < 1
    assert min(rack.settled) >= rack.cfg.settle_ms
    assert len(set(rack.traces)) == 2
    events = [e["event"] for e in rack.logs()]
    assert "CALIBRATION_DRIFT" in events and "retry_after_calibration" in events
    assert len(list(rack.cfg.artifacts.glob("*/*.png"))) >= 8


async def test_repeated_misses_bounded(rack):
    rack.drop = True
    assert not await rack.runner.run(4)
    assert len(rack.taps) == 3 and len(rack.patches) == 1
    assert "recovery_failed" in [e["event"] for e in rack.logs()]


async def test_busy_reobserves_and_never_duplicates(rack):
    rack.busy = 1
    rack.verify_busy = True
    assert await rack.runner.run_once()
    assert len(rack.taps) == 2
    assert math.dist(*rack.taps) > 60
    assert len([e for e in rack.logs() if e["event"] == "backoff"]) == 2


async def test_busy_limit(rack):
    rack.busy = 9
    with pytest.raises(Busy):
        await rack.runner.run_once()
    assert len(rack.taps) == 3


@pytest.mark.parametrize("mode", ["ws", "rest"])
async def test_alarm(rack, mode):
    rack.alarm = mode
    with pytest.raises(Alarm):
        await rack.runner.run()
    assert len(rack.calls) == 1
    event = rack.logs()[-1]
    assert event["event"] == "alarm"
    assert event["alarm_trace_id"] == ("emergency" if mode == "ws" else rack.traces[0])
    with pytest.raises(Alarm):
        await rack.runner.run_once()
    assert len(rack.calls) == 1


async def test_bad_survey_never_patches(rack):
    rack.occlude = True
    with pytest.raises(UnsafeCalibration):
        await rack.runner.run(1, recalibrate=True)
    assert not rack.patches and not rack.taps


async def test_expired_before_submission(rack, monkeypatch):
    original = rack.runner._fresh
    seen = 0

    def fresh(ts):
        nonlocal seen
        seen += 1
        if seen == 2:
            rack.center = (160, 430)
            ts -= rack.cfg.max_age_ms + 1
        return original(ts)

    monkeypatch.setattr(rack.runner, "_fresh", fresh)
    assert await rack.runner.run_once()
    assert len(rack.taps) == 1 and math.dist(rack.taps[0], (480, 1290)) < 6
    assert any(e["event"] == "backoff" for e in rack.logs())


async def test_persistent_counter_and_overlay(rack):
    rack.cfg.hand = load_config(preset="virtual").hand
    assert await rack.runner.run_once()
    assert not rack.exposed_down
    assert ["dwell_ms" in i for i in rack.calls if i["type"] == "tap"] == [False]
    assert any(e.get("signal") == "tap_counter" and e["hit"] for e in rack.logs())
    path = next(rack.cfg.artifacts.glob("*/*verification.png"))
    assert cv2.imread(str(path)).shape == (870, 720, 3)
    assert not list(rack.cfg.artifacts.glob("*/*contact.png"))
    explicit_cfg = rack.cfg.model_copy(update={"tap_dwell_ms": 80})
    explicit_runner = SeeDecideActRunner(explicit_cfg, rack.runner.gw, rack.runner.camera)
    rack.calls.clear()
    assert await explicit_runner.run_once()
    assert [i["dwell_ms"] for i in rack.calls if i["type"] == "tap"] == [80]


async def test_counter_change_outside_target_is_not_a_hit(rack):
    rack.miss_mm = 11
    assert not await rack.runner.run_once()
    assert rack.count == 1
    assert any(e.get("signal") == "outside_target" for e in rack.logs())


async def test_commands_and_feed(rack):
    assert await execute("inspect", rack.cfg, None)
    assert not rack.calls
    assert await execute("recalibrate", rack.cfg, None)
    assert len(rack.patches) == 1 and not rack.taps
    rack.cfg.policy = "feed_scroll"
    assert await execute("run", rack.cfg, 1)
    assert rack.offset == 240


async def test_sentry_ttl_skip_and_disabled(rack, monkeypatch):
    sentry_calls = 0
    orig_survey = rack.runner._survey

    async def counting_survey(force=False):
        nonlocal sentry_calls
        sentry_calls += 1
        return await orig_survey(force)

    monkeypatch.setattr(rack.runner, "_survey", counting_survey)
    rack.cfg.sentry_recheck_ttl_sec = 20.0
    assert await rack.runner.run(4)
    assert sentry_calls == 1
    assert len([e for e in rack.logs() if e["event"] == "survey_skipped"]) == 3

    # ttl=0 关闭跳过，每步都执行完整 sentry 检查。
    sentry_calls = 0
    rack.cfg.sentry_recheck_ttl_sec = 0.0
    assert await rack.runner.run(3)
    assert sentry_calls == 3


async def test_sentry_ttl_fallbacks_on_switch_expiry_miss_busy_and_recalibrate(
    rack, monkeypatch
):
    from weaver.vision.calibrator import DriftCalibrator

    survey_calls = 0
    orig_survey = rack.runner._survey

    async def counting_survey(force=False):
        nonlocal survey_calls
        survey_calls += 1
        return await orig_survey(force)

    monkeypatch.setattr(rack.runner, "_survey", counting_survey)
    rack.cfg.sentry_recheck_ttl_sec = 20.0

    # 1) 同槽连续 run_managed 第 2 步跳过 sentry，切槽再切回必须强制执行。
    shared = DriftCalibrator(rack.cfg)
    rack.runner.cal = shared
    assert await rack.runner.run_managed("tr_s1", False)
    assert await rack.runner.run_managed("tr_s2", False)
    assert survey_calls == 1
    shared.active_slot_id = "phone_02"
    assert await rack.runner.run_managed("tr_s3", False)
    assert survey_calls == 2

    # 2) TTL 过期立即重新执行 sentry。
    rack.runner._last_survey_mono = (rack.runner._last_survey_mono or 0.0) - 21.0
    assert await rack.runner.run_managed("tr_s4", False)
    assert survey_calls == 3

    # 3) recalibrate=True 始终强制执行 sentry，且不保留缓存供下一步跳过。
    assert await rack.runner.run_managed("tr_s5", True)
    assert survey_calls == 4

    # 4) 突发中途发生漂移导致 hit=False，立即补做 sentry 并纠偏自愈。
    assert await rack.runner.run_managed("tr_s6", False)
    assert survey_calls == 5
    patches_before = len(rack.patches)
    rack.hit = False
    rack.inject = True
    assert await rack.runner.run_managed("tr_s7", False)
    assert survey_calls == 6
    assert len(rack.patches) == patches_before + 1
    assert any(e["event"] == "retry_after_calibration" for e in rack.logs())

    # 5) 突发中途遇到 RACK_BUSY，立即失效缓存并重做完整 sentry。
    rack.busy = 1
    assert await rack.runner.run_managed("tr_s8", False)
    assert survey_calls == 7


def test_cli(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["weaver", "validate-config", "--preset", "virtual"])
    main()
    assert "rack_01" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["weaver", "run", "--count", "0"])
    with pytest.raises(SystemExit):
        main()
    assert "--count must be positive" in capsys.readouterr().err

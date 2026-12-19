import json
import math

import cv2
import httpx
import pytest
import test_runner_e2e_mock as rig
from test_runner_e2e_mock import rack as rack

from weaver.artifacts import Artifacts
from weaver.clients.ark import LITE, PRO, ArkClient, BudgetExceeded, Change, Plan, reserve
from weaver.loop.brain import WeaverBrain


def response(answer):
    if isinstance(answer, int):
        return httpx.Response(answer)
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(answer)}}],
            "usage": {"total_tokens": 7},
        },
    )


def client(path, answers):
    def handle(request):
        assert request.headers["authorization"] == "Bearer mock"
        return response(answers.pop(0))

    return ArkClient(mock=httpx.MockTransport(handle), ledger=path / "ledger.db")


async def test_ark_retry_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("VOLCENGINE_PRO_MODEL", PRO)
    out = Artifacts(tmp_path, "test")
    api = client(tmp_path, [403, {"steps": ["bad"]}, {"steps": ["tap"]}])
    assert (await api.ask(out, Plan, "规划")).steps == ["tap"]
    rows = [
        json.loads(s) for s in (out.path / "events.jsonl").read_text(encoding="utf8").splitlines()
    ]
    assert [e["model"] for e in rows] == [PRO, LITE, LITE]
    assert api.calls == 3 and api.tokens == 14 and api.elapsed_ms > 0
    api = client(tmp_path, [{"changed": 1}, {"changed": "true"}, {"changed": True, "foo": 3}])
    with pytest.raises(RuntimeError):
        await api.ask(out, Change, "校验")
    assert api.calls == 3
    with pytest.raises(ValueError):
        ArkClient(ledger=tmp_path / "other")
    monkeypatch.setenv("VOLCENGINE_PRO_MODEL", "invalid")
    with pytest.raises(ValueError):
        ArkClient()


async def test_budget(tmp_path):
    api = client(tmp_path, [{"changed": True}])
    for _ in range(59):
        reserve(api.ledger, LITE)
    out = Artifacts(tmp_path, "test")
    assert (await api.ask(out, Change, "校验")).changed
    with pytest.raises(BudgetExceeded):
        await client(tmp_path, []).ask(out, Change, "校验")


target = {"page": "target"}
hit = {"changed": True}
miss = {"changed": False}
retry = {"action": "retry"}
patch = {"action": "calibrate"}


def build(rack, *answers, count=1):
    api = client(rack.cfg.artifacts, [{"steps": ["tap"] * count}, *answers])
    return WeaverBrain(rack.runner, api)


async def test_two_steps(rack):
    brain = build(rack, target, hit, target, hit, count=2)
    assert await brain.run(2)
    assert len(rack.taps) == 2 and len(set(rack.traces)) == 1
    assert [e["state"] for e in rack.logs() if e["event"] == "state"] == ["Decide"] + [
        "Observe",
        "Decide",
        "Act",
        "Verify",
    ] * 2
    with pytest.raises(ValueError):
        await brain.run(9)


async def test_no_change_retry(rack, monkeypatch):
    original = rig.grid

    def drop_first(center, count):
        return original(center, max(0, count - 1))

    monkeypatch.setattr(rig, "grid", drop_first)
    brain = build(rack, target, miss, retry, target, hit)
    assert await brain.run(1)
    assert 2 <= math.dist(*rack.taps) <= 10 and not rack.patches


async def test_popup(rack, monkeypatch):
    original = rig.grid

    def popup(center, count):
        im = original(center, count)
        if not rack.taps:
            cv2.rectangle(im, (40, 230), (320, 470), (90, 90, 90), -1)
            cv2.rectangle(im, (245, 240), (295, 290), (0, 120, 255), -1)
            cv2.drawMarker(im, (270, 265), (255, 255, 255), cv2.MARKER_TILTED_CROSS, 36, 6)
        return im

    monkeypatch.setattr(rig, "grid", popup)
    brain = build(rack, {"page": "popup"}, {"action": "close"}, hit, target, hit)
    assert await brain.run(1)
    assert rack.taps[0] == pytest.approx((810, 795), abs=6)
    assert len(rack.taps) == 2


async def test_repeated_miss_stop(rack):
    rack.drop = True
    brain = build(rack, target, miss, retry, target, miss, patch, target, miss)
    assert not await brain.run(1)
    assert len(rack.taps) == 3 and len(rack.patches) == 1
    assert list(brain.out.path.glob("*-stopped.png"))
    assert rack.logs()[-1]["success"] is False


async def test_recover_drift(rack):
    rack.inject = True
    brain = build(rack, target, miss, retry, target, hit)
    assert await brain.run(1)
    assert len(rack.patches) == 1 and len(rack.taps) == 2


async def test_alarm_and_no_reset(rack):
    rack.alarm = "ws"
    assert not await build(rack, target).run(1)
    assert rack.runner.gw.stopped.is_set() and not rack.taps


@pytest.mark.parametrize("answers", [[{"page": "unknown"}], [target, miss], [{"page": "popup"}]])
async def test_uncertain_stops(rack, answers):
    brain = build(rack, *answers)
    assert not await brain.run(1)
    assert len(rack.taps) <= 1 and brain.ark.calls == 1 + len(answers)


async def test_pro_refuses_recovery(rack):
    rack.drop = True
    assert not await build(rack, target, miss, {"action": "stop"}).run(1)
    assert len(rack.taps) == 1


async def test_busy_then_offset(rack):
    rack.busy = 1
    rack.miss_mm = 10
    brain = build(rack, target, target, hit, patch, target, hit)
    assert not await brain.run(1)
    assert len(rack.taps) == 3 and len(rack.patches) == 1


async def test_plan_mismatch(rack):
    brain = build(rack, count=2)
    assert not await brain.run(1)
    assert not rack.taps

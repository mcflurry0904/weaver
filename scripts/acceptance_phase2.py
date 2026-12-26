"""准备八槽台面，通过本机管理接口检查每轮动作和叠图。"""

import json
import sys
import time
from pathlib import Path

import httpx
import yaml
from acceptance import GW, require, send

SLOTS = [f"phone_{n:02}" for n in range(1, 9)]
RACK = "/api/v1/racks/rack_01"


def stage_config(folder):
    # 降低同时读回两路 WebGL 画面的频率，分辨率、视场角和槽位保持原值。
    config = Path("../virtual-loom-3d/config")
    data = yaml.safe_load((config / "presets/matrix_8.yaml").read_text(encoding="utf8"))
    data["machine_config"] = str((config / "machine.yaml").resolve())
    data["cameras"]["sentry"]["fps"] = 2
    data["cameras"]["hand"]["fps"] = 4
    (folder / "stage.yaml").write_text(yaml.safe_dump(data), encoding="utf8")
    (folder / "device_profiles.yaml").write_text(
        (config / "device_profiles.yaml").read_text(encoding="utf8"), encoding="utf8"
    )


def prepare(folder):
    # 八槽无头渲染与网关共享本机资源。保持严格新帧和两秒坐标门禁。
    preset = Path("config/presets/virtual.yaml")
    cfg = yaml.safe_load(preset.read_text(encoding="utf8"))
    cfg.update(frame_timeout_s=25, max_age_ms=2000, poll_ms=75)
    (folder / "matrix.yaml").write_text(yaml.safe_dump(cfg), encoding="utf8")
    slots = httpx.get(GW + "/slots", trust_env=False).raise_for_status().json()["slots"]
    require(sorted(s["slot_id"] for s in slots) == SLOTS, "expected matrix_8")
    for k in SLOTS:
        mode = "feed_scroll" if k in SLOTS[1::2] else "target_grid"
        require(send(k, "mock_mode_change", mode=mode)["mock_mode"] == mode, "mode mismatch")


def verify(client, out):
    def get(url):
        return client.get(url).raise_for_status().json()

    def events(trace):
        return get("/api/v1/traces/" + trace)["events"]

    def wait_for(fn, seconds=120):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                value = fn()
                if value:
                    return value
            except httpx.ConnectError:
                pass
            time.sleep(0.6)
        raise RuntimeError(f"timeout in {out}")

    wait_for(lambda: get("/health")["healthy"])
    require(len(get(RACK + "/slots")) == 8, "missing slots")
    page = client.get("/").raise_for_status()
    require("槽位监控" in page.text and "text/html" in page.headers["content-type"], "控制台未就绪")
    report = dict(
        health=get("/health"), web=page.status_code, slots=len(get(RACK + "/slots")), actions=[]
    )

    def check(trace):
        rows = wait_for(lambda: finished(events(trace)))
        meta = next(e for e in rows if e["event"] == "dispatch")
        k = meta["slot_id"]
        require(
            any(e["event"] == "verified" and e["payload"]["hit"] for e in rows),
            f"{k} unverified {trace}: {rows[-1]}",
        )
        action = next(e["payload"]["intent"]["type"] for e in rows if e["event"] == "intent")
        require(action == ("swipe" if k in SLOTS[1::2] else "tap"), "wrong policy")
        name = next(
            e["payload"]["file"]
            for e in rows
            if e["event"] == "snapshot" and e["payload"]["stage"] == "verification"
        )
        png = client.get(f"/api/v1/traces/{trace}/artifacts/{name}").raise_for_status()
        require(
            png.headers["content-type"] == "image/png" and png.content.startswith(b"\x89PNG"),
            "invalid PNG",
        )
        latest = client.get(f"/api/v1/slots/{k}/latest-overlay.png").raise_for_status()
        require(latest.content.startswith(b"\x89PNG"), "bad latest overlay")
        (out / f"{k}-{trace}.png").write_bytes(png.content)
        report["actions"].append(
            dict(
                slot=k,
                trace=trace,
                action=action,
                png_bytes=len(png.content),
                latest_status=latest.status_code,
                **meta["payload"],
            )
        )
        print(k, trace, action, meta["payload"]["priority"], "verified", flush=True)

    def finished(rows):
        return (
            rows
            if any(e["event"] in {"completed", "failed", "skipped", "drift"} for e in rows)
            else None
        )

    def scheduled():
        result = {}
        for t in get("/api/v1/traces?limit=100"):
            if t["slot_id"] and any(
                e["event"] == "dispatch" and e["payload"]["priority"] == "NORMAL"
                for e in events(t["trace_id"])
            ):
                result[t["trace_id"]] = t["slot_id"]
        return list(reversed(result)) if len(set(result.values())) >= 2 else None

    traces = wait_for(scheduled, 210)
    for trace in traces[:-1]:
        check(trace)
    scheduled_slots = {events(trace)[0]["slot_id"] for trace in traces}
    injected = []
    for k in SLOTS:
        if k not in scheduled_slots:
            r = client.post(
                RACK + f"/slots/{k}/tasks", json={"kind": "run_once"}
            ).raise_for_status()
            injected.append(r.json()["trace_id"])
    for trace in [traces[-1], *injected]:
        check(trace)
    client.post(RACK + "/pause").raise_for_status()
    wait_for(lambda: not get(RACK)["running"])
    report["rack"] = get(RACK)
    report["states"] = get(RACK + "/slots")
    require(all(s["completed"] for s in report["states"]), "incomplete slot")
    require(
        report["rack"]["power_supported"]
        and all(s["battery_pct"] is not None for s in report["states"]),
        "no telemetry",
    )
    require(any(a["expired"] for a in report["actions"]), "no expired grants")
    require(any(a["preempt"] for a in report["actions"]), "no preemption")
    require(report["rack"]["breaker"] == "CLOSED", "circuit open")
    (out / "phase2.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("verified", len(report["actions"]), "actions on 8 slots", out)


if __name__ == "__main__":
    if sys.argv[1] == "stage":
        stage_config(Path(sys.argv[2]))
    elif sys.argv[1] == "prepare":
        prepare(Path(sys.argv[2]))
    else:
        with httpx.Client(base_url="http://127.0.0.1:8790", trust_env=False, timeout=10) as client:
            verify(client, Path(sys.argv[2]))

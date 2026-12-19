"""External matrix setup and black-box verification via the local management API."""

import json
import sys
import time
from pathlib import Path

import httpx
from acceptance import GW, require, send

SLOTS = [f"phone_{n:02}" for n in range(1, 9)]
RACK = "/api/v1/racks/rack_01"


def prepare():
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

    def wait_for(fn, seconds=50):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                value = fn()
                if value:
                    return value
            except httpx.ConnectError:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"timeout in {out}")

    wait_for(lambda: get("/health")["healthy"])
    require(len(get(RACK + "/slots")) == 8, "missing slots")
    report = dict(health=get("/health"), slots=8, actions=[])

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
        report["actions"].append(dict(slot=k, trace=trace, action=action, **meta["payload"]))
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

    traces = wait_for(scheduled, 120)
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
    report["rack"] = client.post(RACK + "/pause").raise_for_status().json()
    wait_for(lambda: not get(RACK)["running"])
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
    if sys.argv[1] == "prepare":
        prepare()
    else:
        with httpx.Client(base_url="http://127.0.0.1:8790", trust_env=False, timeout=10) as client:
            verify(client, Path(sys.argv[2]))

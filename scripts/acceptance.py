"""External virtual-stage fixture. No simulator state is passed to Weaver."""

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path

import httpx
import yaml
from websockets.sync.client import connect

SIM = "http://127.0.0.1:8770"
GW = "http://127.0.0.1:8760/api/v1/racks/rack_01"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def send(slot, kind, **fields):
    with connect("ws://127.0.0.1:8770/ws/stage", proxy=None, close_timeout=2) as ws:
        require(json.loads(ws.recv(timeout=8))["type"] == "world_init", "stage not ready")
        ws.send(json.dumps(dict(type=kind, slot_id=slot, **fields)))
        while True:
            event = json.loads(ws.recv(timeout=8))
            if event["type"] == "slots_updated":
                return selected(event["slots"], slot)


def selected(slots, slot):
    return next(s for s in slots if s["slot_id"] == slot)


def run_once(slot, policy):
    cmd = [
        str(Path(sys.executable).with_name("weaver.exe")),
        "run",
        "--preset",
        "virtual",
        "--count",
        "1",
        "--slot",
        slot,
        "--policy",
        policy,
    ]
    result = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, timeout=100)
    print(result.stdout.strip(), flush=True)
    result.check_returncode()
    trace = Path(result.stdout.strip().split()[-1])
    events = [
        json.loads(line)
        for line in (trace / "events.jsonl").read_text(encoding="utf8").splitlines()
    ]
    verified = [e for e in events if e["event"] == "verified"][-1]
    require(verified["hit"] and events[-1]["success"], "action was not verified")
    action = [e["intent"] for e in events if e["event"] == "intent"][-1]
    if policy == "target_grid":
        require(
            action["type"] == "tap"
            and action["dwell_ms"] == 80
            and verified["signal"] == "tap_counter",
            "no persistent tap evidence",
        )
    else:
        require(
            action["type"] == "swipe"
            and action["start_px"][1] > action["end_px"][1]
            and verified["shift_px"] > 0,
            "no upward scroll",
        )
    require(any(trace.glob("*-verification.png")), "missing comparison")
    return {"trace": str(trace), "intent": action, "verification": verified}, events


def error_metrics(truth, measured):
    def yaw(q):
        return math.degrees(math.atan2(q[1][1] - q[0][1], q[1][0] - q[0][0]))

    errors = [math.dist(a, b) for a, b in zip(truth, measured, strict=True)]
    return dict(
        corner_errors_mm=errors,
        max_error_mm=max(errors),
        yaw_error_deg=abs((yaw(measured) - yaw(truth) + 180) % 360 - 180),
    )


def drift(slot, folder, report):
    with httpx.Client(trust_env=False, timeout=10) as http:

        def gateway():
            return selected(http.get(GW + "/slots").raise_for_status().json()["slots"], slot)[
                "calibration_points"
            ]["physical_mm"]

        def physical():
            # This export computes corners from pose + dimensions, ignoring cached calibration.
            export = http.get(SIM + "/api/slots/export-phones-yaml").raise_for_status().text
            return yaml.safe_load(export)["phones"][slot]["calibration_points"]["physical_mm"]

        pose = selected(http.get(SIM + "/api/slots").raise_for_status().json(), slot)["pose"]
        original = gateway()
        x, y = pose["center_mm"]
        new_pose = dict(center_mm=[x + 6, y - 4], yaw_deg=pose["yaw_deg"] + 5)
        moved = send(slot, "slot_pose_dragged", **new_pose)
        require(moved["pose_drifted"] and moved["pose"] == new_pose, "injection failed")
        require(gateway() == original, "gateway calibration changed during injection")
        frozen = folder / "injected.json"
        frozen.write_text(
            json.dumps(
                dict(pose=new_pose, physical_mm=physical(), gateway_before=original), indent=2
            )
        )
        trial, events = run_once(slot, "target_grid")
        truth = json.loads(frozen.read_text())["physical_mm"]
        actual = gateway()
        sequence = [e["event"] for e in events]
        require(
            sequence.count("patched") == 1
            and sequence.index("CALIBRATION_DRIFT")
            < sequence.index("patched")
            < sequence.index("hand")
            < sequence.index("executed")
            < sequence.index("verified"),
            "missing automatic recovery",
        )
        require(
            actual == events[sequence.index("patched")]["physical_mm"] and actual != original,
            "gateway readback mismatch",
        )
        report["drift"] = dict(
            **trial,
            **error_metrics(truth, actual),
            auto_patch=True,
            gateway_after=actual,
            injected=truth,
            physical_after_gateway_put=physical(),
        )
        print(json.dumps(report["drift"], indent=2), flush=True)
        require(
            report["drift"]["max_error_mm"] < 1 and report["drift"]["yaw_error_deg"] < 0.5,
            "geometry outside tolerance",
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=["target", "drift", "feed", "all"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("slot")
    parser.add_argument("count", type=int)
    args = parser.parse_args()
    slot = args.slot
    report = {"scenario": args.scenario, "slot": slot, "passed": False}

    def perform(policy):
        require(
            send(slot, "mock_mode_change", mode=policy)["mock_mode"] == policy, "mode switch failed"
        )
        report[policy] = []
        for _ in range(args.count):
            trial, _ = run_once(slot, policy)
            report[policy].append(trial)
            print(policy, trial["verification"], flush=True)

    try:
        if args.scenario != "feed":
            perform("target_grid")
        if args.scenario in ("drift", "all"):
            drift(slot, args.folder, report)
        if args.scenario in ("feed", "all"):
            perform("feed_scroll")
        report["passed"] = True
    finally:
        path = args.folder / "acceptance.json"
        path.write_text(json.dumps(report, indent=2))
        print("Report", path, flush=True)


if __name__ == "__main__":
    main()

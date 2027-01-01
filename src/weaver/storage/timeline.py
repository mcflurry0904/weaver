import json
from collections import defaultdict
from typing import Any

import aiosqlite


async def timeline(
    db: aiosqlite.Connection, rack: str, slot: str, limit: int
) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """
    WITH recent AS (
      SELECT trace_id, MAX(id) last_id FROM events
      WHERE rack_id=? AND ((slot_id=? AND event IN
      ('dispatch','completed','failed','awaiting_approval','drift','CALIBRATION_DRIFT',
      'pause','resume','thermal.throttle','thermal.recovered','patched','ORIENTATION_ANOMALY','snapshot','intent'))
      OR (slot_id IS NULL AND event IN ('hardware.alarm','estop','CIRCUIT_OPEN','breaker.closed','pause','resume')))
      GROUP BY trace_id ORDER BY last_id DESC LIMIT ?
    )
    SELECT e.trace_id,e.ts_ms,e.event,e.payload FROM recent r JOIN events e
    ON r.trace_id=e.trace_id WHERE e.rack_id=? AND (e.slot_id=? OR e.slot_id IS NULL)
    AND e.event!='power.telemetry' ORDER BY r.last_id DESC,e.id""",
        (rack, slot, limit, rack, slot),
    )
    grouped: dict[str, list[aiosqlite.Row]] = defaultdict(list)
    for row in rows:
        grouped[row[0]].append(row)
    items = []
    for trace, events in grouped.items():
        files: dict[str, str] = {}
        data = {}
        status = events[0][2]
        for _, _ts, name, body in events:
            p = json.loads(body)
            data[name] = p
            if name == "snapshot":
                stage = p.get("stage", "overlay")
                if stage == "before":
                    # 同一 trace 重新观察时，禁止沿用上次尝试的预览或后图。
                    for key in ("preview", "overlay", "after"):
                        files.pop(key, None)
                if not p["file"].endswith("-verification.png"):
                    files[stage] = f"/api/v1/traces/{trace}/artifacts/{p['file']}"
            if name in {
                "completed",
                "drift",
                "failed",
                "awaiting_approval",
                "hardware.alarm",
                "estop",
                "CIRCUIT_OPEN",
            }:
                status = name
        dispatch = data.get("dispatch", {})
        action = data.get("intent", {}).get("intent", {}).get("type") or dispatch.get(
            "kind", status
        )
        action = dispatch.get("phase") or action
        label = dispatch.get("label") or {
            "pause": "暂停",
            "resume": "恢复",
            "thermal.throttle": "过热保护",
            "thermal.recovered": "温度恢复",
            "CIRCUIT_OPEN": "熔断锁定",
            "breaker.closed": "解除熔断",
            "tap": "点击靶心",
            "swipe": "上滑浏览",
            "recalibrate": "视觉重标定",
            "recover": "漂移纠偏",
            "run_once": "视觉观察",
            "estop": "硬件急停",
            "hardware.alarm": "硬件告警",
            "dispatch": "观察中",
        }.get(action, action)
        items.append(
            dict(
                step_id=dispatch.get("step_id") or trace,
                trace_id=trace,
                macro_run_id=dispatch.get("macro_run_id"),
                label=label,
                action_type=action,
                status=status,
                duration_ms=max(0, events[-1][1] - events[0][1]),
                ts_ms=events[0][1],
                overlay_url=files.get("preview")
                or files.get("overlay")
                or files.get("before")
                or files.get("observe"),
                raw_url=files.get("before") or files.get("observe") or files.get("after"),
                before_url=files.get("before"),
                after_url=files.get("after"),
                error=data[status].get("reason")
                or data[status].get("body", {}).get("reason")
                or None,
                verification=data.get("verified"),
                survey=data.get("CALIBRATION_DRIFT") or data.get("survey"),
            )
        )
    return items


async def history(
    db: aiosqlite.Connection, rack: str, slot: str, limit: int
) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """SELECT ts_ms,payload FROM events WHERE rack_id=?
      AND event='power.telemetry' ORDER BY id DESC LIMIT ?""",
        (rack, limit),
    )
    return [
        {"ts_ms": ts, **slots[slot]}
        for ts, p in reversed(list(rows))
        if slot in (slots := json.loads(p).get("slots", {}))
    ]


async def swimlane(
    db: aiosqlite.Connection, rack: str, since: int, now: int
) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """SELECT d.slot_id,d.trace_id,d.ts_ms start_ms,
        COALESCE(MAX(e.ts_ms),?) end_ms,json_extract(d.payload,'$.source') source,
        json_extract(d.payload,'$.macro_run_id') macro_run_id
        FROM events d LEFT JOIN events e ON e.rack_id=d.rack_id AND e.trace_id=d.trace_id
        AND e.event IN ('completed','failed','drift','awaiting_approval')
        WHERE d.rack_id=? AND d.event='dispatch' AND d.ts_ms>=? AND COALESCE(json_extract(d.payload,'$.mock'),0)=0
        GROUP BY d.id ORDER BY d.id""",
        (now, rack, since),
    )
    return [dict(r) for r in rows]

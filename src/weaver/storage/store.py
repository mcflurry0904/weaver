import json
from pathlib import Path
from typing import Any

import aiosqlite

from ..clients.camera import now_ms
from ..macros.models import MacroRun
from ..models import SlotSnapshot
from . import timeline

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
CREATE TABLE IF NOT EXISTS handoff(rack TEXT PRIMARY KEY, owner TEXT);
CREATE TABLE IF NOT EXISTS macro_runs(
 run_id TEXT PRIMARY KEY, rack_id TEXT, slot_id TEXT, status TEXT, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS macro_queue ON macro_runs(rack_id,status);
CREATE TABLE IF NOT EXISTS macro_goals(run_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS macro_steps(step_id TEXT PRIMARY KEY,run_id TEXT,ordinal INTEGER,data TEXT);
CREATE TABLE IF NOT EXISTS hitl_decisions(run_id TEXT, ordinal INTEGER,data TEXT,PRIMARY KEY(run_id,ordinal));
-- 一次写入同时更新主记录、步骤和审批，断电也不会留下半次授权。
CREATE TRIGGER IF NOT EXISTS macro_materialize AFTER INSERT ON macro_runs BEGIN
 INSERT OR REPLACE INTO macro_goals VALUES(new.run_id,json_extract(new.data,'$.goal'));
 INSERT OR REPLACE INTO macro_steps SELECT json_extract(value,'$.step_id'),new.run_id,key,value
 FROM json_each(new.data,'$.steps');
 INSERT OR IGNORE INTO hitl_decisions SELECT new.run_id,key,value FROM json_each(new.data,'$.decisions');
END;
CREATE TABLE IF NOT EXISTS slots(
 rack TEXT, slot TEXT, data TEXT NOT NULL, PRIMARY KEY(rack,slot));
CREATE TABLE IF NOT EXISTS racks(
 rack TEXT PRIMARY KEY, paused INTEGER, breaker TEXT);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, ts_ms INTEGER, rack_id TEXT, slot_id TEXT,
 trace_id TEXT NOT NULL, event TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS rack_events ON events(rack_id,slot_id,event,id);
CREATE INDEX IF NOT EXISTS trace_events ON events(trace_id,id);
CREATE INDEX IF NOT EXISTS slot_events ON events(slot_id,event,id);
"""


class StateStore:
    """Single-statement writes in autocommit mode, safe across async producers."""

    def __init__(self, path: Path):
        self.path = path
        self.db: aiosqlite.Connection | None = None

    def _conn(self) -> aiosqlite.Connection:
        if self.db is None:
            raise RuntimeError("store not open")
        return self.db

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(self.path, isolation_level=None)
        db.row_factory = aiosqlite.Row
        try:
            await db.executescript(SCHEMA)
        except BaseException:
            await db.close()
            raise
        self.db = db

    async def close(self) -> None:
        if self.db is not None:
            await self.db.close()
            self.db = None

    async def healthy(self) -> bool:
        if self.db is None:
            return False
        try:
            return bool(await self.db.execute_fetchall("SELECT 1"))
        except (ValueError, aiosqlite.Error):
            return False

    async def handoff(self, rack: str) -> str | None:
        rows = await self._conn().execute_fetchall(
            "SELECT owner FROM handoff WHERE rack=?", (rack,)
        )
        return next((r[0] for r in rows), None)

    async def set_handoff(self, rack: str, owner: str | None) -> None:
        await self._conn().execute("INSERT OR REPLACE INTO handoff VALUES(?,?)", (rack, owner))

    async def timeline(self, rack: str, slot: str, limit: int) -> list[dict[str, Any]]:
        return await timeline.timeline(self._conn(), rack, slot, limit)

    async def history(self, rack: str, slot: str, limit: int) -> list[dict[str, Any]]:
        return await timeline.history(self._conn(), rack, slot, limit)

    async def swimlane(self, rack: str, seconds: int) -> list[dict[str, Any]]:
        now = now_ms()
        return await timeline.swimlane(self._conn(), rack, now - seconds * 1000, now)

    async def save_runs(self, runs: list[MacroRun]) -> None:
        await self._conn().execute(
            """INSERT OR REPLACE INTO macro_runs
            SELECT json_extract(value,'$.run_id'),json_extract(value,'$.rack_id'),
            json_extract(value,'$.slot_id'),json_extract(value,'$.status'),value FROM json_each(?)""",
            (json.dumps([r.model_dump() for r in runs], allow_nan=False),),
        )

    async def macro_runs(self, rack: str, run_id: str | None = None) -> list[MacroRun]:
        rows = await self._conn().execute_fetchall(
            """SELECT data FROM macro_runs WHERE rack_id=? AND
            ((? IS NULL AND status IN ('QUEUED','APPROVED','AWAITING_APPROVAL','RUNNING')) OR run_id=?)
            ORDER BY json_extract(data,'$.position')""",
            (rack, run_id, run_id),
        )
        return [MacroRun.model_validate_json(row[0]) for row in rows]

    async def save_slot(self, rack: str, s: SlotSnapshot) -> None:
        await self._conn().execute(
            "INSERT OR REPLACE INTO slots VALUES(?,?,?)", (rack, s.slot_id, s.model_dump_json())
        )

    async def slots(self, rack: str) -> dict[str, SlotSnapshot]:
        rows = await self._conn().execute_fetchall(
            "SELECT slot,data FROM slots WHERE rack=?", (rack,)
        )
        return {r[0]: SlotSnapshot.model_validate_json(r[1]) for r in rows}

    async def save_rack(self, rack: str, paused: bool, breaker: str) -> None:
        await self._conn().execute(
            "INSERT OR REPLACE INTO racks VALUES(?,?,?)", (rack, paused, breaker)
        )

    async def rack(self, rack: str) -> tuple[bool, str]:
        rows = await self._conn().execute_fetchall(
            "SELECT paused,breaker FROM racks WHERE rack=?", (rack,)
        )
        row = next(iter(rows), None)
        return (bool(row[0]), str(row[1])) if row else (False, "CLOSED")

    async def log(
        self, rack: str, slot: str | None, trace: str, event: str, /, **data: Any
    ) -> None:
        await self._conn().execute(
            "INSERT INTO events(ts_ms,rack_id,slot_id,trace_id,event,payload) VALUES(?,?,?,?,?,?)",
            (
                data.pop("ts_ms", now_ms()),
                rack,
                slot,
                trace,
                event,
                json.dumps(data, allow_nan=False),
            ),
        )

    async def traces(
        self, limit: int = 50, *, rack: str | None = None, slot: str | None = None
    ) -> list[dict[str, Any]]:
        rows = await self._conn().execute_fetchall(
            """WITH recent AS (
                SELECT trace_id, rack_id, MAX(slot_id) slot_id, MIN(ts_ms) started_ms,
                       MAX(ts_ms) updated_ms, COUNT(*) event_count, MAX(id) latest_id
                FROM events WHERE (? IS NULL OR rack_id=?) AND (? IS NULL OR slot_id=?)
                GROUP BY trace_id, rack_id ORDER BY latest_id DESC LIMIT ?
            )
            SELECT r.trace_id, r.rack_id, r.slot_id, r.started_ms, r.updated_ms, r.event_count,
                   e.event latest_event
            FROM recent r JOIN events e ON e.id=r.latest_id ORDER BY r.latest_id DESC""",
            (rack, rack, slot, slot, limit),
        )
        return [dict(row) for row in rows]

    async def events(self, trace: str, *, rack: str | None = None) -> list[dict[str, Any]]:
        rows = await self._conn().execute_fetchall(
            "SELECT * FROM events WHERE trace_id=? AND (? IS NULL OR rack_id=?) ORDER BY id",
            (trace, rack, rack),
        )
        return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    async def latest_overlay(self, slot: str, *, rack: str | None = None) -> tuple[str, str] | None:
        rows = await self._conn().execute_fetchall(
            """SELECT trace_id,payload FROM events WHERE slot_id=? AND event='snapshot' AND (? IS NULL OR rack_id=?) ORDER BY id DESC LIMIT 1""",
            (slot, rack, rack),
        )
        row = next(iter(rows), None)
        if not row:
            return None
        return row[0], json.loads(row[1])["file"]

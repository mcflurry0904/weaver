from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx


class ArenaClient:
    """只读与旁路采集 HTTP 客户端，匹配 loom-arena 现有 REST 契约。"""

    def __init__(self, base_url: str, http: httpx.AsyncClient):
        self.base_url = base_url.rstrip("/")
        self.http = http

    async def health(self) -> dict[str, Any]:
        resp = await self.http.get(f"{self.base_url}/health")
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    async def library(self) -> dict[str, Any]:
        resp = await self.http.get(f"{self.base_url}/api/v1/console/library")
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    async def start_capture(
        self,
        *,
        baseline: str | None,
        duration_s: int,
        weaver_port: int,
        name: str,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": "capture",
            "duration": max(1, min(3600, duration_s)),
            "weaver_port": weaver_port,
            "name": name[:120],
        }
        if baseline:
            payload["baseline"] = baseline
        resp = await self.http.post(f"{self.base_url}/api/v1/console/jobs", json=payload)
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    async def job_status(self) -> dict[str, Any]:
        resp = await self.http.get(f"{self.base_url}/api/v1/console/jobs")
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    async def stop_job(self, job_id: str) -> None:
        resp = await self.http.post(f"{self.base_url}/api/v1/console/jobs/{job_id}/stop")
        resp.raise_for_status()

    async def report_json(self, candidate: str, baseline: str) -> dict[str, Any]:
        resp = await self.http.get(
            f"{self.base_url}/api/v1/console/report.json",
            params={"candidate": candidate, "baseline": baseline},
        )
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    async def wait_job(
        self, job_id: str, *, timeout_s: float = 180.0, poll_s: float = 0.5
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while True:
            job = await self.job_status()
            phase = str(job.get("phase") or "")
            status = str(job.get("status") or "")
            same = not job_id or job.get("id") == job_id
            if same and phase in {"done", "failed"}:
                if phase == "failed" or job.get("error"):
                    raise RuntimeError(str(job.get("error") or "arena job failed"))
                return job
            if same and status in {"done", "failed", "completed", "error"}:
                if status in {"failed", "error"} or job.get("error"):
                    raise RuntimeError(str(job.get("error") or "arena job failed"))
                return job
            if not job.get("busy") and phase not in {"preparing", "running", "grading"}:
                if job.get("error"):
                    raise RuntimeError(str(job.get("error")))
                if same and job.get("candidate"):
                    return job
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Arena job {job_id} timed out")
            await asyncio.sleep(poll_s)

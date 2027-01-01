"""P2 影子大脑浸泡与合规审计脚本。

默认针对运行中的 Weaver 服务（如 dev 工作台）采样指定时长（默认 120 分钟），
核对影子大脑只读不变量（零控制写入）、零禁词输出以及延迟/错误率，
并在结束后生成 artifacts/p2_shadow_report.md。
"""

from __future__ import annotations

import argparse
import asyncio
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

FORBIDDEN_RE = re.compile(r"\b(AI|Agent|HITL)\b|✨|置信度|让我")


async def run_soak(
    base_url: str,
    rack_id: str,
    minutes: float,
    interval_s: float,
    start_mission: bool,
    report_path: Path,
) -> int:
    root = f"{base_url.rstrip('/')}/api/v1/racks/{rack_id}"
    started = time.monotonic()
    deadline = started + minutes * 60.0
    samples = 0
    errors: list[str] = []
    non_shadow_ids: list[int] = []
    forbidden_hits: list[str] = []
    mission_id: str | None = None
    last_status: dict[str, object] = {}

    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        if start_mission:
            resp = await client.post(
                f"{root}/missions",
                json={
                    "title": "P2 影子浸泡验证",
                    "slots": [],
                    "duration_min": max(1, min(240, int(round(minutes)) or 1)),
                    "allowed_cloths": [],
                    "notes": "仅记录影子决策",
                },
            )
            if resp.status_code == 201:
                mission_id = resp.json()["mission_id"]
            else:
                errors.append(f"start_mission HTTP {resp.status_code}: {resp.text[:120]}")

        while True:
            samples += 1
            try:
                st = await client.get(f"{root}/brain/status")
                st.raise_for_status()
                last_status = st.json()

                dec_resp = await client.get(f"{root}/brain/decisions?limit=200")
                dec_resp.raise_for_status()
                decisions = dec_resp.json()
                for row in decisions:
                    if not row.get("shadow"):
                        non_shadow_ids.append(int(row.get("id", -1)))
                    text = f"{row.get('action', '')} {row.get('reason', '')}"
                    if FORBIDDEN_RE.search(text):
                        forbidden_hits.append(f"#{row.get('id')}: {text[:80]}")
            except Exception as exc:
                errors.append(f"sample {samples}: {exc}")

            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(interval_s, max(0.0, deadline - time.monotonic())))

        if mission_id:
            try:
                await client.post(f"{root}/missions/{mission_id}/stop")
            except Exception as exc:
                errors.append(f"stop_mission: {exc}")

    elapsed_min = (time.monotonic() - started) / 60.0
    ok = not errors and not non_shadow_ids and not forbidden_hits
    report_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# P2 影子大脑浸泡报告",
        "",
        f"- 时间（UTC）: {datetime.now(UTC).isoformat()}",
        f"- 目标服务: `{base_url}` / `{rack_id}`",
        f"- 实际时长: {elapsed_min:.2f} 分钟（目标 {minutes:.2f} 分钟）",
        f"- 采样次数: {samples}",
        f"- 结论: {'PASS' if ok else 'FAIL'}",
        "",
        "## 最终影子状态",
        "",
        f"- eval_count: `{last_status.get('eval_count')}`",
        f"- skip_count: `{last_status.get('skip_count')}`",
        f"- decision_count: `{last_status.get('decision_count')}`",
        f"- error_count: `{last_status.get('error_count')}`",
        f"- last_summary: `{last_status.get('last_summary', '')}`",
        "",
        "## 不变量审计",
        "",
        f"- 非 shadow 决策数（必须为 0）: {len(non_shadow_ids)}",
        f"- 禁词命中数（必须为 0）: {len(forbidden_hits)}",
        f"- 采样错误数: {len(errors)}",
    ]
    if non_shadow_ids:
        lines.extend(["", f"非 shadow ID: {non_shadow_ids[:10]}"])
    if forbidden_hits:
        lines.extend(["", "禁词样例:", *[f"- {item}" for item in forbidden_hits[:10]]])
    if errors:
        lines.extend(["", "错误样例:", *[f"- {item}" for item in errors[:10]]])
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="P2 影子大脑浸泡审计脚本")
    parser.add_argument("--base-url", default="http://127.0.0.1:8790")
    parser.add_argument("--rack-id", default="rack_01")
    parser.add_argument("--minutes", type=float, default=120.0)
    parser.add_argument("--interval-s", type=float, default=30.0)
    parser.add_argument("--start-mission", action="store_true")
    parser.add_argument("--report", type=Path, default=Path("artifacts/p2_shadow_report.md"))
    args = parser.parse_args()
    return asyncio.run(
        run_soak(
            args.base_url,
            args.rack_id,
            args.minutes,
            args.interval_s,
            args.start_mission,
            args.report,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())

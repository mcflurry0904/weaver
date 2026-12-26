"""火山分层调用。只记录通过约束的返回值，任何失败请求也占预算。"""

import asyncio
import base64
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter
from typing import Literal, TypeVar

import cv2
import httpx
from pydantic import Field

from ..artifacts import Artifacts
from ..models import Contract, Image

LITE = "doubao-seed-2-1-lite-260915"
PRO = "doubao-seed-2-1-pro-260915"
URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
LEDGER = Path(__file__).resolve().parents[3] / "artifacts" / "ark.sqlite"


class BudgetExceeded(RuntimeError):
    pass


class Plan(Contract):
    steps: list[Literal["tap", "swipe"]] = Field(min_length=1, max_length=8)


class Page(Contract):
    page: Literal["target", "feed", "popup", "unknown"]


class Change(Contract):
    changed: bool


class Recovery(Contract):
    action: Literal["retry", "calibrate", "close", "stop"]


Reply = TypeVar("Reply", Plan, Page, Change, Recovery)


def reserve(path: Path, model: str) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, model TEXT, tokens INTEGER DEFAULT 0)"
        )
        if db.execute("SELECT count(*) FROM calls").fetchone()[0] >= 60:
            raise BudgetExceeded("已用完 60 次预算")
        row = db.execute("INSERT INTO calls(model) VALUES (?)", (model,)).lastrowid
        assert row is not None
        return row


def picture(image: Image) -> dict[str, object]:
    payload = base64.b64encode(cv2.imencode(".png", image)[1]).decode("ascii")
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + payload}}


class ArkClient:
    def __init__(self, *, mock: httpx.MockTransport | None = None, ledger: Path = LEDGER):
        if mock is None and ledger != LEDGER:
            raise ValueError("真实请求必须共用预算")
        self.mock = mock
        self.ledger = ledger
        self.calls = 0
        self.tokens = 0
        self.elapsed_ms = 0.0
        self.lite = os.getenv("VOLCENGINE_LITE_MODEL", LITE)
        self.pro = os.getenv("VOLCENGINE_PRO_MODEL", PRO)
        if self.lite != LITE or self.pro not in (LITE, PRO):
            raise ValueError("模型不在白名单")

    async def ask(self, out: Artifacts, schema: type[Reply], prompt: str, *images: Image) -> Reply:
        model = self.pro if schema in (Plan, Recovery) else self.lite
        key = "mock" if self.mock else os.environ["VOLCENGINE_API_KEY"]
        content = [{"type": "text", "text": "只返回 JSON。" + prompt}, *map(picture, images)]
        body = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},
            "max_tokens": 160,
        }
        headers = {"Authorization": "Bearer " + key, "X-Client-Request-Id": out.trace}
        async with httpx.AsyncClient(
            transport=self.mock, timeout=22, follow_redirects=False
        ) as client:
            for attempt in range(3):
                body["model"] = model
                number = reserve(self.ledger, model)
                self.calls += 1
                start = perf_counter()
                tokens = 0
                status = 0
                result: Reply | None = None
                try:
                    async with asyncio.timeout(30):
                        response = await client.post(URL, headers=headers, json=body)
                    status = response.status_code
                    response.raise_for_status()
                    data = response.json()
                    tokens = int(data["usage"]["total_tokens"])
                    result = schema.model_validate_json(
                        data["choices"][0]["message"]["content"], strict=True
                    )
                    return result
                except (httpx.HTTPError, TimeoutError, KeyError, IndexError, TypeError, ValueError):
                    if status in (401, 403, 404) and model == PRO:
                        self.pro = LITE
                    elif attempt == 2 or (400 <= status < 500 and status not in (408, 429)):
                        raise RuntimeError(f"模型请求或格式异常，HTTP {status}") from None
                finally:
                    elapsed = (perf_counter() - start) * 1000
                    self.tokens += tokens
                    self.elapsed_ms += elapsed
                    with closing(sqlite3.connect(self.ledger)) as db, db:
                        db.execute("UPDATE calls SET tokens=? WHERE id=?", (tokens, number))
                    out.log(
                        "model",
                        number=number,
                        model=model,
                        role=schema.__name__,
                        prompt=prompt,
                        answer=result.model_dump() if result else None,
                        status=status,
                        tokens=tokens,
                        ms=elapsed,
                    )
                model = self.pro if schema in (Plan, Recovery) else self.lite
                await asyncio.sleep(0.1 * 2**attempt)
        raise RuntimeError("模型请求失败")

import json
from pathlib import Path

import cv2
import numpy as np
from numpy.typing import ArrayLike

from .clients.camera import now_ms
from .models import Image, Point


class Artifacts:
    def __init__(self, root: Path, trace: str):
        self.trace = trace
        self.path = root / trace
        self.path.mkdir(parents=True, exist_ok=True)
        self.index = 0

    def log(self, event: str, **fields: object) -> None:
        row = {"trace_id": self.trace, "ts_ms": now_ms(), "event": event, **fields}
        with (self.path / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")

    def overlay(
        self,
        stage: str,
        image: Image,
        quad: ArrayLike | None = None,
        target: Point | None = None,
        cards: tuple[float, ...] = (),
    ) -> None:
        im = image.copy()
        if quad is not None:
            cv2.polylines(im, [np.rint(np.asarray(quad)).astype(np.int32)], True, (10, 220, 50), 2)
        if target is not None:
            cv2.drawMarker(im, (round(target[0]), round(target[1])), (10, 210, 10))
        for y in cards:
            cv2.line(im, (20, round(y)), (160, round(y)), (30, 180, 20), 2)
        self.index += 1
        name = f"{self.index:02}-{stage}.png"
        (self.path / name).write_bytes(cv2.imencode(".png", im)[1].tobytes())
        self.log("snapshot", stage=stage, file=name, target=target, cards=cards)

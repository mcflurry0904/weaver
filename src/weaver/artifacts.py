import json
from pathlib import Path

import cv2
import numpy as np
from numpy.typing import ArrayLike

from .clients.camera import now_ms
from .models import ActionIntent, Image, Point, ScreenObservation, Slot, Swipe, Tap, Verification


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
            x, y = map(round, target)
            cv2.rectangle(im, (x - 55, y - 55), (x + 55, y + 55), (10, 190, 30), 2)
            cv2.drawMarker(im, (x, y), (0, 80, 240))
        for row in cards:
            cv2.line(im, (20, round(row)), (160, round(row)), (30, 180, 20), 2)
        self.index += 1
        name = f"{self.index:02}-{stage}.png"
        (self.path / name).write_bytes(cv2.imencode(".png", im)[1].tobytes())
        self.log("snapshot", stage=stage, file=name, target=target, cards=cards)

    def preview(self, obs: ScreenObservation, slot: Slot, intent: Tap | Swipe) -> None:
        """只在副本上标注当前意图。前后原图独立留档，不从拼图反裁。"""
        image = obs.image.copy()

        def point(xy: Point) -> tuple[int, int]:
            x, y = obs.from_screen(slot, xy)
            return round(x), round(y)

        color = (250, 100, 12)
        if isinstance(intent, Tap):
            xy = point(intent.pixel_xy)
            cv2.circle(image, xy, 32, color, 2, cv2.LINE_AA)
            cv2.drawMarker(image, xy, color, markerSize=24, thickness=2)
        else:
            cv2.arrowedLine(
                image,
                point(intent.start_px),
                point(intent.end_px),
                color,
                4,
                cv2.LINE_AA,
                tipLength=0.12,
            )
        self.overlay("preview", image)

    def comparison(
        self,
        before: ScreenObservation,
        after: ScreenObservation,
        intent: ActionIntent,
        result: Verification,
        endpoint: Point,
    ) -> None:
        panels = [before.image.copy(), after.image.copy()]
        green = (40, 175, 30)
        label = result.signal
        if isinstance(intent, Tap) and before.target:
            x, y = map(round, before.target)
            cv2.rectangle(panels[0], (x - 55, y - 55), (x + 55, y + 55), green, 2)
            cv2.drawMarker(panels[0], (x, y), (0, 70, 235), markerSize=23, thickness=2)
            cv2.circle(panels[1], (round(endpoint[0]), round(endpoint[1])), 6, (0, 100, 255), 2)
            label += f"   tap {intent.pixel_xy[0]:.0f}, {intent.pixel_xy[1]:.0f} px   {intent.dwell_ms} ms"
        if isinstance(intent, Swipe):
            for im, obs in zip(panels, [before, after], strict=True):
                for row in obs.cards:
                    cv2.rectangle(im, (32, round(row) - 10), (152, round(row) + 10), green, 2)
            if result.shift_px is not None:
                label += f"   up {result.shift_px:.1f} canvas px"
        if result.roi:
            left, t, r, b = result.roi
            for im in panels:
                crop = im[t:b, left:r]
                im[-160:-40, 40:320] = cv2.resize(crop, (280, 120), interpolation=cv2.INTER_NEAREST)
                cv2.rectangle(im, (left - 2, t - 2), (r + 2, b + 2), (255, 120, 0), 2)
            label += f"   {result.changed_pixels} changed px"
        title = np.full((70, 720, 3), 28, np.uint8)
        for offset, heading in ((15, "BEFORE"), (375, "AFTER / Z UP")):
            cv2.putText(
                title,
                heading,
                (offset, 24),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (255, 255, 255),
                1,
                cv2.LINE_AA,
            )
        cv2.putText(
            title,
            ("HIT   " if result.hit else "MISS   ") + label,
            (15, 54),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.48,
            (90, 220, 110) if result.hit else (70, 90, 255),
            1,
            cv2.LINE_AA,
        )
        self.overlay("verification", np.vstack((title, np.hstack(panels))))

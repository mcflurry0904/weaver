from __future__ import annotations

import base64
import logging
from typing import Literal

import cv2
import numpy as np

from ..brain.executor import _has_vision_model
from ..clients.llm import ImagePart, LLMError, LLMMessage, LLMRequest, LLMRouter
from ..models import ActionIntent, Point, ScreenObservation, Slot, Swipe, Tap, Verification
from .base import VisualPolicy
from .web_mock_feed import FeedPolicy
from .web_mock_target import TargetPolicy

logger = logging.getLogger(__name__)

_SAFE_X_MIN = 0.06
_SAFE_X_MAX = 0.94
_SAFE_Y_MIN = 0.12
_SAFE_Y_MAX = 0.92

_GRID_FALLBACKS: tuple[tuple[float, float], ...] = (
    (0.30, 0.35),
    (0.70, 0.35),
    (0.50, 0.52),
    (0.30, 0.68),
    (0.70, 0.68),
)

_TOY_GRID_CENTERS: tuple[tuple[float, float], ...] = (
    (0.28, 0.25),
    (0.72, 0.25),
    (0.28, 0.41),
    (0.72, 0.41),
    (0.28, 0.57),
    (0.72, 0.57),
    (0.28, 0.73),
    (0.72, 0.73),
)

_DRAW_STROKES: tuple[tuple[tuple[float, float], tuple[float, float]], ...] = (
    ((0.24, 0.30), (0.76, 0.30)),
    ((0.76, 0.30), (0.24, 0.66)),
    ((0.24, 0.66), (0.76, 0.66)),
    ((0.28, 0.26), (0.72, 0.70)),
    ((0.50, 0.24), (0.50, 0.72)),
    ((0.22, 0.48), (0.78, 0.48)),
)

_VLM_ACTION_SCHEMA = {
    "type": "object",
    "required": ["action", "x_norm", "y_norm"],
    "properties": {
        "action": {"type": "string", "enum": ["tap", "swipe"]},
        "x_norm": {"type": "number"},
        "y_norm": {"type": "number"},
        "end_x_norm": {"type": "number"},
        "end_y_norm": {"type": "number"},
        "reason": {"type": "string"},
    },
}


def _clamp_norm(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _norm_to_screen(obs: ScreenObservation, slot: Slot, xn: float, yn: float) -> Point:
    h, w = obs.image.shape[:2]
    cx = _clamp_norm(xn, _SAFE_X_MIN, _SAFE_X_MAX) * w
    cy = _clamp_norm(yn, _SAFE_Y_MIN, _SAFE_Y_MAX) * h
    return obs.to_screen(slot, (cx, cy))


def _visual_delta(
    before_img: np.ndarray,
    after_img: np.ndarray,
    *,
    threshold: int = 20,
    top_frac: float = 0.12,
    bottom_frac: float = 0.94,
) -> tuple[int, float, float]:
    if before_img.shape != after_img.shape or before_img.size == 0:
        return 0, 0.0, 0.0
    h, w = before_img.shape[:2]
    y0, y1 = int(h * top_frac), int(h * bottom_frac)
    x0, x1 = int(w * 0.04), int(w * 0.96)
    if y1 <= y0 or x1 <= x0:
        return 0, 0.0, 0.0
    diff = cv2.absdiff(before_img[y0:y1, x0:x1], after_img[y0:y1, x0:x1])
    gray = cv2.cvtColor(diff, cv2.COLOR_BGR2GRAY) if diff.ndim == 3 else diff
    changed_pixels = int(np.count_nonzero(gray > threshold))
    total = max(1, int(gray.size))
    return changed_pixels, changed_pixels / total, float(gray.mean())


def _find_interactive_centers(
    image: np.ndarray,
    *,
    min_sat: int = 55,
    min_val: int = 80,
    top_frac: float = 0.16,
    bottom_frac: float = 0.88,
) -> list[tuple[float, float]]:
    if image.ndim != 3 or image.size == 0:
        return []
    h, w = image.shape[:2]
    y0, y1 = int(h * top_frac), int(h * bottom_frac)
    x0, x1 = int(w * 0.06), int(w * 0.94)
    roi = image[y0:y1, x0:x1]
    if roi.size == 0:
        return []
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = np.asarray(((hsv[:, :, 1] >= min_sat) & (hsv[:, :, 2] >= min_val)).astype(np.uint8) * 255)
    mask = np.asarray(cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8)), np.uint8)
    mask = np.asarray(cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8)), np.uint8)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_area = max(120.0, roi.shape[0] * roi.shape[1] * 0.004)
    max_area = roi.shape[0] * roi.shape[1] * 0.45
    items: list[tuple[float, float, float]] = []
    for c in contours:
        area = cv2.contourArea(c)
        if area < min_area or area > max_area:
            continue
        bx, by, bw, bh = cv2.boundingRect(c)
        cx = x0 + bx + bw / 2.0
        cy = y0 + by + bh / 2.0
        items.append((area, cx, cy))
    items.sort(key=lambda t: t[0], reverse=True)
    centers: list[tuple[float, float]] = []
    for _, cx, cy in items:
        if all(((cx - ox) ** 2 + (cy - oy) ** 2) ** 0.5 >= 28.0 for ox, oy in centers):
            centers.append((cx, cy))
        if len(centers) >= 12:
            break
    return centers


async def _vlm_locate_action(
    llm: LLMRouter | None,
    obs: ScreenObservation,
    slot: Slot,
    *,
    goal_text: str,
    cloth_id: str,
    route: str,
    action_hint: Literal["tap", "swipe", "auto"],
    feed_helper: FeedPolicy,
) -> ActionIntent | None:
    if llm is None or not _has_vision_model(llm):
        return None
    ok, buf = cv2.imencode(".jpg", obs.image, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        return None
    img = ImagePart(data_b64=base64.b64encode(buf.tobytes()).decode("ascii"), media_type="image/jpeg")
    req = LLMRequest(
        messages=[
            LLMMessage(
                role="system",
                content=(
                    "你是织布机移动端界面定位器。根据当前手机画面与操作目标，返回一个归一化屏幕操作。\n"
                    '只输出严格 JSON：{"action":"tap|swipe","x_norm":0.5,"y_norm":0.5,'
                    '"end_x_norm":0.5,"end_y_norm":0.3,"reason":"简短中文原因"}。\n'
                    "坐标为相对画面宽高的 0~1 小数；避开顶栏状态栏（y<0.12）和底栏导航（y>0.92）。"
                ),
            ),
            LLMMessage(
                role="user",
                content=[
                    img,
                    {  # type: ignore[list-item]
                        "type": "text",
                        "text": (
                            f"机位={slot.slot_id} 魔法布={cloth_id or 'unknown'} "
                            f"路由={route or 'default'} "
                            f"建议类型={action_hint} 目标={goal_text}"
                        ),
                    },
                ],
            ),
        ],
        response_schema=_VLM_ACTION_SCHEMA,
        max_tokens=180,
        temperature=0.0,
    )
    try:
        resp = await llm.complete("vision", req)
    except LLMError as exc:
        logger.debug("vlm locate fallback for %s: %s", slot.slot_id, exc)
        return None
    payload = resp.parsed_json if isinstance(resp.parsed_json, dict) else None
    if not payload:
        return None
    raw_action = str(payload.get("action") or action_hint or "tap").strip().lower()
    if action_hint == "tap":
        raw_action = "tap"
    elif action_hint == "swipe":
        raw_action = "swipe"
    try:
        xn = float(payload["x_norm"])
        yn = float(payload["y_norm"])
    except (KeyError, TypeError, ValueError):
        return None
    if raw_action == "swipe":
        try:
            ex = float(payload.get("end_x_norm", xn))
            ey = float(payload.get("end_y_norm", max(_SAFE_Y_MIN, yn - 0.3)))
        except (TypeError, ValueError):
            return None
        start_px = _norm_to_screen(obs, slot, xn, yn)
        end_px = _norm_to_screen(obs, slot, ex, ey)
        if abs(end_px[0] - start_px[0]) + abs(end_px[1] - start_px[1]) < 24.0:
            return None
        return Swipe(
            phone_id=slot.slot_id,
            start_px=start_px,
            end_px=end_px,
            duration_ms=feed_helper._sample_duration_ms(slot, start_px, end_px),
        )
    return Tap(phone_id=slot.slot_id, pixel_xy=_norm_to_screen(obs, slot, xn, yn))


class WhackPolicy(VisualPolicy):
    def __init__(
        self,
        llm: LLMRouter | None = None,
        *,
        step_index: int = 0,
        cloth_id: str = "",
        route: str = "",
        hit_threshold: float = 2.0,
        dwell_ms: int | None = None,
        seed: int | None = None,
    ) -> None:
        self._llm = llm
        self._step_index = max(0, step_index)
        self._cloth_id = cloth_id
        self._route = route
        self._target = TargetPolicy(threshold=hit_threshold, dwell_ms=dwell_ms)
        self._feed = FeedPolicy(seed=seed)

    def decide(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None:
        if obs.target is not None:
            return self._target.decide(obs, slot)
        centers = _find_interactive_centers(obs.image, min_sat=55, min_val=80)
        if centers:
            cx, cy = centers[self._step_index % len(centers)]
            return Tap(phone_id=slot.slot_id, pixel_xy=obs.to_screen(slot, (cx, cy)))
        xn, yn = _TOY_GRID_CENTERS[self._step_index % len(_TOY_GRID_CENTERS)]
        return Tap(phone_id=slot.slot_id, pixel_xy=_norm_to_screen(obs, slot, xn, yn))

    async def decide_async(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None:
        if obs.target is not None:
            return self._target.decide(obs, slot)
        vlm_intent = await _vlm_locate_action(
            self._llm,
            obs,
            slot,
            goal_text="定位高亮目标、地鼠洞或可点击的玩具卡片并点击",
            cloth_id=self._cloth_id,
            route=self._route,
            action_hint="tap",
            feed_helper=self._feed,
        )
        if vlm_intent is not None:
            return vlm_intent
        return self.decide(obs, slot)

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        if before.target is not None and after.target is not None:
            res = self._target.verify(before, after)
            if res.hit:
                return res
        changed_pixels, changed_ratio, _ = _visual_delta(
            before.image, after.image, threshold=20, top_frac=0.10, bottom_frac=0.98
        )
        if changed_pixels >= 60 or changed_ratio >= 0.0008:
            return Verification(True, "whack_hit", changed_pixels=changed_pixels)
        return Verification(False, "no_whack_change")


class CardSwipePolicy(VisualPolicy):
    def __init__(
        self,
        *,
        direction: Literal["auto", "up", "left", "right"] = "auto",
        step_index: int = 0,
        seed: int | None = None,
    ) -> None:
        self._direction = direction
        self._step_index = max(0, step_index)
        self._feed = FeedPolicy(seed=seed)

    def decide(self, obs: ScreenObservation, slot: Slot) -> Swipe | None:
        w, h = slot.screen_resolution
        if self._direction == "up" or (self._direction == "auto" and len(obs.cards) >= 2):
            start_px: Point = (w * 0.58, h * 0.68)
            end_px: Point = (w * 0.58, h * 0.32)
        elif self._direction == "right" or (
            self._direction == "auto" and self._step_index % 2 == 0
        ):
            start_px = (w * 0.26, h * 0.52)
            end_px = (w * 0.76, h * 0.52)
        else:
            start_px = (w * 0.74, h * 0.52)
            end_px = (w * 0.24, h * 0.52)
        return Swipe(
            phone_id=slot.slot_id,
            start_px=start_px,
            end_px=end_px,
            duration_ms=self._feed._sample_duration_ms(slot, start_px, end_px),
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        res = self._feed.verify(before, after)
        if res.hit:
            return res
        changed_pixels, changed_ratio, mean_diff = _visual_delta(
            before.image, after.image, threshold=20, top_frac=0.14, bottom_frac=0.88
        )
        if mean_diff >= 2.2 or changed_ratio >= 0.005:
            return Verification(True, "card_swiped", changed_pixels=changed_pixels)
        return Verification(False, "no_scroll")


class DrawCanvasPolicy(VisualPolicy):
    def __init__(self, *, step_index: int = 0, seed: int | None = None) -> None:
        self._step_index = max(0, step_index)
        self._feed = FeedPolicy(seed=seed)

    def decide(self, obs: ScreenObservation, slot: Slot) -> Swipe:
        (sx, sy), (ex, ey) = _DRAW_STROKES[self._step_index % len(_DRAW_STROKES)]
        w, h = slot.screen_resolution
        start_px: Point = (w * sx, h * sy)
        end_px: Point = (w * ex, h * ey)
        return Swipe(
            phone_id=slot.slot_id,
            start_px=start_px,
            end_px=end_px,
            duration_ms=self._feed._sample_duration_ms(slot, start_px, end_px),
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        changed_pixels, changed_ratio, _ = _visual_delta(
            before.image, after.image, threshold=18, top_frac=0.10, bottom_frac=0.96
        )
        if changed_pixels >= 50 or changed_ratio >= 0.0006:
            return Verification(True, "canvas_stroked", changed_pixels=changed_pixels)
        return Verification(False, "no_canvas_change")


class VisionGuidedPolicy(VisualPolicy):
    def __init__(
        self,
        llm: LLMRouter | None = None,
        *,
        goal_text: str,
        cloth_id: str = "",
        route: str = "",
        step_index: int = 0,
        action_hint: Literal["tap", "swipe", "auto"] = "auto",
        params: dict[str, object] | None = None,
        seed: int | None = None,
    ) -> None:
        self._llm = llm
        self._goal_text = goal_text
        self._cloth_id = cloth_id
        self._route = route
        self._step_index = max(0, step_index)
        self._action_hint = action_hint
        self._params = dict(params or {})
        self._feed = FeedPolicy(seed=seed)

    def decide(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None:
        w, h = slot.screen_resolution
        if self._action_hint == "swipe":
            start_px: Point = (w * 0.58, h * 0.66)
            end_px: Point = (w * 0.58, h * 0.34)
            return Swipe(
                phone_id=slot.slot_id,
                start_px=start_px,
                end_px=end_px,
                duration_ms=self._feed._sample_duration_ms(slot, start_px, end_px),
            )
        ch, cw = obs.image.shape[:2]
        valid_cards = [y for y in obs.cards if ch * 0.16 <= y <= ch * 0.84]
        if valid_cards:
            row = valid_cards[self._step_index % len(valid_cards)]
            return Tap(phone_id=slot.slot_id, pixel_xy=obs.to_screen(slot, (cw * 0.5, row)))
        centers = _find_interactive_centers(obs.image, min_sat=45, min_val=75)
        if centers:
            cx, cy = centers[self._step_index % len(centers)]
            return Tap(phone_id=slot.slot_id, pixel_xy=obs.to_screen(slot, (cx, cy)))
        xn, yn = _GRID_FALLBACKS[self._step_index % len(_GRID_FALLBACKS)]
        return Tap(phone_id=slot.slot_id, pixel_xy=_norm_to_screen(obs, slot, xn, yn))

    async def decide_async(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None:
        vlm_intent = await _vlm_locate_action(
            self._llm,
            obs,
            slot,
            goal_text=self._goal_text,
            cloth_id=self._cloth_id,
            route=self._route,
            action_hint=self._action_hint,
            feed_helper=self._feed,
        )
        if vlm_intent is not None:
            return vlm_intent
        return self.decide(obs, slot)

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        changed_pixels, changed_ratio, _ = _visual_delta(
            before.image, after.image, threshold=20, top_frac=0.10, bottom_frac=0.96
        )
        if changed_pixels >= 50 or changed_ratio >= 0.0006:
            return Verification(True, "visual_interaction", changed_pixels=changed_pixels)
        return Verification(False, "no_visual_change")

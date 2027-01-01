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
    ((0.24, 0.66), (0.76, 0.34)),
    ((0.24, 0.34), (0.76, 0.66)),
    ((0.76, 0.68), (0.24, 0.32)),
    ((0.76, 0.32), (0.24, 0.68)),
    ((0.50, 0.72), (0.50, 0.26)),
    ((0.50, 0.26), (0.50, 0.72)),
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


def _norm_to_screen(
    obs: ScreenObservation,
    slot: Slot,
    xn: float,
    yn: float,
    *,
    y_max: float = _SAFE_Y_MAX,
) -> Point:
    h, w = obs.image.shape[:2]
    cx = _clamp_norm(xn, _SAFE_X_MIN, _SAFE_X_MAX) * w
    cy = _clamp_norm(yn, _SAFE_Y_MIN, y_max) * h
    return obs.to_screen(slot, (cx, cy))


def _region_is_uniform(
    image: np.ndarray,
    *,
    top_frac: float,
    bottom_frac: float,
    left_frac: float = 0.08,
    right_frac: float = 0.92,
    std_limit: float = 6.0,
) -> bool:
    if image.size == 0:
        return False
    h, w = image.shape[:2]
    y0, y1 = int(h * top_frac), int(h * bottom_frac)
    x0, x1 = int(w * left_frac), int(w * right_frac)
    if y1 <= y0 or x1 <= x0:
        return False
    roi = image[y0:y1, x0:x1]
    if roi.ndim == 3:
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        max_chan_std = max(float(roi[:, :, c].std()) for c in range(roi.shape[2]))
        return float(gray.std()) < std_limit and max_chan_std < std_limit
    return float(roi.std()) < std_limit


def _viewport_bottom_empty(image: np.ndarray) -> bool:
    return _region_is_uniform(image, top_frac=0.58, bottom_frac=0.86)


def _viewport_entirely_empty(image: np.ndarray) -> bool:
    return _region_is_uniform(image, top_frac=0.16, bottom_frac=0.86)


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
    avoid_red: bool = False,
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
    cond = (hsv[:, :, 1] >= min_sat) & (hsv[:, :, 2] >= min_val)
    if avoid_red:
        is_red = ((hsv[:, :, 0] <= 12) | (hsv[:, :, 0] >= 168)) & (hsv[:, :, 1] >= 100)
        cond = cond & (~is_red)
    mask = np.asarray(cond.astype(np.uint8) * 255)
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
    step_index: int = 0,
    previous_actions: tuple[str, ...] = (),
    y_max: float = _SAFE_Y_MAX,
) -> ActionIntent | None:
    if llm is None or not _has_vision_model(llm):
        return None
    ok, buf = cv2.imencode(".jpg", obs.image, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        return None
    img = ImagePart(data_b64=base64.b64encode(buf.tobytes()).decode("ascii"), media_type="image/jpeg")
    history_text = "、".join(previous_actions[-4:]) if previous_actions else "无"
    req = LLMRequest(
        messages=[
            LLMMessage(
                role="system",
                content=(
                    "你是织布机移动端界面定位器。根据当前手机画面与操作目标，返回一个归一化屏幕操作。\n"
                    '只输出严格 JSON：{"action":"tap|swipe","x_norm":0.5,"y_norm":0.5,'
                    '"end_x_norm":0.5,"end_y_norm":0.3,"reason":"简短中文原因"}。\n'
                    "规则：\n"
                    f"1. 坐标为相对画面宽高的 0~1 小数；落点必须在真实按钮、卡片、图标或列表项内部中心，"
                    f"严禁落在空白缝隙、静态气泡文本、顶栏状态栏（y<0.12）或系统导航栏（y>{y_max:.2f}）。\n"
                    "2. 若出现系统/输入法弹窗（如 Try out your stylus、权限框、提示遮罩），优先点击 Cancel/取消/关闭/跳过 消除弹窗。\n"
                    "3. 双列卡片页（如 playground 玩具箱）避免点中线缝隙 x≈0.50，尽量点击与当前高亮边框不同的卡片。\n"
                    "4. QQ 聊天页发消息时，严禁点击白色/绿色静态聊天气泡，也尽量避免点文本输入框弹出软键盘或手写笔提示；"
                    "优先点击底部工具栏笑脸表情图标（约 x=0.73, y=0.94）打开贴纸抽屉，或在贴纸抽屉已打开时直接点击任意表情贴纸发出。\n"
                    "5. QQ 消息列表页优先点击首条会话进入群聊或切换底部 Tab，避开顶部搜索输入框以免误触手写笔引导弹窗。\n"
                    "6. 参考历史步骤，尽量换一个不同的目标或动作，避免连续重复点击同一无效位置。"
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
                            f"路由={route or 'default'} 第{step_index + 1}步 "
                            f"建议类型={action_hint} 历史步骤={history_text} 目标={goal_text}"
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
        start_px = _norm_to_screen(obs, slot, xn, yn, y_max=y_max)
        end_px = _norm_to_screen(obs, slot, ex, ey, y_max=y_max)
        if abs(end_px[0] - start_px[0]) + abs(end_px[1] - start_px[1]) < 24.0:
            return None
        return Swipe(
            phone_id=slot.slot_id,
            start_px=start_px,
            end_px=end_px,
            duration_ms=feed_helper._sample_duration_ms(slot, start_px, end_px),
        )
    return Tap(phone_id=slot.slot_id, pixel_xy=_norm_to_screen(obs, slot, xn, yn, y_max=y_max))


class WhackPolicy(VisualPolicy):
    def __init__(
        self,
        llm: LLMRouter | None = None,
        *,
        step_index: int = 0,
        cloth_id: str = "",
        route: str = "",
        previous_actions: tuple[str, ...] = (),
        hit_threshold: float = 2.0,
        dwell_ms: int | None = None,
        seed: int | None = None,
    ) -> None:
        self._llm = llm
        self.intent_max_age_ms: int | None = (
            20_000 if (llm is not None and _has_vision_model(llm)) else None
        )
        self._step_index = max(0, step_index)
        self._cloth_id = cloth_id
        self._route = route
        self._previous_actions = previous_actions
        self._target = TargetPolicy(threshold=hit_threshold, dwell_ms=dwell_ms)
        self._feed = FeedPolicy(seed=seed)

    def decide(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None:
        if obs.target is not None:
            return self._target.decide(obs, slot)
        centers = _find_interactive_centers(obs.image, min_sat=55, min_val=80, avoid_red=True)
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
            goal_text=(
                "若为3×4打地鼠街机画面，点击薄荷绿笑脸(+10)/金星(+30)/紫色数字块(×2)，严禁点击红色叉号陷阱(-15)；"
                "若出现“再来一局”结算弹窗则点击“再来一局”；"
                "若为双列玩具卡片页，避开中线缝隙（x≈0.50）与当前高亮卡片"
            ),
            cloth_id=self._cloth_id,
            route=self._route,
            action_hint="tap",
            feed_helper=self._feed,
            step_index=self._step_index,
            previous_actions=self._previous_actions,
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
            before.image, after.image, threshold=16, top_frac=0.08, bottom_frac=0.985
        )
        if changed_pixels >= 20 or changed_ratio >= 0.0004:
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
            if _viewport_entirely_empty(obs.image):
                start_px: Point = (w * 0.54, h * 0.22)
                end_px: Point = (w * 0.54, h * 0.84)
            elif _viewport_bottom_empty(obs.image):
                start_px = (w * 0.54, h * 0.30)
                end_px = (w * 0.54, h * 0.74)
            elif self._step_index % 2 == 0:
                start_px = (w * 0.58, h * 0.68)
                end_px = (w * 0.58, h * 0.32)
            else:
                start_px = (w * 0.58, h * 0.34)
                end_px = (w * 0.58, h * 0.66)
        elif self._direction == "right" or (
            self._direction == "auto" and self._step_index % 2 == 0
        ):
            y0, y1 = (0.60, 0.40) if self._step_index % 2 == 0 else (0.40, 0.60)
            start_px = (w * 0.23, h * y0)
            end_px = (w * 0.77, h * y1)
        else:
            y0, y1 = (0.60, 0.40) if self._step_index % 2 == 0 else (0.40, 0.60)
            start_px = (w * 0.77, h * y0)
            end_px = (w * 0.23, h * y1)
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
            before.image, after.image, threshold=16, top_frac=0.08, bottom_frac=0.985
        )
        if changed_pixels >= 20 or mean_diff >= 2.0 or changed_ratio >= 0.004:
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
            before.image, after.image, threshold=16, top_frac=0.08, bottom_frac=0.985
        )
        if changed_pixels >= 20 or changed_ratio >= 0.0004:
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
        cloth_backend: str | None = None,
        previous_actions: tuple[str, ...] = (),
        step_index: int = 0,
        action_hint: Literal["tap", "swipe", "auto"] = "auto",
        params: dict[str, object] | None = None,
        seed: int | None = None,
    ) -> None:
        self._llm = llm
        self.intent_max_age_ms: int | None = (
            20_000 if (llm is not None and _has_vision_model(llm)) else None
        )
        self._goal_text = goal_text
        self._cloth_id = cloth_id
        self._route = route
        self._cloth_backend = cloth_backend
        self._previous_actions = previous_actions
        self._step_index = max(0, step_index)
        self._action_hint = action_hint
        self._params = dict(params or {})
        self._feed = FeedPolicy(seed=seed)
        self._last_intent_type = ""
        self._recovery_swipe = False

    def _effective_hint(self) -> Literal["tap", "swipe", "auto"]:
        if (
            self._action_hint == "auto"
            and self._cloth_backend == "mock"
            and self._cloth_id in {"qq", "_template"}
        ):
            return "swipe"
        return self._action_hint

    def _recovery_pull_down(self, obs: ScreenObservation, slot: Slot) -> Swipe | None:
        if self._cloth_id not in {"qq", "demo_social", "_template"}:
            return None
        if self._effective_hint() not in {"swipe", "auto"}:
            return None
        if not _viewport_bottom_empty(obs.image):
            return None
        w, h = slot.screen_resolution
        entirely_empty = _viewport_entirely_empty(obs.image)
        if entirely_empty:
            start_px: Point = (w * 0.54, h * 0.22)
            end_px: Point = (w * 0.54, h * 0.84)
        else:
            start_px = (w * 0.54, h * 0.30)
            end_px = (w * 0.54, h * 0.74)
        self._last_intent_type = "swipe"
        self._recovery_swipe = entirely_empty
        return Swipe(
            phone_id=slot.slot_id,
            start_px=start_px,
            end_px=end_px,
            duration_ms=self._feed._sample_duration_ms(slot, start_px, end_px),
        )

    def decide(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None:
        self._recovery_swipe = False
        recovery = self._recovery_pull_down(obs, slot)
        if recovery is not None:
            return recovery
        w, h = slot.screen_resolution
        if self._effective_hint() == "swipe":
            if self._step_index % 2 == 0:
                start_px: Point = (w * 0.52, h * 0.72)
                end_px: Point = (w * 0.52, h * 0.30)
            else:
                start_px = (w * 0.52, h * 0.30)
                end_px = (w * 0.52, h * 0.72)
            self._last_intent_type = "swipe"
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
            self._last_intent_type = "tap"
            return Tap(phone_id=slot.slot_id, pixel_xy=obs.to_screen(slot, (cw * 0.5, row)))
        centers = _find_interactive_centers(obs.image, min_sat=45, min_val=75)
        if centers:
            cx, cy = centers[self._step_index % len(centers)]
            self._last_intent_type = "tap"
            return Tap(phone_id=slot.slot_id, pixel_xy=obs.to_screen(slot, (cx, cy)))
        xn, yn = _GRID_FALLBACKS[self._step_index % len(_GRID_FALLBACKS)]
        self._last_intent_type = "tap"
        return Tap(phone_id=slot.slot_id, pixel_xy=_norm_to_screen(obs, slot, xn, yn))

    async def decide_async(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None:
        self._recovery_swipe = False
        recovery = self._recovery_pull_down(obs, slot)
        if recovery is not None:
            return recovery
        hint = self._effective_hint()
        y_max = 0.95 if (self._cloth_backend == "adb" and self._cloth_id == "qq") else _SAFE_Y_MAX
        vlm_intent = await _vlm_locate_action(
            self._llm,
            obs,
            slot,
            goal_text=self._goal_text,
            cloth_id=self._cloth_id,
            route=self._route,
            action_hint=hint,
            feed_helper=self._feed,
            step_index=self._step_index,
            previous_actions=self._previous_actions,
            y_max=y_max,
        )
        if vlm_intent is not None:
            if (
                self._cloth_backend == "mock"
                and self._cloth_id in {"qq", "_template"}
                and hint == "swipe"
                and isinstance(vlm_intent, Swipe)
                and self._step_index % 2 == 1
                and vlm_intent.end_px[1] < vlm_intent.start_px[1]
            ):
                w, h = slot.screen_resolution
                start_px: Point = (w * 0.52, h * 0.30)
                end_px: Point = (w * 0.52, h * 0.72)
                self._last_intent_type = "swipe"
                return Swipe(
                    phone_id=slot.slot_id,
                    start_px=start_px,
                    end_px=end_px,
                    duration_ms=self._feed._sample_duration_ms(slot, start_px, end_px),
                )
            self._last_intent_type = vlm_intent.type
            return vlm_intent
        return self.decide(obs, slot)

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        changed_pixels, changed_ratio, _ = _visual_delta(
            before.image, after.image, threshold=16, top_frac=0.08, bottom_frac=0.985
        )
        if changed_pixels >= 20 or changed_ratio >= 0.0004:
            return Verification(True, "visual_interaction", changed_pixels=changed_pixels)
        if (
            self._cloth_backend == "mock"
            and self._cloth_id in {"qq", "_template"}
            and self._last_intent_type == "tap"
        ):
            return Verification(True, "mock_tap_acknowledged", changed_pixels=changed_pixels)
        if (
            self._recovery_swipe
            and self._cloth_backend == "mock"
            and self._cloth_id in {"qq", "_template"}
        ):
            return Verification(True, "mock_scroll_recovery", changed_pixels=changed_pixels)
        return Verification(False, "no_visual_change")

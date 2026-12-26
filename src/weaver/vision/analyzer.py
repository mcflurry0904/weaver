import asyncio
import math

import cv2
import numpy as np

from ..clients.camera import CameraClient, now_ms
from ..clients.gateway import GatewayClient
from ..config import HandMount, WeaverConfig
from ..models import Camera, CameraFrame, Image, Move, Point, ScreenObservation, Slot
from .geometry import Matrix, canvas_size, ordered, rectify


def hand_projection(frame: CameraFrame, slot: Slot, mount: HandMount) -> Matrix:
    """Pinhole camera aimed at (gantry_x, gantry_y, target_z_mm). World axes: right, down, height."""
    offset = np.asarray(mount.offset_mm, dtype=np.float64)
    aim = np.array([0.0, 0.0, mount.target_z_mm], dtype=np.float64) - offset
    forward = aim / np.linalg.norm(aim)
    right = np.cross(forward, [0.0, 1.0, 0.0])
    right /= np.linalg.norm(right)
    down = np.cross(right, forward)
    h, w = frame.image.shape[:2]
    focal = h / (2 * math.tan(math.radians(mount.fov_deg) / 2))
    xy = np.asarray(slot.calibration_points.physical_mm) - frame.gantry_mm
    rays = np.column_stack((xy, np.full(4, mount.plane_z_mm))) - offset
    depth = rays @ forward
    if np.any(depth <= 0):
        raise ValueError("screen behind camera")
    return np.asarray(
        (rays @ np.stack((right, down)).T) * focal / depth[:, None] + [w / 2, h / 2], np.float64
    )


def full_screen(image: Image, slot: Slot) -> Matrix:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    contours, _ = cv2.findContours(
        cv2.inRange(gray, 190, 255), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
    )
    w, h = slot.screen_resolution
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        poly = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
        if (
            len(poly) == 4
            and cv2.isContourConvex(poly)
            and -cv2.contourArea(poly, oriented=True) > gray.size * 0.08
        ):
            quad = ordered(poly)
            lengths = np.linalg.norm(np.roll(quad, -1, axis=0) - quad, axis=1)
            aspect = (lengths[0] + lengths[2]) / (lengths[1] + lengths[3])
            if abs(aspect / (w / h) - 1) < 0.15:
                return quad
    raise ValueError("no complete screen, configure hand mount for partial views")


def find_target(image: Image) -> Point | None:
    # Match the circular outline; the central cross may be covered by the tip.
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    ink = np.asarray(cv2.inRange(gray, 95, 241), np.uint8)
    height, width = gray.shape
    left, top = width // 2 - 130, height // 2 - 130
    search = ink[top : top + 260, left : left + 260]
    # 旧靶纸在短屏上会被纵向压缩。只改变匹配模板，坐标仍在当前画布上。
    for scale in (1.0, 0.9, 0.8):
        matches = []
        for radius in (34, 40, 46, 48):
            template = np.zeros((105, 105), np.uint8)
            axes = (radius, round(radius * scale))
            cv2.ellipse(template, (52, 52), axes, 0, 0, 360, 255, 3)
            scores = cv2.matchTemplate(search, template, cv2.TM_CCORR_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            matches.append((score, x, y))
        score, x, y = max(matches)
        if score >= 0.36:
            return (float(left + x + 52), float(top + y + 52))
    return None


def find_cards(image: Image) -> tuple[float, ...]:
    # Feed Card headings occupy the left side. Exclude white margins and black warp padding.
    panel = image[70:-20, 40:145]
    gray = cv2.cvtColor(panel, cv2.COLOR_BGR2GRAY)
    # The lower edge of a partial warp can create a narrow band against black padding.
    rows = np.flatnonzero(
        (((gray > 25) & (gray < 185)).sum(axis=1) >= 6) & ((gray > 200).mean(axis=1) > 0.28)
    )
    bands = np.split(rows, np.where(np.diff(rows) > 3)[0] + 1)
    return tuple(float(b.mean() + 70) for b in bands if 3 <= len(b) <= 23)


class ScreenAnalyzer:
    def __init__(self, config: WeaverConfig):
        self.config = config

    def hover(self, slot: Slot) -> Point:
        x, y = np.mean(slot.calibration_points.physical_mm, axis=0)
        if self.config.hand:
            x += self.config.hand.hover_dx_mm
            y += self.config.hand.hover_dy_mm
        if not (0 <= x <= self.config.workspace_mm[0] and 0 <= y <= self.config.workspace_mm[1]):
            raise ValueError("hover outside workspace")
        return float(x), float(y)

    async def capture(
        self, gw: GatewayClient, cameras: CameraClient, hand: Camera, slot: Slot, trace: str
    ) -> CameraFrame:
        xy = self.hover(slot)
        result = await gw.action(trace, Move(target_mm=xy))
        if math.dist(xy, result["execution"]["final_gantry_mm"]) > 0.5:
            raise ValueError("move missed hover")
        await asyncio.sleep(self.config.settle_ms / 1000)
        frame = await cameras.wait(hand, now_ms(), trace)
        if frame.z_down or math.dist(xy, frame.gantry_mm) > 0.5:
            raise ValueError("hand moved during exposure")
        return frame

    def analyze(self, frame: CameraFrame, slot: Slot) -> ScreenObservation:
        mount = self.config.hand
        corners = hand_projection(frame, slot, mount) if mount else full_screen(frame.image, slot)
        # 统一采样宽度便于复用圆靶模板，高度随该槽分辨率变化。
        image = rectify(frame.image, corners, canvas_size(slot.screen_resolution, 360))
        return ScreenObservation(image, frame.timestamp_ms, find_target(image), find_cards(image))

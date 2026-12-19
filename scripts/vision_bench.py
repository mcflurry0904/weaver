"""固定种子生成虚拟手机图。评测时只把图片传给定位器。"""

import json
import math
import sys
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np

ROOT = Path("artifacts/vision")


def generate():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    from test_analyzer_and_policies import grid

    rng = np.random.default_rng(1219)
    ROOT.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(72):
        kind = ("旋转", "位移", "模糊", "亮度", "遮挡", "混合")[i % 6]

        def use(name, kind=kind):
            return kind in (name, "混合")

        x, y = map(int, rng.integers([80, 180], [280, 620]))
        image = grid((x, y), i)
        angle = rng.uniform(2, 8) * (-1 if i // 6 % 2 else 1) if use("旋转") else 0
        shift = rng.integers(-38, 39, size=2) if use("位移") else np.zeros(2)
        matrix = cv2.getRotationMatrix2D((180, 400), angle, 1)
        matrix[:, 2] += [140, 90] + shift
        frame = cv2.warpAffine(image, matrix, (640, 980), borderValue=(36, 32, 30))

        def transform(points, matrix=matrix):
            return np.asarray(points) @ matrix[:, :2].T + matrix[:, 2]

        center = transform([x, y])
        sigma = rng.uniform(1, 3.6) if use("模糊") else 0
        gain = rng.uniform(0.52, 0.8) if i // 6 % 2 else rng.uniform(1.1, 1.44)
        if not use("亮度"):
            gain = 1
        frame = cv2.convertScaleAbs(frame, alpha=gain)
        if use("遮挡"):
            pos = np.rint(center + rng.integers(-38, 39, size=2)).astype(int)
            cv2.ellipse(
                frame,
                tuple(pos),
                (27, 51),
                35,
                0,
                360,
                (255, 255, 255) if i // 6 % 2 else (60, 60, 60),
                -1,
            )
        if sigma:
            frame = cv2.GaussianBlur(frame, (0, 0), sigma)
        name = f"{i:03}.png"
        if not cv2.imwrite(str(ROOT / name), frame):
            raise OSError(name)
        rows.append(
            dict(
                file=name,
                kind=kind,
                angle=angle,
                shift=shift.tolist(),
                sigma=sigma,
                gain=gain,
                screen=transform([[0, 0], [359, 0], [359, 799], [0, 799]]).tolist(),
                center=center.tolist(),
                uv=[x / 360, y / 800],
                image_uv=(center / [640, 980]).tolist(),
                box=(np.tile(center, 2) + [-40, -40, 40, 40]).tolist(),
                mm_per_px=72 / 360,
            )
        )
    (ROOT / "labels.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf8"
    )


def score(row, box):
    if box is None:
        return dict(hit=False, iou=0, px=None, mm=None)
    x, y, r, b = box
    left, t, u, v = row["box"]
    inter = max(0, min(r, u) - max(left, x)) * max(0, min(b, v) - max(t, y))
    iou = inter / ((r - x) * (b - y) + (u - left) * (v - t) - inter)
    cx, cy = (x + r) / 2, (y + b) / 2
    px = math.dist((cx, cy), row["center"])
    return dict(hit=left <= cx <= u and t <= cy <= v, iou=iou, px=px, mm=px * row["mm_per_px"])


def evaluate(predict, rows):
    results = []
    for row in rows:
        image = cv2.imread(str(ROOT / row["file"]))
        start = perf_counter()
        box = predict(image)
        elapsed = (perf_counter() - start) * 1000
        results.append(dict(file=row["file"], ms=elapsed, box=box, **score(row, box)))
    return results


if __name__ == "__main__":
    generate()
    rows = json.loads((ROOT / "labels.json").read_text(encoding="utf8"))
    for row in rows:
        assert cv2.imread(str(ROOT / row["file"])).shape == (980, 640, 3)
        q = np.array(row["screen"])
        x, y = np.array(row["uv"]) * [360, 800]
        assert np.allclose(q[0] + (q[1] - q[0]) * x / 359 + (q[3] - q[0]) * y / 799, row["center"])
        assert score(row, row["box"])["iou"] == 1
    print(len(rows), "帧，四角反投影与真值校验通过")

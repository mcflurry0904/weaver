"""比较三个靶环定位器。仅云端需要 torch 和 torchvision。"""

import json
import sys
from pathlib import Path
from zipfile import ZipFile

import cv2
import numpy as np
from vision_bench import ROOT, evaluate


def square(x, y):
    return [float(v) for v in (x - 40, y - 40, x + 40, y + 40)]


def hough(image):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    circles = cv2.HoughCircles(
        gray, cv2.HOUGH_GRADIENT, 1.2, 60, param1=35, param2=34, minRadius=36, maxRadius=44
    )
    return None if circles is None else square(*circles[0, 0, :2])


def template(image):
    edges = cv2.Canny(image, 12, 30)
    kernel = np.zeros((101, 101), np.uint8)
    cv2.circle(kernel, (50, 50), 40, 255, 5)
    scores = cv2.matchTemplate(edges, kernel, cv2.TM_CCORR_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    return square(x + 50, y + 50) if score >= 0.24 else None


def mobile():
    import torch
    import torch.nn.functional as fn
    from torchvision.models import MobileNet_V3_Small_Weights, mobilenet_v3_small

    net = mobilenet_v3_small(weights=MobileNet_V3_Small_Weights.DEFAULT).features[:4].cuda().eval()

    def features(bgr):
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        data = torch.tensor(rgb, device="cuda", dtype=torch.float32)
        data = (data / 255 - data.new_tensor([0.485, 0.456, 0.406])) / data.new_tensor(
            [0.229, 0.224, 0.225]
        )
        return fn.normalize(net(data.permute(2, 0, 1)[None]), dim=1)

    ref = np.full((152, 152, 3), 255, np.uint8)
    cv2.circle(ref, (76, 76), 40, (187, 166, 143), 2)
    cv2.drawMarker(ref, (76, 76), (187, 166, 143), cv2.MARKER_CROSS, 102, 2)
    with torch.no_grad():
        kernel = features(ref)[:, :, 2:-2, 2:-2].contiguous()

    @torch.no_grad()
    def predict(image):
        score = fn.conv2d(features(image), kernel)[0, 0]
        y, x = divmod(int(score.argmax().item()), score.shape[1])
        return square(x * 8 + 60, y * 8 + 60)

    return predict


def run(cloud=False):
    cv2.setNumThreads(1)
    rows = json.loads((ROOT / "labels.json").read_text(encoding="utf8"))
    methods = {"Hough": hough, "Template": template}
    device = "CPU"
    if cloud:
        import torch

        device = torch.cuda.get_device_name(0)
        methods["MobileNetV3"] = mobile()
    out = {}
    for name, method in methods.items():
        method(cv2.imread(str(ROOT / rows[0]["file"])))
        out[name] = evaluate(method, rows)
        print(name, sum(r["hit"] for r in out[name]), flush=True)
    stem = "cloud" if cloud else "local"
    Path(stem + ".json").write_text(json.dumps(dict(device=device, results=out), indent=1))
    tiles = []
    for i in [0, 1, 2, 3, 4, 5, 11, 17]:
        row = rows[i]
        img = cv2.imread(str(ROOT / row["file"]))
        for j, (label, box) in enumerate(
            [("Truth", row["box"])] + [(k, v[i]["box"]) for k, v in out.items()]
        ):
            color = [(0, 180, 0), (255, 50, 0), (0, 0, 240), (200, 0, 200)][j]
            if box:
                x, y, r, b = map(round, box)
                cv2.rectangle(img, (x - j * 4, y - j * 4), (r + j * 4, b + j * 4), color, 3)
            cv2.putText(img, label if box else label + " -", (10, 35 + j * 35), 0, 1, color, 2)
        tiles.append(cv2.resize(img, (320, 490)))
    cv2.imwrite(stem + ".jpg", np.vstack([np.hstack(tiles[:4]), np.hstack(tiles[4:])]))
    if cloud:
        with ZipFile("result.zip", "w") as z:
            for suffix in (".jpg", ".json"):
                z.write(stem + suffix)


if __name__ == "__main__":
    run("--cloud" in sys.argv)

"""从逐帧预测重算命中率、误差和耗时。"""

import json
from pathlib import Path
from statistics import mean

import numpy as np
from vision_bench import score

root = Path("reports")
labels = json.loads((root / "vision_labels.json").read_text(encoding="utf8"))


def table(stem):
    data = json.loads((root / f"{stem}.json").read_text())
    print("设备", data["device"])
    print("""
| 方法 | 中心命中 | IoU ≥ 0.5 | 平均 IoU | 漏检 | 平均 px | 平均 mm | 平均 ms | P95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|""")
    for name, rows in data["results"].items():
        for r, g in zip(rows, labels, strict=True):
            assert r["file"] == g["file"] and score(g, r["box"]) == {
                k: r[k] for k in ("hit", "iou", "px", "mm")
            }
        valid = [r for r in rows if r["box"]]
        times = [r["ms"] for r in rows]
        n = len(rows)
        hits = sum(r["hit"] for r in rows)
        print(
            f"| {name} | {hits}/{n} ({hits / n:.1%}) | {sum(r['iou'] >= 0.5 for r in rows)}/{n} | {mean(r['iou'] for r in rows):.3f} | {n - len(valid)} | {mean(r['px'] for r in valid):.2f} | {mean(r['mm'] for r in valid):.3f} | {mean(times):.2f} | {np.percentile(times, 95):.2f} |"
        )
    print(f"\n[逐帧数据]({stem}.json) · [抽样图]({stem}.jpg)\n")


if __name__ == "__main__":
    table("local")
    if (root / "cloud.json").exists():
        table("cloud")

"""从已有原图核对动作、读回落点和模型判定。离线生成逐步回放页。"""

import argparse
import json
import math
import re
from html import escape
from pathlib import Path

import cv2

from weaver.models import ScreenObservation
from weaver.policies.web_mock_feed import FeedPolicy
from weaver.policies.web_mock_target import TargetPolicy
from weaver.vision.analyzer import find_cards, find_target
from weaver.vision.popup import close_button


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def verify(kind, before, after, point):
    if kind == "close":
        key = close_button(before)
        return bool(key and math.dist(point, key) < 18 and not close_button(after))
    a, b = [ScreenObservation(im, 0, find_target(im), find_cards(im)) for im in (before, after)]
    if kind == "tap":
        return bool(a.target and math.dist(point, a.target) <= 30 and TargetPolicy().verify(a, b))
    return kind == "swipe" and bool(FeedPolicy().verify(a, b))


def replay(folder, case):
    rows = [
        json.loads(line)
        for line in (folder / "events.jsonl").read_text(encoding="utf8").splitlines()
    ]
    start, end = rows[0], rows[-1]
    check(start["event"] == "start" and end["event"] == "finish", "轨迹不完整")
    models = []
    images = {}
    done = []
    actions = []
    summary = []
    pending = None
    late_changes = 0
    plan = None
    intent = motion = executed = page = change = None
    injected = closed = patched = False
    for row in rows:
        check(row["trace_id"] == start["trace_id"], "轨迹串线")
        event = row["event"]
        if event == "snapshot":
            name = row["file"]
            check(re.fullmatch(r"[0-9]+-[a-z-]+[.]png", name), "截图路径无效")
            im = cv2.imread(str(folder / name))
            check(im is not None, "缺少截图")
            images[row["stage"]] = (im, name)
            if row["stage"] == "raw-observe" and pending is not None:
                old, point = pending
                if verify("tap", old, im, point):
                    late_changes += 1
                    summary.append(
                        f'<section class="warn"><h3>重试前已有变化</h3><p>对比前一次点击前的画面和下图，计数已改变。此处存在重复点击。</p><img src="{name}"></section>'
                    )
                pending = None
        elif event == "injected":
            check(len(done) == 1 and row["case"] == case, "故障注入顺序异常")
            injected = True
        elif event == "patched":
            patched = injected and len(row["physical_mm"]) == 4
        elif event == "model":
            check(row["prompt"] and row["ms"] >= 0, "模型记录不完整")
            models.append(row)
            if row["answer"]:
                if row["role"] == "Plan":
                    plan = row["answer"]["steps"]
                if row["role"] == "Page":
                    page = row["answer"]["page"]
                if row["role"] == "Change":
                    change = row["answer"]["changed"]
        elif event == "intent":
            intent = row["intent"]
        elif event == "executed":
            executed = row
        elif event == "motion":
            motion = row
        elif event == "verified":
            kind = row["kind"]
            check(
                intent
                and executed
                and motion
                and not executed["z_is_down"]
                and motion["kind"] == kind,
                "缺少动作回执",
            )
            check(page == {"tap": "target", "swipe": "feed", "close": "popup"}[kind], "页面不符")
            check(intent["type"] == ("tap" if kind == "close" else kind), "动作不符")
            before, bname = images.pop("raw-before")
            after, aname = images.pop("raw-after")
            valid = verify(kind, before, after, motion["canvas"])
            check(valid == row["hit"] and change == row["changed"], "原图或模型结果不符")
            if kind == "tap" and not valid and row["signal"] != "outside_target":
                pending = (before, motion["canvas"])
            passed = valid and change
            actions.append((row["step"], kind, passed))
            if kind == "close":
                closed = injected and passed
            params = escape(json.dumps(intent, ensure_ascii=False))
            summary.append(
                f'<section><h3>第 {row["step"]} 步 · {kind} · {"通过" if passed else "未命中"}</h3><img src="{bname}"> → <img src="{aname}"><p>{params}</p><p>动作 {motion["ms"]:.0f} ms · {escape(row["signal"])}</p></section>'
            )
            intent = executed = motion = page = change = None
        elif event == "completed":
            check(actions and actions[-1] == (row["step"], row["kind"], True), "缺少业务验收")
            check(
                plan and row["step"] == len(done) + 1 and plan[row["step"] - 1] == row["kind"],
                "步骤与计划不符",
            )
            done.append(row["step"])
    goal = start["count"]
    check(
        any(
            m["role"] == "Plan" and m["answer"] and len(m["answer"]["steps"]) == goal
            for m in models
        ),
        "缺少计划",
    )
    recovered = {"feed": not injected, "normal": not injected, "popup": closed, "drift": patched}[
        case
    ]
    success = end["success"] and done == list(range(1, goal + 1)) and recovered
    hits = sum(int(a[2]) for a in actions)
    score = round(100 * hits / len(actions)) if success else 0
    result = dict(
        case=case,
        trace=start["trace_id"],
        steps=len(done),
        goal=goal,
        actions=len(actions),
        hits=hits,
        late_changes=late_changes,
        calls=len(models),
        tokens=sum(m["tokens"] for m in models),
        model_ms=round(sum(m["ms"] for m in models)),
        total_ms=round(end["ms"]),
        success=success,
        score=score,
    )
    return result, summary


def main(root):
    results = []
    page = [
        '<!doctype html><meta charset="utf-8"><title>Weaver 离线回放</title><style>body{max-width:1050px;margin:auto;background:#f5f6f8;color:#132a42;font:16px system-ui}article{display:flex;gap:14px;flex-wrap:wrap}.warn{background:#fff3dd;color:#7b3e00}section{background:white;padding:14px;width:295px;overflow-wrap:anywhere}img{width:44%;vertical-align:middle}p{font:13px monospace}</style><h1>Weaver · 离线回放</h1><p>完成全部业务步骤并验证恢复后，按动作命中率计分。前后画面可点击放大。</p>'
    ]
    for case, title in (("feed", "卡片上滑"), ("popup", "弹窗"), ("drift", "漂移")):
        subdir = case
        if (root / f"{case}.json").is_file():
            subdir = json.loads((root / f"{case}.json").read_text())["trace"]
            check(re.fullmatch(r"tr_[0-9a-f]{24}", subdir), "轨迹目录无效")
        result, sections = replay(root / subdir, case)
        results.append(result)
        print(json.dumps(result, ensure_ascii=False))
        page.append(
            f"<h2>{title} · {result['score']} 分</h2><p>完成 {result['steps']}/{result['goal']} 步 · 命中 {result['hits']}/{result['actions']} 次 · {result['calls']} 次调用 · {result['tokens']} token · {result['total_ms'] / 1000:.1f} 秒</p><article>"
        )
        for section in sections:
            page.append(
                re.sub(
                    r'<img src="([^"]+)">',
                    lambda match, subdir=subdir: (
                        f'<a href="{subdir}/{match[1]}"><img src="{subdir}/{match[1]}"></a>'
                    ),
                    section,
                )
            )
        page.append("</article>")
    (root / "index.html").write_text("\n".join(page), encoding="utf8")
    (root / "scores.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf8")
    return all(r["success"] for r in results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path, nargs="?", default=Path("reports/traces"))
    raise SystemExit(0 if main(parser.parse_args().root) else 1)

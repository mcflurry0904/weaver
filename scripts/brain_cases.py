"""只在本地虚拟台架上注入故障。生产代码不访问模拟器。"""

import asyncio
import json
import sys
from pathlib import Path

import cv2
import httpx
from acceptance import SIM, selected, send
from websockets.sync.client import connect

from weaver.clients.ark import ArkClient
from weaver.clients.camera import CameraClient
from weaver.clients.gateway import GatewayClient
from weaver.config import load_config
from weaver.loop.brain import WeaverBrain
from weaver.loop.runner import SeeDecideActRunner

SLOT = "phone_01"

# 仅改本次浏览器中手机画布的绘制。真实按下落在关闭键内才撤掉弹窗。
POPUP = """(() => {
  const original = CanvasRenderingContext2D.prototype.fillText;
  const touches = new WebSocket("ws://127.0.0.1:8770/ws/mock-phone/phone_01");
  window.dialogState = 'armed';
  touches.onmessage = event => {
    const p = JSON.parse(event.data);
    if (p.type === 'touch' && p.action === 'down' &&
        Math.abs(p.u/3-194)<25 && Math.abs(p.v/3-244)<25) {
      window.dialogState = 'closed';
      CanvasRenderingContext2D.prototype.fillText = original;
      touches.close();
    }
  };
  CanvasRenderingContext2D.prototype.fillText = function(label,...args) {
    original.call(this,label,...args);
    if (!String(label).includes("phone_01") || this.canvas.width !== 360) return;
    window.dialogState = 'visible';
    this.save();
    this.fillStyle="#f4f7fc"; this.fillRect(45,200,188,132);
    this.lineWidth=4; this.strokeStyle="#263649"; this.strokeRect(45,200,188,132);
    this.fillStyle="#ff7900"; this.fillRect(168,218,52,52);
    this.lineWidth=7; this.strokeStyle="#ffffff"; this.beginPath();
    this.moveTo(178,228); this.lineTo(210,260);
    this.moveTo(178,260); this.lineTo(210,228); this.stroke();
    this.textAlign="left"; this.fillStyle="#263649"; this.font="bold 24px sans-serif";
    original.call(this,"NOTICE",62,313); this.restore();
  };
  return true;
})()"""


def browser(folder, expression):
    port = int((folder / "renderer/DevToolsActivePort").read_text().splitlines()[0])
    pages = httpx.get(f"http://127.0.0.1:{port}/json/list", trust_env=False).json()
    page = next(p for p in pages if p["url"] == SIM + "/")
    with connect(page["webSocketDebuggerUrl"], proxy=None, close_timeout=2) as ws:
        ws.send(
            json.dumps(dict(id=1, method="Runtime.evaluate", params=dict(expression=expression)))
        )
        return json.loads(ws.recv(timeout=6))["result"]["result"]["value"]


def inject(case, folder):
    if case == "popup":
        browser(folder, POPUP)
        for mode in ("feed_scroll", "target_grid"):
            send(SLOT, "mock_mode_change", mode=mode)
        import time

        time.sleep(0.5)
        if browser(folder, "window.dialogState") != "visible":
            raise RuntimeError("弹窗未显示")
    else:
        pose = selected(httpx.get(SIM + "/api/slots", trust_env=False).json(), SLOT)["pose"]
        x, y = pose["center_mm"]
        moved = send(
            SLOT, "slot_pose_dragged", center_mm=[x + 6, y - 4], yaw_deg=pose["yaw_deg"] + 5
        )
        if not moved["pose_drifted"]:
            raise RuntimeError("漂移未注入")


async def main(folder, case):
    class Scenario(WeaverBrain):
        async def _step(self, kind):
            if self.step == 2 and case in ("popup", "drift"):
                await asyncio.to_thread(inject, case, folder)
                self.out.log("injected", case=case)
                await asyncio.sleep(0.4)
            await super()._step(kind)

    cfg = load_config(preset="virtual")
    cfg.artifacts = folder
    if case == "feed":
        cfg.policy = "feed_scroll"
    # 无头渲染与模型在同机调度，仅为虚拟测试留出帧传输时间。
    cfg.frame_timeout_s = 25
    cfg.max_age_ms = 3000
    cv2.setNumThreads(1)
    api = ArkClient()
    send(SLOT, "mock_mode_change", mode=cfg.policy)
    async with httpx.AsyncClient(trust_env=False, timeout=15) as http:
        runner = SeeDecideActRunner(cfg, GatewayClient(cfg, http), CameraClient(cfg, http))
        brain = Scenario(runner, api)
        ok = await brain.run(2)
    path = brain.out.path
    print(case, path, "通过" if ok else "未通过", api.calls, api.tokens, flush=True)
    events = [
        json.loads(line) for line in (path / "events.jsonl").read_text(encoding="utf8").splitlines()
    ]
    if case == "popup" and ok:
        ok = browser(folder, "window.dialogState") == "closed" and any(
            e.get("signal") == "popup_closed" for e in events
        )
    if case == "drift":
        ok = ok and any(e["event"] == "patched" for e in events)
    (folder / (case + ".json")).write_text(json.dumps(dict(trace=path.name, case=case, passed=ok)))
    return ok


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    names = ["feed", "popup", "drift"] if sys.argv[2] == "all" else [sys.argv[2]]
    passed = [asyncio.run(main(directory, name)) for name in names]
    sys.exit(0 if all(passed) else 1)

"""在随机本机端口运行隔离的八槽控制台，浏览器操作不会发往网关。"""

import base64
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx
import numpy as np
import uvicorn
from websockets.sync.client import connect

from weaver.api.app import create_app
from weaver.artifacts import Artifacts
from weaver.clients.camera import now_ms
from weaver.config import WeaverConfig
from weaver.models import SlotSnapshot
from weaver.ops.circuit_breaker import CircuitState
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.scheduler.arbiter import trace_id
from weaver.scheduler.fsm import SlotStateMachine


class LocalPanel(MultiSlotOrchestrator):
    async def start(self):
        await self.store.open()
        self.connected = self.power_checked = True
        self.arb.freeze(False)
        self.gw.power_supported = True
        self.last_power_ms = now_ms()
        self.breaker.state = CircuitState.CIRCUIT_OPEN
        self.arb.freeze()

        async def safe(*args, **kwargs):
            return {"state": "idle", "z_is_down": False}

        self.gw.status = self.gw.reset = safe
        for i in range(1, 9):
            key = f"phone_{i:02}"
            t = trace_id()
            data = SlotSnapshot(
                slot_id=key,
                battery_pct=[74, 28, 52, 90, 25, 60, 45, 81][i - 1],
                charging=i in (2, 5),
                temp_c=42 if i == 4 else 30 + i,
                hot=i == 4,
                paused=i == 6,
                completed=i * 3,
                last_trace_id=t,
            )
            slot = self.slots[key] = SlotStateMachine(data)
            slot.active = i in (1, 3, 7)
            slot.refresh(now_ms())
            out = Artifacts(self.cfg.artifacts, t)
            image = np.full((340, 200, 3), 245, np.uint8)
            out.overlay("before", image, target=(100, 170))
            await self.store.log(self.rack, key, t, "snapshot", file="01-before.png")


def check_browser(folder, url):
    port_file = folder / "chrome" / "DevToolsActivePort"
    deadline = time.monotonic() + 25
    while not port_file.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("浏览器未启动")
        time.sleep(0.1)
    port = int(port_file.read_text().splitlines()[0])
    pages = httpx.get(f"http://127.0.0.1:{port}/json/list", trust_env=False).json()
    tab = next(page for page in pages if page["type"] == "page")
    with connect(tab["webSocketDebuggerUrl"], proxy=None, close_timeout=1, max_size=5000000) as ws:

        def call(method, **params):
            ws.send(json.dumps(dict(id=1, method=method, params=params)))
            msg = json.loads(ws.recv(timeout=10))
            return msg["result"]

        def js(expression):
            r = call("Runtime.evaluate", expression=expression, returnByValue=True)
            if "exceptionDetails" in r:
                raise RuntimeError("浏览器脚本异常")
            return r["result"].get("value")

        def wait(condition):
            for _ in range(120):
                if js(f"Boolean({condition})"):
                    return
                time.sleep(0.05)
            raise TimeoutError(condition)

        def click(name, condition):
            js(f"document.querySelector('{name}').click()")
            wait("!busy && (" + condition + ")")

        call("Page.navigate", url=url)
        wait("document.querySelectorAll('.slot').length===8")
        click("#breaker", "$('confirmReset').open")
        click("#cancelReset", "!$('confirmReset').open && rack.breaker==='CIRCUIT_OPEN'")
        click("#breaker", "$('confirmReset').open")
        click("#doReset", "rack.breaker==='CLOSED'")
        click("#auto", "$('auto').getAttribute('aria-checked')==='false'")
        click("[data-filter=issue]", "document.querySelectorAll('.slot:not([hidden])').length===1")
        click("[data-filter=all]", "document.querySelectorAll('.slot:not([hidden])').length===8")
        click("#pauseRack", "rack.paused")
        click("#pauseRack", "!rack.paused")
        click(".slot:nth-child(2)", "selected==='phone_02'")
        click("#pauseSlot", "chosen().paused && $('submit').disabled")
        click("#pauseSlot", "!chosen().paused")
        wait("$('policy').options[0].textContent.includes('卡片上滑')")
        js("$('policy').value='target_grid';$('policy').dispatchEvent(new Event('change'))")
        wait("!$('hint').hidden && $('hint').textContent.includes('不会切换')")
        js("$('policy').value='run_once';$('policy').dispatchEvent(new Event('change'))")
        wait("$('hint').hidden")
        click("#submit", "rack.queue_length===1")
        click("#latest", "$('detail').textContent.includes('snapshot')")
        click("#closeTrace", "!$('drawer').open")
        click("#refreshImage", "!$('large').hidden && $('overlay').naturalWidth===200")
        wait("$('notice').hidden")
        click("#auto", "$('auto').getAttribute('aria-checked')==='true'")
        for width, height in [(1440, 930), (1080, 800), (768, 1024), (320, 720), (390, 844)]:
            call(
                "Emulation.setDeviceMetricsOverride",
                width=width,
                height=height,
                deviceScaleFactor=1,
                mobile=False,
            )
            time.sleep(0.25)
            if not js("document.documentElement.scrollWidth<=innerWidth"):
                raise ValueError(f"{width} 像素下页面超宽")
            js("scrollTo(0,0)")
            png = call("Page.captureScreenshot", format="png")
            Path(f"artifacts/console-{width}.png").write_bytes(base64.b64decode(png["data"]))
        click("#auto", "$('auto').getAttribute('aria-checked')==='false'")
        click(".menu a:nth-child(2)", "view==='tasks' && $('queue').textContent.includes('phone_02')")
        click("#queue button", "$('drawer').open && $('detail').textContent.includes('queued')")
        click("#closeTrace", "!$('drawer').open")
        click(".menu a:nth-child(3)", "view==='traces' && $('history').querySelector('tbody')")
        click("#next", "page===2")
        click("#prev", "page===1")
        js("$('bySlot').value='phone_02';$('bySlot').dispatchEvent(new Event('change'))")
        wait("traces.length>0 && traces.every(t=>t.slot_id==='phone_02')")
        js("$('search').value='已排队';$('search').dispatchEvent(new Event('input'))")
        wait("$('history').querySelectorAll('tbody tr').length===1")
        click("#history button", "$('drawer').open && $('detail').textContent.includes('queued')")
        click("#closeTrace", "!$('drawer').open")
        click(".menu a:first-child", "view==='overview' && $('recent').querySelector('tbody')")
        js("window.realFetch=window.fetch;window.fetch=()=>Promise.reject(new Error('offline'))")
        click("#reload", "!online && $('pauseRack').disabled && $('submit').disabled")
        js("window.fetch=window.realFetch")
        click("#reload", "online && !$('pauseRack').disabled && !$('submit').disabled")
        wait("performance.getEntriesByType('resource').every(r=>r.name.startsWith(location.origin+'/'))")
        print("八槽控制台通过，含启停、熔断确认、策略提示、队列、轨迹、叠图、断线恢复及五种宽度")


def main():
    chrome = Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe"
    with (
        tempfile.TemporaryDirectory(dir="artifacts", ignore_cleanup_errors=True) as temp,
        socket.socket() as sock,
    ):
        folder = Path(temp).resolve()
        cfg = WeaverConfig(
            artifacts=folder,
            storage={"path": folder / "state.db"},
            scheduler={"policies": {f"phone_{n:02}": "feed_scroll" for n in (2, 4, 6, 8)}},
            gateway_url="http://127.0.0.1:1",
        )
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
        server = uvicorn.Server(uvicorn.Config(create_app(cfg, LocalPanel(cfg)), log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.05)
            proc = subprocess.Popen(
                [
                    str(chrome),
                    "--headless=new",
                    "--no-first-run",
                    "--disable-background-networking",
                    "--disable-extensions",
                    "--disable-component-update",
                    "--remote-debugging-port=0",
                    f"--user-data-dir={folder / 'chrome'}",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                check_browser(folder, url)
            finally:
                if proc.poll() is None:
                    subprocess.run(
                        ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=10,
                    )
        finally:
            server.should_exit = True
            thread.join(8)


if __name__ == "__main__":
    main()

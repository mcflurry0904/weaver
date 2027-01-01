import argparse
import asyncio
import json
import secrets
import socket
import webbrowser
from pathlib import Path

import httpx
import uvicorn
import yaml
from websockets.exceptions import WebSocketException

from .api.app import create_app
from .clients.camera import CameraClient
from .clients.gateway import GatewayClient
from .config import WeaverConfig, load_config
from .loop.runner import SeeDecideActRunner


class ConsoleServer(uvicorn.Server):
    """服务真正开始监听后才打开本地控制台。"""

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.started:
            host = self.config.host
            if host in ("0.0.0.0", "::"):
                host = "127.0.0.1" if host == "0.0.0.0" else "::1"
            if ":" in host:
                host = f"[{host}]"
            port = self.servers[0].sockets[0].getsockname()[1]
            url = f"http://{host}:{port}/"
            print("控制台", url, flush=True)
            await asyncio.to_thread(webbrowser.open, url)


async def execute(command: str, config: WeaverConfig, count: int | None) -> bool:
    async with httpx.AsyncClient(timeout=30, trust_env=False) as http:
        gw = GatewayClient(config, http)
        if command == "inspect":
            trace = "tr_" + secrets.token_hex(12)
            status = await gw.status(trace)
            slots = await gw.slots(trace)
            cameras = await gw.cameras(trace)
            print(
                json.dumps(
                    {
                        "status": status,
                        "slots": [s.model_dump() for s in slots.values()],
                        "cameras": [c.model_dump() for c in cameras.values()],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return True
        runner = SeeDecideActRunner(config, gw, CameraClient(config, http))
        success = await runner.run(
            count if command == "run" else 1, recalibrate=command == "recalibrate"
        )
        print("OK" if success else "UNVERIFIED", runner.out.path)
        return success


def main() -> None:
    parser = argparse.ArgumentParser(prog="weaver")
    commands = parser.add_subparsers(dest="command", required=True)
    admin = ["status", "pause", "resume", "reset-breaker"]
    for name in ["validate-config", "inspect", "run-once", "run", "recalibrate", "serve", *admin]:
        cmd = commands.add_parser(name)
        source = cmd.add_mutually_exclusive_group()
        source.add_argument("--config", type=Path)
        source.add_argument("--preset")
        if name == "serve":
            startup = cmd.add_mutually_exclusive_group()
            startup.add_argument("--autostart", action="store_true", help="启动后自动巡航")
            startup.add_argument(
                "--standby", dest="autostart", action="store_false", help="启动后待命，等待指令"
            )
            cmd.set_defaults(autostart=None)
            cmd.add_argument("--db", type=Path)
            cmd.add_argument("--open", action="store_true", help="服务就绪后打开 Web 控制台")
            cmd.add_argument("--port", type=int, help="本机管理端口")
        if name == "reset-breaker":
            cmd.add_argument("--reset", action="store_true")
        if name in {"run", "run-once", "recalibrate", "status", "pause", "resume"}:
            cmd.add_argument("--slot")
        if name in {"run", "run-once"}:
            cmd.add_argument("--policy", choices=["target_grid", "feed_scroll"])
        if name == "run":
            cmd.add_argument("--count", type=int)
    args = parser.parse_args()
    count = getattr(args, "count", None)
    if count is not None and count < 1:
        parser.error("--count must be positive")
    try:
        data = load_config(
            args.config, args.preset, autostart=getattr(args, "autostart", None)
        ).model_dump()
        if getattr(args, "slot", None):
            data["slot_id"] = args.slot
        if getattr(args, "policy", None):
            data["policy"] = args.policy
        if getattr(args, "db", None):
            data["storage"]["path"] = args.db
        if getattr(args, "port", None) is not None:
            data["api"]["port"] = args.port
        config = WeaverConfig.model_validate(data)
        if args.command == "validate-config":
            print(f"OK {config.gateway_url} {config.rack_id}/{config.slot_id}")
        elif args.command == "serve":
            app = create_app(config)
            if args.open:
                ConsoleServer(
                    uvicorn.Config(
                        app,
                        host=config.api.host,
                        port=config.api.port,
                        timeout_graceful_shutdown=2,
                    )
                ).run()
            else:
                uvicorn.run(
                    app,
                    host=config.api.host,
                    port=config.api.port,
                    timeout_graceful_shutdown=2,
                )
        elif args.command in admin:
            url = f"http://{config.api.host}:{config.api.port}/api/v1/racks/{config.rack_id}"
            if getattr(args, "slot", None):
                url += f"/slots/{config.slot_id}"
            with httpx.Client(timeout=30, trust_env=False) as client:
                if args.command == "status":
                    result = client.get(url)
                else:
                    body = {"reset": args.reset} if args.command == "reset-breaker" else None
                    result = client.post(url + "/" + args.command, json=body)
                print(json.dumps(result.raise_for_status().json(), indent=2))
        elif not asyncio.run(execute(args.command, config, count)):
            raise SystemExit(1)
    except (
        ValueError,
        KeyError,
        OSError,
        RuntimeError,
        yaml.YAMLError,
        httpx.HTTPError,
        WebSocketException,
    ) as exc:
        parser.exit(2, f"weaver: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "weaver: interrupted\n")

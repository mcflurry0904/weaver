import argparse
import asyncio
import json
import secrets
from pathlib import Path

import httpx
import yaml
from websockets.exceptions import WebSocketException

from .clients.camera import CameraClient
from .clients.gateway import GatewayClient
from .config import WeaverConfig, load_config
from .loop.runner import SeeDecideActRunner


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
    for name in ["validate-config", "inspect", "run-once", "run", "recalibrate"]:
        cmd = commands.add_parser(name)
        source = cmd.add_mutually_exclusive_group()
        source.add_argument("--config", type=Path)
        source.add_argument("--preset")
        if name in {"run", "run-once", "recalibrate"}:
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
        data = load_config(args.config, args.preset).model_dump()
        if getattr(args, "slot", None):
            data["slot_id"] = args.slot
        if getattr(args, "policy", None):
            data["policy"] = args.policy
        config = WeaverConfig.model_validate(data)
        if args.command == "validate-config":
            print(f"OK {config.gateway_url} {config.rack_id}/{config.slot_id}")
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

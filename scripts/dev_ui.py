"""从仓库启动 Vite 和前台 Weaver，保留 serve 参数和 Ctrl+C 退出。"""

import sys
from pathlib import Path
from subprocess import Popen

from weaver.cli import main


def dev() -> None:
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    vite = frontend / "node_modules/vite/bin/vite.js"
    if not vite.is_file():
        raise SystemExit("请先执行 npm --prefix frontend ci")
    sys.argv[1:] = ["serve", *sys.argv[1:], "--port", "8790"]
    with Popen(["node", str(vite)], cwd=frontend) as server:
        try:
            main()
        finally:
            if server.poll() is None:
                server.terminate()


if __name__ == "__main__":
    dev()

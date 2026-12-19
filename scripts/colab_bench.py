"""只上传白名单文件。任何一步失败都先释放，再由操作者决定是否重试。"""

import secrets
import subprocess
import time
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

session = "weaver-" + secrets.token_hex(4)
deadline = time.monotonic() + 1300


def cli(command, *args, cleanup=False):
    timeout = 60 if cleanup else min(720, max(1, deadline - time.monotonic()))
    print(command, flush=True)
    try:
        result = subprocess.run(["colab", command, *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(command + " 超时") from None
    output = (result.stdout + result.stderr).decode(errors="replace").lower()
    if command in ("status", "sessions") and "no active session" in output:
        print("无活跃会话", flush=True)
        return True
    if result.returncode:
        reason = next(
            (
                k
                for k in (
                    "quota",
                    "authentication",
                    "not found",
                    "timeout",
                    "connection",
                    "403",
                    "429",
                    "404",
                    "cuda",
                    "modulenotfounderror",
                    "runtimeerror",
                    "httperror",
                    "invalid",
                    "permission",
                    "failed",
                )
                if k in output
            ),
            "未知错误",
        )
        raise RuntimeError(command + " " + reason)
    return False


def empty():
    first = cli("status", cleanup=True)
    second = cli("sessions", cleanup=True)
    return first and second


def release():
    for _ in range(3):
        try:
            cli("stop", "-s", session, cleanup=True)
        except RuntimeError:
            pass
        try:
            if empty():
                return
        except RuntimeError:
            pass
        time.sleep(2)
    raise RuntimeError("需核查会话 " + session)


def main():
    data = Path("artifacts/vision")
    with ZipFile("artifacts/input.zip", "w", ZIP_DEFLATED) as z:
        for path in [data / f"{i:03}.png" for i in range(72)] + [data / "labels.json"]:
            z.write(path)
        z.write("src/weaver/vision/rings.py", "rings.py")
        for filename in ("vision_bench.py", "vision_compare.py"):
            z.write("scripts/" + filename, filename)
    run = Path("artifacts/remote.py")
    run.write_text("""import zipfile, subprocess, sys
with zipfile.ZipFile('/content/input.zip') as z:
    z.extractall('/content')
subprocess.run([sys.executable, 'vision_compare.py', '--cloud'],cwd='/content',check=True,timeout=600)
""")
    if not empty():
        raise RuntimeError("存在会话，禁止新建")
    print(session, flush=True)
    try:
        cli("new", "--gpu", "T4", "-s", session)
        cli("upload", "-s", session, "artifacts/input.zip", "/content/input.zip")
        cli("exec", "-s", session, "-f", str(run), "--timeout", "650")
        cli("download", "-s", session, "/content/result.zip", "artifacts/result.zip")
    finally:
        release()
    with ZipFile("artifacts/result.zip") as z:
        for filename in ("cloud.json", "cloud.jpg"):
            Path("reports", filename).write_bytes(z.read(filename))


if __name__ == "__main__":
    main()

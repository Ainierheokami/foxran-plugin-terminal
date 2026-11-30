"""Starts the prebuilt foxterm binary for this platform (``../bin``) with the plugin's token.

The host runs this as the ``foxterm`` service: on POSIX the process is replaced by foxterm
(same pid, the host stops it by process group); on Windows foxterm runs as a child and the
host's ``taskkill /T`` takes both down.
"""

import os
import platform
import subprocess
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"


def binary() -> Path:
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)
    if os.name == "nt":
        name = f"foxterm-windows-{arch}.exe"
    elif sys.platform == "darwin":
        name = f"foxterm-macos-{arch}"
    else:
        name = f"foxterm-linux-{arch}"
    path = BIN_DIR / name
    if not path.exists():
        sys.exit(f"没有这个平台的 foxterm（{name}）。在 native/ 目录用 cargo build --release 编出来，放到 {path}")
    if os.name != "nt" and not os.access(path, os.X_OK):
        path.chmod(0o755)
    return path


def main() -> None:
    args = sys.argv[1:]
    data = Path(os.environ.get("FOXRAN_EXTENSION_DATA") or ".")
    env = dict(os.environ)
    try:
        env["FOXTERM_TOKEN"] = (data / "token").read_text(encoding="utf-8").strip()
    except OSError:
        sys.exit(f"缺少 {data / 'token'}：插件启用时会生成，先在插件市场里启用一次")
    program = str(binary())
    if os.name == "nt":
        # 宿主让托管服务脱离控制台启动，这个脚本没有控制台；不加 CREATE_NO_WINDOW 的话
        # Windows 会给 foxterm（控制台程序）新开一个可见的空白窗口。输出照旧写进宿主给的日志。
        sys.exit(subprocess.call(
            [program, *args], env=env, stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        ))
    os.execve(program, [program, *args], env)


if __name__ == "__main__":
    main()

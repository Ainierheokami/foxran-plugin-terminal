"""Terminals in a session's sandbox container (sessions without a project).

The terminal is ``docker exec -it`` into the same container ``run_command`` uses, so both see the
same files, tools and installed packages. Killing the ``docker exec`` client does not end what it
started inside the container, so every terminal carries ``FOXTERM_TAG=<tag>`` into it and
:func:`reap` kills tagged processes whose terminal is gone (on close and from the sweeper);
otherwise leftover shells would pile up against the container's pid limit.
"""

from __future__ import annotations

import asyncio
import posixpath
import shutil
import uuid
from typing import Any, Dict, Iterable, List, Set

from app.logger import setup_logger

from . import service
from .config import TerminalConfig
from .locations import LocationError, Place

logger = setup_logger(__name__)

WORKDIR = "/workspace"
KIND = "sandbox"

# 打开过沙盒终端的容器；没有活着的终端并清理过后移除
_containers: Set[str] = set()

# 杀掉带 FOXTERM_TAG、但标记不在 LIVE 里的进程（子进程继承环境变量，一起结束）
REAP_SCRIPT = r"""
for d in /proc/[0-9]*; do
  t=$(tr '\0' '\n' < "$d/environ" 2>/dev/null | sed -n 's/^FOXTERM_TAG=//p')
  [ -n "$t" ] || continue
  case " $LIVE " in *" $t "*) ;; *) kill -9 "${d#/proc/}" 2>/dev/null ;; esac
done
true
"""


def container_dir(cwd: str) -> str:
    """``cwd`` inside the container: relative to /workspace; /session means the same directory there."""
    text = (cwd or "").strip().replace("\\", "/")
    if text == "/session" or text.startswith("/session/"):
        text = WORKDIR + text[len("/session"):]
    if not text:
        return WORKDIR
    return posixpath.normpath(text if text.startswith("/") else posixpath.join(WORKDIR, text))


def exec_argv(docker: str, container_id: str, tag: str, directory: str, command: str) -> List[str]:
    tail = ["bash", "-lc", command] if command else ["bash", "-l"]
    return [docker, "exec", "-it", "-w", directory, "-e", f"FOXTERM_TAG={tag}", "-e", "TERM=xterm-256color",
            container_id, *tail]


async def sandbox_place(workspace: Any, cwd: str, command: str, cfg: TerminalConfig) -> Place:
    docker = shutil.which("docker")
    if not docker:
        raise LocationError("这台机器上找不到 docker 命令，没法在沙盒里开终端；一次性命令用 run_command。")
    from app.utils.docker_manager import get_docker_manager

    try:
        manager = await get_docker_manager()
        # 和 run_command 同一个会话容器
        container = await manager.create_session_container(workspace.session_id, workspace)
    except Exception as exc:
        raise LocationError(f"沙盒不可用：{exc}") from exc
    directory = container_dir(cwd)
    tag = uuid.uuid4().hex[:16]
    from app.runtime.paths import TMP_DIR

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    _containers.add(container.id)
    return Place(kind=KIND, label="沙盒", argv=exec_argv(docker, container.id, tag, directory, command),
                 cwd=str(TMP_DIR), shell_kind="bash", workspace=workspace, display_cwd=directory,
                 shell_program="" if command else "bash", extra={"container": container.id, "tag": tag})


def _exec_reap(container_id: str, live: Iterable[str]) -> bool:
    """False when the container is gone."""
    import docker
    from docker.errors import NotFound

    try:
        container = docker.from_env().containers.get(container_id)
    except NotFound:
        return False
    if container.status != "running":
        return False
    # 用容器默认用户（终端的 shell 也是它）：容器里的 root 没有 ptrace 权限，读不了别的用户进程的环境变量
    container.exec_run(["sh", "-c", REAP_SCRIPT], environment={"LIVE": " ".join(sorted(live))})
    return True


async def reap() -> None:
    """End what closed sandbox terminals left running in their containers."""
    if not service.is_running():
        return
    listing = await service.request("GET", "/sessions")
    live: Dict[str, Set[str]] = {}
    for info in listing.get("sessions") or []:
        meta = info.get("meta") or {}
        if meta.get("kind") != KIND or not meta.get("container"):
            continue
        _containers.add(meta["container"])
        if not info.get("exited") and meta.get("tag"):
            live.setdefault(meta["container"], set()).add(meta["tag"])
    for container_id in list(_containers):
        try:
            alive = await asyncio.to_thread(_exec_reap, container_id, live.get(container_id, ()))
        except Exception as exc:
            logger.debug("[终端] 清理沙盒容器 %s 失败: %s", container_id[:12], exc)
            continue
        if not alive or container_id not in live:
            _containers.discard(container_id)

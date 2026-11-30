"""Continue a host coding-tool conversation (coding_agent: Claude Code / Codex / agy) interactively
in a terminal, at the same place it ran (project directory, WSL, SSH target).

The host runs these tools non-interactively, one background turn at a time (ADR 0010). In a
terminal the same session resumes in the tool's own interface, so permission prompts and menus
can be answered and the operator can watch. While a terminal holds the conversation it is locked
(``held_by``) so no background turn writes to the same session; closing the terminal, or the
tool exiting, releases it.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.logger import setup_logger

from . import service
from .config import TerminalConfig
from .locations import LocationError, Place

logger = setup_logger(__name__)

HOLD_PREFIX = "网页终端 "
SWEEP_SECONDS = 20


def holder_label(terminal_id: str) -> str:
    return f"{HOLD_PREFIX}{terminal_id}（交互模式）"


def _program(agent: Dict[str, Any], resume_id: str) -> List[str]:
    command = agent["command"]
    driver = agent["driver"]
    extra = [str(a) for a in agent.get("interactive_args") or []]
    if driver == "claude":
        return [command, *extra, *(["--resume", resume_id] if resume_id else [])]
    if driver == "codex":
        return [command, *(["resume", resume_id] if resume_id else []), *extra]
    if driver == "agy":
        return [command, *extra, *(["--conversation", resume_id] if resume_id else [])]
    raise LocationError(f"「{agent.get('name')}」是通用驱动（plain），没有可以接着的交互会话；直接用 terminal open command=… 开它。")


def coding_place(session_id: str, name: str, cfg: TerminalConfig) -> Tuple[Place, Dict[str, Any]]:
    """Where and how to resume conversation ``name`` of this chat session interactively."""
    from app.config.projects_config import load_projects_config
    from app.projects.coding_agents import CodingAgentError, find_agent, get_conversations

    conversations = get_conversations()
    conversation = conversations.get(session_id, name)
    if conversation is None:
        names = "、".join(c.get("name", "") for c in conversations.list(session_id)) or "（还没有）"
        raise LocationError(f"这个会话没有名为「{name}」的编程对话，现有：{names}。用 coding_agent 开始的对话才能在终端里接着。")
    running = conversations.running_job(conversation)
    if running:
        raise LocationError(f"对话「{name}」正在后台跑一轮（{running.get('job_id')}），等它结束再切到终端，"
                            "或先用 background_job 取消。")
    if conversation.get("held_by"):
        raise LocationError(f"对话「{name}」已经被 {conversation['held_by']} 接管。")
    config = load_projects_config()
    try:
        agent = find_agent(config, str(conversation.get("agent") or ""))
    except CodingAgentError as exc:
        raise LocationError(str(exc)) from exc
    resume_id = str(conversation.get("resume_id") or "")
    program = _program(agent, resume_id)
    launch = conversation.get("launch") or {}
    cwd = str(launch.get("cwd") or "")
    label = f"{agent.get('name') or agent['driver']}「{name}」"

    if conversation.get("target"):
        from .locations import ssh_place

        place = ssh_place(conversation["target"], cwd, shlex.join(program), cfg)
        place.label = f"{place.label} · {label}"
        return place, conversation
    if launch.get("wsl"):
        distro, linux_path = launch["wsl"]
        argv = ["wsl.exe", "-d", distro, "--cd", linux_path, "--exec", "bash", "-lic", shlex.join(program)]
        return Place(kind="project", label=f"WSL · {label}", argv=argv, cwd=str(Path.home()), display_cwd=linux_path,
                     shell_kind=agent["driver"]), conversation
    directory = cwd or str(Path.home())
    if not Path(directory).is_dir():
        raise LocationError(f"对话当时的目录不在了：{directory}")
    if os.name == "nt":
        # npm 装的是 claude.cmd / codex.cmd，交给 cmd.exe 找
        argv = ["cmd.exe", "/c", *program]
    else:
        found = shutil.which(program[0])
        argv = [found, *program[1:]] if found else ["bash", "-lc", shlex.join(program)]
    return Place(kind="project", label=f"本机 · {label}", argv=argv, cwd=directory, display_cwd=directory,
                 shell_kind=agent["driver"]), conversation


def hold(session_id: str, name: str, terminal_id: str) -> None:
    from app.projects.coding_agents import set_hold

    set_hold(session_id, name, True, operator=holder_label(terminal_id))


def release(session_id: str, name: str, terminal_id: str = "") -> bool:
    """Unlock the conversation if this terminal (or any terminal, without an id) holds it."""
    from app.projects.coding_agents import CodingAgentError, get_conversations, set_hold

    conversation = get_conversations().get(session_id, name)
    holder = str((conversation or {}).get("held_by") or "")
    if not holder.startswith(HOLD_PREFIX) or (terminal_id and holder != holder_label(terminal_id)):
        return False
    try:
        set_hold(session_id, name, False)
    except CodingAgentError:
        return False
    logger.info("[终端] 编程对话「%s」交互结束，已放开（%s）", name, holder)
    return True


def release_for(info: Dict[str, Any]) -> bool:
    coding = (info.get("meta") or {}).get("coding") or {}
    if not coding.get("name"):
        return False
    return release(str(coding.get("session_id") or ""), str(coding["name"]), str(info.get("id") or ""))


async def sweep_once() -> int:
    """Release conversations whose terminal has exited or is gone."""
    from app.projects.coding_agents import get_conversations

    alive: Dict[str, bool] = {}
    if service.is_running():
        try:
            listing = await service.request("GET", "/sessions")
        except service.TerminalServiceError:
            return 0
        alive = {s["id"]: not s.get("exited") for s in listing.get("sessions") or []}
    elif not _any_terminal_holds():
        return 0
    released = 0
    store = get_conversations()
    for conversation in _held_conversations(store):
        holder = str(conversation.get("held_by") or "")
        terminal_id = holder[len(HOLD_PREFIX):].split("（", 1)[0]
        if not alive.get(terminal_id, False):
            if release(str(conversation.get("session_id") or ""), str(conversation.get("name") or ""), terminal_id):
                released += 1
    return released


def _held_conversations(store: Any) -> List[Dict[str, Any]]:
    return [c for c in store.all() if str(c.get("held_by") or "").startswith(HOLD_PREFIX)]


def _any_terminal_holds() -> bool:
    from app.projects.coding_agents import get_conversations

    return bool(_held_conversations(get_conversations()))


_sweeper: Optional[asyncio.Task] = None


def start_sweeper() -> None:
    global _sweeper
    if _sweeper is not None and not _sweeper.done():
        return

    async def loop() -> None:
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                await sweep_once()
            except Exception:
                logger.debug("检查终端占用的编程对话失败", exc_info=True)

    _sweeper = asyncio.create_task(loop())


def stop_sweeper() -> None:
    global _sweeper
    if _sweeper is not None:
        _sweeper.cancel()
        _sweeper = None

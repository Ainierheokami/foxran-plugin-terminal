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


DRIVERS = ("claude", "codex", "agy")


def _program(agent: Dict[str, Any], resume_id: str, new_session_id: str = "") -> List[str]:
    command = agent["command"]
    driver = agent["driver"]
    extra = [str(a) for a in agent.get("interactive_args") or []]
    if driver == "claude":
        if new_session_id:
            return [command, *extra, "--session-id", new_session_id]
        return [command, *extra, *(["--resume", resume_id] if resume_id else [])]
    if driver == "codex":
        # 启动时的“有新版本”选单会把敲进去的提示词和回车当成选了“立即更新”
        return [command, *(["resume", resume_id] if resume_id else []), "-c", "check_for_update_on_startup=false", *extra]
    if driver == "agy":
        return [command, *extra, *(["--conversation", resume_id] if resume_id else [])]
    raise LocationError(f"「{agent.get('name')}」是通用驱动（plain），没有可以接着的交互会话；直接用 terminal open command=… 开它。")


def coding_place(session_id: str, name: str, cfg: TerminalConfig) -> Tuple[Place, Dict[str, Any]]:
    """Where and how to resume conversation ``name`` of this chat session interactively."""
    from app.config.projects_config import load_projects_config
    from app.projects import coding_agents
    from app.projects.coding_agents import CodingAgentError, find_agent, get_conversations

    takeover_agent = getattr(coding_agents, "takeover_agent", None)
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
        # 宿主 4.15.29 起：带上项目目录和会话现在的权限；更早的宿主只有配置里的参数
        agent = (takeover_agent(conversation, config) if takeover_agent
                 else find_agent(config, str(conversation.get("agent") or "")))
    except CodingAgentError as exc:
        raise LocationError(str(exc)) from exc
    program = _program(agent, str(conversation.get("resume_id") or ""))
    launch = conversation.get("launch") or {}
    place = place_for(agent, program, str(conversation.get("target") or ""), str(launch.get("cwd") or ""),
                      launch.get("wsl"), name, cfg)
    return place, conversation


def _windows_argv(found: Optional[str], program: List[str]) -> List[str]:
    """Start the program PATH has, by full path: given a bare name, cmd.exe would first run a file
    of that name in the project directory."""
    if not found:
        raise LocationError(f"这台机器上找不到命令 {program[0]}（PATH 里没有）")
    found = os.path.abspath(found)
    if found.lower().endswith((".cmd", ".bat")):
        # npm 装的是 codex.cmd 这种，要 cmd.exe 跑；加 call 才不会把带空格的路径两边的引号去掉
        return ["cmd.exe", "/c", "call", found, *program[1:]]
    return [found, *program[1:]]


def place_for(agent: Dict[str, Any], program: List[str], target: str, cwd: str, wsl: Optional[List[str]],
              name: str, cfg: TerminalConfig, env: Optional[Dict[str, str]] = None) -> Place:
    """Where to run ``program`` (the tool's interactive command): SSH target, WSL, or this machine."""
    label = f"{agent.get('name') or agent['driver']}「{name}」"
    if target:
        from .locations import ssh_place

        place = ssh_place(target, cwd, shlex.join(program), cfg)
        place.label = f"{place.label} · {label}"
        return place
    if wsl:
        distro, linux_path = wsl
        argv = ["wsl.exe", "-d", distro, "--cd", linux_path, "--exec", "bash", "-lic", shlex.join(program)]
        return Place(kind="project", label=f"WSL · {label}", argv=argv, cwd=str(Path.home()), display_cwd=linux_path,
                     shell_kind=agent["driver"], env=dict(env or {}))
    directory = cwd or str(Path.home())
    if not Path(directory).is_dir():
        raise LocationError(f"对话当时的目录不在了：{directory}")
    found = shutil.which(program[0], path=(env or {}).get("PATH") or os.environ.get("PATH"))
    if os.name == "nt":
        argv = _windows_argv(found, program)
    else:
        argv = [found, *program[1:]] if found else ["bash", "-lc", shlex.join(program)]
    return Place(kind="project", label=f"本机 · {label}", argv=argv, cwd=directory, display_cwd=directory,
                 shell_kind=agent["driver"], env=dict(env or {}))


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
    set_terminal(str(coding.get("session_id") or ""), str(coding["name"]), "", only=str(info.get("id") or ""))
    return release(str(coding.get("session_id") or ""), str(coding["name"]), str(info.get("id") or ""))


async def sweep_once() -> int:
    """Release conversations whose terminal has exited or is gone; pick up turns left running."""
    from app.projects.coding_agents import get_conversations

    from . import runner

    await runner.adopt_orphans()
    await runner.follow_up()
    from . import watch

    await watch.adopt()
    await watch.follow_up()
    await _forget_dead_terminals()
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


async def _forget_dead_terminals() -> None:
    from app.projects.coding_agents import get_conversations

    linked = [c for c in await asyncio.to_thread(get_conversations().all) if c.get("terminal_id")]
    if not linked:
        return
    alive: Dict[str, bool] = {}
    if service.is_running():
        try:
            listing = await service.request("GET", "/sessions")
        except service.TerminalServiceError:
            return
        alive = {s["id"]: not s.get("exited") for s in listing.get("sessions") or []}
    for conversation in linked:
        if not alive.get(str(conversation["terminal_id"])):
            await asyncio.to_thread(set_terminal, str(conversation.get("session_id") or ""),
                                    str(conversation.get("name") or ""), "")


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
            try:
                from .sandbox import reap

                await reap()
            except Exception:
                logger.debug("清理沙盒里关掉的终端留下的进程失败", exc_info=True)

    _sweeper = asyncio.create_task(loop())


def stop_sweeper() -> None:
    global _sweeper
    if _sweeper is not None:
        _sweeper.cancel()
        _sweeper = None


# --- the conversation's live terminal ----------------------------------------------------------

def is_coding_terminal(info: Dict[str, Any], session_id: str, name: str) -> bool:
    coding = (info.get("meta") or {}).get("coding") or {}
    return coding.get("session_id") == session_id and coding.get("name") == name and not info.get("exited")


async def live_terminal(session_id: str, name: str) -> Optional[Dict[str, Any]]:
    """The open terminal this conversation is running in, if any."""
    if not service.is_running():
        return None
    listing = await service.request("GET", "/sessions")
    for info in listing.get("sessions") or []:
        if is_coding_terminal(info, session_id, name):
            return info
    return None


def set_terminal(session_id: str, name: str, terminal_id: str, only: str = "") -> None:
    """Remember (or with "" forget) which terminal the conversation lives in; ``only``: forget it
    only if it is that terminal."""
    from app.projects.coding_agents import get_conversations

    store = get_conversations()
    conversation = store.get(session_id, name)
    current = str((conversation or {}).get("terminal_id") or "")
    if conversation is None or current == terminal_id or (only and current != only):
        return
    if terminal_id:
        conversation["terminal_id"] = terminal_id
    else:
        conversation.pop("terminal_id", None)
    store.save(conversation)

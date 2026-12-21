"""The ``terminal`` tool: open a real terminal, type and press keys, read the screen, wait.

Results go to the agent only. The screen comes back as plain text with the cursor marked;
when nothing changed since the last result it is not repeated, and lines that scrolled off
the top since then are included (capped), so shell output is not lost between reads.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Dict, List, Literal, Optional, Type

from pydantic import BaseModel, Field

from app.logger import setup_logger
from app.tools.base import BaseTool, ToolInputSchema, ToolResult

from . import service, shell
from .config import TerminalConfig, load_config
from .locations import LocationError, describe_argv, project_place, ssh_place

logger = setup_logger(__name__)

SCROLLED_CAP = 200
CURSOR_MARK = "█"


class TerminalInput(ToolInputSchema):
    action: Literal["open", "send", "read", "wait", "resize", "close", "list"] = Field(
        ..., description="open 开终端；send 输入文字/按键（默认之后等画面停下并返回）；read 读屏；wait 等待；resize 改大小；close 关闭；list 列出本会话的终端。")
    id: str = Field("", description="终端 ID（open 返回的，如 t3fa91c）；open/list 不用填。")
    target: str = Field("", description="open：SSH 目标名；不填在当前会话绑定的宿主机项目里开。")
    command: str = Field("", description="open：直接运行的程序（如 htop、python3）；不填开一个 shell。程序退出终端就结束。")
    coding: str = Field("", description=(
        "open：用 coding_agent 开过的编程对话名。在它原来的位置以交互模式接着这段对话（Claude Code / Codex / agy 自己的界面），"
        "用来回答中途的权限确认、选项菜单，或让操作员一起看；期间这段对话不能再用 coding_agent 发后台轮次，关掉终端就放开。"))
    cwd: str = Field("", description="open：工作目录。SSH 目标上是远端路径；项目里是相对路径。")
    name: str = Field("", description="open：给终端起个名字，方便操作员认。")
    text: str = Field("", description="send：要输入的文字，原样敲进去；换行就是按回车。")
    keys: List[str] = Field(default_factory=list, description=(
        "send：在 text 之后按的键，按顺序。Enter、Tab、Esc、Backspace、Up/Down/Left/Right、Home、End、PageUp、PageDown、"
        "F1–F12、Space；组合键 C-c（Ctrl+C）、C-d、M-x（Alt+x）、S-Tab、C-Left；单个字符如 q、y、:。"))
    paste: bool = Field(False, description="send：按粘贴方式送入多行文字（程序支持时不会逐行执行）。")
    wait: bool = Field(True, description="send：发完是否等画面停下再返回，默认是。")
    background: bool = Field(False, description=(
        "send/wait：不在这里等，交给后台盯着画面，返回后台任务号；画面停下（idle_ms 没变、看不出在忙）、程序退出、"
        "wait_for 出现、shell 命令结束或看着卡住时系统唤醒你。程序要干很久时用（编程工具在干活、编译、安装），"
        "不用反复 read；中途问进度用 background_job status 看当前画面，不想等了用 background_job cancel（程序不受影响）。"))
    busy: str = Field("", description=(
        "background 时：画面上出现这段（正则）说明它还在忙，不要当成停下。不认识的程序先 read 看看它忙的时候显示什么，"
        "比如 'Ctrl\\+X to stop'、'Thinking'；常见的 esc to interrupt、行首转圈已经认得。"))
    wait_for: str = Field("", description="send/wait：等到这段文字（正则，^ $ 按行）新出现为止，而不是等画面停下。")
    idle_ms: Optional[int] = Field(None, description="send/wait：画面多少毫秒不变算停下，默认 1500；background 默认 5000。")
    timeout: Optional[int] = Field(None, description="send/wait：最多等多少秒，默认 30，上限见配置；background 时是后台最多盯多久，默认用后台任务的时限。")
    history: int = Field(0, description="read：另外返回屏幕上方多少行滚动历史（最多 2000）。")
    cols: Optional[int] = Field(None, description="open/resize：列数。")
    rows: Optional[int] = Field(None, description="open/resize：行数。")


# 每个终端上次返回给模型的画面，用来省掉重复的整屏
_last_seen: Dict[str, Dict[str, Any]] = {}
# wait_for 等的字没出来、画面却停了：分段等，停够这么久就先回来让她看
PATTERN_CHUNK_SECONDS = 15
PATTERN_STALL_MS = 30_000


def _fail(kwargs: Dict[str, Any], message: str) -> ToolResult:
    return ToolResult("terminal", False, error=message, parameters=kwargs)


def _ok(kwargs: Dict[str, Any], text: str, data: Optional[Dict[str, Any]] = None) -> ToolResult:
    return ToolResult("terminal", True, data=text, parameters=kwargs, metadata=data or {})


async def _keep_waiting(terminal_id: str, screen: Dict[str, Any], args: Any, cfg: TerminalConfig,
                        deadline: float) -> Dict[str, Any]:
    """Waiting for text in chunks: stop early when the screen has stood still a while and does not look busy."""
    from .runner import _busy

    waited = int(screen.get("waited_ms") or 0)
    while screen.get("reason") == "timeout" and not screen.get("exited"):
        left = deadline - time.time()
        if left < 1:
            break
        if int(screen.get("unchanged_ms") or 0) >= PATTERN_STALL_MS and not _busy(screen):
            screen["reason"] = "pattern_stalled"
            break
        screen = await service.request("POST", f"/sessions/{terminal_id}/wait", timeout=left + 15, json={
            "idle_ms": args.idle_ms or cfg.wait_idle_ms, "pattern": args.wait_for,
            "timeout_ms": int(min(left, PATTERN_CHUNK_SECONDS) * 1000), "history": SCROLLED_CAP})
        waited += int(screen.get("waited_ms") or 0)
    screen["waited_ms"] = waited
    return screen


def _background_result(kwargs: Dict[str, Any], job: Dict[str, Any], terminal_id: str) -> ToolResult:
    """A host background-job result (status, continuation contract): the host wakes the session when it ends."""
    from app.projects.background import get_jobs
    from app.tools.core.background_jobs import job_result

    result = job_result("terminal", get_jobs().get(job["job_id"]))
    result.data["terminal_id"] = terminal_id
    result.data["note_terminal"] = (f"已交给后台盯着终端 {terminal_id}。停下、退出或看着卡住时系统会唤醒你，结果里是从这次发送开始的画面；"
                                    "在这之前不要反复 read。")
    result.parameters = kwargs
    return result


def _session_id(session_ctx: Any) -> str:
    return str(getattr(session_ctx, "session_id", "") or "")


def _screen_lines(screen: Dict[str, Any]) -> List[str]:
    lines = list(screen.get("lines") or [])
    cursor = screen.get("cursor") or {}
    row, col = int(cursor.get("row", -1)), int(cursor.get("col", 0))
    if cursor.get("visible") and 0 <= row < len(lines):
        line = lines[row]
        # 宽字符算两列：按显示宽度找光标插入点
        width, index = 0, 0
        while index < len(line) and width < col:
            width += 2 if _wide(line[index]) else 1
            index += 1
        if width < col:
            line += " " * (col - width)
            index = len(line)
        # 插在光标所在字符前面，不盖掉它（vim 里光标停在哪个字上也要看得见）
        lines[row] = line[:index] + CURSOR_MARK + line[index:]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _wide(ch: str) -> bool:
    import unicodedata

    return unicodedata.east_asian_width(ch) in ("W", "F")


def _label(info: Dict[str, Any]) -> str:
    meta = info.get("meta") or {}
    parts = [f"终端 {info.get('id')}"]
    if meta.get("name"):
        parts.append(str(meta["name"]))
    parts.append(str(meta.get("place") or "?"))
    if meta.get("shell"):
        parts.append(str(meta["shell"]))
    parts.append(f"{info.get('cols')}×{info.get('rows')}")
    return "｜".join(parts)


def _moving(screen: Dict[str, Any]) -> str:
    rows = screen.get("moving_rows") or []
    if not rows:
        return ""
    parts = [f"第 {int(r.get('row', 0)) + 1} 行『{str(r.get('text') or '').strip()[:80]}』" for r in rows[:3]]
    more = int(screen.get("moving_rows_total") or len(rows)) - len(parts)
    return "、".join(parts) + (f" 等 {len(parts) + more} 行" if more > 0 else "")


def _state_line(screen: Dict[str, Any], reason: str = "", pattern: str = "", command_mode: bool = False) -> str:
    waited = screen.get("waited_ms")
    took = f"，用时 {waited / 1000:.1f} 秒" if waited is not None else ""
    unchanged = f"{screen.get('unchanged_ms', 0) / 1000:.1f}"
    moving = _moving(screen)
    if screen.get("exited"):
        code = screen.get("exit_code")
        return f"状态：程序已退出（退出码 {code if code is not None else '未知'}）{took}。终端已结束，需要的话重新 open。"
    if reason == "match":
        return f"状态：运行中，出现了「{pattern}」{took}"
    if reason == "command_done":
        code = screen.get("command_exit")
        done = f"退出码 {code}" if code is not None else "回到了提示符"
        return f"状态：命令已结束（{done}）{took}"
    if reason == "command_idle":
        return (f"状态：命令还没结束（没回到提示符），画面已 {unchanged} 秒没变{took}。"
                "多半在等输入（看光标所在行的提示），也可能在安静地算。要回答就 send；要接着等就 wait，会一直等到命令结束。")
    if reason == "partial":
        return (f"状态：画面其余部分已稳定，只有 {moving} 还在动（转圈、进度条或计时）{took}。"
                "要等它跑完：shell 里的命令用 wait（等命令结束），全屏程序用 wait_for 等某段文字出现；"
                "要很久的就 wait background=true 交给后台，停下了唤醒你。")
    if reason == "refreshing":
        return f"状态：全屏程序在定时刷新整个画面，这是其中一帧{took}。要等特定内容用 wait_for。"
    if reason == "idle":
        return f"状态：运行中，画面 {unchanged} 秒没变{took}"
    if reason == "pattern_stalled":
        return (f"状态：还没出现「{pattern}」，画面已 {unchanged} 秒没变、也看不出在忙{took}。"
                "它可能在等输入、走了别的分支，或者要等的字写得不对：看画面判断；还要等就再 wait，要很久的用 background=true。")
    if reason == "timeout":
        if pattern:
            hint = f"还没出现「{pattern}」"
        elif command_mode:
            hint = "命令还在跑（没回到提示符）"
        else:
            hint = "画面还在变化"
        where = f"；在动的是 {moving}" if moving else ""
        follow = "再 wait 会接着等到命令结束" if command_mode and not pattern else "可以再 wait，或先看画面判断"
        return f"状态：等到上限，{hint}{took}{where}。{follow}；还要很久的话用 wait background=true 交给后台盯着，停下了唤醒你。"
    return f"状态：运行中，画面已 {unchanged} 秒没变"


def render(info: Dict[str, Any], screen: Dict[str, Any], *, reason: str = "", pattern: str = "",
           history: int = 0, force: bool = False, command_mode: bool = False) -> str:
    """Text for the model: header, state, lines that scrolled off since last time, the screen."""
    terminal_id = str(screen.get("id") or info.get("id"))
    lines = _screen_lines(screen)
    body = "\n".join(lines)
    digest = hashlib.sha1(body.encode("utf-8", "replace")).hexdigest()
    seen = _last_seen.get(terminal_id) or {}
    out = [f"【{_label({**info, 'cols': screen.get('cols'), 'rows': screen.get('rows')})}】", _state_line(screen, reason, pattern, command_mode)]
    title = str(screen.get("title") or "")
    if title and (force or title != seen.get("title")):
        out.append(f"窗口标题：{title}")
    if screen.get("alt_screen"):
        out.append("全屏程序界面（备用屏）：用按键操作，退出它才回到 shell。")

    # 绝对行号 = 滚动历史行数 + 屏幕行号；只补上次没给过的、已经滚出屏幕的行
    history_lines = list(screen.get("history") or [])
    size = int(screen.get("history_size") or 0)
    first_abs = size - len(history_lines)
    if history:
        if history_lines:
            out.append(f"屏幕上方的 {len(history_lines)} 行历史：")
            out.append("```\n" + "\n".join(history_lines) + "\n```")
    elif not screen.get("alt_screen") and "seen_upto" in seen:
        unseen = [line for i, line in enumerate(history_lines) if first_abs + i > seen["seen_upto"]]
        missing = (size - 1 - seen["seen_upto"]) - len(unseen)
        if unseen:
            out.append(f"上次之后滚出屏幕的 {len(unseen) + max(missing, 0)} 行"
                       + (f"（只列最后 {len(unseen)} 行，更早的用 read history 看）" if missing > 0 else "") + "：")
            out.append("```\n" + "\n".join(unseen) + "\n```")

    if not force and seen.get("digest") == digest:
        out.append("屏幕和上次返回的一样，没有变化。")
    else:
        cursor = screen.get("cursor") or {}
        where = f"光标 {CURSOR_MARK} 在第 {int(cursor.get('row', 0)) + 1} 行" if cursor.get("visible") else "光标隐藏"
        out.append(f"屏幕（{where}）：")
        out.append("```\n" + (body or "（空白）") + "\n```")
    raw = list(screen.get("lines") or [])
    last_text = max((i for i, line in enumerate(raw) if line.strip()), default=-1)
    state = {"digest": digest, "title": title}
    if screen.get("alt_screen"):
        state["seen_upto"] = seen.get("seen_upto", size - 1)
    else:
        state["seen_upto"] = size + last_text
    _last_seen[terminal_id] = state
    return "\n".join(out)


def _require_admin(session_ctx: Any) -> None:
    """Terminals on the host or an SSH target, and coding tools anywhere, are for superadmins only.

    开终端时查过一次不够：终端一直开着，之后群里谁说话都可能让她往里输入，完全访问时也没有审批拦。
    """
    from app.projects.access import is_superadmin, refuse

    if getattr(session_ctx, "is_subagent", False):
        raise LocationError("子代理不能使用宿主机、SSH 和编程工具的终端。")
    if not is_superadmin(session_ctx):
        raise LocationError(refuse(session_ctx, "只有超管可以使用宿主机、SSH 和编程工具的终端。"))


async def _owned(session_ctx: Any, terminal_id: str) -> Dict[str, Any]:
    if not terminal_id:
        raise LocationError("要填终端 id（open 时返回的；不记得就用 list 看）")
    info = await service.request("GET", f"/sessions/{terminal_id}")
    owner = str((info.get("meta") or {}).get("session_id") or "")
    if owner != _session_id(session_ctx):
        raise LocationError(f"终端 {terminal_id} 不是这个会话的，不能操作")
    meta = info.get("meta") or {}
    if meta.get("kind") != "sandbox" or meta.get("coding"):
        _require_admin(session_ctx)
    if info.get("exited"):
        from . import coding

        coding.release_for(info)
    return info


def _held(info: Dict[str, Any]) -> str:
    held_by = (info.get("meta") or {}).get("held_by")
    return f"操作员（{held_by}）正在接管终端 {info.get('id')}，现在不能输入。可以 read 看画面；等对方放开，或跟用户说明。" if held_by else ""


# --- approval ------------------------------------------------------------------------------------

def _mode(session_ctx: Any, place_kind: str, info_meta: Dict[str, Any]) -> str:
    if place_kind == "ssh":
        from app.projects.ssh_targets import get_target

        try:
            return get_target(str(info_meta.get("target") or "")).approval
        except Exception:
            return "ask"
    from app.projects.workspace import resolve_workspace

    return resolve_workspace(_session_id(session_ctx)).approval


async def _approve(session_ctx: Any, kind: str, target_name: str, detail: str, *, rule: str = "",
                   cwd: str = "") -> Optional[str]:
    """None when approved, else the refusal text for the model."""
    from app.projects.approval import denial_message, require_approval

    if kind == "ssh":
        from app.projects.ssh_targets import get_target, require_target_approval

        outcome = await require_target_approval(session_ctx, get_target(target_name), "command", detail, cwd=cwd, rule=rule)
    else:
        from app.projects.workspace import workspace_for

        outcome = await require_approval(workspace_for(session_ctx), "command", detail, rule=rule)
    return None if outcome.approved else denial_message(outcome)


def _submitted_lines(text: str, keys: List[str], screen_cursor_line: str) -> List[str]:
    """Lines that this send hands to the program with Enter."""
    parts = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [line for line in parts[:-1] if line.strip()]
    if any(str(key).strip().lower() in ("enter", "return", "cr") for key in keys):
        pending = parts[-1] or screen_cursor_line
        if pending.strip():
            lines.append(pending.strip())
    return lines


def _is_shell(meta: Dict[str, Any]) -> bool:
    return bool(meta.get("shell_family") or meta.get("prompt_regex"))


def _command_wait(meta: Dict[str, Any], cfg: TerminalConfig, *, commands: int) -> Dict[str, Any]:
    return {
        "until_command": True,
        "commands": max(1, commands),
        "prompt": meta.get("prompt_regex") or None,
        "command_idle_ms": cfg.command_idle_seconds * 1000,
    }


async def prepare_shell(info: Dict[str, Any], screen: Dict[str, Any], shell_program: str,
                        cfg: TerminalConfig) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """For a fresh shell: install the command-done hook and learn the prompt (stored in meta)."""
    if not shell_program or screen.get("exited") or screen.get("alt_screen"):
        return info, screen
    family = shell.shell_family(shell_program) if cfg.shell_integration else ""
    try:
        prepared = await shell.install(info["id"], family, cfg.wait_idle_ms)
    except service.TerminalServiceError as exc:
        logger.warning("[终端] %s 装提示符钩子失败: %s", info.get("id"), exc)
        return info, screen
    info = await service.request("PATCH", f"/sessions/{info['id']}/meta", json=prepared["meta"])
    after = prepared["screen"]
    if "reason" not in after:
        after["reason"] = screen.get("reason", "")
    return info, after


# --- session deleted ------------------------------------------------------------------------------

async def close_session_terminals(session_id: str) -> None:
    """The session is being deleted: end its terminals first, so none keeps a directory open
    or leaves processes in its sandbox container."""
    if not service.is_running():
        return
    listing = await service.request("GET", "/sessions")
    from . import coding

    for info in listing.get("sessions") or []:
        if (info.get("meta") or {}).get("session_id") != session_id:
            continue
        try:
            await service.request("DELETE", f"/sessions/{info['id']}")
        except service.TerminalServiceError as exc:
            if exc.status != 404:
                raise
        _last_seen.pop(info["id"], None)
        coding.release_for(info)
        logger.info("[终端] 会话 %s 被删除，关闭终端 %s", session_id, info["id"])
    await _reap_quietly()


async def _reap_quietly() -> None:
    from .sandbox import reap

    try:
        await reap()
    except Exception as exc:
        logger.warning("[终端] 清理沙盒里关掉的终端留下的进程失败: %s", exc)


# --- the tool -------------------------------------------------------------------------------------

class TerminalTool(BaseTool):
    name: str = "terminal"
    description: str = (
        "真实的交互终端（伪终端 + 完整终端模拟），能跑 shell、需要输入确认的命令和全屏程序（vim、htop、less、Claude Code 的界面等）。"
        "open 在 SSH 目标或会话绑定的宿主机项目里开一个终端（没绑项目时开在本会话的沙盒容器里，和 run_command 同一个环境，目录 /workspace），返回 id；open coding=<对话名> 把 coding_agent 的编程对话切到终端里交互地接着做；"
        "send 敲文字和按键（keys 支持方向键、Tab、Esc、F1–F12、C-c 这类组合键，能操作任何交互界面：菜单、确认框、编辑器、别的 AI 工具），默认等画面停下后返回屏幕；"
        "wait_for 可以等某段文字出现；要干很久的，send 或 wait 加 background=true 交给后台盯着，停下了系统唤醒你；"
        "read 读屏（history 看滚动历史）；用完 close。"
        "一次性的命令仍用 run_command（更省）；要交互、要看界面、要持续操作一个程序时才用终端。"
        "操作员能在 WebUI 的“终端”页实时看到并接管。"
    )
    usage: str = "需要和命令行程序交互（回答提示、操作全屏界面、保持 ssh 会话、跑 REPL）时使用。"
    tool_type = "perceptual"
    output_kind = "data"
    result_visibility = "agent_only"
    continuation_policy = "continue_agent"
    manual_tags: List[str] = ["终端", "terminal", "tty", "pty", "shell", "交互", "ssh", "vim", "htop", "tui", "命令行", "repl"]
    args_schema: Type[BaseModel] = TerminalInput

    async def execute(self, session_ctx: Any = None, status_callback=None, **kwargs: Any) -> ToolResult:
        try:
            args = TerminalInput(**kwargs)
        except Exception as exc:
            return _fail(kwargs, f"参数不对：{exc}")
        if not _session_id(session_ctx):
            return _fail(kwargs, "缺少会话上下文")
        cfg = load_config()
        try:
            handler = getattr(self, f"_{args.action}")
            return await handler(args, cfg, session_ctx, kwargs, status_callback)
        except (LocationError, ValueError) as exc:
            return _fail(kwargs, str(exc))
        except service.TerminalServiceError as exc:
            if exc.status == 404:
                return _fail(kwargs, f"{exc}。用 list 看还开着哪些终端。")
            return _fail(kwargs, str(exc))
        except Exception as exc:
            logger.exception("terminal %s 失败", args.action)
            return _fail(kwargs, f"终端操作失败：{exc}")

    # open ------------------------------------------------------------------------------------------
    async def _open(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        session_id = _session_id(session_ctx)
        if args.coding:
            return await self._open_coding(args, cfg, session_ctx, kwargs, status_callback)
        if args.target:
            from app.projects.ssh_targets import check_access

            if (error := check_access(session_ctx)) is not None:
                return _fail(kwargs, error)
            place = ssh_place(args.target, args.cwd, args.command, cfg)
        else:
            from app.projects.workspace import WorkspaceError, workspace_for

            try:
                workspace = workspace_for(session_ctx)
            except WorkspaceError as exc:
                return _fail(kwargs, str(exc))
            if workspace.is_project:
                place = project_place(workspace, args.cwd, args.command, cfg)
            else:
                from .sandbox import sandbox_place

                if status_callback:
                    await status_callback("running", "正在准备本会话的沙盒容器")
                place = await sandbox_place(workspace, args.cwd, args.command, cfg)

        if status_callback and not service.is_running():
            await status_callback("running", "正在启动终端服务（第一次要准备运行环境，可能要一两分钟）")
        listing = await service.request("GET", "/sessions")
        mine = [s for s in listing.get("sessions") or []
                if (s.get("meta") or {}).get("session_id") == session_id and not s.get("exited")]
        if len(mine) >= cfg.max_terminals_per_session:
            ids = "、".join(s["id"] for s in mine)
            return _fail(kwargs, f"这个会话已经开了 {len(mine)} 个终端（{ids}），先 close 不用的。")

        what = args.command or "shell"
        detail = f"打开交互终端（{what}）：{describe_argv(place.argv)}"
        refusal = await _approve(session_ctx, place.kind, args.target, detail, rule="terminal:open", cwd=place.display_cwd)
        if refusal:
            return _fail(kwargs, refusal)

        meta = {
            "session_id": session_id,
            "opened_by": "agent",
            "name": args.name.strip()[:40],
            "place": place.label,
            "kind": place.kind,
            "target": args.target,
            "shell": place.shell_kind if not args.command else args.command.split()[0],
            "command": args.command,
            "cwd": place.display_cwd,
            **place.extra,
        }
        if status_callback:
            await status_callback("running", f"正在{place.label}打开终端")
        info = await service.request("POST", "/sessions", json={
            "argv": place.argv,
            "cwd": place.cwd,
            "env": place.env,
            "cols": args.cols or cfg.cols,
            "rows": args.rows or cfg.rows,
            "scrollback": cfg.scrollback,
            "idle_close_secs": cfg.idle_close_minutes * 60,
            "meta": meta,
        })
        logger.info("[终端] 会话 %s 打开 %s：%s", session_id, info.get("id"), describe_argv(place.argv))
        screen = await service.request("POST", f"/sessions/{info['id']}/wait", timeout=40, json={
            "idle_ms": max(cfg.wait_idle_ms, 1000), "timeout_ms": 20000, "history": SCROLLED_CAP})
        _last_seen.pop(info["id"], None)
        info, screen = await prepare_shell(info, screen, place.shell_program, cfg)
        text = render(info, screen, reason=screen.get("reason", ""))
        tips = "接下来用 send 输入（text 里换行=回车）。"
        if place.kind == "ssh" and screen.get("exited"):
            tips = "ssh 很快就退出了：看上面的报错（连接失败、密钥被拒、目录不存在等）。"
        return _ok(kwargs, f"{text}\n{tips}", {"terminal_id": info["id"]})

    async def _open_coding(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        from . import coding

        _require_admin(session_ctx)
        session_id = _session_id(session_ctx)
        live = await coding.live_terminal(session_id, args.coding.strip())
        if live is not None:
            screen = await service.request("GET", f"/sessions/{live['id']}/screen", params={"history": SCROLLED_CAP})
            return _ok(kwargs, render(live, screen, force=True) + "\n这段对话已经在这个终端里了：发新的要求用 coding_agent send"
                       "（会等它做完再唤醒你），回答确认或按特殊键用 send。", {"terminal_id": live["id"]})
        place, conversation = coding.coding_place(session_id, args.coding.strip(), cfg)
        if place.kind == "ssh":
            from app.projects.ssh_targets import check_access

            if (error := check_access(session_ctx)) is not None:
                return _fail(kwargs, error)
        else:
            from app.projects.workspace import WorkspaceError, workspace_for

            try:
                workspace_for(session_ctx)
            except WorkspaceError as exc:
                return _fail(kwargs, str(exc))
        detail = f"在终端里交互地接着编程对话「{args.coding}」：{describe_argv(place.argv)}"
        refusal = await _approve(session_ctx, "ssh" if place.kind == "ssh" else "project", str(conversation.get("target") or ""),
                                 detail, rule="terminal:coding", cwd=place.display_cwd)
        if refusal:
            return _fail(kwargs, refusal)
        meta = {
            "session_id": session_id, "opened_by": "agent", "name": args.name.strip()[:40] or args.coding,
            "place": place.label, "kind": place.kind, "target": str(conversation.get("target") or ""),
            "shell": place.shell_kind, "command": describe_argv(place.argv), "cwd": place.display_cwd,
            "coding": {"session_id": session_id, "name": args.coding},
        }
        if status_callback:
            await status_callback("running", f"正在终端里接着编程对话「{args.coding}」")
        info = await service.request("POST", "/sessions", json={
            "argv": place.argv, "cwd": place.cwd, "env": place.env,
            "cols": args.cols or cfg.cols, "rows": args.rows or cfg.rows,
            "scrollback": cfg.scrollback, "idle_close_secs": cfg.idle_close_minutes * 60, "meta": meta,
        })
        coding.hold(session_id, args.coding, info["id"])
        logger.info("[终端] 会话 %s 在终端 %s 交互地接着编程对话「%s」", session_id, info["id"], args.coding)
        # 这些界面启动慢、一直有动画：等久一点，只剩局部在动也算起来了
        screen = await service.request("POST", f"/sessions/{info['id']}/wait", timeout=60, json={
            "idle_ms": 2500, "timeout_ms": 45000, "history": SCROLLED_CAP})
        _last_seen.pop(info["id"], None)
        text = render(info, screen, reason=screen.get("reason", ""))
        tips = ("这段对话现在在终端里，用 send 输入（回答权限确认、发新的要求），读屏看它的进度；"
                "做完用 close 关掉终端，对话就放开，之后又能用 coding_agent 发后台轮次。")
        if screen.get("exited"):
            coding.release_for(info)
            tips = "程序很快就退出了：看上面的报错（找不到命令、会话 ID 失效、没登录等）。对话已放开。"
        return _ok(kwargs, f"{text}\n{tips}", {"terminal_id": info["id"]})

    # send ------------------------------------------------------------------------------------------
    async def _send(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        info = await _owned(session_ctx, args.id)
        if held := _held(info):
            return _fail(kwargs, held)
        if info.get("exited"):
            return _fail(kwargs, f"终端 {args.id} 里的程序已经退出，不能再输入；需要的话重新 open。")
        if not args.text and not args.keys:
            return _fail(kwargs, "send 要有 text 或 keys")
        meta = info.get("meta") or {}
        await self._check_lines(args, cfg, session_ctx, info, meta)
        if args.background:
            return await self._send_background(args, cfg, session_ctx, info, meta, kwargs)
        from . import watch

        watch.typed(args.id)
        await watch.end_quietly(args.id, _session_id(session_ctx), "她自己接着往终端里输入了")

        command_mode = False
        submitted = _submitted_lines(args.text, args.keys, "")
        if not submitted and any(str(k).lower() in ("enter", "return", "cr") for k in args.keys):
            submitted = ["(回车)"]
        if args.wait and not args.wait_for and submitted and _is_shell(meta):
            # 只有 shell 正停在提示符上，这次回车才是“执行一条命令”；在别的程序里（python、确认提示）就按画面等
            before = await service.request("GET", f"/sessions/{args.id}/screen")
            command_mode = shell.at_prompt(meta, before) or (not meta.get("prompt_regex") and not before.get("alt_screen"))

        items: List[Dict[str, Any]] = []
        if args.text:
            items.append({"text": args.text, "paste": args.paste})
        items.extend({"key": str(key)} for key in args.keys)
        body: Dict[str, Any] = {"items": items}
        timeout = self._timeout(args, cfg)
        if args.wait:
            body["wait"] = {
                "idle_ms": args.idle_ms or cfg.wait_idle_ms,
                "pattern": args.wait_for or None,
                "timeout_ms": timeout * 1000,
                "history": SCROLLED_CAP,
            }
            if command_mode:
                body["wait"].update(_command_wait(meta, cfg, commands=len(submitted)))
            elif args.wait_for:
                body["wait"]["timeout_ms"] = min(timeout, PATTERN_CHUNK_SECONDS) * 1000
        deadline = time.time() + timeout
        if status_callback and args.wait:
            await status_callback("running", f"终端 {args.id}：已输入，" + ("等命令结束" if command_mode else "等画面停下"))
        result = await service.request("POST", f"/sessions/{args.id}/input", json=body, timeout=timeout + 15)
        if not args.wait:
            return _ok(kwargs, f"已发送到终端 {args.id}（没有等待）。")
        if args.wait_for and not command_mode:
            result = await _keep_waiting(args.id, result, args, cfg, deadline)
        return _ok(kwargs, render(info, result, reason=result.get("reason", ""), pattern=args.wait_for,
                                  command_mode=command_mode))

    async def _send_background(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any,
                               info: Dict[str, Any], meta: Dict[str, Any], kwargs) -> ToolResult:
        from . import watch

        session_id = _session_id(session_ctx)
        if (busy := watch.running_for(args.id, session_id)) is not None:
            return _fail(kwargs, f"终端 {args.id} 已经在后台盯着（任务 {busy['job_id']}），等它唤醒你，"
                                 "或先 background_job cancel 再发。要马上输入就用不带 background 的 send。")
        before = await service.request("GET", f"/sessions/{args.id}/screen")
        submitted = _submitted_lines(args.text, args.keys, "")
        command_mode = bool(submitted) and _is_shell(meta) and shell.at_prompt(meta, before)
        shown = args.text.strip() or " ".join(str(k) for k in args.keys)
        job = await watch.begin(session_id, info, before, display=f"终端 {args.id}：{shown[:200]}", busy=args.busy,
                                until=args.wait_for, idle_ms=args.idle_ms, timeout=args.timeout, command=command_mode,
                                typed_text=args.text)
        items: List[Dict[str, Any]] = []
        if args.text:
            items.append({"text": args.text, "paste": args.paste})
        items.extend({"key": str(key)} for key in args.keys)
        try:
            await service.request("POST", f"/sessions/{args.id}/input", json={"items": items})
        except Exception:
            from app.projects.background import get_jobs

            get_jobs().discard_external(job["job_id"])
            raise
        watch.typed(args.id)
        watch.start(job["job_id"])
        return _background_result(kwargs, job, args.id)

    async def _check_lines(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any,
                           info: Dict[str, Any], meta: Dict[str, Any]) -> None:
        kind = str(meta.get("kind") or "project")
        mode = _mode(session_ctx, kind, meta)
        if mode == "full" or (cfg.approval == "open" and mode != "ask"):
            return
        cursor_line = ""
        if any(str(k).lower() in ("enter", "return", "cr") for k in args.keys) and not args.text.strip():
            screen = await service.request("GET", f"/sessions/{args.id}/screen")
            row = int((screen.get("cursor") or {}).get("row", -1))
            lines = screen.get("lines") or []
            cursor_line = lines[row] if 0 <= row < len(lines) else ""
        for line in _submitted_lines(args.text, args.keys, cursor_line):
            refusal = await _approve(session_ctx, kind, str(meta.get("target") or ""), line, cwd=str(meta.get("cwd") or ""))
            if refusal:
                raise LocationError(f"没有发送。{refusal}")

    def _timeout(self, args: TerminalInput, cfg: TerminalConfig) -> int:
        return max(1, min(int(args.timeout or 30), cfg.max_wait_seconds))

    # read / wait -----------------------------------------------------------------------------------
    async def _read(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        info = await _owned(session_ctx, args.id)
        history = max(0, min(int(args.history or 0), 2000))
        screen = await service.request("GET", f"/sessions/{args.id}/screen", params={"history": history or SCROLLED_CAP})
        if not history:
            # read 总是给出完整画面：模型主动来看，就是要看
            return _ok(kwargs, render(info, screen, force=True))
        return _ok(kwargs, render(info, screen, history=history, force=True))

    async def _wait(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        info = await _owned(session_ctx, args.id)
        if args.background:
            from . import watch

            if info.get("exited"):
                return _fail(kwargs, f"终端 {args.id} 里的程序已经退出了，用 read 看最后的画面。")
            if (busy := watch.running_for(args.id, _session_id(session_ctx))) is not None:
                return _fail(kwargs, f"终端 {args.id} 已经在后台盯着（任务 {busy['job_id']}），等它唤醒你就行。")
            meta = info.get("meta") or {}
            now = await service.request("GET", f"/sessions/{args.id}/screen")
            command_mode = _is_shell(meta) and bool(meta.get("prompt_regex")) and not now.get("alt_screen") \
                and not shell.at_prompt(meta, now)
            job = await watch.begin(_session_id(session_ctx), info, now, display=f"终端 {args.id}：等它停下",
                                    busy=args.busy, until=args.wait_for, idle_ms=args.idle_ms, timeout=args.timeout,
                                    command=command_mode)
            watch.start(job["job_id"])
            return _background_result(kwargs, job, args.id)
        timeout = self._timeout(args, cfg)
        if status_callback:
            await status_callback("running", f"终端 {args.id}：等待中")
        meta = info.get("meta") or {}
        body: Dict[str, Any] = {
            "idle_ms": args.idle_ms or cfg.wait_idle_ms,
            "pattern": args.wait_for or None,
            "timeout_ms": timeout * 1000,
            "history": SCROLLED_CAP,
        }
        command_mode = False
        if not args.wait_for and _is_shell(meta) and meta.get("prompt_regex"):
            # shell 不在提示符上 = 有命令在跑：等它结束
            now = await service.request("GET", f"/sessions/{args.id}/screen")
            command_mode = not now.get("alt_screen") and not shell.at_prompt(meta, now)
            if command_mode:
                body.update(_command_wait(meta, cfg, commands=1))
        deadline = time.time() + timeout
        if args.wait_for and not command_mode:
            body["timeout_ms"] = min(timeout, PATTERN_CHUNK_SECONDS) * 1000
        screen = await service.request("POST", f"/sessions/{args.id}/wait", timeout=timeout + 15, json=body)
        if args.wait_for and not command_mode:
            screen = await _keep_waiting(args.id, screen, args, cfg, deadline)
        return _ok(kwargs, render(info, screen, reason=screen.get("reason", ""), pattern=args.wait_for,
                                  command_mode=command_mode))

    # resize / close / list -------------------------------------------------------------------------
    async def _resize(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        info = await _owned(session_ctx, args.id)
        if held := _held(info):
            return _fail(kwargs, held)
        if not args.cols or not args.rows:
            return _fail(kwargs, "resize 要给 cols 和 rows")
        await service.request("POST", f"/sessions/{args.id}/resize", json={"cols": args.cols, "rows": args.rows})
        screen = await service.request("POST", f"/sessions/{args.id}/wait", json={"idle_ms": 500, "timeout_ms": 5000})
        return _ok(kwargs, render(info, screen, reason=screen.get("reason", ""), force=True))

    async def _close(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        info = await _owned(session_ctx, args.id)
        if held := _held(info):
            return _fail(kwargs, held)
        from . import watch

        await watch.end_quietly(args.id, _session_id(session_ctx), "终端被她关掉了")
        await service.request("DELETE", f"/sessions/{args.id}")
        _last_seen.pop(args.id, None)
        if (info.get("meta") or {}).get("kind") == "sandbox":
            await _reap_quietly()
        from . import coding

        released = coding.release_for(info)
        note = f"编程对话「{(info.get('meta') or {}).get('coding', {}).get('name')}」已放开，可以接着用 coding_agent。" if released else ""
        return _ok(kwargs, f"终端 {args.id} 已关闭。{note}")

    async def _list(self, args: TerminalInput, cfg: TerminalConfig, session_ctx: Any, kwargs, status_callback) -> ToolResult:
        if not service.is_running():
            return _ok(kwargs, "这个会话没有开着的终端。")
        listing = await service.request("GET", "/sessions")
        session_id = _session_id(session_ctx)
        mine = [s for s in listing.get("sessions") or [] if (s.get("meta") or {}).get("session_id") == session_id]
        if not mine:
            return _ok(kwargs, "这个会话没有开着的终端。")
        now = time.time() * 1000
        lines = ["本会话的终端："]
        for item in mine:
            meta = item.get("meta") or {}
            state = f"已退出（{item.get('exit_code')}）" if item.get("exited") else "运行中"
            if meta.get("held_by"):
                state += f"，操作员 {meta['held_by']} 接管中"
            idle = (now - float(item.get("last_change_at") or now)) / 1000
            lines.append(f"- {item['id']}｜{meta.get('name') or meta.get('command') or meta.get('shell') or ''}｜"
                         f"{meta.get('place')}｜{state}｜画面 {idle:.0f} 秒没变")
        return _ok(kwargs, "\n".join(lines))


TOOLS = [TerminalTool]

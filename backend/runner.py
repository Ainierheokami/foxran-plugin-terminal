"""coding_agent turns in the tool's own interface (a host coding runner, see app/projects/coding_runners.py).

With ``coding_interactive`` on, each turn of a Claude Code / Codex / agy conversation is typed
into the tool's interactive interface in a terminal instead of running ``claude -p`` & co. The
terminal stays open between turns, so the next turn continues the same live session; the
operator can watch it on the terminal page, and the agent can answer permission prompts and
menus (they end the turn: the screen stops and shows the question).

A turn is a host background job owned by this runner: it ends when the screen has been still
for ``coding_settle_seconds`` and no "esc to interrupt" (the tools' working indicator) is on it,
or when the program exits. The job's output is the screen from where the prompt was typed.

A still screen doesn't prove the work is over: these tools put long commands in their own
background and carry on by themselves when one ends. So the terminal stays under watch after a
turn (:func:`follow_up`): when something new was written and the screen is still again, the new
part is added to the job and the session is woken once more.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from app.logger import setup_logger

from . import coding, service
from .config import TerminalConfig, load_config
from .locations import LocationError, describe_argv

logger = setup_logger(__name__)

NAME = "terminal"
# Claude Code / Codex 干活时底部有这行；问确认时是 "Esc to cancel"，不算在忙
BUSY = re.compile(r"esc to interrupt|ctrl\+c to interrupt", re.IGNORECASE)
# 干活时的转圈点阵字符：codex 在标题栏开头，agy 在屏幕上某一行开头（它底部写的是 "esc to cancel"，
# 和 Claude Code 问确认时一样，不能当忙碌标志）
SPINNER = re.compile(r"^\s*[\u2801-\u28ff](\s|$)")
# 把耗时的命令放到自己后台时，输入框空出来，界面底部另有一处标着：agy 的状态栏写 "1 task(s) · /tasks"，
# Claude Code 的状态栏写 "1 shell · ↓ to manage"，codex 在输入框上面写 "1 background terminal running · /ps to view"。
# 命令结束后 agy 和 Claude Code 会自己接着干，codex 不会
OWN_TASKS = re.compile(r"·\s*[1-9]\d* task\(s\)\s*·\s*/tasks|·\s*[1-9]\d* shells?\s*·|^\s*[1-9]\d* background terminals? running\s*·\s*/ps\b")
# 第一次在某个目录里启动时问要不要信任它
TRUST = re.compile(r"do you trust the (files|contents)|trust this folder|project you created or one you trust", re.IGNORECASE)
# 选中的那一项（"> Yes, I trust this folder"、"❯ 1. Yes, proceed"）
TRUST_YES = re.compile(r"^\s*[>❯›]\s*(\d+\.\s*)?yes\b", re.IGNORECASE | re.MULTILINE)
# 这些工具的信任问题只是“能不能读写这个目录”，开终端前已经审批过；
# Codex 的同一个问题还决定之后要不要逐条审批，不替它答
AUTO_TRUST_DRIVERS = ("claude", "agy")
# 刚打开就停在全屏界面上、光标藏着：还没到输入框（agy 有新版本后第一次运行时的“条款与数据使用”页就是这样）。
# agy 等输入时在主屏、光标可见（2026-12-21 生产实测）；别的工具的界面没核实过，先只对它判
STARTUP_SETTLE_SECONDS = 20  # 刚打开时有启动动画、像在忙：最多等这么久再下结论
STUCK_SECONDS = 180         # 一直显示在忙、画面却不动：当作停下
PARTIAL_SECONDS = 60        # 认不出忙碌提示、只有一两行一直在变（转圈、计时）：再等这么久没别的变化才当停下
PARTIAL_NOTE = ("画面上还有一两行一直在变（像转圈或计时），认不出它是不是还在干活，先按停下处理。"
                "看上面的内容判断，没写出结果的不要说做完；它要是还在做，做完系统会再唤醒你。")
OWN_TASKS_SECONDS = 600     # 还有自己后台的命令时，画面这么久没动才把新内容报上去（命令可能是不会结束的服务）
READY_TIMEOUT_MS = 45_000
STARTING_SECONDS = 180      # 任务先建好、终端后打开：这段时间里没有终端 ID 是正常的
OUTPUT_HISTORY_CAP = 3000
PROGRESS_EVERY = 10          # 秒：运行中把当前画面记到任务上，最多这么频繁
PROGRESS_CHARS = 1500

OWN_TASKS_NOTE = "还没全部做完：它有命令在自己后台跑。有新进展或者命令结束时系统会再唤醒你，不用反复查。"
# 停下的画面原样交出去时她常替工具补结果（只说了“放到后台了”，她报“构建成功、产物在 dist/”）。
# 生产真实请求回放：这句放在画面后面，6 次里编结果从 2 次降到 1 次（旧的“成功”标签下从 6 次降到 2 次）。
STOPPED_NOTE = ("界面停下来等输入了，这一轮到此为止。上面画面里写了什么就报什么：它说刚开始、放到后台、稍后再看的事还没有结果，"
                "不要替它补结果；它之后有新内容，系统会再唤醒你。")
OWN_TASKS_ENDED = "它放在后台的命令结束了，但它停着没有接着干。要它看结果、继续做，就用 coding_agent send 告诉它。"

_watchers: Dict[str, asyncio.Task] = {}
_seen: Dict[str, int] = {}  # 终端 ID -> 已经看过的最后一次输出时间
_asking: Dict[str, Dict[str, Any]] = {}  # 停在信任问题或启动界面上、还没开始第一轮的终端 -> 开它时的情况
_progress: Dict[str, str] = {}      # 任务 ID -> 上次记到任务上的画面
_progress_at: Dict[str, float] = {}
_loop: Optional[asyncio.AbstractEventLoop] = None


class TerminalRunner:
    name = NAME

    def accepts(self, agent: Dict[str, Any]) -> bool:
        return bool(load_config().coding_interactive) and agent.get("driver") in coding.DRIVERS

    async def start(self, turn: Any) -> Dict[str, Any]:
        return await start_turn(turn)

    def cancel(self, job: Dict[str, Any]) -> None:
        if _loop is None or _loop.is_closed():
            _jobs().finish_external(job["job_id"], "cancelled")
            return
        asyncio.run_coroutine_threadsafe(_cancel(job), _loop)


def _jobs():
    from app.projects.background import get_jobs

    return get_jobs()


def register() -> None:
    global _loop
    from app.projects.coding_runners import register_runner

    _loop = asyncio.get_running_loop()
    register_runner(TerminalRunner())


def unregister() -> None:
    from app.projects.coding_runners import unregister_runner

    unregister_runner(NAME)
    for task in list(_watchers.values()):
        task.cancel()
    _watchers.clear()


# --- starting a turn ------------------------------------------------------------------------------

def _env_overrides(location: Any) -> Dict[str, str]:
    """What the host would change in a coding tool's environment (scratch git ceiling, rg on PATH...)."""
    try:
        from app.tools.core.background_jobs import coding_env

        env = coding_env(location) or {}
    except Exception:
        return {}
    return {k: v for k, v in env.items() if os.environ.get(k) != v}


async def start_turn(turn: Any) -> Dict[str, Any]:
    from app.projects.coding_runners import RunnerUnavailable

    cfg = load_config()
    try:
        info = await coding.live_terminal(turn.session_id, turn.name)
        asked = _asking.pop(info["id"], None) if info is not None else None
        if asked is not None and asked["opening"] == _opening(turn):
            # 上次停在信任问题或启动界面上：回答过了就接着用这个终端，重开又会再问一遍
            screen = await service.request("GET", f"/sessions/{info['id']}/screen")
            if TRUST.search("\n".join(screen.get("lines") or [])):
                _asking[info["id"]] = asked
                raise LocationError(f"终端 {info['id']} 还停在要不要信任目录的问题上，先用 terminal read/send 回答它。")
            if _not_at_input(turn.agent["driver"], screen):
                _asking[info["id"]] = asked
                raise LocationError(_setup_message(f"终端 {info['id']}", info["id"], screen, still=True))
        elif info is not None and turn.fresh:
            # 重开对话：旧界面里的上下文不要了
            await service.request("DELETE", f"/sessions/{info['id']}")
            info = None
    except service.TerminalServiceError as exc:
        raise RunnerUnavailable(str(exc)) from exc
    resume_id = asked["resume_id"] if info is not None and asked is not None else turn.resume_id
    if info is None:
        info, resume_id = await _open(turn, cfg)
    elif (info.get("meta") or {}).get("held_by"):
        raise LocationError(f"操作员正在终端 {info['id']} 里接管这段对话，等对方放开后再发。")
    await asyncio.to_thread(coding.set_terminal, turn.session_id, turn.name, info["id"])

    before = await service.request("GET", f"/sessions/{info['id']}/screen")
    if _busy(before) and int(before.get("unchanged_ms") or 0) < STUCK_SECONDS * 1000:
        raise LocationError(f"它停下后又自己接着在干活（终端 {info['id']}），现在发会打断它。等它停下系统会唤醒你，到时再发；"
                            f"要马上打断就用 terminal send id={info['id']} 按 Escape。\n画面最后几行：\n{_screen_text(before, 600)}")
    anchor = _anchor(before)
    items: List[Dict[str, Any]] = []
    if "\n" in turn.prompt.strip():
        items.append({"text": turn.prompt.strip(), "paste": True})
    else:
        items.append({"text": turn.prompt.strip()})
    # 紧跟在文字后面的回车有的界面会当成输入的一部分，隔一下
    items += [{"sleep_ms": 300}, {"key": "Enter"}]
    await service.request("POST", f"/sessions/{info['id']}/input", json={"items": items})
    meta = {"terminal_id": info["id"], "anchor": anchor, "echo": _echo(turn.prompt)}
    await asyncio.to_thread(_jobs().update, turn.job_id, meta={**_jobs().get(turn.job_id)["meta"], **meta})
    _watch(turn.job_id, info["id"], anchor, cfg)
    logger.info("[终端] 编程对话「%s」这一轮在终端 %s 里跑（任务 %s）", turn.name, info["id"], turn.job_id)
    return {"resume_id": resume_id, "meta": meta}


def _opening(turn: Any) -> Any:
    """What a terminal is opened with; another tool, place or set of permissions needs a new one."""
    location = turn.location
    return turn.agent, location.target_name, location.remote_cwd if location.target_name else location.host_cwd


async def _open(turn: Any, cfg: TerminalConfig) -> tuple[Dict[str, Any], str]:
    from app.projects.coding_runners import RunnerUnavailable

    agent = turn.agent
    resume_id = turn.resume_id
    new_session = ""
    if not resume_id and agent["driver"] == "claude":
        # Claude Code 可以指定新会话的 ID：记下来，终端关掉后还能 --resume 接着
        new_session = resume_id = str(uuid.uuid4())
    program = coding._program(agent, resume_id, new_session)
    location = turn.location
    target = location.target_name
    cwd = location.remote_cwd if target else location.host_cwd
    wsl = [location.wsl_location.distro, location.wsl_location.linux_path] if location.wsl_location else None
    place = coding.place_for(agent, program, target, cwd, wsl, turn.name, cfg,
                             env=None if target else _env_overrides(location))
    meta = {
        "session_id": turn.session_id, "opened_by": "agent", "name": turn.name[:40],
        "place": place.label, "kind": place.kind, "target": target, "shell": place.shell_kind,
        "command": describe_argv(place.argv), "cwd": place.display_cwd,
        "coding": {"session_id": turn.session_id, "name": turn.name, "turns": True},
    }
    try:
        info = await service.request("POST", "/sessions", json={
            "argv": place.argv, "cwd": place.cwd, "env": place.env, "cols": cfg.cols, "rows": cfg.rows,
            "scrollback": cfg.scrollback, "idle_close_secs": cfg.idle_close_minutes * 60, "meta": meta,
        })
    except service.TerminalServiceError as exc:
        if exc.status in (0, 502, 503):
            raise RunnerUnavailable(str(exc)) from exc
        raise
    logger.info("[终端] 编程对话「%s」在终端 %s 里打开：%s", turn.name, info["id"], describe_argv(place.argv))
    screen = await _ready(info["id"])
    if screen.get("exited"):
        text = "\n".join(line for line in screen.get("lines") or [] if line.strip())[-1500:]
        raise LocationError(f"{place.label} 启动后马上退出了（退出码 {screen.get('exit_code')}）：\n{text}")
    text = "\n".join(screen.get("lines") or [])
    if TRUST.search(text):
        if agent["driver"] not in AUTO_TRUST_DRIVERS or not TRUST_YES.search(text):
            _asking[info["id"]] = {"opening": _opening(turn), "resume_id": resume_id}
            raise LocationError(f"{place.label} 启动时在问要不要信任这个目录，没有替你回答。终端 {info['id']} 开着："
                                f"用 terminal read/send 看清楚再回答，然后再 coding_agent send。\n画面：\n{text.strip()[-1500:]}")
        # 第一次进一个目录先问信任（选中的是“是”）；非交互模式本来就不问
        await service.request("POST", f"/sessions/{info['id']}/input", json={"items": [{"key": "Enter"}]})
        screen = await _ready(info["id"])
        logger.info("[终端] 终端 %s：替 %s 确认信任工作目录 %s", info["id"], agent["driver"], place.display_cwd)
    screen = await _settle_startup(info["id"], agent["driver"], screen)
    if _not_at_input(agent["driver"], screen):
        # 新版本第一次运行的条款页、登录页之类：不替人选，把画面交给她
        _asking[info["id"]] = {"opening": _opening(turn), "resume_id": resume_id}
        logger.info("[终端] 终端 %s：%s 打开后停在启动界面上，没有发提示词", info["id"], agent["driver"])
        raise LocationError(_setup_message(place.label, info["id"], screen))
    return info, resume_id


def _screen_text(screen: Dict[str, Any], limit: int = 1500) -> str:
    return "\n".join(str(line).rstrip() for line in screen.get("lines") or [] if str(line).strip())[-limit:]


def _setup_screen(driver: str, screen: Dict[str, Any]) -> bool:
    cursor = screen.get("cursor") or {}
    # 全屏界面又藏起了光标：选单、协议页（实测 codex 输入框也是全屏但光标可见，Claude Code 不用全屏）
    return bool(screen.get("alt_screen")) and cursor.get("visible") is False


def _not_at_input(driver: str, screen: Dict[str, Any]) -> bool:
    """刚打开、还没发过东西的界面不在输入框上：启动界面、或者一直像在忙。"""
    return not screen.get("exited") and (_setup_screen(driver, screen) or _busy(screen))


async def _settle_startup(terminal_id: str, driver: str, screen: Dict[str, Any]) -> Dict[str, Any]:
    """启动动画、加载转圈过一会儿就没了；停在要人回答的界面上则一直在。"""
    deadline = time.monotonic() + STARTUP_SETTLE_SECONDS
    while _not_at_input(driver, screen) and time.monotonic() < deadline:
        await asyncio.sleep(1)
        screen = await service.request("GET", f"/sessions/{terminal_id}/screen")
    return screen


def _setup_message(label: str, terminal_id: str, screen: Dict[str, Any], *, still: bool = False) -> str:
    head = f"{label} 还停在启动界面上" if still else f"{label} 打开后停在下面这个界面上"
    return (f"{head}，还没到能输入的地方（不是在干活），提示词没有发。终端 {terminal_id} 开着。\n"
            "同意条款、授权数据、登录这类选择，先把画面要点告诉管理员，等他决定，不要替他选。"
            "定了以后用 terminal send 按画面底部写的按键操作（比如写着 ↑/↓ Navigate 就用 Up/Down 移到要的那项，再按 Enter），"
            "每按一次看一眼画面；到了输入框再 coding_agent send，会接着用这个终端。\n"
            f"画面：\n{_screen_text(screen)}")


async def _ready(terminal_id: str) -> Dict[str, Any]:
    """Wait until the interface is up: something is on screen, then it has been still a moment.

    Windows 上 node 写的工具启动要好几秒，期间屏幕是空的；只等“画面不变”会在空屏上就以为起来了，
    提示词敲进随后弹出的对话框里。启动后一直有动画的，只剩局部在动也算起来了。
    """
    deadline = time.monotonic() + READY_TIMEOUT_MS / 1000
    while True:
        screen = await service.request("GET", f"/sessions/{terminal_id}/screen")
        if screen.get("exited") or any(line.strip() for line in screen.get("lines") or []):
            break
        if time.monotonic() > deadline:
            return screen
        await asyncio.sleep(0.5)
    if screen.get("exited"):
        return screen
    left = max(3000, int((deadline - time.monotonic()) * 1000))
    return await service.request("POST", f"/sessions/{terminal_id}/wait", timeout=left / 1000 + 15,
                                 json={"idle_ms": 2500, "timeout_ms": left})


def _anchor(screen: Dict[str, Any]) -> int:
    """Absolute line (history counted) from which this turn's output starts: the input line."""
    size = int(screen.get("history_size") or 0)
    lines = screen.get("lines") or []
    row = int((screen.get("cursor") or {}).get("row", -1))
    if not 0 <= row < len(lines):
        row = max((i for i, line in enumerate(lines) if line.strip()), default=0)
    return size + row


def _echo(prompt: str) -> str:
    """The start of the prompt as the interface shows it back, to find where this turn begins."""
    return next((line.strip() for line in prompt.splitlines() if line.strip()), "")[:24]


# --- watching a turn ------------------------------------------------------------------------------

def _watch(job_id: str, terminal_id: str, anchor: int, cfg: TerminalConfig) -> None:
    old = _watchers.pop(job_id, None)
    if old is not None:
        old.cancel()
    task = asyncio.create_task(_run(job_id, terminal_id, anchor, cfg.coding_settle_seconds))
    _watchers[job_id] = task
    task.add_done_callback(lambda _: _watchers.pop(job_id, None) if _watchers.get(job_id) is task else None)
    task.add_done_callback(lambda _: (_progress.pop(job_id, None), _progress_at.pop(job_id, None)))


async def _run(job_id: str, terminal_id: str, anchor: int, settle_seconds: int) -> None:
    jobs = _jobs()
    try:
        job = await asyncio.to_thread(jobs.get, job_id)
        deadline = float(job.get("started_at") or time.time()) + float(job.get("max_seconds") or 3600)
        busy_since: Optional[float] = None
        partial: Optional[tuple] = None  # (开始时间, 除了一直在变的行以外的画面)
        await asyncio.sleep(1.0)
        while True:
            if time.time() > deadline:
                await _press(terminal_id, "Escape")
                await _finish(job_id, terminal_id, anchor, "timed_out", note="到了后台任务时限，已按 Esc 打断。")
                return
            try:
                screen = await service.request("POST", f"/sessions/{terminal_id}/wait", timeout=60, json={
                    "idle_ms": settle_seconds * 1000, "timeout_ms": 30_000})
            except service.TerminalServiceError as exc:
                if exc.status == 404:
                    await _finish(job_id, terminal_id, anchor, "lost", note="终端已经关掉了。")
                    return
                logger.warning("[终端] 等编程对话终端 %s 失败: %s", terminal_id, exc)
                await asyncio.sleep(5)
                continue
            await _report_progress(job_id, screen)
            if screen.get("exited"):
                code = screen.get("exit_code")
                await _finish(job_id, terminal_id, anchor, "succeeded" if code in (0, None) else "failed",
                              exit_code=code, note=f"程序已退出（退出码 {code}），终端结束了；下一轮会重新打开。")
                return
            if screen.get("reason") != "partial":
                partial = None
            if screen.get("reason") not in ("idle", "partial", "refreshing"):
                continue
            if not _busy(screen):
                if screen.get("reason") == "partial":
                    # 别的工具的忙碌提示不一定认得：只剩转圈/计时在动时多等一会儿，其余内容有变化就重新算
                    still = _still_part(screen)
                    if partial is None or partial[1] != still:
                        partial = (time.time(), still)
                    if time.time() - partial[0] < PARTIAL_SECONDS:
                        continue
                    await _finish(job_id, terminal_id, anchor, "succeeded", note=PARTIAL_NOTE)
                    return
                await _finish(job_id, terminal_id, anchor, "succeeded", note=OWN_TASKS_NOTE if _own_tasks(screen) else STOPPED_NOTE)
                return
            if screen.get("reason") == "idle":
                busy_since = busy_since or time.time()
                if time.time() - busy_since >= STUCK_SECONDS:
                    await _finish(job_id, terminal_id, anchor, "succeeded",
                                  note=f"界面显示还在工作，但已经 {STUCK_SECONDS} 秒没有变化，可能卡住了；看画面判断。")
                    return
            else:
                busy_since = None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("[终端] 跟踪编程对话任务 %s 出错: %s", job_id, exc, exc_info=True)
        try:
            await _finish(job_id, terminal_id, anchor, "failed", note=f"跟踪这一轮时出错：{exc}")
        except Exception:
            pass


async def _report_progress(job_id: str, screen: Dict[str, Any]) -> None:
    """Keep what the tool shows now on the running job: its log is only written when the turn ends,
    and the agent asked for progress should see where it is (宿主 4.15.37 起显示成 screen_now)."""
    text = _screen_text(screen, PROGRESS_CHARS)
    if not text or _progress.get(job_id) == text or time.monotonic() - _progress_at.get(job_id, 0.0) < PROGRESS_EVERY:
        return
    _progress[job_id], _progress_at[job_id] = text, time.monotonic()

    def write() -> None:
        jobs = _jobs()
        job = jobs.get(job_id)
        if job.get("state") == "running":
            jobs.update(job_id, meta={**(job.get("meta") or {}), "progress": text, "progress_at": time.time()})

    try:
        await asyncio.to_thread(write)
    except Exception as exc:
        logger.debug("[终端] 记录任务 %s 的当前画面失败: %s", job_id, exc)


def _still_part(screen: Dict[str, Any]) -> str:
    """The screen without the rows that keep changing (spinner, timer)."""
    moving = {m.get("row") for m in screen.get("moving_rows") or [] if isinstance(m, dict)}
    return "\n".join(line for row, line in enumerate(screen.get("lines") or []) if row not in moving)


def _busy(screen: Dict[str, Any]) -> bool:
    lines = [str(line) for line in screen.get("lines") or []]
    return bool(BUSY.search("\n".join(lines))) or any(SPINNER.match(text) for text in (str(screen.get("title") or ""), *lines))


def _own_tasks(screen: Dict[str, Any]) -> bool:
    """A command the tool put in its own background is still running (only the bottom of the interface counts)."""
    shown = [str(line) for line in screen.get("lines") or [] if str(line).strip()]
    return any(OWN_TASKS.search(line) for line in shown[-7:])


async def follow_up() -> int:
    """Report what a tool wrote after its turn was over (it carried on by itself, or someone answered it)."""
    if not service.is_running():
        return 0
    try:
        sessions = (await service.request("GET", "/sessions")).get("sessions") or []
    except service.TerminalServiceError:
        return 0
    for gone in set(_seen) - {s["id"] for s in sessions}:
        del _seen[gone]
    settle_ms = max(5, load_config().coding_settle_seconds) * 1000
    told = 0
    for info in sessions:
        meta = info.get("meta") or {}
        link = meta.get("coding") or {}
        terminal_id, output_at = info["id"], int(info.get("last_output_at") or 0)
        if not link.get("turns") or info.get("exited") or _seen.get(terminal_id) == output_at:
            continue
        if meta.get("held_by"):
            _seen[terminal_id] = output_at  # 操作员自己在用，看得到
            continue
        job = await asyncio.to_thread(_last_turn, str(link.get("session_id") or ""), str(link.get("name") or ""))
        if job is None or job.get("state") == "running":
            continue
        turn = job.get("meta") or {}
        if job.get("state") == "cancelled" or turn.get("terminal_id") != terminal_id:
            _seen[terminal_id] = output_at
            continue
        try:
            screen = await service.request("GET", f"/sessions/{terminal_id}/screen")
            still = int(screen.get("unchanged_ms") or 0)
            wait = STUCK_SECONDS * 1000 if _busy(screen) else OWN_TASKS_SECONDS * 1000 if _own_tasks(screen) else settle_ms
            if still < wait:
                continue
            text = await _output(terminal_id, int(turn.get("anchor") or 0), str(turn.get("echo") or ""))
        except service.TerminalServiceError:
            continue
        _seen[terminal_id] = output_at
        if await asyncio.to_thread(_tell_more, job, text, OWN_TASKS_NOTE if _own_tasks(screen) else ""):
            logger.info("[终端] 编程对话「%s」停下后又有新内容，再唤醒一次（任务 %s）", link.get("name"), job["job_id"])
            told += 1
    return told


def _last_turn(session_id: str, name: str) -> Optional[Dict[str, Any]]:
    return next((job for job in _jobs().list(session_id)
                 if job.get("kind") == "coding" and (job.get("meta") or {}).get("conversation") == name), None)


def _tell_more(job: Dict[str, Any], text: str, note: str) -> bool:
    jobs, job_id = _jobs(), job["job_id"]
    old = jobs.read(job_id, 0, True)[0]
    new = _new_part(old, text)
    if new:
        more = f"（上面停下之后，它又接着做了，以下是新内容）\n{new}" + (f"\n\n（{note}）" if note else "")
    elif not note and old.rstrip().endswith(f"（{OWN_TASKS_NOTE}）"):
        more = f"（{OWN_TASKS_ENDED}）"
    else:
        return False
    if hasattr(jobs, "add_external_result"):
        return jobs.add_external_result(job_id, f"\n{more}\n")
    # 宿主 4.15.29 及以前：汇报过的任务再唤醒会被丢掉，只能把内容记下，问起时查得到
    if jobs.get(job_id).get("state") == "running":
        return False
    jobs.write_external(job_id, f"\n{more}\n")
    return True


def _new_part(old: str, text: str) -> str:
    """``text`` from its first line that isn't in ``old`` ("" = nothing new).

    只比文字和数字，换过窗口宽度重新折行的不算新。不看输入框和它下面的状态栏；带省略号的行
    （折叠起来的命令）会随宽度和计数变，也不能说明有新进展。
    """
    def plain(value: str) -> str:
        return "".join(ch for ch in value if ch.isalnum())

    lines = text.splitlines()
    end = next((at for at in range(len(lines) - 1, -1, -1) if re.match(r"\s*[>›❯]", lines[at])), len(lines) - 1)
    known = plain(old)
    for at, line in enumerate(lines[:end]):
        words = plain(line)
        if len(words) >= 2 and "..." not in line and "…" not in line and words not in known:
            return "\n".join(lines[at:])
    return ""


async def _press(terminal_id: str, key: str) -> None:
    try:
        await service.request("POST", f"/sessions/{terminal_id}/input", json={"items": [{"key": key}]})
    except service.TerminalServiceError:
        pass


async def _finish(job_id: str, terminal_id: str, anchor: int, state: str, *, exit_code: Optional[int] = None,
                  note: str = "") -> None:
    text = ""
    jobs = _jobs()
    try:
        echo = str(((await asyncio.to_thread(jobs.get, job_id)).get("meta") or {}).get("echo") or "")
        text = await _output(terminal_id, anchor, echo)
    except (service.TerminalServiceError, ValueError):
        pass
    if note:
        text = f"{text}\n\n（{note}）" if text else f"（{note}）"
    if text:
        await asyncio.to_thread(jobs.write_external, job_id, text + "\n")
    await asyncio.to_thread(jobs.finish_external, job_id, state, exit_code)
    if state == "lost" or exit_code is not None:
        job = await asyncio.to_thread(jobs.get, job_id)
        meta = job.get("meta") or {}
        await asyncio.to_thread(coding.set_terminal, str(job.get("session_id") or ""),
                                str(meta.get("conversation") or ""), "", terminal_id)


async def _output(terminal_id: str, anchor: int, echo: str = "") -> str:
    """The screen from where this turn's prompt is shown (scrolled-off lines included).

    Codex 的输入框固定在底部，对话插在它上面，按输入行往下取只剩状态栏；所以先找界面回显的提示词，
    找不到（被折叠成“粘贴了 N 行”、清过屏）再从输入行取。
    """
    now = await service.request("GET", f"/sessions/{terminal_id}/screen", params={"history": 0})
    size = int(now.get("history_size") or 0)
    want = max(0, min(size - anchor + (int(now.get("rows") or 0) if size else 0), size, OUTPUT_HISTORY_CAP))
    screen = now
    if want:
        screen = await service.request("GET", f"/sessions/{terminal_id}/screen", params={"history": want})
        size = int(screen.get("history_size") or 0)
    history = list(screen.get("history") or [])
    lines = list(screen.get("lines") or [])
    first = size - len(history)
    numbered = [(first + i, line) for i, line in enumerate(history)] + [(size + i, line) for i, line in enumerate(lines)]
    shown = re.compile(r"^\s*[>›❯]\s*" + re.escape(echo)) if echo else None
    start = next((at for at, line in reversed(numbered) if shown and shown.match(line)), None)
    if start is None and screen.get("alt_screen"):
        start = size  # 全屏界面没有滚动历史，提示词已经翻出去了：给整个画面
    if start is not None:
        anchor = start
    picked = [line for at, line in numbered if at >= anchor] if anchor <= size + len(lines) else []
    if sum(1 for line in picked if line.strip()) < 2:
        picked = lines  # 清过屏或整屏重画：给整个画面
    while picked and not picked[-1].strip():
        picked.pop()
    while picked and not picked[0].strip():
        picked.pop(0)
    return "\n".join(line.rstrip() for line in picked)


async def _cancel(job: Dict[str, Any]) -> None:
    meta = job.get("meta") or {}
    terminal_id = str(meta.get("terminal_id") or "")
    job_id = job["job_id"]
    task = _watchers.pop(job_id, None)
    if task is not None:
        task.cancel()
    if terminal_id:
        await _press(terminal_id, "Escape")
        await asyncio.sleep(1.5)  # 让画面显示出被打断
    await _finish(job_id, terminal_id, int(meta.get("anchor") or 0), "cancelled", note="已按 Esc 打断这一轮。")


# --- after a host restart -------------------------------------------------------------------------

async def adopt_orphans() -> int:
    """Pick up this runner's turns still marked running (host restarted while they ran)."""
    jobs = _jobs()
    running = [j for j in await asyncio.to_thread(jobs.running) if j.get("external") == NAME and j["job_id"] not in _watchers]
    if not running:
        return 0
    alive: Dict[str, bool] = {}
    if service.is_running():
        try:
            listing = await service.request("GET", "/sessions")
            alive = {s["id"]: not s.get("exited") for s in listing.get("sessions") or []}
        except service.TerminalServiceError:
            return 0
    cfg = load_config()
    for job in running:
        meta = job.get("meta") or {}
        terminal_id = str(meta.get("terminal_id") or "")
        if not terminal_id and time.time() - float(job.get("started_at") or 0) < STARTING_SECONDS:
            continue  # 正在打开终端，不是重启前留下的
        if terminal_id and alive.get(terminal_id):
            _watch(job["job_id"], terminal_id, int(meta.get("anchor") or 0), cfg)
            logger.info("[终端] 接回编程对话任务 %s（终端 %s）", job["job_id"], terminal_id)
        else:
            await asyncio.to_thread(jobs.write_external, job["job_id"], "（和终端失去了联系，不知道这一轮做了多少、做完没有；先检查实际结果再决定要不要重发。）\n")
            await asyncio.to_thread(jobs.finish_external, job["job_id"], "lost")
    return len(running)

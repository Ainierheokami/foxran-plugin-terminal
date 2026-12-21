"""Watching a terminal in the background (``terminal send/wait background=true``).

The agent drives any interactive program with text and keys. When what she sent will take a while
(a coding tool working, a build, an installer), she does not have to keep reading the screen: we
keep looking at it in a host background job and end that job, which wakes her session, when

- the screen has stopped (nothing changed for a while and it does not look busy),
- the program exited, the text she asked to wait for appeared, or a shell command finished,
- or it looks stuck (shows it is busy, or a command prints nothing, for minutes).

Meanwhile the current screen is kept on the job (``background_job status`` shows it as
``screen_now``). After the job ended, new output that settles again wakes her once more
(a couple of times at most, and not after she typed into the terminal herself).
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Dict, List, Optional

from app.logger import setup_logger

from . import runner, service, shell

logger = setup_logger(__name__)

OWNER = "terminal-watch"
DEFAULT_SETTLE_MS = 5000
MIN_SETTLE_MS = 2000
FOLLOW_UPS = 2               # 停下后又有新内容，最多再唤醒几次
FOLLOW_UP_WINDOW = 1800      # 秒：停下后多久以内的新内容还算这件事的
UNTIL_STALL_SECONDS = 60     # 画面停这么久、看不出在忙（等的字没出来 / 命令没结束），就先回来
STARTING_GRACE = 30          # 秒：任务建好、还没开始盯的这段时间，重启接回时不当丢失

STOPPED_NOTE = ("画面停下来了（{seconds} 秒没变，看不出还在忙）。上面是从你发送那里开始的画面：看清它是做完了、"
                "在问问题还是在等输入，再决定用 terminal send 输入什么、按什么键。没写出来的结果不要说做完。")
EXITED_NOTE = "程序已退出（退出码 {code}），终端结束了。"
FOUND_NOTE = "要等的内容出现了。"
COMMAND_NOTE = "命令结束了（退出码 {code}）。"
STUCK_NOTE = ("界面显示还在忙，但已经 {seconds} 秒没有任何变化，可能卡住了。看画面判断：要打断就 terminal send 按 "
              "C-c 或 Esc，要接着等就再 background 等一次。")
SILENT_NOTE = ("命令已经 {seconds} 秒没有新输出，也没回到提示符：可能在等输入，也可能只是慢。看画面判断，"
               "需要回答就 terminal send，要接着等就再 background 等一次。")
NOT_FOUND_NOTE = "画面停下 {seconds} 秒了，要等的内容（{pattern}）还没出现。看画面判断是不是走到了别的分支。"
CANCELLED_NOTE = "已停止在后台盯着（程序本身没动，还在终端里）。"
TIMED_OUT_NOTE = "到了时限，停止在后台盯着（程序本身没动，还在终端里）。"
MORE_NOTE = "（上面停下之后，画面又有了新内容）"

_tasks: Dict[str, asyncio.Task] = {}
_recent: Dict[str, float] = {}       # 刚结束的任务 ID -> 结束时间（看停下后的新内容）
_last_input: Dict[str, float] = {}   # 终端 ID -> 她最近一次往里输入的时间
_loop: Optional[asyncio.AbstractEventLoop] = None


def _jobs():
    from app.projects.background import get_jobs

    return get_jobs()


def register() -> None:
    global _loop
    _loop = asyncio.get_running_loop()
    _jobs().on_external_cancel(OWNER, cancel)


def unregister() -> None:
    try:
        _jobs().on_external_cancel(OWNER, None)
    except Exception:
        pass
    for task in list(_tasks.values()):
        task.cancel()
    _tasks.clear()


def typed(terminal_id: str) -> None:
    """She sent something to this terminal: what it shows next is her doing, not news to report."""
    _last_input[terminal_id] = time.time()


async def end_quietly(terminal_id: str, session_id: str, why: str) -> None:
    """She is working the terminal herself (typed into it, closed it): stop watching, no wake for it."""
    job = running_for(terminal_id, session_id)
    if job is None:
        return
    task = _tasks.pop(job["job_id"], None)
    if task is not None:
        task.cancel()
        try:
            await task  # 等它真停下，免得它正在写的进度把下面的标记盖掉
        except (asyncio.CancelledError, Exception):
            pass
    jobs = _jobs()
    job = await asyncio.to_thread(jobs.get, job["job_id"])
    if job.get("state") != "running":
        return
    await asyncio.to_thread(jobs.update, job["job_id"], meta={**(job.get("meta") or {}), "quiet_end": why})
    await asyncio.to_thread(jobs.write_external, job["job_id"], f"（{why}，不再在后台盯着。）\n")
    await asyncio.to_thread(jobs.finish_external, job["job_id"], "cancelled")
    logger.info("[终端] %s：终端 %s 不再在后台盯着（任务 %s）", why, terminal_id, job["job_id"])


def running_for(terminal_id: str, session_id: str) -> Optional[Dict[str, Any]]:
    for job in _jobs().running():
        if job.get("external") == OWNER and (job.get("meta") or {}).get("terminal_id") == terminal_id \
                and job.get("session_id") == session_id:
            return job
    return None


def _limits(timeout: Optional[int]) -> tuple[float, int]:
    from app.config.projects_config import load_projects_config

    background = load_projects_config()["background"]
    most = float(background["max_hours"]) * 3600
    return (min(float(timeout), most) if timeout else most), int(background["max_running"])


async def begin(session_id: str, info: Dict[str, Any], screen: Dict[str, Any], *, display: str,
                busy: str = "", until: str = "", idle_ms: Optional[int] = None, timeout: Optional[int] = None,
                command: bool = False, typing: bool = True) -> Dict[str, Any]:
    """Create the job (before the input is sent, so nothing is missed); :func:`start` begins watching."""
    for name, pattern in (("busy", busy), ("wait_for", until)):
        if pattern:
            try:
                re.compile(pattern, re.MULTILINE)
            except re.error as exc:
                raise ValueError(f"{name} 不是有效的正则：{exc}") from exc
    max_seconds, max_running = _limits(timeout)
    meta = info.get("meta") or {}
    anchor = runner._anchor(screen)
    # 等的字在哪找（同前台等待）：刚输入的，光标那行是她敲的命令，只看下面；单纯等的，光标那行也算，
    # 跟开始时已有的比；全屏界面看整屏，跟开始时比
    after = anchor if typing else anchor - 1
    seen = 0
    if until and (screen.get("alt_screen") or not typing):
        seen = _count(until, _text_after(screen, after))
    rules = {"busy": busy, "until": until, "until_after": after, "until_seen": seen,
             "settle_ms": max(MIN_SETTLE_MS, int(idle_ms or DEFAULT_SETTLE_MS)), "command": command}
    return await asyncio.to_thread(
        _jobs().start_external, owner=OWNER, session_id=session_id, kind="terminal", display=display,
        location_label=str(meta.get("place") or "终端"), max_seconds=max_seconds, max_running=max_running,
        target=str(meta.get("target") or ""),
        meta={"terminal_id": info["id"], "anchor": anchor, "rules": rules,
              "follow_ups": 0},
    )


def start(job_id: str) -> None:
    old = _tasks.pop(job_id, None)
    if old is not None:
        old.cancel()
    task = asyncio.create_task(_run(job_id))
    _tasks[job_id] = task
    task.add_done_callback(lambda _: _tasks.pop(job_id, None) if _tasks.get(job_id) is task else None)


def _matches(pattern: str, text: str) -> bool:
    return bool(pattern) and re.search(pattern, text, re.MULTILINE) is not None


def _count(pattern: str, text: str) -> int:
    return len(re.findall(pattern, text, re.MULTILINE)) if pattern and text else 0


def _lines_to_cursor(screen: Dict[str, Any]) -> List[str]:
    """Screen lines with the cursor's line kept up to the cursor (a prompt ends in "$ ")."""
    from .tools import _wide

    lines = list(screen.get("lines") or [])
    cursor = screen.get("cursor") or {}
    row, col = int(cursor.get("row", -1)), int(cursor.get("col", 0))
    if 0 <= row < len(lines):
        width = sum(2 if _wide(ch) else 1 for ch in lines[row])
        if width < col:
            lines[row] += " " * (col - width)
    return lines


def _text_after(screen: Dict[str, Any], after: int) -> str:
    lines = _lines_to_cursor(screen)
    if screen.get("alt_screen"):
        return "\n".join(lines)
    size = int(screen.get("history_size") or 0)
    history = list(screen.get("history") or [])
    first = size - len(history)
    numbered = [(first + i, line) for i, line in enumerate(history)] + [(size + i, line) for i, line in enumerate(lines)]
    return "\n".join(line for at, line in numbered if at > after)


async def _until_text(terminal_id: str, anchor: int) -> str:
    """Where the awaited text is looked for, as the foreground wait does: on the main screen only below
    the line the input was typed on (her own command line is not a match); for a full-screen program
    the whole screen, compared with the count when watching began."""
    now = await service.request("GET", f"/sessions/{terminal_id}/screen", params={"history": 0})
    size = int(now.get("history_size") or 0)
    want = 0 if now.get("alt_screen") else max(0, min(size - anchor, size, runner.OUTPUT_HISTORY_CAP))
    screen = now
    if want:
        screen = await service.request("GET", f"/sessions/{terminal_id}/screen", params={"history": want})
    return _text_after(screen, anchor)


def _screen_body(screen: Dict[str, Any]) -> str:
    return "\n".join(str(line) for line in screen.get("lines") or [])


async def _run(job_id: str) -> None:
    jobs = _jobs()
    job = await asyncio.to_thread(jobs.get, job_id)
    meta = job.get("meta") or {}
    terminal_id, anchor = str(meta["terminal_id"]), int(meta.get("anchor") or 0)
    rules = meta.get("rules") or {}
    settle_ms = int(rules.get("settle_ms") or DEFAULT_SETTLE_MS)
    deadline = float(job.get("started_at") or time.time()) + float(job.get("max_seconds") or 3600)
    partial: Optional[tuple] = None
    try:
        info = await service.request("GET", f"/sessions/{terminal_id}")
        tmeta = info.get("meta") or {}
        await asyncio.sleep(0.5)
        while True:
            if time.time() > deadline:
                await _finish(job_id, "timed_out", note=TIMED_OUT_NOTE)
                return
            body: Dict[str, Any] = {"idle_ms": settle_ms, "timeout_ms": 15_000}
            if rules.get("command"):
                body.update({"until_command": True, "commands": 1, "prompt": tmeta.get("prompt_regex") or None,
                             "command_idle_ms": runner.STUCK_SECONDS * 1000})
            try:
                screen = await service.request("POST", f"/sessions/{terminal_id}/wait", timeout=60, json=body)
            except service.TerminalServiceError as exc:
                if exc.status == 404:
                    await _finish(job_id, "lost", note="终端已经关掉了。")
                    return
                logger.warning("[终端] 后台盯着终端 %s 失败: %s", terminal_id, exc)
                await asyncio.sleep(5)
                continue
            await runner._report_progress(job_id, screen)
            reason = screen.get("reason")
            if screen.get("exited"):
                code = screen.get("exit_code")
                await _finish(job_id, "succeeded" if code in (0, None) else "failed", exit_code=code,
                              note=EXITED_NOTE.format(code=code))
                return
            until_after = int(rules.get("until_after", anchor))
            if rules.get("until") and _count(rules["until"], await _until_text(terminal_id, until_after)) > int(rules.get("until_seen") or 0):
                await _finish(job_id, "succeeded", note=FOUND_NOTE)
                return
            still = int(screen.get("unchanged_ms") or 0) / 1000
            if rules.get("command"):
                if reason == "command_done":
                    code = screen.get("command_exit")
                    await _finish(job_id, "succeeded" if code in (0, None) else "failed", exit_code=code,
                                  note=COMMAND_NOTE.format(code=code if code is not None else "未知"))
                    return
                at = int(screen.get("history_size") or 0) + int((screen.get("cursor") or {}).get("row", -1))
                if at > anchor and shell.at_prompt(tmeta, screen):
                    # 两次等待之间就结束了，这次没看到结束标记
                    await _finish(job_id, "succeeded", note=COMMAND_NOTE.format(code="未知"))
                    return
                # 命令没结束、画面停着：看着在忙（转圈）的多等，不像在忙的多半在等输入
                busy = runner._busy(screen) or _matches(str(rules.get("busy") or ""), _screen_body(screen))
                if still >= (runner.STUCK_SECONDS if busy else UNTIL_STALL_SECONDS):
                    if busy:
                        note = STUCK_NOTE.format(seconds=int(still))
                    elif rules.get("until"):
                        note = NOT_FOUND_NOTE.format(seconds=int(still), pattern=rules["until"])
                    else:
                        note = SILENT_NOTE.format(seconds=int(still))
                    await _finish(job_id, "succeeded", note=note)
                    return
                continue
            if reason != "partial":
                partial = None
            if reason not in ("idle", "partial", "refreshing"):
                continue
            busy = runner._busy(screen) or _matches(str(rules.get("busy") or ""), _screen_body(screen))
            if busy:
                if reason == "idle" and still >= runner.STUCK_SECONDS:
                    await _finish(job_id, "succeeded", note=STUCK_NOTE.format(seconds=int(still)))
                    return
                continue
            if rules.get("until"):
                # 要等的东西还没出来：画面停住很久才回来说
                if reason == "idle" and still >= UNTIL_STALL_SECONDS:
                    await _finish(job_id, "succeeded",
                                  note=NOT_FOUND_NOTE.format(seconds=int(still), pattern=rules["until"]))
                    return
                continue
            if reason == "partial":
                # 认不出的忙碌提示（转圈、计时）：其余内容有变化就重新算
                rest = runner._still_part(screen)
                if partial is None or partial[1] != rest:
                    partial = (time.time(), rest)
                if time.time() - partial[0] < runner.PARTIAL_SECONDS:
                    continue
                await _finish(job_id, "succeeded", note=runner.PARTIAL_NOTE)
                return
            await _finish(job_id, "succeeded", note=STOPPED_NOTE.format(seconds=max(1, settle_ms // 1000)))
            return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("[终端] 后台盯着任务 %s 出错: %s", job_id, exc, exc_info=True)
        try:
            await _finish(job_id, "failed", note=f"后台盯着画面时出错：{exc}")
        except Exception:
            pass


async def _finish(job_id: str, state: str, *, exit_code: Optional[int] = None, note: str = "") -> None:
    jobs = _jobs()
    job = await asyncio.to_thread(jobs.get, job_id)
    if job.get("state") != "running":
        return
    meta = job.get("meta") or {}
    text = ""
    try:
        text = await runner._output(str(meta.get("terminal_id") or ""), int(meta.get("anchor") or 0))
    except (service.TerminalServiceError, ValueError):
        pass
    text = f"{text}\n\n（{note}）" if text and note else (f"（{note}）" if note else text)
    if text:
        await asyncio.to_thread(jobs.write_external, job_id, text + "\n")
    await asyncio.to_thread(jobs.finish_external, job_id, state, exit_code)
    if state not in ("cancelled", "lost") and exit_code is None:
        _recent[job_id] = time.time()
    logger.info("[终端] 后台盯着的终端 %s 结束（%s）：%s", meta.get("terminal_id"), state, note[:60])


def cancel(job: Dict[str, Any]) -> None:
    """background_job cancel (called from a worker thread): stop watching; the program is left alone."""
    async def stop() -> None:
        task = _tasks.pop(job["job_id"], None)
        if task is not None:
            task.cancel()
        await _finish(job["job_id"], "cancelled", note=CANCELLED_NOTE)

    if _loop is None or _loop.is_closed():
        _jobs().finish_external(job["job_id"], "cancelled")
        return
    asyncio.run_coroutine_threadsafe(stop(), _loop)


# --- every sweep ----------------------------------------------------------------------------------

async def adopt() -> int:
    """Keep watching after a host restart (the terminal survived it); give up on terminals that are gone."""
    jobs = _jobs()
    running = [j for j in await asyncio.to_thread(jobs.running) if j.get("external") == OWNER and j["job_id"] not in _tasks]
    if not running:
        return 0
    alive: Dict[str, bool] = {}
    if service.is_running():
        try:
            listing = await service.request("GET", "/sessions")
        except service.TerminalServiceError:
            return 0
        alive = {s["id"]: not s.get("exited") for s in listing.get("sessions") or []}
    picked = 0
    for job in running:
        if time.time() - float(job.get("started_at") or 0) < STARTING_GRACE:
            continue
        terminal_id = str((job.get("meta") or {}).get("terminal_id") or "")
        if alive.get(terminal_id):
            start(job["job_id"])
            logger.info("[终端] 接着在后台盯着终端 %s（任务 %s）", terminal_id, job["job_id"])
            picked += 1
        else:
            await asyncio.to_thread(jobs.write_external, job["job_id"], "（终端已经不在了，没法再看它的画面。）\n")
            await asyncio.to_thread(jobs.finish_external, job["job_id"], "lost")
    return picked


async def follow_up() -> int:
    """A watched program that carried on by itself after the job ended: report what is new once it settles."""
    if not _recent or not service.is_running():
        return 0
    jobs = _jobs()
    told = 0
    for job_id, ended in list(_recent.items()):
        try:
            job = await asyncio.to_thread(jobs.get, job_id)
        except Exception:
            _recent.pop(job_id, None)
            continue
        meta = job.get("meta") or {}
        terminal_id = str(meta.get("terminal_id") or "")
        if (time.time() - ended > FOLLOW_UP_WINDOW or _last_input.get(terminal_id, 0) > ended
                or int(meta.get("follow_ups") or 0) >= FOLLOW_UPS or job.get("state") == "running"):
            _recent.pop(job_id, None)
            continue
        try:
            screen = await service.request("GET", f"/sessions/{terminal_id}/screen")
        except service.TerminalServiceError:
            _recent.pop(job_id, None)
            continue
        settle_ms = int((meta.get("rules") or {}).get("settle_ms") or DEFAULT_SETTLE_MS)
        busy = runner._busy(screen) or _matches(str((meta.get("rules") or {}).get("busy") or ""), _screen_body(screen))
        if screen.get("exited") or busy or int(screen.get("unchanged_ms") or 0) < settle_ms:
            continue
        try:
            text = await runner._output(terminal_id, int(meta.get("anchor") or 0))
        except service.TerminalServiceError:
            continue
        old = (await asyncio.to_thread(jobs.read, job_id, 0, True))[0]
        new = runner._new_part(old, text)
        if not new:
            continue
        await asyncio.to_thread(jobs.update, job_id, meta={**meta, "follow_ups": int(meta.get("follow_ups") or 0) + 1})
        if await asyncio.to_thread(jobs.add_external_result, job_id, f"\n{MORE_NOTE}\n{new}\n"):
            _recent[job_id] = time.time()
            logger.info("[终端] 后台盯过的终端 %s 停下后又有新内容，再唤醒一次（任务 %s）", terminal_id, job_id)
            told += 1
    return told

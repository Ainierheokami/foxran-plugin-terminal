"""Run from the host repo: ``.venv/bin/python -m pytest <plugin>/tests``.

The live tests start the prebuilt ``bin/foxterm-linux-x64`` (skipped elsewhere) and drive a
real bash through the ``terminal`` tool, with the project workspace and approvals faked.
"""

import asyncio
import importlib.util
import os
import platform
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
BINARY = PLUGIN_ROOT / "bin" / "foxterm-linux-x64"


def _load_package():
    name = "terminal_plugin_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, PLUGIN_ROOT / "__init__.py", submodule_search_locations=[str(PLUGIN_ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pkg = _load_package()
tools_mod = sys.modules[f"{pkg.__name__}.backend.tools"]
service_mod = sys.modules[f"{pkg.__name__}.backend.service"]
locations_mod = sys.modules[f"{pkg.__name__}.backend.locations"]
config_mod = sys.modules[f"{pkg.__name__}.backend.config"]
shell_mod = sys.modules[f"{pkg.__name__}.backend.shell"]
coding_mod = sys.modules[f"{pkg.__name__}.backend.coding"]


# --- pure logic --------------------------------------------------------------------------------

def test_submitted_lines():
    f = tools_mod._submitted_lines
    assert f("ls -la\n", [], "") == ["ls -la"]
    assert f("a\nb\npartial", [], "") == ["a", "b"]
    assert f("git push", ["Enter"], "") == ["git push"]
    assert f("", ["Enter"], "$ rm -rf build") == ["$ rm -rf build"]
    assert f("", ["Up", "C-c"], "$ x") == []


def test_render_marks_cursor_and_skips_repeats():
    tools_mod._last_seen.clear()
    info = {"id": "t1", "cols": 80, "rows": 4, "meta": {"place": "项目「x」", "shell": "bash"}}
    screen = {"id": "t1", "cols": 80, "rows": 4, "lines": ["$ echo 你好", "你好", "$", ""],
              "cursor": {"row": 2, "col": 2, "visible": True}, "history_size": 0, "unchanged_ms": 1500,
              "waited_ms": 1600}
    first = tools_mod.render(info, screen, reason="idle")
    assert "$ █" in first and "画面 1.5 秒没变" in first and "```" in first
    again = tools_mod.render(info, screen, reason="idle")
    assert "没有变化" in again and "$ █" not in again
    # wide characters count two columns when placing the cursor
    wide = dict(screen, lines=["你好x"], cursor={"row": 0, "col": 4, "visible": True})
    assert "你好█x" in tools_mod.render(info, wide, force=True)


def test_render_includes_only_unseen_scrolled_lines():
    tools_mod._last_seen.clear()
    info = {"id": "t2", "meta": {"place": "本机"}}
    base = {"id": "t2", "cols": 80, "rows": 3, "cursor": {"row": 2, "col": 2, "visible": True}}
    # 上次：历史 10 行，屏幕 a b $ —— 绝对行 10..12 都看过了
    tools_mod.render(info, dict(base, lines=["a", "b", "$"], history=[], history_size=10))
    # 这次又输出了 5 行：a b $ 和 c d 滚出屏幕，只有 c d 是没看过的
    history = [f"h{i}" for i in range(10)] + ["a", "b", "$ seq", "c", "d"]
    text = tools_mod.render(info, dict(base, lines=["e", "f", "$"], history=history, history_size=15))
    assert "滚出屏幕的 2 行" in text and "```\nc\nd\n```" in text
    # 输出太多、历史只取回了一部分：写明还有更早的
    tools_mod._last_seen["t2"] = {"seen_upto": 14, "digest": "", "title": ""}
    many = [f"x{i}" for i in range(200)]
    text = tools_mod.render(info, dict(base, lines=["y", "z", "$"], history=many, history_size=15 + 500))
    assert "滚出屏幕的 500 行" in text and "只列最后 200 行" in text


def test_ssh_place_allocates_tty(monkeypatch):
    from app.projects import ssh_targets

    target = ssh_targets.SshTarget(name="box", host="example.org", user="me", cwd="~/work")
    monkeypatch.setattr(ssh_targets, "get_target", lambda name, config=None: target)
    monkeypatch.setattr(ssh_targets, "ssh_binary", lambda: "/usr/bin/ssh")
    cfg = config_mod.TerminalConfig()
    place = locations_mod.ssh_place("box", "", "", cfg)
    assert place.argv[:2] == ["/usr/bin/ssh", "-tt"] and "BatchMode=yes" in place.argv
    assert place.argv[-1] == "cd ~/work && exec bash -l"
    place = locations_mod.ssh_place("box", "/srv", "htop -d 5", cfg)
    assert place.argv[-1] == "cd /srv && exec bash -lic 'htop -d 5'"


def test_prompt_regex_survives_cd():
    import re

    bash = shell_mod.prompt_regex("root@box:~/work/foxran#")
    assert re.search(bash, "root@box:/tmp#") and not re.search(bash, "root@box:~# ls")
    ps = shell_mod.prompt_regex("PS C:\\Users\\me>")
    assert re.search(ps, "PS D:\\proj>")
    assert re.search(shell_mod.prompt_regex("$"), "$") and shell_mod.prompt_regex("") == ""
    assert shell_mod.shell_family("C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe") == "powershell"
    assert shell_mod.shell_family("bash") == "bash" and shell_mod.shell_family("cmd.exe") == ""


def test_state_lines_tell_the_agent_what_is_going_on():
    f = tools_mod._state_line
    assert "退出码 3" in f({"command_exit": 3, "waited_ms": 2000}, "command_done")
    assert "等输入" in f({"unchanged_ms": 8000}, "command_idle")
    moving = {"moving_rows": [{"row": 17, "text": "/ 下载中 6%"}], "moving_rows_total": 1}
    text = f(moving, "partial")
    assert "第 18 行『/ 下载中 6%』" in text and "wait" in text
    assert "命令还在跑" in f(moving, "timeout", command_mode=True)


def test_config_validation():
    with pytest.raises(ValueError):
        config_mod.validate({"cols": 5})
    with pytest.raises(ValueError):
        config_mod.validate({"nope": 1})
    assert config_mod.validate({"approval": "each_line"}).approval == "each_line"


# --- live --------------------------------------------------------------------------------------

live = pytest.mark.skipif(not (BINARY.exists() and sys.platform.startswith("linux") and platform.machine() in ("x86_64", "AMD64")),
                          reason="needs bin/foxterm-linux-x64 on linux x64")


@pytest.fixture
def foxterm(monkeypatch, tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = "test-token"
    env = dict(os.environ, FOXTERM_TOKEN=token)
    proc = subprocess.Popen([str(BINARY), "--port", str(port), "--max-sessions", "3"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            if httpx.get(url + "/health", timeout=0.5).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)

    async def base_url():
        return url

    monkeypatch.setattr(service_mod, "base_url", base_url)
    monkeypatch.setattr(service_mod, "ensure_token", lambda: token)
    monkeypatch.setattr(service_mod, "is_running", lambda: True)
    service_mod._client = None
    monkeypatch.setattr(config_mod, "_config_path", lambda: tmp_path / "terminal.yaml")
    yield url
    proc.terminate()
    proc.wait(5)


@pytest.fixture
def project(monkeypatch, tmp_path):
    from app.projects import workspace as workspace_mod
    from app.projects.store import Project

    root = tmp_path / "proj"
    root.mkdir()
    (root / "hello.txt").write_text("hi there\n")
    approvals = []
    mode = {"value": "full"}

    def fake_workspace(session_ctx):
        project = Project(project_id="p1", name="demo", root_path=str(root), mode="host", approval=mode["value"])
        return workspace_mod.Workspace(session_id=str(session_ctx.session_id), root=root.resolve(),
                                       session_dir=tmp_path / "session", project=project, approval=mode["value"])

    monkeypatch.setattr(workspace_mod, "workspace_for", fake_workspace)
    monkeypatch.setattr(workspace_mod, "resolve_workspace",
                        lambda sid: fake_workspace(SimpleNamespace(session_id=sid)))

    from app.projects import approval as approval_mod

    async def fake_require(workspace, kind, detail, **kw):
        approvals.append(detail)
        allowed = not detail.startswith("rm ")
        return approval_mod.ApprovalOutcome(allowed, "" if allowed else "不许删")

    monkeypatch.setattr(approval_mod, "require_approval", fake_require)
    return SimpleNamespace(root=root, approvals=approvals, mode=mode)


def _run(tool, ctx, **kwargs):
    service_mod._client = None  # each asyncio.run has its own loop
    return asyncio.run(tool.execute(session_ctx=ctx, **kwargs))


def _call(*args, **kwargs):
    service_mod._client = None
    return asyncio.run(service_mod.request(*args, **kwargs))


@live
def test_tool_end_to_end(foxterm, project):
    tool = tools_mod.TerminalTool()
    ctx = SimpleNamespace(session_id="webui:s1", platform="webui")
    other = SimpleNamespace(session_id="webui:other", platform="webui")

    project.mode["value"] = "auto"
    config_mod.save_config(config_mod.TerminalConfig(command_idle_seconds=2))
    opened = _run(tool, ctx, action="open", name="试验")
    assert opened.success, opened.error
    terminal_id = opened.metadata["terminal_id"]
    assert any(d.startswith("打开交互终端") for d in project.approvals)
    assert "项目「demo」" in opened.data

    sent = _run(tool, ctx, action="send", id=terminal_id, text="cat hello.txt; echo $((40+2))\n")
    assert sent.success, sent.error
    assert "hi there" in sent.data and "42" in sent.data
    assert "命令已结束（退出码 0）" in sent.data
    hook_meta = _call("GET", f"/sessions/{terminal_id}")["meta"]
    assert hook_meta["shell_family"] == "bash" and hook_meta["prompt_regex"]
    assert "__fx_done" not in opened.data  # the hook line was cleared off the screen

    failed = _run(tool, ctx, action="send", id=terminal_id, text="sleep 2; (exit 3)\n")
    assert "命令已结束（退出码 3）" in failed.data
    assert failed.data.rstrip().endswith(("# █\n```", "$ █\n```"))  # the prompt is back on screen

    # a command waiting for input comes back without waiting for the whole timeout
    asked = _run(tool, ctx, action="send", id=terminal_id, text="read -p '继续吗？[y/N] ' x; echo got-$x\n", timeout=20)
    assert "等输入" in asked.data and "继续吗" in asked.data
    answered = _run(tool, ctx, action="send", id=terminal_id, text="y\n")
    assert "got-y" in answered.data

    # sent without waiting, then wait: waits for the running command to finish
    _run(tool, ctx, action="send", id=terminal_id, text="sleep 2; echo LATE-DONE\n", wait=False)
    late = _run(tool, ctx, action="wait", id=terminal_id, timeout=10)
    assert "命令已结束" in late.data and "LATE-DONE" in late.data

    # auto + approval "open": lines are not asked one by one
    assert not any(d.startswith("cat ") for d in project.approvals)

    waited = _run(tool, ctx, action="send", id=terminal_id, text="sleep 1; echo FIN-$((1+1))\n", wait_for="^FIN-2$", timeout=10)
    assert waited.success and "出现了「^FIN-2$」" in waited.data

    # full-screen program: alternate screen, keys, back to the shell
    shown = _run(tool, ctx, action="send", id=terminal_id, text="seq 1 500 | less\n")
    assert "备用屏" in shown.data
    paged = _run(tool, ctx, action="send", id=terminal_id, keys=["PageDown"])
    assert paged.success and "```" in paged.data
    back = _run(tool, ctx, action="send", id=terminal_id, keys=["q"])
    assert "备用屏" not in back.data

    # output longer than the screen: the scrolled-off lines come back too
    long = _run(tool, ctx, action="send", id=terminal_id, text="seq 1 60\n")
    assert "滚出屏幕" in long.data and "\n1\n" in long.data

    # another session cannot touch it
    denied = _run(tool, other, action="send", id=terminal_id, text="ls\n")
    assert not denied.success and "不是这个会话" in denied.error

    # ask mode: each submitted line goes through approval; refusal stops the send
    project.mode["value"] = "ask"
    refused = _run(tool, ctx, action="send", id=terminal_id, text="rm -rf x\n")
    assert not refused.success and "不许删" in refused.error
    assert "rm -rf x" in project.approvals

    listed = _run(tool, ctx, action="list")
    assert terminal_id in listed.data and "试验" in listed.data

    # operator takeover blocks input but not reading
    _call("PATCH", f"/sessions/{terminal_id}/meta", json={"held_by": "WebUI"})
    blocked = _run(tool, ctx, action="send", id=terminal_id, text="ls\n")
    assert not blocked.success and "接管" in blocked.error
    assert _run(tool, ctx, action="read", id=terminal_id).success
    _call("PATCH", f"/sessions/{terminal_id}/meta", json={"held_by": None})

    project.mode["value"] = "full"
    ended = _run(tool, ctx, action="send", id=terminal_id, text="exit 7\n")
    assert "退出码 7" in ended.data
    closed = _run(tool, ctx, action="close", id=terminal_id)
    assert closed.success


@live
def test_program_and_limits(foxterm, project):
    tool = tools_mod.TerminalTool()
    ctx = SimpleNamespace(session_id="webui:s2", platform="webui")
    config_mod.save_config(config_mod.TerminalConfig(max_terminals_per_session=1))
    # a program (not a shell) with a spinner: only that row moves, the wait comes back early
    config_mod.save_config(config_mod.TerminalConfig(max_terminals_per_session=2))
    spin = _run(tool, ctx, action="open", command="bash -c 'echo start; for i in $(seq 60); do printf \"\\r%s %d%%\" \"/-\\|\" $i; sleep 0.2; done'")
    assert spin.success, spin.error
    assert "还在动" in spin.data
    _run(tool, ctx, action="close", id=spin.metadata["terminal_id"])
    config_mod.save_config(config_mod.TerminalConfig(max_terminals_per_session=1))
    first = _run(tool, ctx, action="open", command="python3 -q")
    assert first.success, first.error
    assert ">>>" in first.data
    second = _run(tool, ctx, action="open")
    assert not second.success and "先 close" in second.error
    answer = _run(tool, ctx, action="send", id=first.metadata["terminal_id"], text="print(6*7)\n")
    assert "42" in answer.data
    gone = _run(tool, ctx, action="send", id=first.metadata["terminal_id"], keys=["C-d"])
    assert "程序已退出" in gone.data


def test_sandbox_dirs_and_argv():
    sandbox_mod = importlib.import_module(f"{pkg.__name__}.backend.sandbox")
    assert sandbox_mod.container_dir("") == "/workspace"
    assert sandbox_mod.container_dir("repo/src") == "/workspace/repo/src"
    assert sandbox_mod.container_dir("/session/repo") == "/workspace/repo"
    assert sandbox_mod.container_dir("/tmp") == "/tmp"
    argv = sandbox_mod.exec_argv("docker", "c1", "t1", "/workspace", "")
    assert argv[:3] == ["docker", "exec", "-it"] and "FOXTERM_TAG=t1" in argv and argv[-3:] == ["c1", "bash", "-l"]
    assert sandbox_mod.exec_argv("docker", "c1", "t1", "/workspace", "make test")[-3:] == ["bash", "-lc", "make test"]


@live
def test_open_without_project_runs_in_the_sandbox(foxterm, monkeypatch, tmp_path):
    """No project: docker exec into the session's container (a fake docker runs bash here)."""
    from app.projects import workspace as workspace_mod

    sandbox_mod = importlib.import_module(f"{pkg.__name__}.backend.sandbox")
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "docker"
    # 跳过 exec 的参数和容器 id，剩下的照跑；-w 换成会话目录
    fake.write_text("#!/bin/bash\nshift\nwhile [ \"${1#-}\" != \"$1\" ]; do case $1 in -w|-e) shift 2;; *) shift;; esac; done\n"
                    f"shift\ncd {session_dir}\nexec \"$@\"\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")

    def no_project(session_ctx):
        return workspace_mod.Workspace(session_id=str(session_ctx.session_id), root=session_dir.resolve(),
                                       session_dir=session_dir, project=None)

    monkeypatch.setattr(workspace_mod, "workspace_for", no_project)
    monkeypatch.setattr(workspace_mod, "resolve_workspace", lambda sid: no_project(SimpleNamespace(session_id=sid)))
    from app.utils import docker_manager as dm_mod

    containers = []

    class FakeManager:
        async def create_session_container(self, key, workspace):
            containers.append(key)
            return SimpleNamespace(id="cid123")

    async def fake_get():
        return FakeManager()

    monkeypatch.setattr(dm_mod, "get_docker_manager", fake_get)
    reaped = []
    monkeypatch.setattr(sandbox_mod, "_exec_reap", lambda cid, live: reaped.append((cid, set(live))) or True)

    tool = tools_mod.TerminalTool()
    ctx = SimpleNamespace(session_id="qq:g9", platform="qq", session_notes={})  # 不需要超管：和 run_command 一样
    opened = _run(tool, ctx, action="open", name="沙盒")
    assert opened.success, opened.error
    assert containers == ["qq:g9"] and "沙盒" in opened.data
    meta = _call("GET", f"/sessions/{opened.metadata['terminal_id']}")["meta"]
    assert meta["kind"] == "sandbox" and meta["container"] == "cid123" and meta["tag"]
    sent = _run(tool, ctx, action="send", id=opened.metadata["terminal_id"], text="echo $((6*7)) > out.txt; cat out.txt\n")
    assert "42" in sent.data and (session_dir / "out.txt").read_text().strip() == "42"

    second = _run(tool, ctx, action="open", command="sleep 60")
    assert second.success, second.error
    closed = _run(tool, ctx, action="close", id=opened.metadata["terminal_id"])
    assert closed.success
    # 关掉后清理容器里的残留，只保留还开着的那个终端的标记
    second_tag = _call("GET", f"/sessions/{second.metadata['terminal_id']}")["meta"]["tag"]
    assert reaped[-1] == ("cid123", {second_tag})

    # deleting the session ends its terminals first; other sessions' terminals stay
    other_ctx = SimpleNamespace(session_id="qq:g10", platform="qq", session_notes={})
    other = _run(tool, other_ctx, action="open", command="sleep 60")
    assert other.success, other.error
    service_mod._client = None
    asyncio.run(tools_mod.close_session_terminals("qq:g9"))
    left = {s["id"] for s in _call("GET", "/sessions")["sessions"]}
    assert second.metadata["terminal_id"] not in left and other.metadata["terminal_id"] in left
    other_tag = _call("GET", f"/sessions/{other.metadata['terminal_id']}")["meta"]["tag"]
    assert reaped[-1] == ("cid123", {other_tag})
    _run(tool, other_ctx, action="close", id=other.metadata["terminal_id"])


@live
def test_live_view_relay(foxterm, monkeypatch):
    import base64
    import json as jsonlib

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from app.api.endpoints.auth import issue_ws_token

    api_mod = sys.modules[f"{pkg.__name__}.backend.api"]
    app = FastAPI()
    app.include_router(api_mod.router)
    info = _call("POST", "/sessions", json={"argv": ["bash", "--norc", "-i"], "cols": 80, "rows": 24,
                                            "env": {"PS1": "$ "}, "meta": {"session_id": ""}})
    terminal_id = info["id"]
    token, _ = issue_ws_token()
    proto = "foxran.wst." + base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")
    path = f"{api_mod.PREFIX}/sessions/{terminal_id}/ws"
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(path) as ws:
                ws.receive_text()
        with client.websocket_connect(path, subprotocols=[proto]) as ws:
            hello = jsonlib.loads(ws.receive_text())
            assert hello["type"] == "init" and hello["cols"] == 80
            ws.receive_bytes()  # snapshot
            ws.send_text(jsonlib.dumps({"type": "input", "data": "echo relay-$((2*3))\r"}))
            seen = b""
            deadline = time.time() + 5
            while b"relay-6" not in seen and time.time() < deadline:
                seen += ws.receive_bytes()
            assert b"relay-6" in seen
            ws.send_text(jsonlib.dumps({"type": "resize", "cols": 100, "rows": 30}))
            while True:
                message = ws.receive()
                if message.get("text") and jsonlib.loads(message["text"]).get("type") == "reset":
                    assert jsonlib.loads(message["text"])["cols"] == 100
                    break
    _call("DELETE", f"/sessions/{terminal_id}")


@live
def test_old_kept_foxterm_is_replaced_when_idle(foxterm, monkeypatch):
    from app.extensions import services as host_services

    restarted = []

    async def fake_restart(extension_type, name, service):
        restarted.append(service)
        return foxterm

    monkeypatch.setattr(host_services, "restart_service", fake_restart)
    monkeypatch.setattr(service_mod, "_version_checked", False)
    service_mod._client = None
    assert asyncio.run(service_mod._check_version(foxterm)) == foxterm and not restarted, "same version: kept"

    monkeypatch.setattr(service_mod, "_version_checked", False)
    monkeypatch.setattr(service_mod, "FOXTERM_VERSION", "9.9.9")
    service_mod._client = None
    asyncio.run(service_mod._check_version(foxterm))
    assert restarted == ["foxterm"], "older and nothing open: replaced"

    restarted.clear()
    info = _call("POST", "/sessions", json={"argv": ["bash", "--norc"], "meta": {}})
    monkeypatch.setattr(service_mod, "_version_checked", False)
    service_mod._client = None
    asyncio.run(service_mod._check_version(foxterm))
    assert restarted == [], "terminals open: left alone"
    _call("DELETE", f"/sessions/{info['id']}")


@pytest.fixture
def conversations(monkeypatch, tmp_path):
    from app.projects import coding_agents

    store = coding_agents.Conversations(path=tmp_path / "conversations.json")
    monkeypatch.setattr(coding_agents, "_conversations", store)
    monkeypatch.setattr(coding_agents, "get_conversations", lambda: store)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text("#!/bin/bash\necho \"FAKE-CLAUDE args: $*\"\nread -p '> ' line\necho \"got: $line\"\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    config = {"coding_agents": [{"name": "claude", "driver": "claude", "command": "claude", "args": []}]}
    from app.config import projects_config

    monkeypatch.setattr(projects_config, "load_projects_config", lambda: config)
    work = tmp_path / "work"
    work.mkdir()
    store.save({"session_id": "webui:c1", "name": "fix-bug", "agent": "claude", "target": "", "resume_id": "abc-123",
                "turns": 2, "launch": {"cwd": str(work), "wsl": None}})
    return store


def test_interactive_program_per_driver():
    program = coding_mod._program
    claude = {"name": "c", "driver": "claude", "command": "claude", "interactive_args": ["--permission-mode", "default"]}
    assert program(claude, "id1") == ["claude", "--permission-mode", "default", "--resume", "id1"]
    assert program(claude, "") == ["claude", "--permission-mode", "default"]
    assert program(claude, "", "new-uuid") == ["claude", "--permission-mode", "default", "--session-id", "new-uuid"]
    assert program({"driver": "codex", "command": "codex"}, "id2") == [
        "codex", "resume", "id2", "-c", "check_for_update_on_startup=false"]
    assert program({"driver": "agy", "command": "agy"}, "id3") == ["agy", "--conversation", "id3"]
    with pytest.raises(locations_mod.LocationError, match="plain"):
        program({"name": "x", "driver": "plain", "command": "x"}, "")


def test_coding_place_refuses_plain_running_and_held(conversations):
    cfg = config_mod.TerminalConfig()
    place, _ = coding_mod.coding_place("webui:c1", "fix-bug", cfg)
    assert place.argv[-2:] == ["--resume", "abc-123"] and place.argv[0].endswith("claude")
    with pytest.raises(locations_mod.LocationError, match="没有名为「nope」"):
        coding_mod.coding_place("webui:c1", "nope", cfg)
    coding_mod.hold("webui:c1", "fix-bug", "t1")
    with pytest.raises(locations_mod.LocationError, match="已经被 网页终端 t1"):
        coding_mod.coding_place("webui:c1", "fix-bug", cfg)
    assert not coding_mod.release("webui:c1", "fix-bug", "t2"), "another terminal cannot release it"
    assert coding_mod.release("webui:c1", "fix-bug", "t1")


@live
def test_coding_conversation_in_terminal(foxterm, project, conversations):
    from app.tools.core.background_jobs import send_turn

    tool = tools_mod.TerminalTool()
    ctx = SimpleNamespace(session_id="webui:c1", platform="webui")
    opened = _run(tool, ctx, action="open", coding="fix-bug")
    assert opened.success, opened.error
    assert "--resume abc-123" in " ".join(opened.data.split()), "the screen may wrap the long command line"
    assert "FAKE-CLAUDE args: --permission-mode" in opened.data  # 会话是完全访问：接管时也是
    terminal_id = opened.metadata["terminal_id"]
    held = conversations.get("webui:c1", "fix-bug")["held_by"]
    assert held == coding_mod.holder_label(terminal_id)
    job, reason = asyncio.run(send_turn(ctx, "fix-bug", "another background turn"))
    assert job is None and f"网页终端 {terminal_id}" in reason, "no background turn while the terminal holds it"

    answered = _run(tool, ctx, action="send", id=terminal_id, text="yes please\n")
    assert "got: yes please" in answered.data

    # the program exited: the sweeper releases the conversation
    service_mod._client = None
    asyncio.run(coding_mod.sweep_once())
    assert not conversations.get("webui:c1", "fix-bug").get("held_by")

    # again, this time closed by the agent
    again = _run(tool, ctx, action="open", coding="fix-bug")
    closed = _run(tool, ctx, action="close", id=again.metadata["terminal_id"])
    assert "已放开" in closed.data and not conversations.get("webui:c1", "fix-bug").get("held_by")


runner_mod = sys.modules[f"{pkg.__name__}.backend.runner"]

FAKE_TUI = r'''#!/bin/bash
sleep 3  # 像 Windows 上的 node 工具：启动的头几秒屏幕是空的
echo "FAKE-TUI args: $*"
if [ ! -f .trusted ]; then
  printf 'Do you trust the contents of this project?\n\n> Yes, I trust this folder\n  No, exit\n'
  read -s ans
  touch .trusted; clear
fi
while true; do
  read -p '> ' line || exit 0
  line=${line//$'\e'/}  # 真的工具自己处理 Esc；这里丢掉被打断时按的 Esc
  [ "$line" = "quit" ] && exit 3
  n=3; [ "$line" = "slow" ] && n=25
  [ "$line" = "later" ] && (sleep 7; printf '\r\033[K* carried on by itself\n> ') &
  for i in $(seq $n); do printf '\r* working %s (esc to interrupt)' "$i"; sleep 0.4; done
  printf '\r\033[K'
  echo "* done: $line"
done
'''


@live
def test_coding_turns_run_in_the_tools_own_interface(foxterm, project, conversations, monkeypatch, tmp_path):
    from app.projects import background as bg
    from app.projects.coding_runners import CodingTurn

    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    monkeypatch.setattr(bg, "_store", jobs)
    (tmp_path / "bin" / "claude").write_text(FAKE_TUI)
    config_mod.save_config(config_mod.TerminalConfig(coding_settle_seconds=2))
    work = tmp_path / "work"
    agent = {"name": "claude", "driver": "claude", "command": "claude", "interactive_args": []}

    async def turn(prompt):
        job = jobs.start_external(owner="terminal", session_id="webui:c1", kind="coding", display=prompt,
                                  location_label="项目", max_seconds=600, max_running=5,
                                  meta={"conversation": "fix-bug", "driver": "terminal"})
        started = await runner_mod.start_turn(CodingTurn(
            job_id=job["job_id"], session_id="webui:c1", name="fix-bug", prompt=prompt, agent=agent,
            location=bg.Location(label="项目", host_cwd=str(work)), resume_id="abc-123", fresh=False))
        return job["job_id"], started

    async def finished(job_id, seconds=30):
        for _ in range(seconds * 10):
            job = jobs.get(job_id)
            if job["state"] != "running":
                return job, jobs.read(job_id, 0, True)[0]
            await asyncio.sleep(0.1)
        raise AssertionError("turn did not finish")

    async def scenario():
        runner_mod.register()
        try:
            opening = asyncio.create_task(turn("make it blue"))
            await asyncio.sleep(1.5)  # 终端还在打开，定时检查正好跑到
            await runner_mod.adopt_orphans()
            assert [job["state"] for job in jobs.list()] == ["running"], "a turn being started is not an orphan"
            first, started = await opening
            terminal_id = started["meta"]["terminal_id"]
            job, text = await finished(first)
            assert job["state"] == "succeeded" and "* done: make it blue" in text, text
            assert text.startswith("> make it blue"), "only this turn, from the input line on"
            assert (work / ".trusted").exists(), "Claude Code's trust question is answered for it"
            assert conversations.get("webui:c1", "fix-bug")["terminal_id"] == terminal_id

            second, again = await turn("now green")
            assert again["meta"]["terminal_id"] == terminal_id, "the next turn reuses the open interface"
            job, text = await finished(second)
            assert "* done: now green" in text and "make it blue" not in text, text

            later, _ = await turn("later")
            job, text = await finished(later)
            assert "carried on" not in text
            for _ in range(60):
                if await runner_mod.follow_up():
                    break
                await asyncio.sleep(0.5)
            assert "* carried on by itself" in jobs.read(later, 0, True)[0]

            slow, _ = await turn("slow")
            await asyncio.sleep(1.5)
            assert jobs.get(slow)["state"] == "running", "still working: the indicator is on screen"
            await asyncio.to_thread(jobs.cancel, slow)
            job, text = await finished(slow, 10)
            assert job["state"] == "cancelled" and "Esc" in text

            # 操作员接管着终端时，agent 的这一轮不发进去
            await service_mod.request("PATCH", f"/sessions/{terminal_id}/meta", json={"held_by": "webui"})
            with pytest.raises(locations_mod.LocationError, match="操作员正在终端"):
                await turn("x")
            await service_mod.request("PATCH", f"/sessions/{terminal_id}/meta", json={"held_by": None})

            await asyncio.sleep(9)  # the slow one is still printing; let it settle before quitting
            last, _ = await turn("quit")
            job, text = await finished(last)
            assert job["state"] == "failed" and job["exit_code"] == 3 and "退出码 3" in text, (job, text)
            for _ in range(30):  # cleared just after the job is marked finished
                if not conversations.get("webui:c1", "fix-bug").get("terminal_id"):
                    break
                await asyncio.sleep(0.1)
            assert not conversations.get("webui:c1", "fix-bug").get("terminal_id")
        finally:
            runner_mod.unregister()

    service_mod._client = None
    asyncio.run(scenario())


@live
def test_after_answering_the_trust_question_the_same_terminal_is_used(foxterm, project, conversations, monkeypatch, tmp_path):
    """2026-12-21: Claude Code preselects "No"; sending again opened a new terminal that asked the same question."""
    from app.projects import background as bg
    from app.projects.coding_runners import CodingTurn

    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    monkeypatch.setattr(bg, "_store", jobs)
    monkeypatch.setattr(runner_mod, "_asking", {})
    (tmp_path / "bin" / "claude").write_text("""#!/bin/bash
printf ' Trust this folder?\\n\\n > No, exit\\n   Yes, I trust this folder\\n'
read -s ans; clear
while true; do read -p '> ' line || exit 0; echo "* done: $line ($*)"; done
""")
    config_mod.save_config(config_mod.TerminalConfig(coding_settle_seconds=2))
    agent = {"name": "claude", "driver": "claude", "command": "claude", "interactive_args": []}

    async def turn(prompt):
        job = jobs.start_external(owner="terminal", session_id="webui:c1", kind="coding", display=prompt,
                                  location_label="项目", max_seconds=600, max_running=9, meta={"conversation": "fix-bug"})
        started = await runner_mod.start_turn(CodingTurn(
            job_id=job["job_id"], session_id="webui:c1", name="fix-bug", prompt=prompt, agent=dict(agent),
            location=bg.Location(label="项目", host_cwd=str(tmp_path / "work")), resume_id="", fresh=True))
        return job["job_id"], started

    async def scenario():
        runner_mod.register()
        try:
            with pytest.raises(locations_mod.LocationError, match="要不要信任"):
                await turn("a")
            with pytest.raises(locations_mod.LocationError, match="还停在要不要信任"):
                await turn("b")
            [info] = (await service_mod.request("GET", "/sessions"))["sessions"]
            await service_mod.request("POST", f"/sessions/{info['id']}/input", json={"items": [{"key": "Enter"}]})
            await asyncio.sleep(1)
            job_id, started = await turn("make it blue")
            assert started["meta"]["terminal_id"] == info["id"]
            for _ in range(100):
                if jobs.get(job_id)["state"] != "running":
                    break
                await asyncio.sleep(0.1)
            text = jobs.read(job_id, 0, True)[0]
            assert f"* done: make it blue (--session-id {started['resume_id']})" in text, text
            with pytest.raises(locations_mod.LocationError, match="要不要信任"):  # 重开对话照旧换新终端
                await turn("start over")
            assert info["id"] not in [s["id"] for s in (await service_mod.request("GET", "/sessions"))["sessions"]]
        finally:
            runner_mod.unregister()

    service_mod._client = None
    asyncio.run(scenario())


@live
def test_a_terms_page_at_startup_is_handed_over_not_typed_into(foxterm, project, conversations, monkeypatch, tmp_path):
    """2026-12-21: agy 新版本第一次运行停在全屏“条款与数据使用”页，插件说它“停下后又自己接着在干活”，
    她在页面上乱按了四分钟。现在画面交给她，提示词不发，回答后接着用这个终端。"""
    from app.projects import background as bg
    from app.projects.coding_runners import CodingTurn

    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    monkeypatch.setattr(bg, "_store", jobs)
    monkeypatch.setattr(runner_mod, "_asking", {})
    monkeypatch.setattr(runner_mod, "STARTUP_SETTLE_SECONDS", 2)
    (tmp_path / "bin" / "agy").write_text("""#!/bin/bash
printf '\\e[?1049h\\e[?25l\\e[H'
printf 'Terms of Service & Data Use\\n\\n  > [ ] Yes, I agree to share my data\\n\\n    [Previous]      [Done]\\n\\n  ↑/↓ Navigate · enter Toggle\\n'
read -s -n 1 key
printf '\\e[?1049l\\e[?25h'
while true; do read -p '> ' line || exit 0; echo "* done: $line"; echo '? for shortcuts'; done
""")
    (tmp_path / "bin" / "agy").chmod(0o755)
    config_mod.save_config(config_mod.TerminalConfig(coding_settle_seconds=2))
    agent = {"name": "agy", "driver": "agy", "command": "agy", "interactive_args": []}

    async def turn(prompt):
        job = jobs.start_external(owner="terminal", session_id="webui:c1", kind="coding", display=prompt,
                                  location_label="项目", max_seconds=600, max_running=9, meta={"conversation": "srv"})
        started = await runner_mod.start_turn(CodingTurn(
            job_id=job["job_id"], session_id="webui:c1", name="srv", prompt=prompt, agent=dict(agent),
            location=bg.Location(label="项目", host_cwd=str(tmp_path / "work")), resume_id="", fresh=False))
        return job["job_id"], started

    async def scenario():
        runner_mod.register()
        try:
            with pytest.raises(locations_mod.LocationError) as first:
                await turn("fix the upload")
            message = str(first.value)
            assert "不是在干活" in message and "Terms of Service" in message and "管理员" in message, message
            assert "接着在干活" not in message
            [info] = (await service_mod.request("GET", "/sessions"))["sessions"]
            screen = await service_mod.request("GET", f"/sessions/{info['id']}/screen")
            assert "fix the upload" not in "\n".join(screen["lines"]), "the prompt is not typed into the page"
            with pytest.raises(locations_mod.LocationError, match="还停在启动界面上"):
                await turn("again")
            await service_mod.request("POST", f"/sessions/{info['id']}/input", json={"items": [{"key": "Enter"}]})
            await asyncio.sleep(1)
            job_id, started = await turn("fix the upload")
            assert started["meta"]["terminal_id"] == info["id"], "the answered terminal is reused"
            for _ in range(100):
                if jobs.get(job_id)["state"] != "running":
                    break
                await asyncio.sleep(0.1)
            assert "* done: fix the upload" in jobs.read(job_id, 0, True)[0]
        finally:
            runner_mod.unregister()

    service_mod._client = None
    asyncio.run(scenario())


def test_a_setup_screen_is_a_full_screen_page_with_the_cursor_hidden_for_any_tool():
    """Checked on the production machine (12-21): codex waits for input full-screen with the cursor shown,
    agy's trust question and terms page hide it; a tool we have never seen gets the same judgement."""
    page = {"alt_screen": True, "cursor": {"visible": False}, "lines": ["Terms of Service"], "title": "agy"}
    for driver in ("agy", "claude", "codex"):
        assert runner_mod._not_at_input(driver, page), driver
    assert not runner_mod._not_at_input("agy", {**page, "alt_screen": False, "cursor": {"visible": True}})
    assert not runner_mod._not_at_input("codex", {**page, "cursor": {"visible": True}}), "codex's own input screen"
    assert not runner_mod._not_at_input("agy", {**page, "exited": True})


@live
def test_a_tool_whose_busy_sign_is_unknown_is_not_reported_done_while_it_spins(foxterm, project, conversations, monkeypatch, tmp_path):
    """2026-12-21 实测：别的工具的忙碌提示（“| Working 5s (Ctrl+X to stop)”）认不出，干到一半就报“9 秒成功”。
    只剩转圈在动时多等一会儿，中间打出新步骤就重新算；运行中的画面记在任务上，问进度时看得到。"""
    from app.projects import background as bg
    from app.projects.coding_runners import CodingTurn

    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    monkeypatch.setattr(bg, "_store", jobs)
    monkeypatch.setattr(runner_mod, "PROGRESS_EVERY", 0)
    (tmp_path / "bin" / "spin").write_text("""#!/bin/bash
read -p '> ' line
spin() { for i in $(seq 1 $1); do printf '\\r| Working %ss (Ctrl+X to stop)' $i; sleep 0.25; printf '\\r/ Working %ss (Ctrl+X to stop)' $i; sleep 0.25; done; }
spin 6; printf '\\r\\e[K* step 1/2 ok\\n'; spin 6; printf '\\r\\e[K* step 2/2 ok\\n* ALL DONE: %s\\n' "$line"
read -p '> ' line
""")
    (tmp_path / "bin" / "spin").chmod(0o755)
    config_mod.save_config(config_mod.TerminalConfig(coding_settle_seconds=2))
    agent = {"name": "spin", "driver": "claude", "command": "spin", "interactive_args": []}

    async def scenario():
        runner_mod.register()
        try:
            job = jobs.start_external(owner="terminal", session_id="webui:c2", kind="coding", display="go",
                                      location_label="项目", max_seconds=600, max_running=9, meta={"conversation": "sp"})
            await runner_mod.start_turn(CodingTurn(
                job_id=job["job_id"], session_id="webui:c2", name="sp", prompt="build it", agent=dict(agent),
                location=bg.Location(label="项目", host_cwd=str(tmp_path / "work")), resume_id="", fresh=False))
            seen = set()
            for _ in range(300):
                current = jobs.get(job["job_id"])
                seen.add((current.get("meta") or {}).get("progress") or "")
                if current["state"] != "running":
                    break
                await asyncio.sleep(0.1)
            assert current["state"] == "succeeded"
            log = jobs.read(job["job_id"], 0, True)[0]
            assert "ALL DONE: build it" in log, log
            assert any("Working" in shown for shown in seen), "the screen while it ran was kept on the job"
        finally:
            runner_mod.unregister()

    service_mod._client = None
    asyncio.run(scenario())


def test_turns_left_by_a_restart_before_their_terminal_opened_are_closed(monkeypatch, tmp_path):
    from app.projects import background as bg

    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    monkeypatch.setattr(bg, "_store", jobs)
    monkeypatch.setattr(runner_mod.service, "is_running", lambda: False)
    ids = [jobs.start_external(owner="terminal", session_id="s", kind="coding", display="x", location_label="项目",
                               max_seconds=600, max_running=5)["job_id"] for _ in range(2)]
    jobs.update(ids[0], started_at=runner_mod.time.time() - runner_mod.STARTING_SECONDS - 1)
    asyncio.run(runner_mod.adopt_orphans())
    assert [jobs.get(i)["state"] for i in ids] == ["lost", "running"]


def test_windows_tools_start_by_full_path():
    """A codex.cmd inside the project must not be picked over the installed one."""
    build = coding_mod._windows_argv
    assert build("/npm dir/codex.CMD", ["codex", "-C", "x"]) == ["cmd.exe", "/c", "call", "/npm dir/codex.CMD", "-C", "x"]
    assert build("/agy/agy.exe", ["agy", "--x"]) == ["/agy/agy.exe", "--x"]
    with pytest.raises(locations_mod.LocationError, match="找不到命令 codex"):
        build(None, ["codex"])


def test_busy_from_the_screen_or_the_title():
    busy = runner_mod._busy
    assert busy({"lines": ["• Working (2s • esc to interrupt)"], "title": "fix | app"})
    assert busy({"lines": ["› Ask Codex to do anything"], "title": "⠦ 写文件 | app"})
    assert busy({"lines": ["> 写文件", "⡿  Target file generation requires…", "esc to cancel"], "title": ""})
    assert not busy({"lines": ["> 写文件", "好了", "? for shortcuts"], "title": "agy"})
    assert not busy({"lines": ["› Ask Codex to do anything"], "title": "写文件 | app"})
    assert not busy({"lines": [], "title": "✳ Claude Code"}) and not busy({"lines": None, "title": None})


AGY_IDLE = "? for shortcuts          auto · Gemini Hydrogen · medium"
RULE = "─" * 40
REAL_SLEEP = asyncio.sleep


def test_commands_left_in_the_tools_own_background():
    own = runner_mod._own_tasks
    assert own({"lines": ["❯", RULE, "  ⏵⏵ auto mode on · 1 shell · ↓ to manage", ""]})
    assert own({"lines": ["  2 background terminals running · /ps to view · /stop to close", "", RULE, "› Ask Codex", RULE, "  model", "  ← for agents"]})
    assert not own({"lines": ["✻ Baked for 2s · done 10:19 AM", RULE, "❯", RULE, "  ⏵⏵ auto mode on (shift+tab to cycle)"]})
    assert not own({"lines": ["有 · 1 task(s) · /tasks", *["正文"] * 7]}) and not own({"lines": None})


def test_new_part_ignores_rewrapping_the_input_box_and_the_status_bar():
    new = runner_mod._new_part
    old = "> 装服务端\n● Ran 4 commands (wsl.exe -d Ubuntu...)\n  正在下载 minecraft-\n  server 核心，完成后继续。\n" + f"{RULE}\n>\n{RULE}\n{AGY_IDLE} · 1 task(s)"
    rewrapped = "> 装服务端\n● Ran 5 commands (wsl.exe -d Ubuntu --cd /x...)\n  正在下载 minecraft-server\n  核心，完成后继续。\n" + f"{RULE}\n> 操作员打了一半的字\n{RULE}\n{AGY_IDLE}"
    assert new(old, rewrapped) == "" == new(old, old) == new(old, "")
    more = rewrapped.replace("完成后继续。\n", "完成后继续。\n\n● Ran 6 commands (a...)\n\n  装好了，服务已启动。\n")
    assert new(old, more).startswith("  装好了，服务已启动。")


def test_what_a_tool_does_after_its_turn_is_reported_once(monkeypatch, tmp_path):
    """2026-12-21: agy put a download in its background, the turn ended, and nobody heard its final report."""
    from app.projects import background as bg

    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    woken = []
    jobs.add_finish_listener(lambda job: woken.append(job["job_id"]))
    monkeypatch.setattr(bg, "_store", jobs)
    body = ["> 装服务端", "  正在后台下载，完成后继续。"]
    box = [RULE, ">", RULE]
    info = {"id": "t1", "last_output_at": 1, "meta": {"coding": {"session_id": "s", "name": "n", "turns": True}}}
    shown = {"lines": [*body, *box, AGY_IDLE + " · 1 task(s) · /tasks"], "unchanged_ms": 60_000, "rows": 9, "history_size": 0}

    async def fake_request(method, path, **kw):
        return {"sessions": [info]} if path == "/sessions" else shown

    monkeypatch.setattr(service_mod, "request", fake_request)
    monkeypatch.setattr(service_mod, "is_running", lambda: True)
    monkeypatch.setattr(runner_mod, "_seen", {})
    job_id = jobs.start_external(owner="terminal", session_id="s", kind="coding", display="x", location_label="项目",
                                 max_seconds=600, max_running=5,
                                 meta={"conversation": "n", "terminal_id": "t1", "anchor": 0, "echo": "装服务端"})["job_id"]

    def step(at, lines=None, status=AGY_IDLE, still=60_000):
        info["last_output_at"] = at
        shown["unchanged_ms"] = still
        if lines is not None:
            shown["lines"] = [*lines, *box, status]
        return asyncio.run(runner_mod.follow_up())

    assert step(2) == 0, "the turn itself is still tracked"
    monkeypatch.setattr(runner_mod.asyncio, "sleep", lambda _: REAL_SLEEP(0))
    shown["reason"] = "idle"
    asyncio.run(runner_mod._run(job_id, "t1", 0, 2))
    monkeypatch.setattr(runner_mod.asyncio, "sleep", REAL_SLEEP)
    assert woken == [job_id] and "还没全部做完" in jobs.read(job_id, 0, True)[0], "ends at once, so more can be sent meanwhile"

    assert step(3, [*body, "⡿  Updating config"]) == 0, "working again"
    waiting = AGY_IDLE + " · 1 task(s) · /tasks"
    assert step(4, [*body, "  改好配置，等开服。"], waiting) == 0, "one report for all of it"
    info["meta"]["held_by"] = "webui"
    assert step(5, [*body, "  改好配置，等开服。"]) == 0, "the operator is looking at it"
    info["meta"]["held_by"] = None
    final = [*body, "  改好配置，等开服。", "  全部完成。"]
    assert step(6, final, still=1000) == 0, "not still yet"
    assert step(6, final) == 1 and woken == [job_id] * 2
    log = jobs.read(job_id, 0, True)[0]
    assert log.count("正在后台下载") == 1 and log.count("全部完成") == 1 and jobs.get(job_id)["state"] == "succeeded"
    assert step(7, final) == 0 and step(8, final, AGY_IDLE + " · tip") == 0 and len(woken) == 2

    codex = [*final, "• 已放后台", "  1 background terminal running · /ps to view · /stop to close"]
    long_ago = runner_mod.OWN_TASKS_SECONDS * 1000
    assert step(81, codex) == 0 and step(82, codex, still=long_ago) == 1
    assert step(83, codex[:-1]) == 1 and step(84, codex[:-1]) == 0, "codex doesn't carry on when its command ends: say so, once"
    assert jobs.read(job_id, 0, True)[0].rstrip().endswith(f"（{runner_mod.OWN_TASKS_ENDED}）")
    final = codex[:-1]

    assert step(9, [*final, "  开发服务器已启动。"], waiting, still=runner_mod.OWN_TASKS_SECONDS * 1000) == 1, "a server never ends"
    jobs.update(job_id, state="cancelled")
    assert step(10, [*final, "  别的内容。"]) == 0, "stopped on purpose"


def _output_of(monkeypatch, screen, anchor, echo):
    async def fake_request(method, path, params=None, **kw):
        want = int((params or {}).get("history") or 0)
        return {"rows": 4, "history_size": len(screen["past"]), "lines": screen["lines"], "alt_screen": screen.get("alt", False),
                "history": screen["past"][-want:] if want else []}

    monkeypatch.setattr(service_mod, "request", fake_request)
    return asyncio.run(runner_mod._output("t1", anchor, echo))


def test_output_starts_at_the_prompt_even_above_the_input_box(monkeypatch):
    """Codex pins its input box to the bottom and inserts the conversation above it."""
    footer = ["› Ask Codex to do anything", "  model · dir · 修登录"]
    lines = ["› 旧任务", "• 旧回复", "› 修登录", "• 修好了", *footer]
    assert _output_of(monkeypatch, {"past": [], "lines": lines}, 4, "修登录") == "\n".join(lines[2:])
    # 往上滚出去的部分也要，哪怕在当时的输入行之上
    text = _output_of(monkeypatch, {"past": ["header", "› 修登录", "• 一", "• 二"], "lines": ["• 三", "", *footer]}, 3, "修登录")
    assert text.startswith("› 修登录\n• 一\n• 二\n• 三")
    # 全屏界面里提示词翻没了：给整个画面，不能只剩状态栏
    full = _output_of(monkeypatch, {"past": [], "lines": ["• 很长的回复", "• 结论", *footer], "alt": True}, 2, "修登录")
    assert full.startswith("• 很长的回复")
    # 回显被折叠：照旧从输入行取
    assert _output_of(monkeypatch, {"past": [], "lines": ["a", "> [Pasted text #1]", "● 好了"]}, 1, "修登录").startswith("> [Pasted")


@pytest.mark.parametrize("meta, guarded", [
    ({"kind": "project"}, True), ({"kind": "ssh"}, True), ({"kind": "project", "coding": {"name": "fix"}}, True),
    ({"kind": "sandbox"}, False),
])
def test_only_admins_may_touch_an_open_host_terminal(monkeypatch, meta, guarded):
    """The admin opened it, but anyone in the group can speak next; "full" approval would not stop them."""
    from app.projects import access

    sent = []

    async def fake_request(method, path, **kw):
        sent.append((method, path))
        return {"id": "t1", "meta": {"session_id": "qq:g1", **meta}, "lines": ["$ "], "cursor": {"row": 0, "col": 2}}

    admin = {"value": False}
    monkeypatch.setattr(service_mod, "request", fake_request)
    monkeypatch.setattr(access, "is_superadmin", lambda ctx: admin["value"])
    ctx = SimpleNamespace(session_id="qq:g1", platform="qq", session_notes={})
    tool = tools_mod.TerminalTool()

    for action in ("send", "read", "wait", "resize", "close"):
        sent.clear()
        result = _run(tool, ctx, action=action, id="t1", text="rm -rf x\n" if action == "send" else "", cols=80, rows=24)
        if guarded:
            assert not result.success and "只有超管" in result.error and sent == [("GET", "/sessions/t1")], action
        else:
            assert "只有超管" not in str(result.error), action
    opened = _run(tool, ctx, action="open", coding="fix")
    assert not opened.success and "只有超管" in opened.error

    admin["value"] = True
    assert "只有超管" not in str(_run(tool, ctx, action="read", id="t1").error)
    ctx.is_subagent = True
    assert not guarded or "子代理" in _run(tool, ctx, action="read", id="t1").error


@live
def test_background_watch_drives_any_interactive_program(foxterm, project, monkeypatch, tmp_path):
    """terminal send/wait background=true：别的程序（不认识的忙碌提示、中途问问题、停下后自己又干了点）
    交给后台盯着，停下了才结束任务（宿主据此唤醒她），问进度看得到当前画面。"""
    from app.projects import background as bg


    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    monkeypatch.setattr(bg, "_store", jobs)
    monkeypatch.setattr(runner_mod, "PROGRESS_EVERY", 0)
    watch = sys.modules[tools_mod.__name__.rsplit(".", 1)[0] + ".watch"]
    (project.root / "slowtui").write_text("""#!/bin/bash
read -p '> ' line
for i in 1 2 3 4 5 6 7 8; do printf '\\r| Working %ss (Ctrl+X to stop)' $i; sleep 0.5; printf '\\r/ Working %ss (Ctrl+X to stop)' $i; sleep 0.5; done
printf '\\r\\e[K* DONE: %s\\n' "$line"
read -p 'Overwrite config? (y/n) ' answer
echo "* answered $answer"
sleep 4
echo "* also cleaned up the cache"
read -p '> ' line
""")
    (project.root / "slowtui").chmod(0o755)
    tool = tools_mod.TerminalTool()
    ctx = SimpleNamespace(session_id="webui:w1", platform="webui")

    async def until_done(job_id, seconds=40):
        for _ in range(seconds * 10):
            if jobs.get(job_id)["state"] != "running":
                return jobs.get(job_id)
            await asyncio.sleep(0.1)
        raise AssertionError(f"still running: {jobs.read(job_id, 0, True)[0]}")

    async def scenario():
        watch.register()
        try:
            opened = await tool.execute(session_ctx=ctx, action="open", command="./slowtui")
            assert opened.success, opened.error
            tid = opened.metadata["terminal_id"]
            started = await tool.execute(session_ctx=ctx, action="send", id=tid, text="build it", keys=["Enter"],
                                         background=True, busy=r"Ctrl\+X to stop", idle_ms=2000)
            assert started.success, started.error
            assert started.data["state"] == "running" and started.data["async_continuation"]["poll_tool"] == "background_job"
            job_id = started.data["job_id"]
            again = await tool.execute(session_ctx=ctx, action="send", id=tid, text="x", background=True)
            assert not again.success and "已经在后台盯着" in again.error
            seen = set()
            for _ in range(30):
                seen.add((jobs.get(job_id).get("meta") or {}).get("progress") or "")
                await asyncio.sleep(0.1)
            assert any("Working" in shown for shown in seen), "progress while it ran"
            done = await until_done(job_id)
            log = jobs.read(job_id, 0, True)[0]
            assert done["state"] == "succeeded" and "DONE: build it" in log and "Overwrite config? (y/n)" in log, log
            assert "画面停下来了" in log

            answered = await tool.execute(session_ctx=ctx, action="send", id=tid, text="y", keys=["Enter"],
                                          background=True, idle_ms=2000)
            job2 = answered.data["job_id"]
            await until_done(job2)
            assert "answered y" in jobs.read(job2, 0, True)[0]
            assert "also cleaned up" not in jobs.read(job2, 0, True)[0], "stopped before it carried on"
            await asyncio.sleep(7)
            assert await watch.follow_up() == 1
            assert "also cleaned up the cache" in jobs.read(job2, 0, True)[0]
            assert await watch.follow_up() == 0, "reported once"

            shell = await tool.execute(session_ctx=ctx, action="open")
            sid = shell.metadata["terminal_id"]
            ran = await tool.execute(session_ctx=ctx, action="send", id=sid, text="sleep 3; echo FIN-$((1+1)); (exit 4)\n",
                                     background=True)
            finished = await until_done(ran.data["job_id"])
            assert finished["exit_code"] == 4 and finished["state"] == "failed"
            assert "FIN-2" in jobs.read(ran.data["job_id"], 0, True)[0]
            await tool.execute(session_ctx=ctx, action="send", id=sid, text="sleep 2; echo READY-NOW; sleep 30\n", wait=False)
            waited = await tool.execute(session_ctx=ctx, action="wait", id=sid, wait_for="^READY-NOW", background=True)
            assert waited.success, waited.error
            found = await until_done(waited.data["job_id"])
            assert "要等的内容出现了" in jobs.read(found["job_id"], 0, True)[0]
            cancelled = await tool.execute(session_ctx=ctx, action="wait", id=sid, background=True)
            watch.cancel(jobs.get(cancelled.data["job_id"]))
            assert (await until_done(cancelled.data["job_id"]))["state"] == "cancelled"
            assert not jobs.get(cancelled.data["job_id"])["meta"].get("quiet_end"), "her cancel is reported"

            # 后台盯着的时候她自己又往里输入：不再盯，也不为这件事唤醒她
            watched = await tool.execute(session_ctx=ctx, action="wait", id=sid, background=True)
            await asyncio.sleep(0.3)
            await tool.execute(session_ctx=ctx, action="send", id=sid, keys=["C-c"])
            ended = jobs.get(watched.data["job_id"])
            assert ended["state"] == "cancelled" and ended["meta"]["quiet_end"]
            watched = await tool.execute(session_ctx=ctx, action="wait", id=sid, background=True)
            await tool.execute(session_ctx=ctx, action="close", id=sid)
            assert jobs.get(watched.data["job_id"])["meta"]["quiet_end"] == "终端被她关掉了"
        finally:
            watch.unregister()

    service_mod._client = None
    asyncio.run(scenario())


@live
def test_waiting_for_text_that_never_comes_returns_once_the_screen_stands_still(foxterm, project, monkeypatch, tmp_path):
    from app.projects import background as bg

    monkeypatch.setattr(tools_mod, "PATTERN_STALL_MS", 3000)
    monkeypatch.setattr(tools_mod, "PATTERN_CHUNK_SECONDS", 2)
    watch = sys.modules[tools_mod.__name__.rsplit(".", 1)[0] + ".watch"]
    monkeypatch.setattr(watch, "UNTIL_STALL_SECONDS", 3)
    jobs = bg.BackgroundJobs(tmp_path / "jobs")
    monkeypatch.setattr(bg, "_store", jobs)
    (project.root / "asker").write_text("#!/bin/bash\necho working; sleep 2; read -p 'Continue? (y/n) ' a\necho \"got $a\"\nsleep 60\n")
    (project.root / "asker").chmod(0o755)
    tool = tools_mod.TerminalTool()
    ctx = SimpleNamespace(session_id="webui:p1", platform="webui")

    async def scenario():
        watch.register()
        try:
            opened = await tool.execute(session_ctx=ctx, action="open", command="./asker")
            tid = opened.metadata["terminal_id"]
            started = time.time()
            waited = await tool.execute(session_ctx=ctx, action="wait", id=tid, wait_for="^exit 0", timeout=120)
            took = time.time() - started
            assert waited.success and "还没出现「^exit 0」" in waited.data and "Continue? (y/n)" in waited.data, waited.data
            assert 4 < took < 20, took
            found = await tool.execute(session_ctx=ctx, action="send", id=tid, text="y", keys=["Enter"],
                                       wait_for="^got y", timeout=30)
            assert "got y" in found.data and "还没出现" not in found.data
            bg_wait = await tool.execute(session_ctx=ctx, action="wait", id=tid, wait_for="^never", background=True)
            assert bg_wait.success, bg_wait.error
            for _ in range(200):
                if jobs.get(bg_wait.data["job_id"])["state"] != "running":
                    break
                await asyncio.sleep(0.1)
            assert "还没出现" in jobs.read(bg_wait.data["job_id"], 0, True)[0]

            # 在 shell 里跑的程序（等 shell 命令结束的方式盯）：她敲的命令里本来就有要等的字，不能当成等到了；
            # 停在问题上不像在忙，也要先回来
            shell = await tool.execute(session_ctx=ctx, action="open")
            sid = shell.metadata["terminal_id"]
            ran = await tool.execute(session_ctx=ctx, action="send", id=sid, text="./asker all\n", wait_for="all",
                                     background=True)
            assert ran.success, ran.error
            assert jobs.get(ran.data["job_id"])["meta"]["rules"]["command"] is True
            await asyncio.sleep(1.5)
            assert jobs.get(ran.data["job_id"])["state"] == "running", "the typed command line is not a match"
            for _ in range(250):
                if jobs.get(ran.data["job_id"])["state"] != "running":
                    break
                await asyncio.sleep(0.1)
            log = jobs.read(ran.data["job_id"], 0, True)[0]
            assert "Continue? (y/n)" in log and "还没出现" in log, log

            # 提示符以空格结尾（"$ "），光标停在空格后：等 "[$#] $" 前台后台都要等得到
            fresh = await tool.execute(session_ctx=ctx, action="open")
            assert fresh.success and "还在动" not in fresh.data, fresh.data
            fid = fresh.metadata["terminal_id"]
            fg = await tool.execute(session_ctx=ctx, action="send", id=fid, text="sleep 1; echo hi\n",
                                    wait_for=r"[$#] $", timeout=20)
            assert "出现了「[$#] $」" in fg.data and "hi" in fg.data, fg.data
            await tool.execute(session_ctx=ctx, action="send", id=fid, text="sleep 1; echo READY-FG\n", wait=False)
            waited_fg = await tool.execute(session_ctx=ctx, action="wait", id=fid, wait_for="^READY-FG", timeout=20)
            assert "出现了「^READY-FG」" in waited_fg.data, waited_fg.data
            bg_prompt = await tool.execute(session_ctx=ctx, action="send", id=fid, text="sleep 2; echo there\n",
                                           wait_for=r"[$#] $", background=True)
            await asyncio.sleep(1)
            assert jobs.get(bg_prompt.data["job_id"])["state"] == "running", "the old prompt line is not a match"
            for _ in range(100):
                if jobs.get(bg_prompt.data["job_id"])["state"] != "running":
                    break
                await asyncio.sleep(0.1)
            assert "要等的内容出现了" in jobs.read(bg_prompt.data["job_id"], 0, True)[0]
        finally:
            watch.unregister()

    service_mod._client = None
    asyncio.run(scenario())

"""Where a terminal runs and the argv that starts it there.

- SSH target: system ``ssh -tt`` with the target's key, ``cd`` into the directory, then a login
  shell (or the program, inside an interactive login bash so PATH from ~/.bashrc applies).
- Host project on Linux: the configured unix shell in the project directory.
- Host project inside WSL: ``wsl.exe -d <distro> --cd <dir> --exec bash -l``.
- Host project on Windows: PowerShell (configurable) in the project directory.
- Session without a project: ``docker exec`` into the session's sandbox container (see sandbox.py).
- Operator only (WebUI): the host machine itself, in the user's home directory.
"""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import TerminalConfig


class LocationError(ValueError):
    pass


@dataclass
class Place:
    kind: str                     # ssh / project / sandbox / host
    label: str                    # 给人看：SSH devbox、项目「foxran」、本机
    argv: List[str]
    cwd: str = ""                 # foxterm 进程的工作目录（本机路径）
    shell_kind: str = "bash"      # bash / powershell：提示模型这是什么 shell
    target: Any = None            # SshTarget
    workspace: Any = None
    env: Dict[str, str] = field(default_factory=dict)
    display_cwd: str = ""
    shell_program: str = ""       # 开的是 shell 时，shell 程序名（装提示符钩子用）；跑指定程序时为空
    extra: Dict[str, Any] = field(default_factory=dict)  # 额外写进终端 meta 的（沙盒：容器、标记）


def _is_windows() -> bool:
    return os.name == "nt"


def ssh_place(target_name: str, cwd: str, command: str, cfg: TerminalConfig) -> Place:
    from app.projects.ssh_targets import get_target, remote_cd, ssh_argv

    target = get_target(target_name)
    directory = cwd or target.cwd
    if command:
        # 交互式登录 bash 才会把 ~/.bashrc 里 nvm、conda 的 PATH 带上
        run = f"exec bash -lic {shlex.quote(command)}"
    else:
        run = "exec " + shlex.join(cfg.shell_unix)
    remote = f"{remote_cd(directory)} && {run}" if directory else run
    argv = ssh_argv(target, remote)
    # 分配远端伪终端；BatchMode 仍然开着，只用密钥不会卡在密码提示上
    argv.insert(1, "-tt")
    from app.runtime.paths import TMP_DIR

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    return Place(kind="ssh", label=target.label(), argv=argv, cwd=str(TMP_DIR), target=target,
                 display_cwd=directory or "~", shell_program="" if command else cfg.shell_unix[0])


def project_place(workspace: Any, cwd: str, command: str, cfg: TerminalConfig) -> Place:
    from app.projects import wsl

    if workspace.mode != "host":
        raise LocationError("交互终端只支持宿主机模式的项目和 SSH 目标；沙盒项目请用 run_command。")
    label = f"项目「{workspace.project.name}」"
    location = wsl.wsl_location(workspace.root)
    if location is not None:
        linux_dir = location.linux_path
        if cwd:
            linux = wsl.linux_path_of(location, cwd) if cwd.startswith("/") else None
            linux_dir = linux or f"{location.linux_path.rstrip('/')}/{cwd.strip('/')}"
        tail = ["bash", "-lic", command] if command else list(cfg.shell_unix)
        argv = ["wsl.exe", "-d", location.distro, "--cd", linux_dir, "--exec", *tail]
        return Place(kind="project", label=label, argv=argv, cwd=str(Path.home()), workspace=workspace,
                     display_cwd=linux_dir, shell_program="" if command else cfg.shell_unix[0])
    directory = workspace.resolve(cwd) if cwd else workspace.root
    if not Path(directory).is_dir():
        raise LocationError(f"目录不存在：{cwd}")
    if _is_windows():
        shell = list(cfg.shell_windows)
        argv = [*shell, "-Command", command] if command else shell
        kind = "powershell" if "powershell" in shell[0].lower() or "pwsh" in shell[0].lower() else "cmd"
    else:
        argv = ["bash", "-lc", command] if command else list(cfg.shell_unix)
        kind = "bash"
    return Place(kind="project", label=label, argv=argv, cwd=str(directory), shell_kind=kind,
                 workspace=workspace, display_cwd=str(directory), shell_program="" if command else argv[0])


def host_place(cwd: str, command: str, cfg: TerminalConfig) -> Place:
    """The host machine itself; only the operator opens these from the WebUI."""
    directory = Path(cwd).expanduser() if cwd else Path.home()
    if not directory.is_dir():
        raise LocationError(f"目录不存在：{directory}")
    if _is_windows():
        shell = list(cfg.shell_windows)
        argv = [*shell, "-Command", command] if command else shell
        kind = "powershell"
    else:
        argv = ["bash", "-lc", command] if command else list(cfg.shell_unix)
        kind = "bash"
    return Place(kind="host", label="本机", argv=argv, cwd=str(directory), shell_kind=kind, display_cwd=str(directory),
                 shell_program="" if command else argv[0])


def available_places() -> List[Dict[str, Any]]:
    """What the WebUI can open: the host, host-mode projects and SSH targets."""
    from app.projects.ssh_targets import list_targets
    from app.projects.store import get_project_store

    items: List[Dict[str, Any]] = [{"kind": "host", "name": "", "label": "本机"}]
    try:
        for project in get_project_store().list_projects():
            if project.mode == "host":
                items.append({"kind": "project", "name": project.project_id, "label": f"项目「{project.name}」",
                              "path": project.root_path})
    except Exception:
        pass
    try:
        for target in list_targets():
            items.append({"kind": "ssh", "name": target.name, "label": target.label(), "path": target.cwd or "~"})
    except Exception:
        pass
    return items


def operator_place(kind: str, name: str, cwd: str, command: str, cfg: TerminalConfig) -> Place:
    if kind == "ssh":
        return ssh_place(name, cwd, command, cfg)
    if kind == "project":
        from app.projects.store import get_project_store
        from app.projects.workspace import Workspace

        project = get_project_store().get_project(name)
        if project is None:
            raise LocationError(f"没有项目 {name}")
        workspace = Workspace(session_id="", root=project.root.resolve(), session_dir=Path("."), project=project,
                              approval="full")
        return project_place(workspace, cwd, command, cfg)
    return host_place(cwd, command, cfg)


def describe_argv(argv: List[str]) -> Optional[str]:
    try:
        return shlex.join(argv)
    except Exception:
        return " ".join(argv)

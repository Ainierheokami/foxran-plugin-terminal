"""``config/terminal.yaml``: sizes, limits, approval and shells."""

from __future__ import annotations

from pathlib import Path
from typing import List, Literal

from pydantic import BaseModel, Field

from app.logger import setup_logger

logger = setup_logger(__name__)

PLUGIN_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = PLUGIN_DIR / "config_template.yaml"


def _config_path() -> Path:
    from app.runtime.paths import CONFIG_DIR

    return CONFIG_DIR / "terminal.yaml"


class CustomKey(BaseModel):
    label: str = Field(..., min_length=1, max_length=12)
    keys: str = Field(..., min_length=1, max_length=200)


MAX_CUSTOM_KEYS = 40


class TerminalConfig(BaseModel):
    cols: int = Field(120, description="新开终端的列数")
    rows: int = Field(36, description="新开终端的行数")
    scrollback: int = Field(5000, description="每个终端保留的滚动历史行数")
    max_terminals_per_session: int = Field(4, description="每个会话最多同时开几个终端")
    idle_close_minutes: int = Field(120, description="多少分钟没有输入也没有输出就自动关掉，0 为不自动关")
    wait_idle_ms: int = Field(1500, description="发送后默认等画面多少毫秒不变算停下来")
    max_wait_seconds: int = Field(300, description="一次等待最长多少秒")
    command_idle_seconds: int = Field(8, description="等 shell 命令结束时，画面多少秒不变就先回来（命令可能在等输入）")
    shell_integration: bool = Field(True, description="开 shell 时装提示符钩子，用来准确知道命令什么时候结束、退出码是多少")
    approval: Literal["open", "each_line"] = Field(
        "open", description="open：开终端时审批一次（逐项确认模式下每条提交的输入都审批）；each_line：每次提交输入都按命令审批")
    shell_windows: List[str] = Field(default_factory=lambda: ["powershell.exe", "-NoLogo"],
                                     description="Windows 宿主机项目用的 shell")
    shell_unix: List[str] = Field(default_factory=lambda: ["bash", "-l"],
                                  description="Linux / WSL 项目和 SSH 目标用的 shell")
    coding_interactive: bool = Field(
        True, description="编程工具（coding_agent 的 Claude Code / Codex / agy）优先在交互终端里用它自己的界面跑；关掉则照旧非交互后台运行")
    coding_settle_seconds: int = Field(5, description="交互终端里的编程工具画面多少秒不变（且没有在工作的提示）算这一轮做完")
    custom_keys: List[CustomKey] = Field(default_factory=list,
                                         description="网页终端按键栏里自己加的按键/组合键（在按键栏上用＋添加）")


RANGES = {
    "cols": (40, 400),
    "rows": (10, 150),
    "scrollback": (100, 100000),
    "max_terminals_per_session": (1, 20),
    "idle_close_minutes": (0, 7 * 24 * 60),
    "wait_idle_ms": (200, 60000),
    "max_wait_seconds": (5, 600),
    "command_idle_seconds": (2, 600),
    "coding_settle_seconds": (2, 120),
}


def load_config() -> TerminalConfig:
    from app.utils.yaml_utils import load_yaml_file

    path = _config_path()
    if not path.exists():
        return TerminalConfig()
    try:
        data = load_yaml_file(path) or {}
        return TerminalConfig(**{k: v for k, v in data.items() if k in TerminalConfig.model_fields})
    except Exception as exc:
        logger.warning("读取 %s 失败，用默认值: %s", path, exc)
        return TerminalConfig()


def validate(raw: dict) -> TerminalConfig:
    unknown = sorted(set(raw) - set(TerminalConfig.model_fields))
    if unknown:
        raise ValueError(f"未知配置项: {', '.join(unknown)}")
    cfg = TerminalConfig(**raw)
    problems = [f"{name} 应在 {low}~{high} 之间" for name, (low, high) in RANGES.items()
                if not low <= getattr(cfg, name) <= high]
    if not cfg.shell_windows or not cfg.shell_unix:
        problems.append("shell 不能为空")
    if len(cfg.custom_keys) > MAX_CUSTOM_KEYS:
        problems.append(f"自定义按键最多 {MAX_CUSTOM_KEYS} 个")
    if problems:
        raise ValueError("；".join(problems))
    return cfg


def save_config(cfg: TerminalConfig) -> None:
    from app.utils.yaml_utils import dump_yaml_preserving_comments

    path = _config_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TEMPLATE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    dump_yaml_preserving_comments(path, cfg.model_dump())

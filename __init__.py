"""交互终端：真实伪终端 + 完整终端模拟，agent 用 terminal 工具操作，操作员在 WebUI 实时看、接管。

终端跑在 foxterm 里（Rust，``native/``，预编译在 ``bin/``），由宿主作为 ``runtime.services.foxterm``
托管：第一次用到时启动，宿主关闭或插件停用时停掉（开着的终端随之结束）。
"""

from app.logger import setup_logger

from .backend.api import router
from .backend import runner, watch
from .backend.coding import start_sweeper, stop_sweeper
from .backend.service import close_client, ensure_token
from .backend.tools import TOOLS, close_session_terminals

logger = setup_logger(__name__)

register_tool_classes = list(TOOLS)
HOOK_NAME = "terminal"


async def startup() -> None:
    ensure_token()
    # 终端里交互地接着的编程对话：终端结束后把锁放开
    start_sweeper()
    # coding_agent 的每一轮可以改在终端里用工具自己的界面跑（设置里可关）
    runner.register()
    # terminal send/wait background=true：后台盯着画面，停下了唤醒会话
    watch.register()
    # 会话被删除时先关掉它的终端，免得 shell 占着会话目录删不掉
    try:
        from app.runtime.session_resources import register_release_hook
    except ImportError:  # 宿主早于 4.13.3
        pass
    else:
        register_release_hook(HOOK_NAME, close_session_terminals)
    logger.info("交互终端插件已启动")


async def shutdown() -> None:
    try:
        from app.runtime.session_resources import unregister_release_hook
    except ImportError:
        pass
    else:
        unregister_release_hook(HOOK_NAME)
    runner.unregister()
    watch.unregister()
    stop_sweeper()
    await close_client()


__all__ = ["register_tool_classes", "router", "startup", "shutdown"]

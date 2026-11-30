"""Talking to foxterm, the terminal process the host runs from ``runtime.services.foxterm``.

The service listens on 127.0.0.1 only; every request also carries a token the plugin writes
into its data directory (``launch.py`` hands it to foxterm), so other local users cannot
drive the terminals.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx

from app.logger import setup_logger

logger = setup_logger(__name__)

SERVICE = "foxterm"
# 和 bin/ 里预编译的 foxterm 版本一致（native/Cargo.toml）
FOXTERM_VERSION = "1.1.0"
_client: Optional[httpx.AsyncClient] = None
_version_checked = False


class TerminalServiceError(RuntimeError):
    """foxterm refused or could not be reached; the message is user-facing."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def extension() -> Tuple[str, str]:
    from app.extensions.lifecycle import extension_of_module

    found = extension_of_module(__name__)
    return found or ("tool", "terminal")


def token_path() -> Path:
    from app.extensions import envs

    return envs.data_dir(*extension()) / "token"


def ensure_token() -> str:
    path = token_path()
    try:
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(24)
    path.write_text(value, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return value


def is_running() -> bool:
    from app.extensions.services import services_status

    return any(item.get("service") == SERVICE and item.get("running") for item in services_status(*extension()))


async def base_url() -> str:
    from app.extensions.services import ServiceError, service_url

    ensure_token()
    try:
        url = await service_url(*extension(), SERVICE)
    except ServiceError as exc:
        raise TerminalServiceError(f"终端服务起不来：{exc}") from exc
    if not _version_checked:
        url = await _check_version(url)
    return url


async def _check_version(url: str) -> str:
    """A foxterm kept from before a plugin update may be older: replace it when no terminal is open."""
    global _version_checked
    from app.extensions.services import ServiceError, restart_service

    try:
        running = (await _http().get(url + "/health", timeout=5)).json().get("version")
        if running == FOXTERM_VERSION:
            _version_checked = True
            return url
        sessions = (await _http().get(url + "/sessions", headers=headers(), timeout=5)).json().get("sessions") or []
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("检查 foxterm 版本失败: %s", exc)
        return url
    _version_checked = True
    live = [s for s in sessions if not s.get("exited")]
    if live:
        logger.warning("终端服务是旧版 foxterm %s（插件带的是 %s），还有 %d 个终端开着，先不换；都关掉后重启宿主或停用再启用插件即可换新",
                       running, FOXTERM_VERSION, len(live))
        return url
    logger.info("终端服务是旧版 foxterm %s，换成 %s", running, FOXTERM_VERSION)
    try:
        return await restart_service(*extension(), SERVICE)
    except ServiceError as exc:
        raise TerminalServiceError(f"终端服务起不来：{exc}") from exc


def headers() -> Dict[str, str]:
    return {"x-foxterm-token": ensure_token()}


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0), trust_env=False)
    return _client


async def request(method: str, path: str, *, json: Any = None, params: Any = None, timeout: float = 30.0) -> Any:
    url = await base_url()
    try:
        response = await _http().request(method, url + path, json=json, params=params, headers=headers(), timeout=timeout)
    except httpx.HTTPError as exc:
        raise TerminalServiceError(f"连不上终端服务：{exc}") from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code >= 400:
        message = data.get("error") if isinstance(data, dict) else ""
        raise TerminalServiceError(message or f"终端服务返回 {response.status_code}", response.status_code)
    return data


async def ws_url(terminal_id: str) -> str:
    return (await base_url()).replace("http://", "ws://", 1) + f"/sessions/{terminal_id}/ws"


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None

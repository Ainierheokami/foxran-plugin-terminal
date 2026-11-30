"""WebUI endpoints: list/open/close terminals, take over, settings, and the live view socket.

The browser never reaches foxterm directly: ``/api/v1/plugins/terminal/sessions/{id}/ws``
checks the WebUI's ws-token (sent as the ``foxran.wst.<token>`` subprotocol, like the chat
socket) and relays frames both ways.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, WebSocket
from pydantic import BaseModel, ValidationError

from app.api.endpoints.auth import require_auth
from app.logger import setup_logger

from . import service
from .config import RANGES, TerminalConfig, load_config, save_config, validate
from .locations import LocationError, available_places, describe_argv, operator_place

logger = setup_logger(__name__)

PREFIX = "/api/v1/plugins/terminal"
router = APIRouter()
OPERATOR = "WebUI"


def _http_error(exc: Exception) -> HTTPException:
    status = getattr(exc, "status", 0) or 400
    return HTTPException(status_code=404 if status == 404 else 400, detail=str(exc))


@router.get(f"{PREFIX}/sessions", dependencies=[Depends(require_auth)])
async def list_sessions() -> Dict[str, Any]:
    if not service.is_running():
        return {"running": False, "sessions": []}
    try:
        data = await service.request("GET", "/sessions")
    except service.TerminalServiceError as exc:
        raise _http_error(exc)
    return {"running": True, "sessions": data.get("sessions") or []}


@router.get(f"{PREFIX}/places", dependencies=[Depends(require_auth)])
async def places() -> Dict[str, Any]:
    return {"places": available_places()}


class OpenRequest(BaseModel):
    kind: str = "host"          # host / project / ssh
    name: str = ""              # 项目 ID 或 SSH 目标名
    cwd: str = ""
    command: str = ""
    title: str = ""
    session_id: str = ""        # 交给哪个会话的 agent 使用（可空）
    coding_session_id: str = ""  # 在终端里交互地接着某个会话的编程对话（任务面板“在网页终端打开”）
    coding_name: str = ""
    cols: Optional[int] = None
    rows: Optional[int] = None


@router.post(f"{PREFIX}/sessions", dependencies=[Depends(require_auth)])
async def open_session(body: OpenRequest) -> Dict[str, Any]:
    cfg = load_config()
    if body.coding_name:
        return await _open_coding(body, cfg)
    try:
        place = operator_place(body.kind, body.name, body.cwd, body.command, cfg)
    except (LocationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    meta = {
        "session_id": body.session_id.strip(),
        "opened_by": "operator",
        "name": body.title.strip()[:40],
        "place": place.label,
        "kind": place.kind,
        "target": body.name if body.kind == "ssh" else "",
        "shell": place.shell_kind if not body.command else body.command.split()[0],
        "command": body.command,
        "cwd": place.display_cwd,
    }
    try:
        info = await service.request("POST", "/sessions", json={
            "argv": place.argv, "cwd": place.cwd, "env": place.env,
            "cols": body.cols or cfg.cols, "rows": body.rows or cfg.rows,
            "scrollback": cfg.scrollback, "idle_close_secs": cfg.idle_close_minutes * 60, "meta": meta,
        })
    except service.TerminalServiceError as exc:
        raise _http_error(exc)
    logger.info("[终端] 操作员打开 %s：%s", info.get("id"), describe_argv(place.argv))
    if place.shell_program:
        from .tools import prepare_shell

        try:
            screen = await service.request("POST", f"/sessions/{info['id']}/wait", timeout=40,
                                           json={"idle_ms": max(cfg.wait_idle_ms, 1000), "timeout_ms": 20000})
            info, _ = await prepare_shell(info, screen, place.shell_program, cfg)
        except service.TerminalServiceError as exc:
            logger.warning("[终端] %s 准备 shell 失败: %s", info.get("id"), exc)
    return info


async def _open_coding(body: OpenRequest, cfg: TerminalConfig) -> Dict[str, Any]:
    """The operator continues an agent's coding conversation in the web terminal, holding the keyboard."""
    from . import coding

    session_id = body.coding_session_id.strip()
    try:
        live = await coding.live_terminal(session_id, body.coding_name)
    except service.TerminalServiceError as exc:
        raise _http_error(exc)
    if live is not None:
        # 这段对话已经在终端里跑着（agent 的交互模式）：直接看那个终端，要接管键盘在终端页点接管
        return live
    try:
        place, conversation = coding.coding_place(session_id, body.coding_name, cfg)
    except (LocationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    meta = {
        "session_id": session_id, "opened_by": "operator", "name": body.title.strip()[:40] or body.coding_name,
        "place": place.label, "kind": place.kind, "target": str(conversation.get("target") or ""),
        "shell": place.shell_kind, "command": describe_argv(place.argv), "cwd": place.display_cwd,
        "coding": {"session_id": session_id, "name": body.coding_name}, "held_by": OPERATOR,
    }
    try:
        info = await service.request("POST", "/sessions", json={
            "argv": place.argv, "cwd": place.cwd, "env": place.env,
            "cols": body.cols or cfg.cols, "rows": body.rows or cfg.rows,
            "scrollback": cfg.scrollback, "idle_close_secs": cfg.idle_close_minutes * 60, "meta": meta,
        })
    except service.TerminalServiceError as exc:
        raise _http_error(exc)
    coding.hold(session_id, body.coding_name, info["id"])
    logger.info("[终端] 操作员在终端 %s 接着编程对话「%s」：%s", info.get("id"), body.coding_name, describe_argv(place.argv))
    return info


@router.delete(f"{PREFIX}/sessions/{{terminal_id}}", dependencies=[Depends(require_auth)])
async def close_session(terminal_id: str) -> Dict[str, Any]:
    from . import coding

    try:
        info = await service.request("GET", f"/sessions/{terminal_id}")
        result = await service.request("DELETE", f"/sessions/{terminal_id}")
    except service.TerminalServiceError as exc:
        raise _http_error(exc)
    coding.release_for(info)
    return result


class MetaUpdate(BaseModel):
    held: Optional[bool] = None
    session_id: Optional[str] = None
    title: Optional[str] = None


@router.post(f"{PREFIX}/sessions/{{terminal_id}}/meta", dependencies=[Depends(require_auth)])
async def update_meta(terminal_id: str, body: MetaUpdate) -> Dict[str, Any]:
    patch: Dict[str, Any] = {}
    if body.held is not None:
        patch["held_by"] = OPERATOR if body.held else None
    if body.session_id is not None:
        patch["session_id"] = body.session_id.strip()
    if body.title is not None:
        patch["name"] = body.title.strip()[:40]
    try:
        return await service.request("PATCH", f"/sessions/{terminal_id}/meta", json=patch)
    except service.TerminalServiceError as exc:
        raise _http_error(exc)


# --- settings ------------------------------------------------------------------------------------

class ConfigUpdate(BaseModel):
    config: Dict[str, Any]


def _config_payload(cfg: TerminalConfig) -> Dict[str, Any]:
    return {
        "config": cfg.model_dump(),
        "defaults": TerminalConfig().model_dump(),
        "descriptions": {name: field.description or "" for name, field in TerminalConfig.model_fields.items()},
        "ranges": {name: list(bounds) for name, bounds in RANGES.items()},
        "file_name": "terminal.yaml",
        "service_running": service.is_running(),
    }


@router.get(f"{PREFIX}/config", dependencies=[Depends(require_auth)])
async def get_config() -> Dict[str, Any]:
    return _config_payload(load_config())


@router.post(f"{PREFIX}/config", dependencies=[Depends(require_auth)])
async def put_config(body: ConfigUpdate) -> Dict[str, Any]:
    try:
        cfg = validate(body.config)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise HTTPException(status_code=400, detail=f"{'.'.join(str(p) for p in first.get('loc', ()))}: {first.get('msg', '无效')}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    save_config(cfg)
    return _config_payload(cfg)


class KeysUpdate(BaseModel):
    keys: list


@router.get(f"{PREFIX}/keys", dependencies=[Depends(require_auth)])
async def get_keys() -> Dict[str, Any]:
    return {"keys": [k.model_dump() for k in load_config().custom_keys]}


@router.post(f"{PREFIX}/keys", dependencies=[Depends(require_auth)])
async def put_keys(body: KeysUpdate) -> Dict[str, Any]:
    """The key bar's own combos; saved in terminal.yaml so every device sees the same ones."""
    raw = load_config().model_dump()
    raw["custom_keys"] = body.keys
    try:
        cfg = validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise HTTPException(status_code=400, detail=f"{'.'.join(str(p) for p in first.get('loc', ()))}: {first.get('msg', '无效')}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    save_config(cfg)
    return {"keys": [k.model_dump() for k in cfg.custom_keys]}


# --- live view -----------------------------------------------------------------------------------

def _ws_credential(websocket: WebSocket) -> tuple[Optional[str], Optional[str]]:
    """(credential, subprotocol to echo). The WebUI sends ``foxran.wst.<base64url ws-token>``."""
    for part in (p.strip() for p in (websocket.headers.get("sec-websocket-protocol") or "").split(",")):
        if part.startswith("foxran.wst.") and len(part) > len("foxran.wst."):
            encoded = part[len("foxran.wst."):]
            try:
                padded = encoded + "=" * (-len(encoded) % 4)
                return "ws:" + base64.urlsafe_b64decode(padded).decode("utf-8"), part
            except Exception:
                return "ws:" + encoded, part
    return None, None


def _authorized(websocket: WebSocket, credential: Optional[str]) -> bool:
    from app.api.auth_guard import get_auth_guard
    from app.api.endpoints.auth import check_credential, verify_ws_token

    guard = get_auth_guard()
    ip = websocket.client.host if websocket.client else ""
    if guard.retry_after(ip):
        return False
    if not credential:
        return False
    ok = verify_ws_token(credential[3:]) if credential.startswith("ws:") else check_credential(credential)
    if not ok:
        guard.record_failure(ip, hashlib.sha256(credential.encode("utf-8", "replace")).hexdigest()[:32], PREFIX + "/ws")
    return ok


@router.websocket(f"{PREFIX}/sessions/{{terminal_id}}/ws")
async def live_view(websocket: WebSocket, terminal_id: str) -> None:
    import websockets

    credential, subprotocol = _ws_credential(websocket)
    if not _authorized(websocket, credential):
        await websocket.close(code=4401)
        return
    try:
        url = await service.ws_url(terminal_id)
        upstream = await websockets.connect(url, additional_headers=service.headers(), max_size=None,
                                            open_timeout=10, ping_interval=None)
    except Exception as exc:
        await websocket.accept(subprotocol=subprotocol)
        await websocket.send_json({"type": "error", "error": f"连不上终端 {terminal_id}：{exc}"})
        await websocket.close(code=4404)
        return
    await websocket.accept(subprotocol=subprotocol)

    async def downstream() -> None:
        async for frame in upstream:
            if isinstance(frame, bytes):
                await websocket.send_bytes(frame)
            else:
                await websocket.send_text(frame)

    async def upstream_pump() -> None:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            if message.get("text") is not None:
                await upstream.send(message["text"])

    tasks = [asyncio.create_task(downstream()), asyncio.create_task(upstream_pump())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await upstream.close()
        try:
            await websocket.close()
        except Exception:
            pass

"""控制台账号：登录、退出、首次改密。"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import defaultdict
from threading import Lock

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...adapters import admin_auth
from ..app_auth import require_token

_LOGIN_WINDOW = 15 * 60
_LOGIN_MAX = 5
_MAX_TRACKED_IPS = 2000
_attempts: dict[str, list[float]] = defaultdict(list)
_attempts_lock = Lock()
_login_semaphore = asyncio.Semaphore(4)

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_trusted_admin_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.is_loopback or addr in _TAILSCALE_NET


class LoginBody(BaseModel):
    username: str
    password: str = Field(default="")


class PasswordBody(BaseModel):
    current_password: str
    new_password: str
    new_password_again: str
    username: str | None = None


class UsernameBody(BaseModel):
    current_password: str
    username: str


_GLOBAL_LOGIN_WINDOW = 10 * 60
_GLOBAL_LOGIN_MAX = 10
_global_attempts: list[float] = []


def _check_global_blocked() -> bool:
    now = time.monotonic()
    global _global_attempts
    with _attempts_lock:
        _global_attempts = [item for item in _global_attempts if now - item < _GLOBAL_LOGIN_WINDOW]
        return len(_global_attempts) >= _GLOBAL_LOGIN_MAX


def _record_global_fail() -> None:
    with _attempts_lock:
        _global_attempts.append(time.monotonic())


def _clear_global_fails() -> None:
    global _global_attempts
    with _attempts_lock:
        _global_attempts.clear()


def reset_login_attempts() -> None:
    """供单测重置登录限流状态。"""
    global _global_attempts
    with _attempts_lock:
        _attempts.clear()
        _global_attempts.clear()


def _prune_attempts_locked(now: float) -> None:
    for tracked_ip in list(_attempts):
        stamps = [item for item in _attempts[tracked_ip] if now - item < _LOGIN_WINDOW]
        if stamps:
            _attempts[tracked_ip] = stamps
        else:
            _attempts.pop(tracked_ip, None)
    while len(_attempts) > _MAX_TRACKED_IPS:
        oldest_ip = min(_attempts, key=lambda key: _attempts[key][-1])
        _attempts.pop(oldest_ip, None)


def _too_many(ip: str) -> bool:
    now = time.monotonic()
    with _attempts_lock:
        stamps = [item for item in _attempts.get(ip, ()) if now - item < _LOGIN_WINDOW]
        if stamps:
            _attempts[ip] = stamps
        else:
            _attempts.pop(ip, None)
        return len(stamps) >= _LOGIN_MAX


def _record_fail(ip: str) -> None:
    now = time.monotonic()
    with _attempts_lock:
        _attempts[ip].append(now)
        if len(_attempts) > _MAX_TRACKED_IPS:
            _prune_attempts_locked(now)


def _clear_fails(ip: str) -> None:
    with _attempts_lock:
        _attempts.pop(ip, None)


def register(app: FastAPI) -> None:
    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> dict:
        row = await admin_auth.owner_row()
        session = await admin_auth.load_session(admin_auth.cookie_from(request))
        return {
            "owner_exists": row is not None,
            "authenticated": session is not None,
            "username": session.username if session else None,
            "must_change_password": bool(session.must_change_password) if session else False,
        }

    @app.post("/api/auth/login")
    async def login(payload: LoginBody, request: Request) -> JSONResponse:
        ip = admin_auth.client_ip(request) or "unknown"
        async with _login_semaphore:
            if not _is_trusted_admin_ip(ip) and _check_global_blocked():
                raise HTTPException(status_code=429, detail="登录失败次数过多，接口已锁定，请稍后再试")
            if _too_many(ip):
                raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")
            username = await admin_auth.verify_login(payload.username, payload.password)
            if username is None:
                _record_fail(ip)
                if not _is_trusted_admin_ip(ip):
                    _record_global_fail()
                raise HTTPException(status_code=401, detail="用户名或密码不正确")
            _clear_fails(ip)
            _clear_global_fails()
        raw = await admin_auth.issue_session(username, request)
        session = await admin_auth.load_session(raw)
        body = JSONResponse({
            "ok": True,
            "username": username,
            "must_change_password": bool(session and session.must_change_password),
        })
        admin_auth.attach_session_cookie(body, raw, request)
        return body

    @app.post("/api/auth/logout")
    async def logout(request: Request) -> JSONResponse:
        await admin_auth.revoke_session(admin_auth.cookie_from(request))
        body = JSONResponse({"ok": True})
        admin_auth.clear_session_cookie(body)
        return body

    @app.get("/api/auth/me", dependencies=[Depends(require_token)])
    async def me(request: Request) -> dict:
        return {"username": getattr(request.state, "admin_username", "")}

    @app.post("/api/auth/password", dependencies=[Depends(require_token)])
    async def password(payload: PasswordBody, request: Request) -> JSONResponse:
        if payload.new_password != payload.new_password_again:
            raise HTTPException(status_code=400, detail="两次密码不一致")
        try:
            name = await admin_auth.change_password(
                payload.current_password,
                payload.new_password,
                payload.username,
            )
        except FileNotFoundError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except PermissionError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        raw = await admin_auth.issue_session(name, request)
        body = JSONResponse({"ok": True, "must_change_password": False, "username": name})
        admin_auth.attach_session_cookie(body, raw, request)
        return body

    @app.post("/api/auth/username", dependencies=[Depends(require_token)])
    async def username(payload: UsernameBody, request: Request) -> dict:
        try:
            name = await admin_auth.change_username(payload.current_password, payload.username)
        except FileNotFoundError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except PermissionError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        request.state.admin_username = name
        return {"ok": True, "username": name}

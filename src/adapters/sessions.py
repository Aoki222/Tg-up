"""Telegram session 池。

sessions/ 下每个 *.session 对应一个 worker，文件名（不含后缀）即 worker 名。
本模块只负责连上/断开 Client，不创建 UploadWorker（那是 application 的事）。

断线或连不上：最多试 5 次，等待 1→2→4→8→16 秒，上限 30 秒；5 次仍失败再等 30 秒开新一轮。
try_connect 不 sleep，避免卡住 Application 的 session 锁。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from pathlib import Path

from telethon import TelegramClient

from ..domain.telegram_credentials import credentials_ready
from ..logger import get_logger
from .session_login import parse_proxy

logger = get_logger(__name__)

RECONNECT_MAX_ATTEMPTS = 5
RECONNECT_MAX_WAIT = 30.0


def list_session_files(session_dir: Path) -> dict[str, Path]:
    """扫描 sessions/*.session；stem 即 worker 名。

    返回值去掉 .session 后缀：Telethon 自己会再拼回去。
    """
    session_dir.mkdir(parents=True, exist_ok=True)
    return {
        path.stem: path.with_suffix("")
        for path in sorted(session_dir.glob("*.session"))
        if not path.stem.startswith("_tmp_")
    }


def reconnect_wait_seconds(attempt: int) -> float:
    """第 attempt 次失败后的等待。attempt 从 1 计。"""
    if attempt >= RECONNECT_MAX_ATTEMPTS:
        return RECONNECT_MAX_WAIT
    return min(RECONNECT_MAX_WAIT, float(2 ** (attempt - 1)))


@dataclass
class ReconnectStatus:
    attempt: int = 0
    next_at: float = 0.0
    error: str = ""
    auth_failed: bool = False

    def snapshot(self) -> dict:
        wait = max(0.0, self.next_at - time.monotonic())
        reconnecting = (not self.auth_failed) and (self.attempt > 0 or bool(self.error))
        return {
            "reconnecting": reconnecting,
            "reconnect_attempt": self.attempt,
            "reconnect_max": RECONNECT_MAX_ATTEMPTS,
            "reconnect_wait_seconds": round(wait, 1),
            "reconnect_error": self.error,
        }


class SessionPool:
    """按 sessions/ 目录动态持有已连接的 TelegramClient。"""

    def __init__(self, session_dir: Path, api_id: int, api_hash: str, proxy_url: str | None = None):
        self.session_dir = session_dir
        self.proxy = parse_proxy(proxy_url)
        self.api_id = int(api_id)
        self.api_hash = (api_hash or "").strip()
        self.clients: dict[str, TelegramClient] = {}
        self.usernames: dict[str, str | None] = {}
        # user 或 bot。管理群和话题时只使用 user。
        self.kinds: dict[str, str] = {}
        self.reconnect: dict[str, ReconnectStatus] = {}
        self._name_locks: dict[str, asyncio.Lock] = {}
        self._dict_lock = asyncio.Lock()
        # 凭据更换后，旧 session 授权失败只提示一次，避免两秒循环刷屏。
        self._sessions_need_relogin = False

    @property
    def configured(self) -> bool:
        return credentials_ready(self.api_id, self.api_hash)

    def classify_credentials(self, api_id: int, api_hash: str) -> str:
        """same：值没变。activated：从空变成可用。replaced：原来可用的凭据变了。"""
        new_id = int(api_id)
        new_hash = (api_hash or "").strip()
        if new_id == self.api_id and new_hash == self.api_hash:
            return "same"
        if not self.configured and credentials_ready(new_id, new_hash):
            return "activated"
        return "replaced"

    async def replace_credentials(self, api_id: int, api_hash: str) -> str:
        """换上新凭据。值相同则不断开。真正换了 API 时断开已有客户端，不删 session 文件。"""
        outcome = self.classify_credentials(api_id, api_hash)
        if outcome == "same":
            return outcome
        self.api_id = int(api_id)
        self.api_hash = (api_hash or "").strip()
        if outcome == "replaced":
            self._sessions_need_relogin = True
            await self.disconnect_all()
            self.reconnect.clear()
        return outcome

    def list_files(self) -> dict[str, Path]:
        """返回当前磁盘 session 快照，供 Application 对比并增删 Worker。"""
        return list_session_files(self.session_dir)

    def any_client(self) -> TelegramClient | None:
        """给话题创建用：哪个账号在线都行。全部断线或池空时返回 None。"""
        for name, client in self.clients.items():
            if client.is_connected() and not self.is_reconnecting(name):
                return client
        return None

    def reconnect_snapshot(self, name: str) -> dict:
        """返回指定 Worker 的重连状态，供 API 看板展示。"""
        status = self.reconnect.get(name)
        if status is None:
            return ReconnectStatus().snapshot()
        return status.snapshot()

    def is_reconnecting(self, name: str) -> bool:
        """判断 Worker 是否暂时不能接单，包括退避等待和客户端断开。"""
        status = self.reconnect.get(name)
        if status is None or status.auth_failed:
            return False
        if status.attempt > 0 or status.error:
            return True
        client = self.clients.get(name)
        return client is not None and not client.is_connected()

    def can_retry_now(self, name: str) -> bool:
        """判断指定 Worker 是否已经到达下一次重连时间点。"""
        status = self.reconnect.get(name)
        if status is None or status.auth_failed:
            return True
        return time.monotonic() >= status.next_at

    def mark_disconnected(self, name: str, error: str) -> None:
        """记录上传层发现的断线，启动指数退避重连。"""
        status = self.reconnect.setdefault(name, ReconnectStatus())
        if status.auth_failed:
            return
        if status.attempt <= 0:
            status.attempt = 1
            status.next_at = time.monotonic()
        status.error = error[:300]

    async def ensure_client(self, name: str, session_path: Path) -> TelegramClient | None:
        """已在池里且已连接则复用。未到重试点则返回已有 client 或 None，不阻塞。"""
        if not self.configured:
            return None
        # 短暂持锁：快速检查已连接的情况，获取 per-name 锁
        async with self._dict_lock:
            existing = self.clients.get(name)
            if existing is not None and existing.is_connected():
                status = self.reconnect.setdefault(name, ReconnectStatus())
                status.attempt = 0
                status.error = ""
                status.next_at = 0.0
                return existing
            if name not in self._name_locks:
                self._name_locks[name] = asyncio.Lock()
            name_lock = self._name_locks[name]
        # 长时间网络 I/O 在 per-name 锁内，不阻塞其他 session
        async with name_lock:
            return await self._ensure_client_locked(name, session_path)

    async def _ensure_client_locked(self, name: str, session_path: Path) -> TelegramClient | None:
        """在连接锁内执行一次连接/授权检查，并更新重连状态和 Worker 客户端缓存。"""
        status = self.reconnect.setdefault(name, ReconnectStatus())
        if status.auth_failed:
            return None
        existing = self.clients.get(name)
        if existing is not None and existing.is_connected():
            status.attempt = 0
            status.error = ""
            status.next_at = 0.0
            return existing
        if not self.can_retry_now(name):
            return existing
        if status.attempt >= RECONNECT_MAX_ATTEMPTS and time.monotonic() >= status.next_at:
            status.attempt = 0
        status.attempt += 1
        client = existing or TelegramClient(
            str(session_path), self.api_id, self.api_hash, proxy=self.proxy
        )
        try:
            if not client.is_connected():
                await asyncio.wait_for(client.connect(), timeout=8)
            if not await asyncio.wait_for(client.is_user_authorized(), timeout=8):
                status.auth_failed = True
                status.error = "session 未授权"
                if self._sessions_need_relogin:
                    logger.warning("[%s] 该会话属于旧的 API_ID，需要重新登录", name)
                else:
                    logger.warning("[%s] 未授权, 跳过: %s", name, session_path)
                await client.disconnect()
                self.clients.pop(name, None)
                return None
            current_user = await asyncio.wait_for(client.get_me(), timeout=8)
            username = getattr(current_user, "username", None)
            self.clients[name] = client
            self.usernames[name] = username
            self.kinds[name] = "bot" if getattr(current_user, "bot", False) else "user"
            status.attempt = 0
            status.error = ""
            status.next_at = 0.0
            logger.info("[%s] 连接成功: %s", name, username)
            return client
        except Exception as error:
            wait = reconnect_wait_seconds(status.attempt)
            status.error = str(error)[:300]
            status.next_at = time.monotonic() + wait
            logger.warning(
                "[%s] 连接失败 %s/%s，%.0fs 后重试: %s",
                name,
                status.attempt,
                RECONNECT_MAX_ATTEMPTS,
                wait,
                error,
            )
            if existing is None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            return existing if existing is not None and existing.is_connected() else None

    async def remove_client(self, name: str) -> None:
        """从池里拿掉并 disconnect。Application 会先停对应 Worker。"""
        client = self.clients.pop(name, None)
        self.usernames.pop(name, None)
        self.kinds.pop(name, None)
        self.reconnect.pop(name, None)
        lock = self._name_locks.get(name)
        if lock is not None and not lock.locked():
            self._name_locks.pop(name, None)
        if client is None:
            return
        try:
            await asyncio.wait_for(client.disconnect(), timeout=2)
        except Exception:
            logger.exception("断开客户端失败: %s", name)

    async def disconnect_all(self) -> None:
        """依次断开池中所有客户端，供应用停机阶段调用。"""
        for name in list(self.clients):
            await self.remove_client(name)

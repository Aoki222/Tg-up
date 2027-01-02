"""Telegram MTProto 并行上传连接池（SenderPool）。

职责：
1. 为同一 Telegram 客户端（Worker）管理多条用于分块上传的并行 MTProtoSender 长连接；
2. 借用（acquire）优先复用空闲连接，支持小文件按需借用（如 parts=1 时只借 1 条）；
3. 归还（release）不断开连接，支持存活校验与空闲超时惰性淘汰；
4. 联动断线（invalidate_all）与优雅关机（close），杜绝连接泄漏。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Coroutine

from telethon import TelegramClient
from telethon.network import MTProtoSender

from ..logger import get_logger
from .FastTelethon import create_parallel_sender as default_create_sender

logger = get_logger(__name__)


class SenderPool:
    def __init__(
        self,
        client: TelegramClient,
        max_senders: int = 6,
        idle_timeout: float = 120.0,
        sender_factory: Callable[[TelegramClient], Coroutine[Any, Any, MTProtoSender]] | None = None,
    ) -> None:
        self.client = client
        self.max_senders = max(1, int(max_senders))
        self.idle_timeout = max(0.01, float(idle_timeout))
        self._sender_factory = sender_factory or default_create_sender

        self._lock = asyncio.Lock()
        self._idle_senders: list[tuple[MTProtoSender, float]] = []
        self._active_senders: set[MTProtoSender] = set()
        self._is_closed = False

    @property
    def idle_count(self) -> int:
        return len(self._idle_senders)

    @property
    def active_count(self) -> int:
        return len(self._active_senders)

    async def acquire(self, count: int) -> list[MTProtoSender]:
        """借用最多 count 条连接，优先从空闲队列获取并检查健康度，不足且未达上限时新建。"""
        if count <= 0:
            return []

        async with self._lock:
            if self._is_closed:
                return []

            now = time.monotonic()
            acquired: list[MTProtoSender] = []
            expired: list[MTProtoSender] = []
            reconnect_candidates: list[MTProtoSender] = []

            # 1. 尝试从空闲连接中借用（锁内不做网络 IO）
            while self._idle_senders and len(acquired) + len(reconnect_candidates) < count:
                sender, released_at = self._idle_senders.pop()
                if now - released_at > self.idle_timeout:
                    expired.append(sender)
                    continue
                if sender.is_connected():
                    acquired.append(sender)
                    self._active_senders.add(sender)
                else:
                    reconnect_candidates.append(sender)

            total_current = len(self._idle_senders) + len(self._active_senders) + len(reconnect_candidates)
            needed = count - len(acquired) - len(reconnect_candidates)
            can_create = max(0, self.max_senders - total_current)
            to_create = min(max(0, needed), can_create)

        # 锁外清理超时连接
        for sender in expired:
            try:
                await sender.disconnect()
            except Exception:
                pass

        # 锁外尝试重连断开的空闲连接
        for sender in reconnect_candidates:
            try:
                dc = await self.client._get_dc(self.client.session.dc_id)
                await sender.connect(
                    self.client._connection(
                        dc.ip_address,
                        dc.port,
                        dc.id,
                        loggers=self.client._log,
                        proxy=self.client._proxy,
                        local_addr=getattr(self.client, "_local_addr", None),
                    )
                )
                async with self._lock:
                    if self._is_closed:
                        await sender.disconnect()
                        continue
                    acquired.append(sender)
                    self._active_senders.add(sender)
            except Exception:
                try:
                    await sender.disconnect()
                except Exception:
                    pass
                to_create += 1

        # 锁外新建所需连接
        if to_create > 0:
            async with self._lock:
                if self._is_closed:
                    to_create = 0
                else:
                    total_now = len(self._idle_senders) + len(self._active_senders)
                    to_create = min(to_create, max(0, self.max_senders - total_now), max(0, count - len(acquired)))

        for _ in range(to_create):
            try:
                sender = await self._sender_factory(self.client)
            except Exception as err:
                logger.warning("SenderPool 额外上传连接建立失败: %s", err)
                break
            async with self._lock:
                if self._is_closed:
                    try:
                        await sender.disconnect()
                    except Exception:
                        pass
                    break
                acquired.append(sender)
                self._active_senders.add(sender)

        return acquired

    async def release(self, senders: list[MTProtoSender]) -> None:
        """归还借用的连接，存活且未满的放回空闲队列，损坏或多余的断开回收。"""
        if not senders:
            return

        async with self._lock:
            now = time.monotonic()
            for sender in senders:
                self._active_senders.discard(sender)

                if self._is_closed:
                    try:
                        await sender.disconnect()
                    except Exception:
                        pass
                    continue

                # 存活且容量未满则放回空闲池，否则断开
                if sender.is_connected() and len(self._idle_senders) < self.max_senders:
                    self._idle_senders.append((sender, now))
                else:
                    try:
                        await sender.disconnect()
                    except Exception:
                        pass

    async def invalidate_all(self) -> None:
        """主连接断开或网络异常时调用，将所有空闲连接标记为失效并彻底断开。"""
        async with self._lock:
            to_disconnect = [sender for sender, _ in self._idle_senders]
            self._idle_senders.clear()

        for sender in to_disconnect:
            try:
                await sender.disconnect()
            except Exception:
                pass

    async def close(self) -> None:
        """Worker 卸载或系统停机时调用，彻底关闭池中所有连接。"""
        async with self._lock:
            self._is_closed = True
            all_senders = [s for s, _ in self._idle_senders] + list(self._active_senders)
            self._idle_senders.clear()
            self._active_senders.clear()

        for sender in all_senders:
            try:
                await sender.disconnect()
            except Exception:
                pass

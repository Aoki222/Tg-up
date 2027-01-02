"""按「群 + 文件所在目录的绝对路径」复用或创建论坛话题。

同一目录只应有一个 topic_id，按 (chat_id, 目录) 加锁，避免并发创建出两个同名话题。
不同目录可以并行创建。库里已有记录时不占锁。
映射没有这条路径时，先按文件夹名匹配这个群里已有的话题，对上就复用。
get_client() 取当前先连上的账号。管理员机器人也可以创建话题。
session 被热卸载后不会拿着死连接，因为每次现取。
发送时还必须把这个 topic_id 传给 Transport 的 reply_to，否则消息进 General。
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from pathlib import Path

from contextlib import AsyncExitStack

from telethon.errors import BotMethodInvalidError, RPCError
from telethon.tl.functions.messages import CreateForumTopicRequest

from ..adapters.db.topics import list_topics, replace_topics, upsert_topic
from ..adapters.task_store import TaskRepository
from ..adapters.telegram.topics import forum_topics
from ..database.connection import pg_advisory_lock, pool_is_open
from ..logger import get_logger

logger = get_logger(__name__)

# Telegram 支持的 6 种话题颜色（来自官方颜色选择器，传其他值会报错）
_TOPIC_COLORS = [0x6FB9F0, 0xFFD67E, 0xCB86DB, 0x8EEE98, 0xFF93B2, 0xFB6F5F]

# 启动时入库和连接 session 同时开始。磁盘上已有 *.session 也不代表客户端已经进池。
_CLIENT_WAIT_SECONDS = 20.0
_CLIENT_POLL_SECONDS = 0.5
# 同一群在冷却时间内刚用个人号全量拉取过话题时，不再重复翻页请求 Telegram。
_REFRESH_COOLDOWN_SECONDS = 60.0
_TOPIC_TITLE_MAX_LEN = 128


class TopicSessionUnavailable(RuntimeError):
    """进程里还没有连上的 Telegram 客户端，话题先不建。"""


class TopicCreator:
    """按文件目录为群组复用或创建 Telegram 话题。"""

    def __init__(
        self,
        get_client: Callable,
        task_repository: TaskRepository,
        client_wait_seconds: float = _CLIENT_WAIT_SECONDS,
        get_user_client: Callable | None = None,
        refresh_cooldown_seconds: float = _REFRESH_COOLDOWN_SECONDS,
    ):
        # get_client 每次现取，避免绑死某个后来被卸掉的 session
        self.get_client = get_client
        self.get_user_client = get_user_client
        self.task_repository = task_repository
        self._client_wait_seconds = client_wait_seconds
        self._refresh_cooldown_seconds = max(0.0, float(refresh_cooldown_seconds))
        self._folder_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._refresh_locks: dict[int, asyncio.Lock] = {}
        self._refresh_locks_guard = asyncio.Lock()
        self._last_refresh_at: dict[int, float] = {}
        self._client_wait: asyncio.Task | None = None
        self._client_wait_guard = asyncio.Lock()
        # 限制同时持有 PG 咨询锁的并发数，防止慢速 Telegram RPC 耗尽 asyncpg 连接池（MAX_POOL_SIZE=20）
        self._pg_lock_gate = asyncio.Semaphore(4)

    def mark_refreshed(self, chat_id: int) -> None:
        """外部（如启动预热或 TopicAdmin）刚全量拉取过该群话题后，记录刷新时间戳。"""
        self._last_refresh_at[int(chat_id)] = time.monotonic()

    async def _refresh_lock_for(self, chat_id: int) -> asyncio.Lock:
        async with self._refresh_locks_guard:
            lock = self._refresh_locks.get(chat_id)
            if lock is None:
                lock = asyncio.Lock()
                self._refresh_locks[chat_id] = lock
            return lock

    async def _lock_for(self, chat_id: int, topic_path: str) -> asyncio.Lock:
        key = (chat_id, topic_path)
        async with self._locks_guard:
            lock = self._folder_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._folder_locks[key] = lock
            return lock

    async def _release_lock(self, chat_id: int, topic_path: str) -> None:
        """锁无等待者时从字典中移除，避免内存泄漏。"""
        key = (chat_id, topic_path)
        async with self._locks_guard:
            lock = self._folder_locks.get(key)
            if lock is not None and not lock.locked():
                del self._folder_locks[key]

    async def get_or_create_topic(self, fold_path: str, folder_name: str, chat_id: int) -> int | None:
        """按群组和目录路径复用话题，目录变化时创建新话题。非论坛群或无权限时降级返回 None。"""
        topic_path = str(Path(fold_path).resolve())
        existing_topic_id = await self.task_repository.get_chat_topic(chat_id, topic_path)
        if existing_topic_id is not None:
            return existing_topic_id

        telegram_client = await self._await_client()
        if telegram_client is None:
            raise TopicSessionUnavailable("没有可用的 Telegram session，无法创建话题")

        clean_title = _normalize_title(folder_name)
        lock_key = f"title:{clean_title.casefold()}" if clean_title else topic_path
        lock = await self._lock_for(chat_id, lock_key)
        try:
            async with lock:
                existing_topic_id = await self.task_repository.get_chat_topic(chat_id, topic_path)
                if existing_topic_id is not None:
                    return existing_topic_id

                telegram_client = self.get_client()
                if telegram_client is None:
                    raise TopicSessionUnavailable("没有可用的 Telegram session，无法创建话题")

                # 先在无 DB 事务锁的状态下检查群组是否为论坛群，避免慢 RPC 占用连接池
                if hasattr(telegram_client, "get_entity"):
                    try:
                        entity = await telegram_client.get_entity(chat_id)
                        if getattr(entity, "forum", None) is False:
                            logger.info("目标不是论坛群，跳过建话题，直接发送到群聊 chat_id=%s", chat_id)
                            return None
                    except Exception:
                        logger.debug("检查论坛属性失败，继续尝试匹配/建话题 chat_id=%s", chat_id, exc_info=True)

                # 跨多台 VPS 并发防重复建话题：通过信号量限制并发 PG 咨询锁数量，杜绝连接池耗尽
                async with self._pg_lock_gate:
                    async with AsyncExitStack() as stack:
                        if pool_is_open():
                            await stack.enter_async_context(
                                pg_advisory_lock(f"tg_up:topic:{chat_id}:{lock_key}")
                            )

                        existing_topic_id = await self.task_repository.get_chat_topic(chat_id, topic_path)
                        if existing_topic_id is not None:
                            return existing_topic_id

                        matched = await self._match_existing(telegram_client, chat_id, clean_title or folder_name)
                        if matched is not None:
                            await self.task_repository.save_chat_topic(chat_id, matched, topic_path)
                            logger.info(
                                "复用群里同名话题 chat_id=%s topic_id=%s name=%s path=%s",
                                chat_id,
                                matched,
                                clean_title or folder_name.strip(),
                                topic_path,
                            )
                            return matched

                        create_title = clean_title or folder_name
                        try:
                            result = await telegram_client(
                                CreateForumTopicRequest(
                                    peer=chat_id,
                                    title=create_title,
                                    icon_color=random.choice(_TOPIC_COLORS),
                                )
                            )
                        except RPCError as err:
                            if _is_non_forum_or_permission_error(err):
                                logger.warning(
                                    "目标群不支持话题或当前账号无建话题权限，降级为无话题发送 chat_id=%s: %s",
                                    chat_id,
                                    err,
                                )
                                return None
                            raise
                        topic_id = _extract_topic_id(result)
                        await self.task_repository.save_chat_topic(chat_id, topic_id, topic_path)
                        if pool_is_open():
                            try:
                                await upsert_topic("", chat_id, topic_id, create_title)
                            except Exception:
                                logger.debug("话题名单未写入 chat=%s topic=%s", chat_id, topic_id, exc_info=True)
                        logger.info("已创建群组话题 chat_id=%s topic_id=%s path=%s", chat_id, topic_id, topic_path)
                        return topic_id
        finally:
            await self._release_lock(chat_id, lock_key)

    async def _match_existing(self, client, chat_id: int, folder_name: str) -> int | None:
        """按标题找这个群里已有的话题：先查本地表；未命中时优先用个人号按需刷新（带冷却），不再拿 Bot 撞墙。"""
        wanted = _normalize_title(folder_name)
        if not wanted or client is None:
            return None
        cached: list[dict] = []
        if pool_is_open():
            try:
                cached = await list_topics(chat_id)
            except Exception:
                logger.debug("读取本地话题名单失败 chat=%s", chat_id, exc_info=True)
                cached = []
        chosen = _pick_same_title(wanted, cached)
        if chosen is not None:
            _log_duplicate_titles(wanted, chat_id, cached, chosen)
            return chosen

        refresh_lock = await self._refresh_lock_for(chat_id)
        async with refresh_lock:
            # 拿到按群刷新锁后再查一次本地表，前序并发请求可能刚拉完
            if pool_is_open():
                try:
                    rechecked = await list_topics(chat_id)
                except Exception:
                    rechecked = []
                chosen = _pick_same_title(wanted, rechecked)
                if chosen is not None:
                    _log_duplicate_titles(wanted, chat_id, rechecked, chosen)
                    return chosen

            now = time.monotonic()
            last_at = self._last_refresh_at.get(chat_id, 0.0)
            if last_at > 0.0 and (now - last_at) < self._refresh_cooldown_seconds:
                return None

            account_name = ""
            fetch_client = client
            if self.get_user_client is not None:
                try:
                    account_name, user_client, reason = await self.get_user_client()
                except Exception:
                    logger.debug("获取个人号客户端失败 chat=%s", chat_id, exc_info=True)
                    return None
                if user_client is None:
                    logger.info(
                        "个人号未在线，跳过远程拉取群话题 chat=%s name=%s (%s)",
                        chat_id,
                        wanted,
                        reason or "无可用个人号",
                    )
                    return None
                fetch_client = user_client

            try:
                fresh = await forum_topics(fetch_client, chat_id)
            except BotMethodInvalidError:
                logger.info(
                    "当前账号为 Bot，无法调用 GetForumTopicsRequest，跳过远程匹配 chat=%s name=%s",
                    chat_id,
                    wanted,
                )
                return None
            except Exception:
                logger.warning(
                    "读取群话题失败，将新建同名话题 chat=%s name=%s",
                    chat_id,
                    wanted,
                    exc_info=True,
                )
                return None

            self._last_refresh_at[chat_id] = time.monotonic()
            if not fresh:
                return None
            if pool_is_open():
                try:
                    await replace_topics(account_name or "", chat_id, fresh)
                except Exception:
                    logger.debug("话题名单未刷新 chat=%s", chat_id, exc_info=True)
            chosen = _pick_same_title(wanted, fresh)
            if chosen is not None:
                _log_duplicate_titles(wanted, chat_id, fresh, chosen)
            return chosen

    async def _await_client(self):
        """同一轮等待只轮询一次。多个目录同时建话题时共用这次结果。"""
        async with self._client_wait_guard:
            task = self._client_wait
            if task is None or task.done():
                task = asyncio.create_task(self._poll_client())
                self._client_wait = task
        return await task

    async def _poll_client(self):
        deadline = time.monotonic() + self._client_wait_seconds
        announced = False
        while True:
            client = self.get_client()
            if client is not None:
                return client
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if not announced:
                logger.info("等待 Telegram session 连上后再创建话题")
                announced = True
            await asyncio.sleep(min(_CLIENT_POLL_SECONDS, remaining))

def _normalize_title(raw: str) -> str:
    return str(raw or "").strip()[:_TOPIC_TITLE_MAX_LEN]


def _pick_same_title(wanted: str, topics: list[dict]) -> int | None:
    target = _normalize_title(wanted)
    if not target:
        return None
    exact = sorted(
        int(item["topic_id"])
        for item in topics
        if _normalize_title(item.get("title") or "") == target and int(item.get("topic_id") or 0) > 0
    )
    if exact:
        return exact[0]
    folded = target.casefold()
    ci_matches = sorted(
        int(item["topic_id"])
        for item in topics
        if _normalize_title(item.get("title") or "").casefold() == folded
        and int(item.get("topic_id") or 0) > 0
    )
    if not ci_matches:
        return None
    return ci_matches[0]


def _log_duplicate_titles(wanted: str, chat_id: int, topics: list[dict], chosen: int) -> None:
    folded = _normalize_title(wanted).casefold()
    matches = [
        int(item["topic_id"])
        for item in topics
        if _normalize_title(item.get("title") or "").casefold() == folded
    ]
    if len(matches) <= 1:
        return
    logger.warning(
        "群里有多个同名话题，使用较早的一个 chat_id=%s name=%s topic_id=%s candidates=%s",
        chat_id,
        wanted,
        chosen,
        sorted(matches),
    )


def _is_non_forum_or_permission_error(error: RPCError) -> bool:
    name = type(error).__name__
    if name in {"ChannelForumMissingError", "ChatAdminRequiredError", "ChatWriteForbiddenError"}:
        return True
    upper = str(error).upper()
    return "FORUM" in upper or "ADMIN_REQUIRED" in upper


def _extract_topic_id(result) -> int:
    """从 CreateForumTopicRequest 的 Updates 里取出话题根消息 id。"""
    for update in getattr(result, "updates", ()):
        message = getattr(update, "message", None)
        message_id = getattr(message, "id", None)
        if message_id is not None:
            return int(message_id)
        update_id = getattr(update, "id", None)
        if update_id is not None:
            return int(update_id)
    raise RuntimeError("Telegram 创建话题成功但未找到 topic_id")

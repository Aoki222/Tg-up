"""个人号论坛话题实时同步与启动预热。

职责：
1. 监听 Telethon Raw 事件，秒级同步手机/客户端上新建、改名、删除的话题到本地 telegram_topics；
2. 个人号连上后后台全量预热已配置群组的话题，补齐重启/离线期间的差异。
"""

from __future__ import annotations

from telethon import events
from telethon.tl.types import (
    MessageActionTopicCreate,
    MessageActionTopicEdit,
    MessageService,
    PeerChannel,
    UpdateDeleteChannelMessages,
    UpdateNewChannelMessage,
)

from ...database.connection import pool_is_open
from ...logger import get_logger
from ..db.topics import deactivate_topics, replace_topics, upsert_topic
from .topics import forum_topics

logger = get_logger(__name__)


def _channel_chat_id(channel_id: int | None) -> int | None:
    if not channel_id or int(channel_id) <= 0:
        return None
    return int(f"-100{int(channel_id)}")


def _extract_edit_topic_id(message: MessageService) -> int:
    reply_to = getattr(message, "reply_to", None)
    if reply_to is not None:
        top_id = getattr(reply_to, "reply_to_top_id", None)
        if top_id:
            return int(top_id)
        msg_id = getattr(reply_to, "reply_to_msg_id", None)
        if msg_id:
            return int(msg_id)
    return int(getattr(message, "id", 0) or 0)


async def handle_raw_topic_update(update, account_name: str) -> None:
    """处理单条 Raw 更新：话题新建 / 改名 / 删除。"""
    if not pool_is_open():
        return

    if isinstance(update, UpdateNewChannelMessage):
        message = getattr(update, "message", None)
        if not isinstance(message, MessageService):
            return
        peer = getattr(message, "peer_id", None)
        if not isinstance(peer, PeerChannel):
            return
        chat_id = _channel_chat_id(getattr(peer, "channel_id", None))
        if chat_id is None:
            return
        action = getattr(message, "action", None)
        if isinstance(action, MessageActionTopicCreate):
            topic_id = int(getattr(message, "id", 0) or 0)
            title = str(getattr(action, "title", "") or "").strip()
            if topic_id > 0 and title:
                await upsert_topic(account_name, chat_id, topic_id, title)
                logger.info(
                    "实时同步新建话题 chat_id=%s topic_id=%s title=%s",
                    chat_id,
                    topic_id,
                    title,
                )
        elif isinstance(action, MessageActionTopicEdit):
            raw_title = getattr(action, "title", None)
            title = str(raw_title or "").strip() if raw_title is not None else ""
            topic_id = _extract_edit_topic_id(message)
            if topic_id > 0 and title:
                await upsert_topic(account_name, chat_id, topic_id, title)
                logger.info(
                    "实时同步改名话题 chat_id=%s topic_id=%s title=%s",
                    chat_id,
                    topic_id,
                    title,
                )
        return

    if isinstance(update, UpdateDeleteChannelMessages):
        chat_id = _channel_chat_id(getattr(update, "channel_id", None))
        msg_ids = getattr(update, "messages", None) or []
        if chat_id is None or not msg_ids:
            return
        removed = await deactivate_topics(chat_id, msg_ids)
        if removed > 0:
            logger.info("实时同步删除话题 chat_id=%s count=%s", chat_id, removed)


def attach_topic_event_handlers(client, account_name: str) -> None:
    """在个人号客户端上注册幂等的话题事件监听。"""
    if client is None or getattr(client, "_tgup_topic_sync_attached", False):
        return
    if not hasattr(client, "add_event_handler"):
        return

    async def _on_raw(update) -> None:
        try:
            await handle_raw_topic_update(update, account_name)
        except Exception:
            logger.debug("处理实时话题事件失败", exc_info=True)

    client.add_event_handler(_on_raw, events.Raw())
    setattr(client, "_tgup_topic_sync_attached", True)
    logger.info("已注册个人号实时话题同步监听: %s", account_name)


def configured_telegram_chat_ids(settings) -> list[int]:
    """收集配置中所有 Telegram 目标群组 ID（去重保序）。"""
    seen: set[int] = set()
    result: list[int] = []

    def _add(raw) -> None:
        try:
            cid = int(raw or 0)
        except (TypeError, ValueError):
            return
        if cid != 0 and cid not in seen:
            seen.add(cid)
            result.append(cid)

    _add(getattr(settings, "chat_id", 0))
    for item in getattr(settings, "chats", ()) or ():
        _add(getattr(item, "chat_id", 0))
    for route in getattr(settings, "routes", ()) or ():
        platform = str(getattr(route, "platform", "telegram") or "telegram").strip().lower()
        if platform != "telegram":
            continue
        _add(getattr(route, "chat_id", 0) or getattr(route, "dest_id", 0))
    return result


async def sync_configured_chat_topics(
    account_name: str,
    client,
    settings_hub,
    *,
    topic_creator=None,
) -> int:
    """启动/新增群组时用个人号全量预热已配置群组的话题到本地表。"""
    if client is None or not pool_is_open():
        return 0
    chat_ids = configured_telegram_chat_ids(settings_hub.get())
    synced = 0
    for chat_id in chat_ids:
        try:
            fresh = await forum_topics(client, chat_id)
        except Exception as err:
            logger.warning("启动预热话题跳过 chat_id=%s: %s", chat_id, err)
            continue
        if fresh is None:
            continue
        try:
            await replace_topics(account_name or "", chat_id, fresh)
            if topic_creator is not None and hasattr(topic_creator, "mark_refreshed"):
                topic_creator.mark_refreshed(chat_id)
            synced += 1
        except Exception:
            logger.debug("写入预热话题名单失败 chat_id=%s", chat_id, exc_info=True)
    if synced:
        logger.info("个人号话题预热完成 account=%s chats=%s/%s", account_name, synced, len(chat_ids))
    return synced

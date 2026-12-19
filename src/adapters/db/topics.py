"""chat_topic 表：一个群加一个目录路径，对应一个话题编号。

只记自动创建出来的话题。路径上指定的话题编号写在路由配置里，不进这张表。
"""

from __future__ import annotations

from collections.abc import Sequence

from ...database.connection import get_db


async def get_chat_topic(chat_id: int, topic_path: str) -> int | None:
    """topic_path 是目录绝对路径。同一群同一目录复用 topic_id。"""
    async with get_db() as database:
        async with database.execute(
            "SELECT topic_id FROM chat_topic WHERE chat_id = ? AND topic_path = ?",
            (chat_id, topic_path),
        ) as cursor:
            row = await cursor.fetchone()
            return int(row[0]) if row else None


async def save_chat_topic(chat_id: int, topic_id: int, topic_path: str) -> None:
    """重复的 (chat_id, topic_path) 更新 topic_id 和时间戳。"""
    async with get_db() as database:
        await database.execute(
            """INSERT INTO chat_topic (chat_id, topic_id, topic_path)
               VALUES (?, ?, ?)
               ON CONFLICT(chat_id, topic_path) DO UPDATE SET
                   topic_id = excluded.topic_id,
                   updated_at = CURRENT_TIMESTAMP""",
            (chat_id, topic_id, topic_path),
        )
        await database.commit()


async def list_topics(chat_id: int) -> list[dict]:
    """这个群里仍有效的话题名单。没有记录表示还没刷新过。"""
    async with get_db() as database:
        async with database.execute(
            """SELECT topic_id, title FROM telegram_topics
               WHERE chat_id = ? AND is_active = 1
               ORDER BY title COLLATE NOCASE, topic_id""",
            (chat_id,),
        ) as cursor:
            return [
                {"topic_id": int(row[0]), "title": str(row[1] or "")}
                for row in await cursor.fetchall()
            ]


async def replace_topics(account_name: str, chat_id: int, topics: list[dict]) -> None:
    """用一次 Telegram 刷新覆盖这个群的话题名单。"""
    async with get_db() as database:
        await database.execute(
            "UPDATE telegram_topics SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE chat_id = ?",
            (chat_id,),
        )
        await database.executemany(
            """INSERT INTO telegram_topics (account_name, chat_id, topic_id, title, is_active)
               VALUES (?, ?, ?, ?, 1)
               ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                   account_name = excluded.account_name,
                   title = excluded.title,
                   is_active = 1,
                   updated_at = CURRENT_TIMESTAMP""",
            [
                (account_name, chat_id, int(item["topic_id"]), str(item.get("title") or ""))
                for item in topics
            ],
        )
        # 群里已经消失的话题，同步清掉 chat_topic 里的失效路径映射，避免后续往已删话题发消息
        await database.execute(
            """DELETE FROM chat_topic
               WHERE chat_id = ?
                 AND topic_id IN (
                     SELECT topic_id FROM telegram_topics
                     WHERE chat_id = ? AND is_active = 0
                 )""",
            (chat_id, chat_id),
        )
        await database.commit()


async def upsert_topic(account_name: str, chat_id: int, topic_id: int, title: str) -> None:
    """新建或改名后只更新这一行，避免再拉整群。"""
    async with get_db() as database:
        await database.execute(
            """INSERT INTO telegram_topics (account_name, chat_id, topic_id, title, is_active)
               VALUES (?, ?, ?, ?, 1)
               ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                   account_name = excluded.account_name,
                   title = excluded.title,
                   is_active = 1,
                   updated_at = CURRENT_TIMESTAMP""",
            (account_name, chat_id, topic_id, title),
        )
        await database.commit()


async def deactivate_topic(chat_id: int, topic_id: int) -> None:
    await deactivate_topics(chat_id, [topic_id])


async def deactivate_topics(chat_id: int, topic_ids: Sequence[int]) -> int:
    """批量下线已删除的话题，并同步清理 chat_topic 映射。返回实际命中的活跃话题数。"""
    clean_ids = sorted({int(item) for item in topic_ids if int(item) > 0})
    if not clean_ids:
        return 0
    deactivated = 0
    async with get_db() as database:
        for offset in range(0, len(clean_ids), 400):
            chunk = clean_ids[offset : offset + 400]
            placeholders = ",".join("?" * len(chunk))
            cursor = await database.execute(
                f"""UPDATE telegram_topics SET is_active = 0, updated_at = CURRENT_TIMESTAMP
                    WHERE chat_id = ? AND is_active = 1 AND topic_id IN ({placeholders})""",
                (chat_id, *chunk),
            )
            deactivated += max(0, cursor.rowcount)
            await database.execute(
                f"DELETE FROM chat_topic WHERE chat_id = ? AND topic_id IN ({placeholders})",
                (chat_id, *chunk),
            )
        await database.commit()
    return deactivated

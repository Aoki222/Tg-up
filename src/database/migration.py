"""使用 Python 内置 sqlite3 只读读取老版 data/app.db，幂等迁入 PostgreSQL。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

from ..logger import get_logger
from .connection import get_db

logger = get_logger(__name__)


def _read_legacy_sync(sqlite_path: Path) -> dict[str, list[dict[str, Any]]]:
    conn = sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    result: dict[str, list[dict[str, Any]]] = {}
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for name in (
            "chat_topic",
            "telegram_channels",
            "telegram_topics",
            "admin_users",
            "upload_tasks",
            "unmatched_files",
        ):
            if name not in tables:
                result[name] = []
                continue
            result[name] = [dict(r) for r in conn.execute(f"SELECT * FROM {name}").fetchall()]
        return result
    finally:
        conn.close()


async def import_legacy_sqlite_to_pg(
    sqlite_path: str | Path,
    *,
    default_node_id: str = "default",
) -> dict[str, int]:
    """只读读取老 app.db，按主键/唯一键 ON CONFLICT DO NOTHING 幂等写入当前 PG。"""
    path = Path(sqlite_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到老版 SQLite 文件: {path}")

    raw = await asyncio.to_thread(_read_legacy_sync, path)
    stats: dict[str, int] = {
        "chat_topic_imported": 0,
        "channels_imported": 0,
        "topics_imported": 0,
        "admin_imported": 0,
        "tasks_imported": 0,
        "unmatched_imported": 0,
    }

    async with get_db() as db:
        for r in raw["chat_topic"]:
            cur = await db.execute(
                """INSERT INTO chat_topic (chat_id, topic_id, topic_path, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, topic_path) DO NOTHING""",
                (
                    int(r["chat_id"]),
                    int(r["topic_id"]),
                    str(r["topic_path"]),
                    r.get("created_at"),
                    r.get("updated_at"),
                ),
            )
            stats["chat_topic_imported"] += cur.rowcount

        for r in raw["telegram_channels"]:
            cur = await db.execute(
                """INSERT INTO telegram_channels
                   (account_name, chat_id, title, type, username, is_active, forum, updated_at, synced_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(account_name, chat_id) DO NOTHING""",
                (
                    str(r["account_name"]),
                    int(r["chat_id"]),
                    str(r.get("title") or ""),
                    str(r.get("type") or "group"),
                    str(r.get("username") or ""),
                    int(r.get("is_active") if r.get("is_active") is not None else 1),
                    int(r.get("forum") or 0),
                    r.get("updated_at"),
                    r.get("synced_at"),
                ),
            )
            stats["channels_imported"] += cur.rowcount

        for r in raw["telegram_topics"]:
            cur = await db.execute(
                """INSERT INTO telegram_topics
                   (account_name, chat_id, topic_id, title, is_active, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, topic_id) DO NOTHING""",
                (
                    str(r.get("account_name") or ""),
                    int(r["chat_id"]),
                    int(r["topic_id"]),
                    str(r.get("title") or ""),
                    int(r.get("is_active") if r.get("is_active") is not None else 1),
                    r.get("updated_at"),
                ),
            )
            stats["topics_imported"] += cur.rowcount

        for r in raw["admin_users"]:
            if int(r.get("id") or 0) != 1:
                continue
            cur = await db.execute(
                """INSERT INTO admin_users
                   (id, username, password_hash, must_change_password, created_at, updated_at)
                   VALUES (1, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO NOTHING""",
                (
                    str(r["username"]),
                    str(r["password_hash"]),
                    int(r.get("must_change_password") if r.get("must_change_password") is not None else 0),
                    r.get("created_at"),
                    r.get("updated_at"),
                ),
            )
            stats["admin_imported"] += cur.rowcount

        for r in raw["upload_tasks"]:
            cur = await db.execute(
                """INSERT INTO upload_tasks
                   (node_id, task_id, telegram_msg_id, file_path, file_name, folder_name,
                    file_size, chat_id, topic_id, caption, single_page, content_page, page_path,
                    status, assigned_bot, assigned_worker, platform, dest_id, dest_extra, remote_id,
                    retry_count, max_retries, after_success, error_msg, parent_id, part_index,
                    part_count, slice_parts, claim_token, slice_phase, source_born_at, natural_key,
                    source_mtime, created_at, assigned_at, started_at, finished_at, deleted)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(task_id) DO NOTHING""",
                (
                    str(r.get("node_id") or default_node_id),
                    str(r["task_id"]),
                    r.get("telegram_msg_id"),
                    str(r["file_path"]),
                    str(r["file_name"]),
                    r.get("folder_name"),
                    int(r.get("file_size") or 0),
                    int(r.get("chat_id") or 0),
                    int(r["topic_id"]) if r.get("topic_id") is not None else None,
                    r.get("caption") or "",
                    int(r.get("single_page") or 0),
                    int(r.get("content_page") or 0),
                    r.get("page_path"),
                    str(r.get("status") or "pending"),
                    r.get("assigned_bot"),
                    r.get("assigned_worker"),
                    str(r.get("platform") or "telegram"),
                    r.get("dest_id"),
                    r.get("dest_extra"),
                    r.get("remote_id"),
                    int(r.get("retry_count") or 0),
                    int(r.get("max_retries") or 3),
                    str(r.get("after_success") or "keep"),
                    r.get("error_msg"),
                    int(r["parent_id"]) if r.get("parent_id") is not None else None,
                    int(r["part_index"]) if r.get("part_index") is not None else None,
                    int(r["part_count"]) if r.get("part_count") is not None else None,
                    int(r["slice_parts"]) if r.get("slice_parts") is not None else None,
                    r.get("claim_token"),
                    r.get("slice_phase"),
                    r.get("source_born_at"),
                    r.get("natural_key"),
                    r.get("source_mtime"),
                    r.get("created_at"),
                    r.get("assigned_at"),
                    r.get("started_at"),
                    r.get("finished_at"),
                    int(r.get("deleted") or 0),
                ),
            )
            stats["tasks_imported"] += cur.rowcount

        for r in raw["unmatched_files"]:
            cur = await db.execute(
                """INSERT INTO unmatched_files (node_id, file_path, file_name, folder_name, file_size, discovered_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(node_id, file_path) DO NOTHING""",
                (
                    str(r.get("node_id") or default_node_id),
                    str(r["file_path"]),
                    str(r["file_name"]),
                    r.get("folder_name"),
                    int(r.get("file_size") or 0),
                    r.get("discovered_at"),
                ),
            )
            stats["unmatched_imported"] += cur.rowcount

        await db.commit()

    return stats

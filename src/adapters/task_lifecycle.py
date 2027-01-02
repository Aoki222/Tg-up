"""upload_tasks 任务入库、认领、状态流转、超时回收与手动操作混入类。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

from ..database.connection import get_db
from ..domain import limits
from ..domain.schedule_key import extract_source_born_at, make_natural_key
from ..domain.slices import ACTIVE_SLICE_PHASES
from .db.topics import get_chat_topic, save_chat_topic


def _bot_limit() -> int:
    return limits.TELEGRAM_BOT_MAX_BYTES


async def _requeue_ids(database, task_ids: list[int], status: str, error_message: str) -> int:
    updated = 0
    for offset in range(0, len(task_ids), 400):
        chunk = task_ids[offset : offset + 400]
        placeholders = ",".join("?" * len(chunk))
        cursor = await database.execute(
            f"""UPDATE upload_tasks SET status = ?, retry_count = 0,
                assigned_worker = NULL, assigned_at = NULL, started_at = NULL,
                finished_at = NULL, error_msg = ?
                WHERE status = 'failed' AND id IN ({placeholders})""",
            (status, error_message, *chunk),
        )
        updated += cursor.rowcount
    return updated


class TaskLifecycleMixin:
    async def add_task(
        self,
        file_path: str,
        file_name: str,
        file_size: int,
        folder_name: str,
        chat_id: int,
        single_page: bool = False,
        content_page: bool = False,
        status: str = "pending",
        max_retries: int = 3,
        topic_id: int | None = None,
        caption: str = "",
        after_success: str = "keep",
        platform: str = "telegram",
        dest_id: str | None = None,
        error_msg: str | None = None,
        source_mtime: float | None = None,
    ) -> int:
        """插入一条任务。封面需求和 after_success 入库时拍快照。"""
        born = extract_source_born_at(Path(file_path))
        natural_key = make_natural_key(file_path)
        node_id = self._node_id()
        async with get_db() as database:
            cursor = await database.execute(
                """INSERT INTO upload_tasks
                (
                   node_id,
                   task_id,
                   file_path,
                   file_name,
                   folder_name,
                   file_size,
                   chat_id,
                   caption,
                   single_page,
                   content_page,
                   page_path,
                   status,
                   max_retries,
                   after_success,
                   platform,
                   dest_id,
                   dest_extra,
                   error_msg,
                   source_born_at,
                   natural_key,
                   source_mtime
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   RETURNING id""",
                (
                    node_id,
                    str(uuid.uuid4()),
                    file_path,
                    file_name,
                    folder_name,
                    file_size,
                    chat_id,
                    caption,
                    int(single_page),
                    int(content_page),
                    status,
                    max_retries,
                    after_success,
                    platform,
                    dest_id if dest_id else (str(chat_id) if platform == "telegram" else ""),
                    str(topic_id) if topic_id is not None else None,
                    error_msg,
                    born,
                    natural_key,
                    source_mtime,
                ),
            )
            await database.commit()
            task_id = cursor.lastrowid
            if task_id is None:
                raise RuntimeError("入库失败：未返回任务 id")
            return int(task_id)

    async def get_chat_topic(self, chat_id: int, topic_path: str) -> int | None:
        """转调 adapters.db.topics。topic_path 是目录绝对路径。"""
        return await get_chat_topic(chat_id, topic_path)

    async def save_chat_topic(self, chat_id: int, topic_id: int, topic_path: str) -> None:
        """转调 adapters.db.topics。重复键更新 topic_id。"""
        await save_chat_topic(chat_id, topic_id, topic_path)

    async def claim_task(self, task_id: int, worker_name: str) -> str | None:
        """用带状态与 node_id 条件的 CAS 抢占本机 pending。"""
        token = uuid.uuid4().hex
        node_id = self._node_id()
        async with get_db() as database:
            cursor = await database.execute(
                """UPDATE upload_tasks SET status = 'assigned',
                   assigned_worker = ?, claim_token = ?, assigned_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND node_id = ? AND status IN ('pending', 'retrying')
                     AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'""",
                (worker_name, token, task_id, node_id),
            )
            await database.commit()
            return token if cursor.rowcount > 0 else None

    async def claim_oversized(self, task_id: int, worker_name: str) -> str | None:
        """手动把本机 oversized 交给个人号。切片进行中的行抢不到，成功返回租约。"""
        token = uuid.uuid4().hex
        node_id = self._node_id()
        blocked = tuple(sorted(ACTIVE_SLICE_PHASES))
        placeholders = ",".join("?" * len(blocked))
        async with get_db() as database:
            cursor = await database.execute(
                f"""UPDATE upload_tasks SET status = 'assigned',
                   assigned_worker = ?, claim_token = ?, assigned_at = CURRENT_TIMESTAMP,
                   error_msg = NULL, slice_phase = 'idle'
                   WHERE id = ? AND node_id = ? AND status = 'oversized' AND parent_id IS NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM upload_slices WHERE parent_id = upload_tasks.id
                     )
                     AND COALESCE(slice_phase, 'idle') NOT IN ({placeholders})""",
                (worker_name, token, task_id, node_id, *blocked),
            )
            await database.commit()
            return token if cursor.rowcount > 0 else None

    async def cancel_queued_task(self, task_id: int) -> str:
        """取消本机尚未开始上传的排队/截图任务（不删除磁盘文件）。"""
        node_id = self._node_id()
        async with get_db() as database:
            cursor = await database.execute(
                "SELECT status, node_id FROM upload_tasks WHERE id = ?",
                (task_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return "not_found"
            if str(row["node_id"] or "") != node_id:
                return "wrong_node"
            status = str(row["status"] or "")
            if status not in {"preparing", "pending", "retrying"}:
                return "not_queued"
            deleted = await database.execute(
                """DELETE FROM upload_tasks
                   WHERE id = ? AND node_id = ? AND status IN ('preparing', 'pending', 'retrying')""",
                (task_id, node_id),
            )
            await database.commit()
            return "ok" if deleted.rowcount > 0 else "not_queued"

    async def park_oversized(self, task_id: int, error_message: str) -> None:
        """停在 oversized，清空归属，不增加 retry_count。"""
        async with get_db() as database:
            await database.execute(
                """UPDATE upload_tasks SET status = 'oversized', error_msg = ?,
                   assigned_worker = NULL, assigned_at = NULL, started_at = NULL
                   WHERE id = ?""",
                (error_message[:500], task_id),
            )
            await database.commit()

    async def mark_task_uploading(self, task_id: int, claim_token: str | None = None) -> bool:
        """只有仍持有租约的 assigned 才能进入 uploading。返回是否真的写上了。"""
        async with get_db() as database:
            if claim_token:
                cursor = await database.execute(
                    """UPDATE upload_tasks SET status = 'uploading', started_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND status = 'assigned' AND claim_token = ?""",
                    (task_id, claim_token),
                )
            else:
                cursor = await database.execute(
                    """UPDATE upload_tasks SET status = 'uploading', started_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND status = 'assigned'""",
                    (task_id,),
                )
            await database.commit()
            return cursor.rowcount > 0

    async def touch_uploading(self, task_id: int, claim_token: str | None = None) -> bool:
        """上传有字节推进时续租，避免活跃断点续传或慢速大文件被总时长强杀。"""
        async with get_db() as database:
            if claim_token:
                cursor = await database.execute(
                    """UPDATE upload_tasks SET started_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND status = 'uploading' AND claim_token = ?""",
                    (task_id, claim_token),
                )
            else:
                cursor = await database.execute(
                    """UPDATE upload_tasks SET started_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND status = 'uploading'""",
                    (task_id,),
                )
            await database.commit()
            return cursor.rowcount > 0

    async def mark_task_succeeded(
        self,
        task_id: int,
        telegram_message_id: int,
        claim_token: str | None = None,
    ) -> bool:
        """记录远端消息 id。带租约时只有仍在 uploading 的这一轮才能写成成功。"""
        async with get_db() as database:
            if claim_token:
                cursor = await database.execute(
                    """UPDATE upload_tasks SET status = 'success', finished_at = CURRENT_TIMESTAMP,
                       remote_id = ?, claim_token = NULL
                       WHERE id = ? AND status = 'uploading' AND claim_token = ?""",
                    (str(telegram_message_id), task_id, claim_token),
                )
            else:
                cursor = await database.execute(
                    """UPDATE upload_tasks SET status = 'success', finished_at = CURRENT_TIMESTAMP,
                       remote_id = ?, claim_token = NULL
                       WHERE id = ?""",
                    (str(telegram_message_id), task_id),
                )
            await database.commit()
            return cursor.rowcount > 0

    async def mark_task_failed(
        self,
        task_id: int,
        retry_count: int,
        max_retries: int,
        error_message: str,
        claim_token: str | None = None,
    ) -> bool:
        """未超限回 pending 并清空归属。超过 Bot 上限则停在 oversized，不换 Bot。

        带租约时，超时回收已经换过主人的行不会被旧 Worker 改掉。
        """
        limit = _bot_limit()
        fallback_status = "failed" if int(retry_count) >= int(max_retries) else "pending"
        async with get_db() as database:
            cursor = await database.execute(
                """UPDATE upload_tasks SET
                   status = CASE
                       WHEN parent_id IS NOT NULL THEN ?
                       WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                           THEN 'oversized'
                       ELSE ?
                   END,
                   retry_count = ?, error_msg = ?,
                   assigned_worker = NULL, assigned_at = NULL, started_at = NULL,
                   claim_token = NULL
                   WHERE id = ?"""
                + (" AND claim_token = ?" if claim_token else ""),
                (
                    fallback_status,
                    limit,
                    fallback_status,
                    retry_count,
                    error_message[:500],
                    task_id,
                    *([claim_token] if claim_token else []),
                ),
            )
            await database.commit()
            return cursor.rowcount > 0

    async def release_task(self, task_id: int, error_message: str, claim_token: str | None = None) -> bool:
        """回 pending 且不增加 retry_count。超过 Bot 上限则改为 oversized。"""
        async with get_db() as database:
            cursor = await database.execute(
                """UPDATE upload_tasks SET
                   status = CASE
                       WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                           THEN 'oversized'
                       ELSE 'pending'
                   END,
                   error_msg = ?,
                   assigned_worker = NULL, assigned_at = NULL, started_at = NULL,
                   claim_token = NULL
                   WHERE id = ? AND status IN ('assigned', 'uploading')"""
                + (" AND claim_token = ?" if claim_token else ""),
                (_bot_limit(), error_message[:500], task_id, *([claim_token] if claim_token else [])),
            )
            await database.commit()
            return cursor.rowcount > 0

    async def release_tasks_for_worker(self, worker_name: str, error_message: str) -> list[int]:
        """本机这个号名下还挂着的 assigned/uploading 全部释放，不增加 retry_count。返回被释放的 id。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT id FROM upload_tasks
                   WHERE node_id = ?
                     AND COALESCE(assigned_worker, assigned_bot) = ?
                     AND status IN ('assigned', 'uploading')""",
                (node_id, worker_name),
            ) as cursor:
                task_ids = [int(row[0]) for row in await cursor.fetchall()]
            if not task_ids:
                return []
            await database.execute(
                """UPDATE upload_tasks SET
                   status = CASE
                       WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                           THEN 'oversized'
                       ELSE 'pending'
                   END,
                   error_msg = ?,
                   assigned_worker = NULL, assigned_at = NULL, started_at = NULL,
                   claim_token = NULL
                   WHERE node_id = ?
                     AND COALESCE(assigned_worker, assigned_bot) = ?
                     AND status IN ('assigned', 'uploading')""",
                (_bot_limit(), error_message[:500], node_id, worker_name),
            )
            await database.commit()
            return task_ids

    async def reconcile_stale_tasks(self) -> int:
        """进程刚起来时只回收本机 node_id 的幽灵任务，不误伤其他在线 VPS。"""
        limit = _bot_limit()
        node_id = self._node_id()
        async with get_db() as database:
            cursor = await database.execute(
                """UPDATE upload_tasks SET
                   status = CASE
                       WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                           THEN 'oversized'
                       ELSE 'pending'
                   END,
                   assigned_worker = NULL,
                   assigned_at = NULL,
                   started_at = NULL,
                   claim_token = NULL,
                   error_msg = CASE
                       WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                           THEN COALESCE(NULLIF(error_msg, ''), ?)
                       ELSE 'recovered on startup'
                   END
                   WHERE node_id = ? AND status IN ('assigned', 'uploading')""",
                (limit, limit, limits.OVERSIZED_REASON, node_id),
            )
            await database.commit()
            return cursor.rowcount

    async def recover_timed_out_tasks(
        self,
        uploading_timeout_seconds: int = 1200,
        assigned_timeout_seconds: int = 600,
    ) -> list[int]:
        """运行中兜底：只回收本机 node_id 的超时任务。"""
        limit = _bot_limit()
        node_id = self._node_id()
        now_utc = datetime.now(timezone.utc)
        uploading_cutoff = (now_utc - timedelta(seconds=uploading_timeout_seconds)).strftime("%Y-%m-%d %H:%M:%S")
        assigned_cutoff = (now_utc - timedelta(seconds=assigned_timeout_seconds)).strftime("%Y-%m-%d %H:%M:%S")
        async with get_db() as database:
            await database.execute("BEGIN")
            async with database.execute(
                """SELECT id FROM upload_tasks
                   WHERE node_id = ? AND status = 'uploading' AND started_at < ?""",
                (node_id, uploading_cutoff),
            ) as cursor:
                uploading_ids = [int(row[0]) for row in await cursor.fetchall()]
            async with database.execute(
                """SELECT id FROM upload_tasks
                   WHERE node_id = ? AND status = 'assigned' AND assigned_at < ?""",
                (node_id, assigned_cutoff),
            ) as cursor:
                assigned_ids = [int(row[0]) for row in await cursor.fetchall()]
            if not uploading_ids and not assigned_ids:
                await database.rollback()
                return []
            if uploading_ids:
                placeholders = ",".join("?" for _ in uploading_ids)
                await database.execute(
                    f"""UPDATE upload_tasks SET
                       status = CASE
                           WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                               THEN 'oversized'
                           ELSE 'pending'
                       END,
                       assigned_worker = NULL,
                       assigned_at = NULL, started_at = NULL, claim_token = NULL,
                       error_msg = 'timeout recovered'
                       WHERE node_id = ? AND status = 'uploading' AND id IN ({placeholders})""",
                    (limit, node_id, *uploading_ids),
                )
            if assigned_ids:
                placeholders = ",".join("?" for _ in assigned_ids)
                await database.execute(
                    f"""UPDATE upload_tasks SET
                       status = CASE
                           WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                               THEN 'oversized'
                           ELSE 'pending'
                       END,
                       assigned_worker = NULL,
                       assigned_at = NULL, started_at = NULL, claim_token = NULL,
                       error_msg = 'assigned timeout recovered'
                       WHERE node_id = ? AND status = 'assigned' AND id IN ({placeholders})""",
                    (limit, node_id, *assigned_ids),
                )
            await database.commit()
            return list(dict.fromkeys([*uploading_ids, *assigned_ids]))

    async def update_preview(
        self,
        task_id: int,
        page_path: str | None,
        success: bool,
        error_message: str = "",
        actual_size: int | None = None,
    ) -> None:
        """截图结束的放行点。小文件转 pending；超过 Bot 上限转 oversized，不进调度。"""
        limit = _bot_limit()
        preview_note = "" if success else f"preview failed: {error_message}"[:500]
        oversized_note = preview_note or limits.OVERSIZED_REASON
        async with get_db() as database:
            if actual_size is not None and actual_size > 0:
                await database.execute(
                    """UPDATE upload_tasks SET page_path = ?,
                       file_size = CASE
                           WHEN file_size < ? THEN ?
                           ELSE file_size
                       END,
                       status = CASE
                           WHEN (CASE WHEN file_size < ? THEN ? ELSE file_size END) > ?
                                AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                               THEN 'oversized'
                           ELSE 'pending'
                       END,
                       error_msg = CASE
                           WHEN (CASE WHEN file_size < ? THEN ? ELSE file_size END) > ?
                                AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                               THEN ?
                           ELSE ?
                       END
                       WHERE id = ? AND status = 'preparing'""",
                    (
                        page_path,
                        actual_size,
                        actual_size,
                        actual_size,
                        actual_size,
                        limit,
                        actual_size,
                        actual_size,
                        limit,
                        oversized_note[:500],
                        preview_note,
                        task_id,
                    ),
                )
            else:
                await database.execute(
                    """UPDATE upload_tasks SET page_path = ?,
                       status = CASE
                           WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                               THEN 'oversized'
                           ELSE 'pending'
                       END,
                       error_msg = CASE
                           WHEN file_size > ? AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                               THEN ?
                           ELSE ?
                       END
                       WHERE id = ? AND status = 'preparing'""",
                    (page_path, limit, limit, oversized_note[:500], preview_note, task_id),
                )
            await database.commit()

    async def requeue_failed(self, task_id: int) -> str:
        """手动重试一条 failed：次数归零并回 pending。CAS，非 failed 不动。

        返回 ok / not_found / not_failed / missing_file。
        """
        row = await self.get_task_by_id(task_id)
        if row is None:
            return "not_found"
        if str(row.get("status")) != "failed":
            return "not_failed"
        file_path = str(row.get("file_path") or "")
        if not file_path or not Path(file_path).exists():
            return "missing_file"
        platform = str(row.get("platform") or "telegram")
        huge = limits.telegram_bot_blocked(int(row.get("file_size") or 0), platform)
        target = "oversized" if huge else "pending"
        note = limits.OVERSIZED_REASON if huge else "manual retry"
        async with get_db() as database:
            cursor = await database.execute(
                """UPDATE upload_tasks SET status = ?, retry_count = 0,
                   assigned_worker = NULL, assigned_at = NULL, started_at = NULL,
                   finished_at = NULL, error_msg = ?
                   WHERE id = ? AND status = 'failed'""",
                (target, note, task_id),
            )
            await database.commit()
            if cursor.rowcount == 0:
                return "not_failed"
        return "ok"

    async def requeue_all_failed(self) -> tuple[int, int, int]:
        """重置本机 failed。缺文件跳过；超过 Bot 上限改为 oversized，不回到 Bot。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT id, file_path, file_size, platform FROM upload_tasks
                   WHERE node_id = ? AND status = 'failed'""",
                (node_id,),
            ) as cursor:
                rows = await cursor.fetchall()
        ready: list[int] = []
        parked_ids: list[int] = []
        skipped = 0
        for row in rows:
            file_path = str(row[1] or "")
            if not file_path or not Path(file_path).exists():
                skipped += 1
                continue
            if limits.telegram_bot_blocked(int(row[2] or 0), str(row[3] or "telegram")):
                parked_ids.append(int(row[0]))
            else:
                ready.append(int(row[0]))
        retried = 0
        parked = 0
        async with get_db() as database:
            retried = await _requeue_ids(database, ready, "pending", "manual retry")
            parked = await _requeue_ids(database, parked_ids, "oversized", limits.OVERSIZED_REASON)
            await database.commit()
        return retried, skipped, parked

    async def delete_failed(self, task_id: int) -> str:
        """物理删除一条 failed 或 oversized 行。返回 ok / not_found / not_failed。"""
        row = await self.get_task_by_id(task_id)
        if row is None:
            return "not_found"
        if str(row.get("status")) not in {"failed", "oversized"}:
            return "not_failed"
        async with get_db() as database:
            cursor = await database.execute(
                "DELETE FROM upload_tasks WHERE id = ? AND status IN ('failed', 'oversized')",
                (task_id,),
            )
            await database.commit()
            if cursor.rowcount == 0:
                return "not_failed"
        return "ok"

    async def delete_failed_ids(self, task_ids: list[int]) -> int:
        """删除指定 failed 行。非 failed / 不存在的跳过。"""
        ids = [int(task_id) for task_id in task_ids if int(task_id) > 0]
        if not ids:
            return 0
        deleted = 0
        async with get_db() as database:
            for offset in range(0, len(ids), 400):
                chunk = ids[offset : offset + 400]
                placeholders = ",".join("?" * len(chunk))
                cursor = await database.execute(
                    f"DELETE FROM upload_tasks WHERE status = 'failed' AND id IN ({placeholders})",
                    chunk,
                )
                deleted += cursor.rowcount
            await database.commit()
        return deleted

    async def record_unmatched(self, file_path: str, file_name: str, folder_name: str, file_size: int) -> None:
        """没有路由的文件只按本机 node_id 记账，不进入上传队列。"""
        node_id = self._node_id()
        async with get_db() as database:
            await database.execute(
                """INSERT INTO unmatched_files (node_id, file_path, file_name, folder_name, file_size, discovered_at)
                   VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(node_id, file_path) DO UPDATE SET
                     file_name = excluded.file_name,
                     folder_name = excluded.folder_name,
                     file_size = excluded.file_size,
                     discovered_at = CURRENT_TIMESTAMP""",
                (node_id, file_path, file_name, folder_name, file_size),
            )
            await database.commit()

    async def clear_unmatched(self, file_path: str) -> None:
        node_id = self._node_id()
        async with get_db() as database:
            await database.execute(
                "DELETE FROM unmatched_files WHERE node_id = ? AND file_path = ?",
                (node_id, file_path),
            )
            await database.commit()

    async def delete_all_failed(self) -> int:
        """删除本机全部 failed 源行。"""
        node_id = self._node_id()
        async with get_db() as database:
            cursor = await database.execute(
                "DELETE FROM upload_tasks WHERE node_id = ? AND status = 'failed' AND parent_id IS NULL",
                (node_id,),
            )
            await database.commit()
            return cursor.rowcount

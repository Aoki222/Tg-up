"""upload_tasks / unmatched_files 只读查询与看板统计混入类。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..database.connection import get_db


_MTIME_MATCH_SECONDS = 0.01


def _same_fingerprint(stored_mtime: float | None, source_mtime: float | None) -> bool:
    """旧行没有 source_mtime 时只认大小（调用方已比过大小）。两边都有才比时间。"""
    if stored_mtime is None or source_mtime is None:
        return True
    return abs(float(stored_mtime) - float(source_mtime)) < _MTIME_MATCH_SECONDS


def _local_today_utc_bounds() -> tuple[str, str]:
    """返回本地今天 00:00 到明天 00:00 对应的 UTC 时间字符串，方便走 finished_at 索引。"""
    local_now = datetime.now().astimezone()
    start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    fmt = "%Y-%m-%d %H:%M:%S"
    return (
        start_local.astimezone(timezone.utc).strftime(fmt),
        end_local.astimezone(timezone.utc).strftime(fmt),
    )


class TaskQueriesMixin:
    async def find_active_by_file_path(self, file_path: str) -> int | None:
        """未完成任务按本机绝对路径去重。结束的行由 find_ingest_block 再认指纹。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT id FROM upload_tasks
                   WHERE node_id = ? AND file_path = ? AND status NOT IN ('success', 'failed')
                   LIMIT 1""",
                (node_id, file_path),
            ) as cursor:
                row = await cursor.fetchone()
                return int(row[0]) if row else None

    async def find_ingest_block(
        self,
        file_path: str,
        file_size: int,
        source_mtime: float | None,
    ) -> tuple[str, int] | None:
        """自动入库是否该跳过（仅在当前 node_id 范围内比对本地文件指纹）。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT id FROM upload_tasks
                   WHERE node_id = ? AND file_path = ? AND status NOT IN ('success', 'failed')
                   LIMIT 1""",
                (node_id, file_path),
            ) as cursor:
                active = await cursor.fetchone()
            if active is not None:
                return ("active", int(active[0]))
            async with database.execute(
                """SELECT id, status, file_size, source_mtime, after_success
                   FROM upload_tasks
                   WHERE node_id = ? AND file_path = ?
                   ORDER BY id DESC
                   LIMIT 1""",
                (node_id, file_path),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        task_id = int(row[0])
        status = str(row[1])
        if int(row[2]) != int(file_size):
            return None
        if status == "success" and str(row[4] or "") == "delete":
            return ("same", task_id)
        stored_mtime = None if row[3] is None else float(row[3])
        if _same_fingerprint(stored_mtime, source_mtime):
            return ("same", task_id)
        return None

    async def count_active_tasks(self, worker_name: str) -> int:
        """assigned + uploading 都占槽。只数内存队列会在崩溃后低估负载。"""
        counts = await self.count_active_by_workers()
        return int(counts.get(worker_name, 0))

    async def count_active_by_workers(self) -> dict[str, int]:
        """一次查出本机每个 worker 的 assigned+uploading 数量。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT COALESCE(assigned_worker, assigned_bot) AS worker, COUNT(*) AS n
                   FROM upload_tasks
                   WHERE node_id = ?
                     AND status IN ('assigned', 'uploading')
                     AND COALESCE(assigned_worker, assigned_bot) IS NOT NULL
                   GROUP BY worker""",
                (node_id,),
            ) as cursor:
                rows = await cursor.fetchall()
                return {str(row[0]): int(row[1]) for row in rows}

    async def fetch_pending_tasks(self, limit: int, order: str = "oldest") -> list[dict]:
        """只捞本机 node_id 下 Telegram 的 pending。oversized 不在这里。"""
        ordering = {
            "natural": "natural_key ASC, id ASC",
            "created": "source_born_at ASC, file_size ASC, id ASC",
            "smallest": "file_size ASC, source_born_at ASC, id ASC",
        }.get(order, "id ASC")
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                f"""SELECT * FROM upload_tasks
                   WHERE node_id = ?
                     AND status IN ('pending', 'retrying')
                     AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'
                   ORDER BY {ordering} LIMIT ?""",
                (node_id, limit),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def list_failed_root_ids(self) -> list[int]:
        """本机失败列里的源任务。分段失败行另算。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT id FROM upload_tasks
                   WHERE node_id = ? AND status = 'failed' AND parent_id IS NULL
                   ORDER BY id ASC""",
                (node_id,),
            ) as cursor:
                return [int(row[0]) for row in await cursor.fetchall()]

    async def list_oversized_root_ids(self) -> list[int]:
        """本机过大列里的源文件。分段子任务不算。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT id FROM upload_tasks
                   WHERE node_id = ? AND status = 'oversized' AND parent_id IS NULL
                   ORDER BY id ASC""",
                (node_id,),
            ) as cursor:
                return [int(row[0]) for row in await cursor.fetchall()]

    async def list_success_page(
        self,
        *,
        scope: str,
        page: int,
        page_size: int,
        node_id: str | None = None,
        q: str | None = None,
    ) -> tuple[list[dict], int]:
        """成功记录分页。支持 node_id='all' 查看全集群汇总，支持 q 按文件名/目录服务端模糊检索。"""
        target_node = self._resolve_filter_node(node_id)
        where = """status = 'success'
                   AND NOT (parent_id IS NULL AND COALESCE(slice_parts, 0) > 0)"""
        params: list[object] = []
        if target_node is not None:
            where += " AND node_id = ?"
            params.append(target_node)
        if scope == "today":
            start_utc, end_utc = _local_today_utc_bounds()
            where += " AND finished_at >= ? AND finished_at < ?"
            params.extend([start_utc, end_utc])
        search = q.strip() if isinstance(q, str) else ""
        if search:
            like = f"%{search}%"
            where += " AND (file_name ILIKE ? OR COALESCE(folder_name, '') ILIKE ?)"
            params.extend([like, like])
        offset = max(0, page - 1) * page_size
        async with get_db() as database:
            async with database.execute(
                f"SELECT COUNT(*) FROM upload_tasks WHERE {where}",
                params,
            ) as cursor:
                row = await cursor.fetchone()
                total = int(row[0] if row else 0)
            async with database.execute(
                f"""SELECT id, node_id, file_name, file_size, folder_name, finished_at,
                           part_index, part_count, platform, dest_id, remote_id
                    FROM upload_tasks
                    WHERE {where}
                    ORDER BY finished_at DESC NULLS LAST, id DESC
                    LIMIT ? OFFSET ?""",
                [*params, page_size, offset],
            ) as cursor:
                items = [dict(row) for row in await cursor.fetchall()]
        return items, total

    async def list_status_page(
        self, status: str, page: int, page_size: int, *, node_id: str | None = None
    ) -> tuple[list[dict], int]:
        """失败或过大列的分页。支持 node_id='all' 查看全集群汇总。"""
        if status not in {"failed", "oversized"}:
            return [], 0
        target_node = self._resolve_filter_node(node_id)
        where = "status = ?"
        params: list[object] = [status]
        if target_node is not None:
            where += " AND node_id = ?"
            params.append(target_node)
        offset = max(0, page - 1) * page_size
        async with get_db() as database:
            async with database.execute(
                f"SELECT COUNT(*) FROM upload_tasks WHERE {where}",
                params,
            ) as cursor:
                row = await cursor.fetchone()
                total = int(row[0] if row else 0)
            async with database.execute(
                f"""SELECT * FROM upload_tasks
                   WHERE {where}
                   ORDER BY id DESC
                   LIMIT ? OFFSET ?""",
                [*params, page_size, offset],
            ) as cursor:
                items = [dict(item) for item in await cursor.fetchall()]
        return items, total

    async def fetch_preparing_tasks(self) -> list[dict]:
        """启动时把本机未做完的封面任务重新丢给预览池。"""
        node_id = self._node_id()
        async with get_db() as database:
            async with database.execute(
                """SELECT * FROM upload_tasks
                   WHERE node_id = ? AND status = 'preparing'
                   ORDER BY id ASC""",
                (node_id,),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def get_task_by_id(self, task_id: int) -> dict | None:
        """Worker 开工前重读，主要是拿截图回填的 page_path。"""
        async with get_db() as database:
            async with database.execute(
                "SELECT * FROM upload_tasks WHERE id = ?", (task_id,)
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def list_board_tasks(
        self, *, node_id: str | None = None, queue_limit: int = 200
    ) -> list[dict]:
        """看板热快照：全部在途任务 + 有上限的排队/截图任务，防止海量入库拖垮 API 与浏览器。"""
        target_node = self._resolve_filter_node(node_id)
        node_clause = " AND node_id = ?" if target_node is not None else ""
        base_params: list[object] = [target_node] if target_node is not None else []
        capped = max(20, int(queue_limit))
        async with get_db() as database:
            async with database.execute(
                f"""SELECT * FROM upload_tasks
                    WHERE status IN ('assigned', 'uploading'){node_clause}
                    ORDER BY id ASC""",
                base_params,
            ) as cursor:
                inflight = [dict(row) for row in await cursor.fetchall()]
            async with database.execute(
                f"""SELECT * FROM upload_tasks
                    WHERE status IN ('preparing', 'pending', 'retrying'){node_clause}
                    ORDER BY id ASC
                    LIMIT ?""",
                [*base_params, capped],
            ) as cursor:
                queued = [dict(row) for row in await cursor.fetchall()]
        return [*inflight, *queued]

    async def count_board_statuses(self, *, node_id: str | None = None) -> dict[str, int]:
        """看板列计数。支持 node_id='all' 查看全集群汇总。"""
        target_node = self._resolve_filter_node(node_id)
        counts = {
            "preparing": 0,
            "pending": 0,
            "assigned": 0,
            "uploading": 0,
            "oversized": 0,
            "failed": 0,
            "success": 0,
            "success_today": 0,
        }
        node_clause = "AND node_id = ?" if target_node is not None else ""
        node_params: tuple[object, ...] = (target_node,) if target_node is not None else ()
        async with get_db() as database:
            async with database.execute(
                f"""SELECT status, COUNT(*) AS n FROM upload_tasks
                   WHERE status IN (
                       'preparing', 'pending', 'retrying', 'assigned', 'uploading',
                       'oversized', 'failed', 'success'
                     )
                     {node_clause}
                     AND NOT (
                       status = 'success'
                       AND parent_id IS NULL
                       AND COALESCE(slice_parts, 0) > 0
                     )
                   GROUP BY status""",
                node_params,
            ) as cursor:
                rows = await cursor.fetchall()
            start_utc, end_utc = _local_today_utc_bounds()
            async with database.execute(
                f"""SELECT COUNT(*) FROM upload_tasks
                   WHERE status = 'success'
                     {node_clause}
                     AND NOT (
                       parent_id IS NULL
                       AND COALESCE(slice_parts, 0) > 0
                     )
                     AND finished_at >= ? AND finished_at < ?""",
                (*node_params, start_utc, end_utc),
            ) as cursor:
                today = await cursor.fetchone()
                counts["success_today"] = int(today[0] if today else 0)
        for row in rows:
            status = str(row[0])
            n = int(row[1])
            if status == "retrying":
                counts["pending"] += n
            elif status in counts:
                counts[status] = n
        return counts

    async def list_unmatched(self, limit: int = 100, *, node_id: str | None = None) -> list[dict]:
        target_node = self._resolve_filter_node(node_id)
        async with get_db() as database:
            if target_node is not None:
                async with database.execute(
                    """SELECT id, node_id, file_path, file_name, folder_name, file_size, discovered_at
                       FROM unmatched_files WHERE node_id = ? ORDER BY id DESC LIMIT ?""",
                    (target_node, limit),
                ) as cursor:
                    return [dict(row) for row in await cursor.fetchall()]
            async with database.execute(
                """SELECT id, node_id, file_path, file_name, folder_name, file_size, discovered_at
                   FROM unmatched_files ORDER BY id DESC LIMIT ?""",
                (limit,),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def get_tasks_status_by_paths(self, file_paths: list[str]) -> dict[str, dict]:
        """批量获取本机文件在 upload_tasks 和 unmatched_files 中的状态。"""
        if not file_paths:
            return {}
        node_id = self._node_id()
        result: dict[str, dict] = {}
        async with get_db() as database:
            for offset in range(0, len(file_paths), 400):
                chunk = file_paths[offset : offset + 400]
                placeholders = ",".join("?" * len(chunk))
                async with database.execute(
                    f"""SELECT file_path, status, error_msg, id
                        FROM upload_tasks
                        WHERE node_id = ? AND file_path IN ({placeholders})
                        ORDER BY id ASC""",
                    (node_id, *chunk),
                ) as cursor:
                    for row in await cursor.fetchall():
                        r = dict(row)
                        result[r["file_path"]] = {
                            "status": r.get("status") or "pending",
                            "task_id": r.get("id"),
                            "error": r.get("error_msg"),
                        }
                async with database.execute(
                    f"""SELECT file_path
                        FROM unmatched_files
                        WHERE node_id = ? AND file_path IN ({placeholders})""",
                    (node_id, *chunk),
                ) as cursor:
                    for row in await cursor.fetchall():
                        fp = row["file_path"]
                        if fp not in result:
                            result[fp] = {"status": "unmatched"}
        return result

"""PostgreSQL 表结构初始化与向前兼容升级（支持多 VPS node_id 隔离与共享策略同步）。"""

from __future__ import annotations

import os
from pathlib import Path

from ..config import DATABASE_PATH, PROJECT_DIR, get_node_id
from ..logger import get_logger
from .connection import get_db, open_pool

logger = get_logger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS upload_tasks (
    id              BIGSERIAL PRIMARY KEY,
    node_id         TEXT    NOT NULL DEFAULT 'default',
    task_id         TEXT    NOT NULL UNIQUE,
    telegram_msg_id TEXT,
    file_path       TEXT    NOT NULL,
    file_name       TEXT    NOT NULL,
    folder_name     TEXT,
    file_size       BIGINT  NOT NULL DEFAULT 0,
    chat_id         BIGINT  NOT NULL,
    topic_id        BIGINT,
    caption         TEXT    DEFAULT '',

    single_page     INTEGER NOT NULL DEFAULT 0,
    content_page    INTEGER NOT NULL DEFAULT 0,
    page_path       TEXT    DEFAULT NULL,

    status          TEXT    NOT NULL DEFAULT 'pending',

    assigned_bot    TEXT,
    assigned_worker TEXT,
    platform        TEXT    NOT NULL DEFAULT 'telegram',
    dest_id         TEXT,
    dest_extra      TEXT,
    remote_id       TEXT,
    retry_count     INTEGER NOT NULL DEFAULT 0,
    max_retries     INTEGER NOT NULL DEFAULT 3,
    after_success   TEXT    NOT NULL DEFAULT 'keep',
    error_msg       TEXT,
    parent_id       BIGINT,
    part_index      INTEGER,
    part_count      INTEGER,
    slice_parts     INTEGER,
    claim_token     TEXT,
    slice_phase     TEXT,
    source_born_at  DOUBLE PRECISION,
    natural_key     TEXT,
    source_mtime    DOUBLE PRECISION,

    created_at      TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    assigned_at     TEXT,
    started_at      TEXT,
    finished_at     TEXT,
    deleted         INTEGER NOT NULL DEFAULT 0,

    CHECK(status IN ('preparing','pending','assigned','uploading','success','failed','retrying','oversized'))
);

CREATE INDEX IF NOT EXISTS idx_status             ON upload_tasks(status);
CREATE INDEX IF NOT EXISTS idx_node_status        ON upload_tasks(node_id, status);
CREATE INDEX IF NOT EXISTS idx_status_size        ON upload_tasks(status, file_size);
CREATE INDEX IF NOT EXISTS idx_assigned_bot       ON upload_tasks(assigned_bot);
CREATE INDEX IF NOT EXISTS idx_assigned_status    ON upload_tasks(assigned_bot, status);
CREATE INDEX IF NOT EXISTS idx_assigned_worker_status ON upload_tasks(node_id, assigned_worker, status);
CREATE INDEX IF NOT EXISTS idx_file_path_status   ON upload_tasks(node_id, file_path, status);
CREATE INDEX IF NOT EXISTS idx_started_at         ON upload_tasks(started_at);
CREATE INDEX IF NOT EXISTS idx_finished_at        ON upload_tasks(finished_at);
CREATE INDEX IF NOT EXISTS idx_parent_id          ON upload_tasks(parent_id);

CREATE TABLE IF NOT EXISTS upload_slices (
    id            BIGSERIAL PRIMARY KEY,
    node_id       TEXT    NOT NULL DEFAULT 'default',
    parent_id     BIGINT  NOT NULL,
    part_index    INTEGER NOT NULL,
    part_count    INTEGER NOT NULL,
    segment_path  TEXT    NOT NULL,
    segment_size  BIGINT  NOT NULL DEFAULT 0,
    child_task_id BIGINT,
    status        TEXT    NOT NULL DEFAULT 'planned',
    UNIQUE(parent_id, part_index)
);

CREATE INDEX IF NOT EXISTS idx_upload_slices_parent ON upload_slices(parent_id);
CREATE INDEX IF NOT EXISTS idx_upload_slices_child  ON upload_slices(child_task_id);
CREATE INDEX IF NOT EXISTS idx_upload_slices_node   ON upload_slices(node_id, status);

CREATE TABLE IF NOT EXISTS chat_topic (
    id          BIGSERIAL PRIMARY KEY,
    chat_id     BIGINT  NOT NULL,
    topic_id    BIGINT  NOT NULL,
    topic_path  TEXT    NOT NULL,
    created_at  TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    updated_at  TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    UNIQUE(chat_id, topic_path)
);

CREATE INDEX IF NOT EXISTS idx_chat_topic_chat_path
    ON chat_topic(chat_id, topic_path);

CREATE TABLE IF NOT EXISTS unmatched_files (
    id            BIGSERIAL PRIMARY KEY,
    node_id       TEXT    NOT NULL DEFAULT 'default',
    file_path     TEXT    NOT NULL,
    file_name     TEXT    NOT NULL,
    folder_name   TEXT,
    file_size     BIGINT  NOT NULL DEFAULT 0,
    discovered_at TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    UNIQUE(node_id, file_path)
);

CREATE INDEX IF NOT EXISTS idx_unmatched_node ON unmatched_files(node_id);

CREATE TABLE IF NOT EXISTS telegram_channels (
    id           BIGSERIAL PRIMARY KEY,
    account_name TEXT    NOT NULL,
    chat_id      BIGINT  NOT NULL,
    title        TEXT    NOT NULL DEFAULT '',
    type         TEXT    NOT NULL DEFAULT 'group',
    username     TEXT    NOT NULL DEFAULT '',
    is_active    INTEGER NOT NULL DEFAULT 1,
    forum        INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    synced_at    TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    UNIQUE(account_name, chat_id)
);

CREATE INDEX IF NOT EXISTS idx_telegram_channels_active
    ON telegram_channels(account_name, is_active);

CREATE TABLE IF NOT EXISTS telegram_topics (
    id           BIGSERIAL PRIMARY KEY,
    account_name TEXT    NOT NULL DEFAULT '',
    chat_id      BIGINT  NOT NULL,
    topic_id     BIGINT  NOT NULL,
    title        TEXT    NOT NULL DEFAULT '',
    is_active    INTEGER NOT NULL DEFAULT 1,
    updated_at   TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    UNIQUE(chat_id, topic_id)
);

CREATE INDEX IF NOT EXISTS idx_telegram_topics_chat
    ON telegram_topics(chat_id, is_active);

CREATE TABLE IF NOT EXISTS admin_users (
    id                   INTEGER PRIMARY KEY CHECK (id = 1),
    username             TEXT    NOT NULL UNIQUE,
    password_hash        TEXT    NOT NULL,
    must_change_password INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    updated_at           TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_admin_users_username_lower
    ON admin_users(LOWER(username));

CREATE TABLE IF NOT EXISTS admin_sessions (
    id           BIGSERIAL PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES admin_users(id),
    token_hash   TEXT    NOT NULL UNIQUE,
    created_at   TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
    expires_at   TEXT NOT NULL,
    last_seen_at TEXT,
    ip           TEXT DEFAULT '',
    user_agent   TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires
    ON admin_sessions(expires_at);

CREATE TABLE IF NOT EXISTS shared_settings (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    revision     BIGINT  NOT NULL DEFAULT 1,
    toml_content TEXT    NOT NULL,
    updated_by   TEXT    NOT NULL DEFAULT '',
    updated_at   TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS uploader_nodes (
    node_id      TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT DEFAULT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
);
"""


def _auto_import_enabled() -> bool:
    raw = (os.getenv("AUTO_IMPORT_SQLITE") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


async def init_db(db_path: str | Path | None = None, *, auto_import_legacy: bool = True) -> None:
    """初始化 PostgreSQL 表结构与向前兼容补列，并在首次升级时自动迁入老 app.db。"""
    await open_pool(db_path)
    async with get_db(db_path) as db:
        await db.executescript(SCHEMA)
        # 向前兼容已建 PG 库补列
        await db.execute("ALTER TABLE upload_tasks ADD COLUMN IF NOT EXISTS node_id TEXT NOT NULL DEFAULT 'default'")
        await db.execute("ALTER TABLE upload_slices ADD COLUMN IF NOT EXISTS node_id TEXT NOT NULL DEFAULT 'default'")
        await db.execute("ALTER TABLE unmatched_files ADD COLUMN IF NOT EXISTS node_id TEXT NOT NULL DEFAULT 'default'")
        await _backfill_schedule_keys(db)
        await _backfill_destination_columns(db)
        await _park_existing_oversized(db)
        await db.commit()

    if auto_import_legacy and _auto_import_enabled():
        legacy_path = Path((os.getenv("LEGACY_SQLITE_PATH") or "").strip() or DATABASE_PATH)
        if legacy_path.is_file():
            from .migration import import_legacy_sqlite_to_pg

            try:
                stats = await import_legacy_sqlite_to_pg(
                    legacy_path,
                    default_node_id=get_node_id(),
                )
                if any(v > 0 for k, v in stats.items() if k.endswith("_imported")):
                    logger.info("已自动迁入老版 SQLite 数据到 PostgreSQL: %s", stats)
            except Exception:
                logger.warning("自动迁入老版 SQLite 失败（不影响主服务运行）", exc_info=True)

    logger.info("PostgreSQL 数据库初始化完成 (node_id=%s)", get_node_id())


async def register_node_heartbeat(node_id: str, display_name: str = "") -> None:
    """登记/刷新当前上传节点的存在感，供看板节点筛选下拉框展示人类可读名称。"""
    async with get_db() as db:
        await db.execute(
            """INSERT INTO uploader_nodes (node_id, display_name, last_seen_at)
               VALUES (?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(node_id) DO UPDATE SET
                   display_name = EXCLUDED.display_name,
                   last_seen_at = CURRENT_TIMESTAMP""",
            (node_id, display_name or node_id),
        )
        await db.commit()


async def list_registered_nodes() -> list[dict]:
    async with get_db() as db:
        async with db.execute(
            "SELECT node_id, display_name, last_seen_at FROM uploader_nodes ORDER BY node_id"
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                {
                    "node_id": str(r[0]),
                    "display_name": str(r[1] or r[0]),
                    "last_seen_at": str(r[2] or ""),
                }
                for r in rows
            ]


async def _backfill_schedule_keys(db) -> None:
    """未完成的旧任务补上自然序键和落盘时间。已完成的行不碰磁盘。"""
    from ..domain.schedule_key import (
        UNKNOWN_SOURCE_BORN,
        child_natural_key,
        extract_source_born_at,
        make_natural_key,
    )

    async with db.execute(
        """SELECT id, file_path, parent_id, part_index
           FROM upload_tasks
           WHERE status NOT IN ('success', 'failed')
             AND (natural_key IS NULL OR TRIM(natural_key) = '' OR source_born_at IS NULL)"""
    ) as cursor:
        rows = list(await cursor.fetchall())
    if not rows:
        return
    parent_ids = sorted({int(row[2]) for row in rows if row[2] is not None})
    parents: dict[int, tuple[str, float]] = {}
    if parent_ids:
        placeholders = ",".join("?" for _ in parent_ids)
        async with db.execute(
            f"""SELECT id, file_path, natural_key, source_born_at
                FROM upload_tasks WHERE id IN ({placeholders})""",
            parent_ids,
        ) as cursor:
            for parent_id, path, key, born in await cursor.fetchall():
                parent_key = str(key or "").strip() or make_natural_key(str(path or ""))
                parent_born = float(born) if born is not None else UNKNOWN_SOURCE_BORN
                parents[int(parent_id)] = (parent_key, parent_born)
    for row_id, path, parent_id, part_index in rows:
        if parent_id is not None:
            parent_key, parent_born = parents.get(
                int(parent_id),
                (make_natural_key(str(path or "")), UNKNOWN_SOURCE_BORN),
            )
            key = child_natural_key(parent_key, int(part_index or 0))
            born = parent_born
        else:
            key = make_natural_key(str(path or ""))
            born = extract_source_born_at(Path(str(path or "")))
        await db.execute(
            "UPDATE upload_tasks SET natural_key = ?, source_born_at = ? WHERE id = ?",
            (key, born, int(row_id)),
        )


async def _park_existing_oversized(db) -> int:
    """启动时把已经超过 Bot 上限的待传/失败/在途任务拉出自动调度。"""
    from ..domain import limits

    cursor = await db.execute(
        """UPDATE upload_tasks
           SET status = 'oversized',
               assigned_worker = NULL,
               assigned_bot = NULL,
               assigned_at = NULL,
               started_at = NULL,
               error_msg = CASE
                   WHEN error_msg IS NULL OR TRIM(error_msg) = '' THEN ?
                   ELSE error_msg
               END
           WHERE status IN ('pending', 'retrying', 'failed', 'assigned', 'uploading')
             AND file_size > ?
             AND COALESCE(NULLIF(platform, ''), 'telegram') = 'telegram'""",
        (limits.OVERSIZED_REASON, limits.TELEGRAM_BOT_MAX_BYTES),
    )
    count = int(cursor.rowcount or 0)
    if count:
        logger.info("超过 2GB 的任务已改为过大，不自动分配: %s", count)
    return count


async def _backfill_destination_columns(db) -> None:
    """旧行没有通用目的地列时，用 Telegram 列补上。已有值不覆盖。"""
    await db.execute(
        """UPDATE upload_tasks
           SET platform = 'telegram'
           WHERE platform IS NULL OR platform = ''"""
    )
    await db.execute(
        """UPDATE upload_tasks
           SET dest_id = CAST(chat_id AS TEXT)
           WHERE (dest_id IS NULL OR dest_id = '') AND chat_id IS NOT NULL"""
    )
    await db.execute(
        """UPDATE upload_tasks
           SET dest_extra = CAST(topic_id AS TEXT)
           WHERE (dest_extra IS NULL OR dest_extra = '') AND topic_id IS NOT NULL"""
    )
    await db.execute(
        """UPDATE upload_tasks
           SET remote_id = telegram_msg_id
           WHERE (remote_id IS NULL OR remote_id = '') AND telegram_msg_id IS NOT NULL"""
    )
    await db.execute(
        """UPDATE upload_tasks
           SET assigned_worker = assigned_bot
           WHERE (assigned_worker IS NULL OR assigned_worker = '') AND assigned_bot IS NOT NULL"""
    )

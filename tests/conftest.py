import os
import asyncpg
import pytest

from src.database.connection import close_pool, normalize_pg_dsn
from src.database.init import SCHEMA

os.environ.setdefault("API_ID", "1")
os.environ.setdefault("API_HASH", "ci_test_hash")
os.environ.setdefault("NODE_ID", "test-node")
os.environ.setdefault("AUTO_IMPORT_SQLITE", "false")
os.environ.setdefault(
    "TEST_PG_DSN",
    "postgresql://cba_user:cba_password_2026@127.0.0.1:5432/tg_up_test",
)
os.environ.setdefault("DATABASE_URL", os.environ["TEST_PG_DSN"])

_schema_ready = False
_db_dirty = True
_orig_create_pool = asyncpg.create_pool


async def _tracked_create_pool(*args, **kwargs):
    global _db_dirty
    _db_dirty = True
    return await _orig_create_pool(*args, **kwargs)


asyncpg.create_pool = _tracked_create_pool


@pytest.fixture(autouse=True)
async def _isolate_pg_database():
    """仅在上一个用例触碰过 PG 时清空 tg_up_test 表，兼顾严格隔离与测试速度。"""
    global _schema_ready, _db_dirty
    if not _schema_ready or _db_dirty:
        dsn = normalize_pg_dsn(os.environ["DATABASE_URL"])
        conn = await asyncpg.connect(dsn)
        try:
            if not _schema_ready:
                await conn.execute(SCHEMA)
                _schema_ready = True
            await conn.execute(
                """TRUNCATE TABLE
                    upload_tasks,
                    upload_slices,
                    chat_topic,
                    unmatched_files,
                    telegram_channels,
                    telegram_topics,
                    admin_sessions,
                    admin_users,
                    shared_settings,
                    uploader_nodes
                   RESTART IDENTITY CASCADE"""
            )
            _db_dirty = False
        finally:
            await conn.close()
    yield
    await close_pool()

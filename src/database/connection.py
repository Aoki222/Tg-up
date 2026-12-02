"""进程内 SQLite 小池：启动打开，用完归还，退出关掉。

WAL + busy_timeout。池固定 4 条长连接，不是每次 SQL 新建，也不是大连接池。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from ..config import DATABASE_PATH
from ..logger import get_logger

logger = get_logger(__name__)

POOL_SIZE = 4

_pool: asyncio.Queue[aiosqlite.Connection] | None = None
_connections: list[aiosqlite.Connection] = []
_pool_path: Path | None = None
_open_lock: asyncio.Lock | None = None
_replacement_tasks: set[asyncio.Task] = set()


def _lock() -> asyncio.Lock:
    global _open_lock
    if _open_lock is None:
        _open_lock = asyncio.Lock()
    return _open_lock


async def _configure(db: aiosqlite.Connection) -> None:
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA foreign_keys = ON")
    await db.execute("PRAGMA busy_timeout = 5000")
    await db.execute("PRAGMA journal_mode = WAL")
    await db.execute("PRAGMA synchronous = NORMAL")


async def _create_connection(path: Path) -> aiosqlite.Connection:
    db = await aiosqlite.connect(path)
    await _configure(db)
    return db


async def open_pool(path: Path | None = None) -> None:
    """打开固定数量的长连接。同一路径重复调用是空操作。"""
    global _pool, _connections, _pool_path
    db_path = Path(path or DATABASE_PATH)
    async with _lock():
        if _pool is not None and _pool_path == db_path:
            return
        if _pool is not None:
            await _close_pool_locked()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        pool: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue()
        connections: list[aiosqlite.Connection] = []
        for _ in range(POOL_SIZE):
            db = await _create_connection(db_path)
            connections.append(db)
            await pool.put(db)
        _connections = connections
        _pool = pool
        _pool_path = db_path
        logger.info("SQLite 连接池已打开 size=%s path=%s", POOL_SIZE, db_path)


async def _close_pool_locked() -> None:
    global _pool, _connections, _pool_path
    connections = list(_connections)
    _pool = None
    _connections = []
    _pool_path = None
    for db in connections:
        try:
            await db.close()
        except Exception:
            logger.exception("关闭 SQLite 连接失败")
    try:
        from ..adapters.admin_auth import clear_session_cache

        clear_session_cache()
    except Exception:
        pass


def pool_is_open() -> bool:
    """连接池是否已经由启动流程打开。单测不应被顺带拉起。"""
    return _pool is not None


async def close_pool() -> None:
    pending = list(_replacement_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    async with _lock():
        await _close_pool_locked()


@asynccontextmanager
async def get_db():
    """从池里借一条连接，用完归还。尚未 open 时自动按默认路径打开。

    取消安全：正常路径同步 put_nowait 归还（无 await，不会被取消打断）；
    被取消或回滚失败时，旧连接作废，由后台任务补一条新的进池。
    """
    if _pool is None:
        await open_pool()
    pool = _pool
    if pool is None:
        raise RuntimeError("SQLite 连接池未打开")
    db = await pool.get()
    healthy = True
    cancelled: BaseException | None = None
    try:
        yield db
    finally:
        try:
            if db.in_transaction:
                await db.rollback()
        except asyncio.CancelledError as exc:
            healthy = False
            cancelled = exc
        except BaseException:
            logger.warning("归还连接前回滚失败，换一条新连接")
            healthy = False
        if healthy:
            pool.put_nowait(db)
        elif cancelled is not None:
            task = asyncio.get_running_loop().create_task(_retire_and_replace(pool, db))
            _replacement_tasks.add(task)
            task.add_done_callback(_replacement_tasks.discard)
        else:
            await _retire_and_replace(pool, db)
        if cancelled is not None:
            raise cancelled


async def _retire_and_replace(
    pool: asyncio.Queue[aiosqlite.Connection], broken: aiosqlite.Connection
) -> None:
    """作废一条连接，并在原池里补上一条新的，保证池容量不缩水。"""
    try:
        await broken.close()
    except BaseException:
        pass
    async with _lock():
        if _pool is not pool or _pool_path is None:
            return
        try:
            new_db = await _create_connection(_pool_path)
        except Exception:
            logger.exception("重建 SQLite 连接失败")
            return
        if broken in _connections:
            _connections.remove(broken)
        _connections.append(new_db)
        pool.put_nowait(new_db)
        logger.info("已重建并补充一条 SQLite 连接到连接池")

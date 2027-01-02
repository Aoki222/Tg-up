"""纯 PostgreSQL 异步连接池（asyncpg），提供与原 DB 仓储层一致的轻量事务封装。"""

from __future__ import annotations

import asyncio
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

import asyncpg

from ..config import DATABASE_PATH, DATABASE_URL as DEFAULT_DATABASE_URL
from ..logger import get_logger

logger = get_logger(__name__)

POOL_SIZE = 4
MAX_POOL_SIZE = 20

_pool: asyncpg.Pool | None = None
_pool_dsn: str | None = None
_pool_loop: asyncio.AbstractEventLoop | None = None
_open_lock: asyncio.Lock | None = None
_open_lock_loop: asyncio.AbstractEventLoop | None = None

_UTC_NOW_SQL = "to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')"
_CURRENT_TS_RE = re.compile(r"\bCURRENT_TIMESTAMP\b", re.IGNORECASE)


def _lock() -> asyncio.Lock:
    global _open_lock, _open_lock_loop
    loop = asyncio.get_running_loop()
    if _open_lock is None or _open_lock_loop is not loop:
        _open_lock = asyncio.Lock()
        _open_lock_loop = loop
    return _open_lock


def normalize_pg_dsn(raw: str) -> str:
    """将常见 PostgreSQL URL 规范为 asyncpg 可接受的 postgresql:// DSN。"""
    dsn = (raw or "").strip()
    if not dsn:
        raise RuntimeError("未配置 PostgreSQL 连接串 (DATABASE_URL)")
    if dsn.startswith("postgresql+asyncpg://"):
        return "postgresql://" + dsn[len("postgresql+asyncpg://") :]
    if dsn.startswith("postgresql+psycopg"):
        return "postgresql://" + dsn.split("://", 1)[1]
    if dsn.startswith("postgres://"):
        return "postgresql://" + dsn[len("postgres://") :]
    if not dsn.startswith("postgresql://"):
        raise ValueError("DATABASE_URL 必须是 PostgreSQL 连接串（如 postgresql://user:pass@host:5432/tg_up）")
    return dsn


def resolve_pg_dsn(target: str | Path | None = None) -> str:
    """解析目标 DSN。兼容旧单测传入 Path 的调用（自动回退到 TEST_PG_DSN / DATABASE_URL）。"""
    if isinstance(target, str) and ("://" in target):
        return normalize_pg_dsn(target)
    env_dsn = (
        os.getenv("DATABASE_URL")
        or os.getenv("TEST_PG_DSN")
        or DEFAULT_DATABASE_URL
        or ""
    ).strip()
    return normalize_pg_dsn(env_dsn)


def translate_sql(sql: str) -> str:
    """安全将 ? 占位符转为 $1, $2...（跳过单引号字符串和注释），并统一 CURRENT_TIMESTAMP 为 UTC 文本。"""
    out: list[str] = []
    idx = 0
    param_no = 0
    n = len(sql)
    in_single = False
    in_double = False
    while idx < n:
        ch = sql[idx]
        if in_single:
            out.append(ch)
            if ch == "'":
                if idx + 1 < n and sql[idx + 1] == "'":
                    out.append("'")
                    idx += 2
                    continue
                in_single = False
            idx += 1
            continue
        if in_double:
            out.append(ch)
            if ch == '"':
                in_double = False
            idx += 1
            continue
        if ch == "-" and idx + 1 < n and sql[idx + 1] == "-":
            end = sql.find("\n", idx)
            if end == -1:
                out.append(sql[idx:])
                break
            out.append(sql[idx : end + 1])
            idx = end + 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            idx += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            idx += 1
            continue
        if ch == "?":
            param_no += 1
            out.append(f"${param_no}")
            idx += 1
            continue
        if (ch == "C" or ch == "c") and sql[idx : idx + 17].upper() == "CURRENT_TIMESTAMP":
            prev_ok = idx == 0 or not (sql[idx - 1].isalnum() or sql[idx - 1] == "_")
            next_pos = idx + 17
            next_ok = next_pos >= n or not (sql[next_pos].isalnum() or sql[next_pos] == "_")
            if prev_ok and next_ok:
                out.append(_UTC_NOW_SQL)
                idx = next_pos
                continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _split_sql_statements(script: str) -> list[str]:
    """按分号拆分多条 DDL/SQL（正确跳过单引号字符串与 -- 注释）。"""
    stmts: list[str] = []
    buf: list[str] = []
    idx = 0
    n = len(script)
    in_single = False
    while idx < n:
        ch = script[idx]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if idx + 1 < n and script[idx + 1] == "'":
                    buf.append("'")
                    idx += 2
                    continue
                in_single = False
            idx += 1
            continue
        if ch == "-" and idx + 1 < n and script[idx + 1] == "-":
            end = script.find("\n", idx)
            if end == -1:
                break
            idx = end + 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            idx += 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
            idx += 1
            continue
        buf.append(ch)
        idx += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def _parse_rowcount(status: str) -> int:
    if not status:
        return 0
    parts = status.strip().split()
    if parts and parts[-1].isdigit():
        return int(parts[-1])
    return 0


class PgCursor:
    """兼容 aiosqlite.Cursor 的只读结果游标（支持 fetchone/fetchall/rowcount/lastrowid 与 async with）。"""

    def __init__(
        self,
        rows: list[asyncpg.Record] | None = None,
        *,
        rowcount: int = 0,
        lastrowid: int | None = None,
    ) -> None:
        self._rows = rows or []
        self._pos = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    async def fetchone(self) -> asyncpg.Record | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    async def fetchall(self) -> list[asyncpg.Record]:
        if self._pos == 0:
            self._pos = len(self._rows)
            return list(self._rows)
        rest = self._rows[self._pos :]
        self._pos = len(self._rows)
        return list(rest)

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> "PgCursor":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _ExecuteAwaitable:
    """同时支持 `cursor = await db.execute(...)` 和 `async with db.execute(...) as cursor:`。"""

    def __init__(self, coro) -> None:
        self._coro = coro
        self._cursor: PgCursor | None = None

    def __await__(self):
        return self._coro.__await__()

    async def __aenter__(self) -> PgCursor:
        self._cursor = await self._coro
        return self._cursor

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class PgConnection:
    """围绕单条 asyncpg 连接的事务封装，兼容原 get_db() 的使用方式。"""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn
        self._tx: asyncpg.transaction.Transaction | None = None
        self._closed: bool = False

    async def _ensure_tx(self) -> None:
        if self._tx is None:
            self._tx = self._conn.transaction()
            await self._tx.start()

    async def _do_execute(self, sql: str, params: Sequence[Any] = ()) -> PgCursor:
        stripped = sql.strip()
        upper = stripped.upper()
        if upper in {"BEGIN", "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE", "BEGIN DEFERRED"}:
            await self._ensure_tx()
            return PgCursor()
        if upper == "COMMIT":
            await self.commit()
            return PgCursor()
        if upper == "ROLLBACK":
            await self.rollback()
            return PgCursor()

        pg_sql = translate_sql(stripped)
        args = tuple(params) if params is not None else ()

        is_write_cte = upper.startswith("WITH") and any(
            kw in upper for kw in ("INSERT ", "UPDATE ", "DELETE ")
        )
        is_read = (upper.startswith(("SELECT", "SHOW", "EXPLAIN")) or (upper.startswith("WITH") and not is_write_cte))
        has_returning = "RETURNING" in upper

        if not is_read:
            await self._ensure_tx()

        if is_read or has_returning:
            rows = await self._conn.fetch(pg_sql, *args)
            lastrowid: int | None = None
            if has_returning and rows and len(rows[0]) >= 1:
                try:
                    lastrowid = int(rows[0][0])
                except (TypeError, ValueError):
                    lastrowid = None
            return PgCursor(rows, rowcount=len(rows), lastrowid=lastrowid)

        status = await self._conn.execute(pg_sql, *args)
        return PgCursor([], rowcount=_parse_rowcount(status))

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _ExecuteAwaitable:
        return _ExecuteAwaitable(self._do_execute(sql, params))

    async def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> PgCursor:
        items = [tuple(p) for p in seq_of_params]
        if not items:
            return PgCursor(rowcount=0)
        await self._ensure_tx()
        pg_sql = translate_sql(sql.strip())
        await self._conn.executemany(pg_sql, items)
        return PgCursor(rowcount=len(items))

    async def executescript(self, script: str) -> None:
        await self._ensure_tx()
        for stmt in _split_sql_statements(script):
            pg_sql = translate_sql(stmt)
            await self._conn.execute(pg_sql)

    async def commit(self) -> None:
        if self._tx is not None:
            tx = self._tx
            self._tx = None
            await tx.commit()

    async def rollback(self) -> None:
        if self._tx is not None:
            tx = self._tx
            self._tx = None
            await tx.rollback()

    async def close(self) -> None:
        if self._tx is not None:
            try:
                await self._tx.rollback()
            except Exception:
                pass
            self._tx = None
        self._closed = True
        try:
            self._conn.terminate()
        except Exception:
            try:
                await self._conn.close()
            except Exception:
                pass

    async def advisory_xact_lock(self, key: str) -> None:
        """在当前事务中申请 PostgreSQL 64 位咨询锁，事务提交/回滚时自动释放（防多机并发重复建话题）。"""
        await self._ensure_tx()
        await self._conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)


async def open_pool(path: str | Path | None = None) -> None:
    """打开 PostgreSQL 异步连接池。同 DSN + 同事件循环重复调用是空操作。"""
    global _pool, _pool_dsn, _pool_loop
    dsn = resolve_pg_dsn(path)
    loop = asyncio.get_running_loop()
    async with _lock():
        if _pool is not None and _pool_dsn == dsn and _pool_loop is loop:
            return
        if _pool is not None:
            await _close_pool_locked()
        pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=POOL_SIZE,
            max_size=MAX_POOL_SIZE,
            command_timeout=30.0,
        )
        _pool = pool
        _pool_dsn = dsn
        _pool_loop = loop
        logger.info("PostgreSQL 连接池已打开 min=%s max=%s", POOL_SIZE, MAX_POOL_SIZE)


async def _close_pool_locked() -> None:
    global _pool, _pool_dsn, _pool_loop
    pool = _pool
    loop = _pool_loop
    _pool = None
    _pool_dsn = None
    _pool_loop = None
    if pool is not None:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if loop is current_loop:
            try:
                await pool.close()
            except Exception:
                logger.exception("关闭 PostgreSQL 连接池失败")
    try:
        from ..adapters.admin_auth import clear_session_cache

        clear_session_cache()
    except Exception:
        pass


def pool_is_open() -> bool:
    return _pool is not None


async def close_pool() -> None:
    async with _lock():
        await _close_pool_locked()


@asynccontextmanager
async def get_db(path: str | Path | None = None) -> AsyncIterator[PgConnection]:
    """从连接池借一条 PostgreSQL 连接，退出时自动回滚未提交事务并归还连接池。"""
    if _pool is None or _pool_loop is not asyncio.get_running_loop():
        await open_pool(path)
    pool = _pool
    assert pool is not None
    raw_conn = await pool.acquire()
    wrapper = PgConnection(raw_conn)
    try:
        yield wrapper
    except BaseException:
        if not wrapper._closed:
            try:
                if not raw_conn.is_closed():
                    await wrapper.rollback()
            except Exception:
                pass
        raise
    finally:
        if not wrapper._closed:
            try:
                if not raw_conn.is_closed():
                    await wrapper.rollback()
            except Exception:
                pass
        try:
            await pool.release(raw_conn)
        except Exception:
            pass


@asynccontextmanager
async def pg_advisory_lock(key: str, path: str | Path | None = None) -> AsyncIterator[PgConnection]:
    """跨多台 VPS 的分布式互斥临界区（基于 PostgreSQL pg_advisory_xact_lock）。"""
    async with get_db(path) as db:
        await db.advisory_xact_lock(key)
        yield db
        await db.commit()

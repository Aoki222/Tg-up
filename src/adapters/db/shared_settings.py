"""shared_settings 表：在 PostgreSQL 中共享 upload.toml 策略，多台 VPS 按 revision 自动热同步。"""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path

from ...config import get_node_id
from ...database.connection import get_db, pool_is_open
from ...domain.settings_hub import SettingsHub
from ...domain.upload_toml import render_upload_toml
from ...logger import get_logger

logger = get_logger(__name__)

# 仅在多节点间同步的集群级策略键；单机路径、并发与硬件调优保留各节点本地配置，防止多机互踩。
_NODE_LOCAL_KEYS = frozenset({
    "watch_enabled",
    "observer_roots",
    "observer_paths",
    "observer_path",
    "routes",
    "page_dir",
    "archive_dir",
    "concurrency",
    "engine",
})


def merge_shared_toml_into_local(local_text: str, remote_text: str) -> str:
    """将远端共享策略合并到本地 upload.toml，严格保留本机的物理路径、路由、并发与引擎参数。"""
    remote_clean = (remote_text or "").strip()
    if not remote_clean:
        return local_text
    local_clean = (local_text or "").strip()
    if not local_clean:
        return remote_text
    try:
        local_data = tomllib.loads(local_clean)
        remote_data = tomllib.loads(remote_clean)
    except Exception:
        logger.warning("解析本地或远端 upload.toml 失败，保留本地配置", exc_info=True)
        return local_text

    merged = dict(local_data)
    for key, value in remote_data.items():
        if key in _NODE_LOCAL_KEYS:
            continue
        merged[key] = value
    if "chat_id" not in merged:
        merged["chat_id"] = int(remote_data.get("chat_id", 0))
    return render_upload_toml(merged)


async def get_shared_revision() -> int | None:
    if not pool_is_open():
        return None
    async with get_db() as db:
        async with db.execute("SELECT revision FROM shared_settings WHERE id = 1") as cursor:
            row = await cursor.fetchone()
            return int(row[0]) if row is not None else None


async def load_shared_settings() -> tuple[int, str] | None:
    if not pool_is_open():
        return None
    async with get_db() as db:
        async with db.execute(
            "SELECT revision, toml_content FROM shared_settings WHERE id = 1"
        ) as cursor:
            row = await cursor.fetchone()
            if row is None:
                return None
            return int(row[0]), str(row[1])


async def save_shared_settings(toml_content: str, updated_by: str | None = None) -> int:
    """将整份 upload.toml 写入 PG 并原子递增 revision。"""
    actor = (updated_by or get_node_id()).strip()
    async with get_db() as db:
        cursor = await db.execute(
            """INSERT INTO shared_settings (id, revision, toml_content, updated_by, updated_at)
               VALUES (1, 1, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(id) DO UPDATE SET
                   revision = shared_settings.revision + 1,
                   toml_content = EXCLUDED.toml_content,
                   updated_by = EXCLUDED.updated_by,
                   updated_at = CURRENT_TIMESTAMP
               RETURNING revision""",
            (toml_content, actor),
        )
        await db.commit()
        row = await cursor.fetchone()
        return int(row[0]) if row else 1


def _write_toml_atomic(target: Path, text: str) -> None:
    temp = target.with_suffix(".toml.sync.tmp")
    temp.write_text(text, encoding="utf-8")
    try:
        temp.replace(target)
    except OSError:
        shutil.copy2(temp, target)
        temp.unlink(missing_ok=True)


async def bootstrap_shared_settings(hub: SettingsHub, node_id: str | None = None) -> int | None:
    """启动对齐：PG 已有策略则拉取覆盖本机；PG 为空则把本机 upload.toml 推送为初始版本。"""
    if not pool_is_open():
        return None
    existing = await load_shared_settings()
    if existing is None:
        if hub.config_path.is_file():
            content = hub.config_path.read_text(encoding="utf-8")
            rev = await save_shared_settings(content, updated_by=node_id)
            setattr(hub, "_pg_revision", rev)
            logger.info("已将本地 upload.toml 初始化到 PostgreSQL shared_settings (revision=%s)", rev)
            return rev
        return None

    rev, content = existing
    current_text = hub.config_path.read_text(encoding="utf-8") if hub.config_path.is_file() else ""
    merged = merge_shared_toml_into_local(current_text, content)
    if merged.strip() and merged != current_text:
        _write_toml_atomic(hub.config_path, merged)
        hub.reload_if_changed()
        logger.info("启动时已从 PostgreSQL 合并共享上传策略 (revision=%s，保留本机路径与并发)", rev)
    setattr(hub, "_pg_revision", rev)
    return rev


async def push_hub_to_pg(hub: SettingsHub, node_id: str | None = None) -> int | None:
    """Web API 保存策略后推送到 PG，供其他 VPS 10 秒内自动热同步。"""
    if not pool_is_open() or not hub.config_path.is_file():
        return None
    try:
        content = hub.config_path.read_text(encoding="utf-8")
        rev = await save_shared_settings(content, updated_by=node_id)
        setattr(hub, "_pg_revision", rev)
        return rev
    except Exception:
        logger.warning("推送 upload.toml 到 PostgreSQL shared_settings 失败", exc_info=True)
        return None


async def sync_hub_from_pg_if_newer(hub: SettingsHub) -> bool:
    """轻量轮询：仅查 revision，变化时拉取最新策略并热加载。"""
    if not pool_is_open():
        return False
    try:
        remote_rev = await get_shared_revision()
        local_rev = getattr(hub, "_pg_revision", None)
        if remote_rev is None or (local_rev is not None and remote_rev <= local_rev):
            return False
        loaded = await load_shared_settings()
        if loaded is None:
            return False
        rev, content = loaded
        if content.strip():
            current_text = hub.config_path.read_text(encoding="utf-8") if hub.config_path.is_file() else ""
            merged = merge_shared_toml_into_local(current_text, content)
            if merged.strip() and merged != current_text:
                _write_toml_atomic(hub.config_path, merged)
            changed = hub.reload_if_changed()
            setattr(hub, "_pg_revision", rev)
            if changed:
                logger.info("已从 PostgreSQL 热合并共享上传策略 (revision=%s，保留本机路径与并发)", rev)
            return changed
        setattr(hub, "_pg_revision", rev)
        return False
    except Exception:
        logger.debug("检查 PostgreSQL 共享策略版本失败", exc_info=True)
        return False

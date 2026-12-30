"""应用运行时目录监听、Session 同步与 Worker 启停控制混入类。"""

from __future__ import annotations

import asyncio
import json

from ..adapters.after_upload import ConfigurableAfterUpload
from ..adapters.session_login import unlink_session
from ..adapters.sessions import SessionPool
from ..adapters.task_store import TaskRepository
from ..adapters.telegram.topic_sync import attach_topic_event_handlers, sync_configured_chat_topics
from ..adapters.telegram_transport import FAST_UPLOAD_WORKERS, TelegramTransport
from ..domain.settings_hub import SettingsHub
from ..logger import get_logger
from ..utils.sender_pool import SenderPool
from .schedule import UploadScheduler
from .worker import UploadWorker

logger = get_logger(__name__)


def _session_kind(session_dir, name: str) -> str:
    """读取 session 旁路元数据，供群组选择时区分个人号与 Bot。"""
    meta_path = session_dir / f"{name}.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            return "bot" if meta.get("is_bot") else "user"
        except (OSError, json.JSONDecodeError):
            pass
    if name.startswith("bot_"):
        return "bot"
    if name.startswith("user_"):
        return "user"
    return "unknown"


class ApplicationRuntimeMixin:
    async def _sync_watch_paths(self) -> None:
        """配置里的监听目录和 watchdog 对齐；新加的目录补扫已有文件。同时处理单目录路由从禁用变为启用的局部补扫。"""
        if self._watcher is None or self._settings_hub is None or self._file_queue is None:
            return
        settings = self._settings_hub.get()
        if not settings.watch_enabled:
            usable = []
        elif settings.observer_roots:
            usable = [root.path for root in settings.observer_roots if root.enabled and root.path.is_dir()]
        else:
            usable = [path for path in settings.observer_paths if path.is_dir()]
        added = self._watcher.apply_paths(usable)
        if added:
            self._schedule_scan(
                added, settings.watch_extensions, f"物理监听目录更新 {[str(p) for p in added]}"
            )

        if settings.watch_enabled:
            current_active_routes = {
                route.path.resolve()
                for route in settings.routes
                if route.enabled and route.path.is_dir()
            }
            reactivated = current_active_routes - self._last_active_routes
            if reactivated:
                self._schedule_scan(
                    list(reactivated),
                    settings.watch_extensions,
                    f"路由重新启用 {[str(p) for p in reactivated]}",
                )
            self._last_active_routes = current_active_routes
        else:
            self._last_active_routes = set()

    async def _sync_sessions(
        self,
        session_pool: SessionPool,
        scheduler: UploadScheduler,
        repository: TaskRepository,
        after_upload: ConfigurableAfterUpload,
        settings_hub: SettingsHub,
    ) -> None:
        """按磁盘 session 和禁用名单同步 Worker，连接 SessionPool、Scheduler 与任务回收。"""
        async with self._session_lock:
            await self._sync_sessions_locked(
                session_pool, scheduler, repository, after_upload, settings_hub
            )

    async def _sync_sessions_locked(
        self,
        session_pool: SessionPool,
        scheduler: UploadScheduler,
        repository: TaskRepository,
        after_upload: ConfigurableAfterUpload,
        settings_hub: SettingsHub,
    ) -> None:
        """调用方已持有 _session_lock。"""
        discovered = session_pool.list_files()
        for name, session_path in discovered.items():
            kind = self._known_kind(session_pool, name)
            if kind == "user":
                await self._sync_user_locked(
                    name, session_path, session_pool, scheduler, repository, after_upload, settings_hub
                )
                continue
            if name in self._disabled:
                if name in scheduler.worker_map:
                    await self._unload_worker(name, reason="worker disabled", in_flight_timeout=0)
                continue
            if name in scheduler.worker_map:
                continue
            client = await session_pool.ensure_client(name, session_path)
            if client is None:
                continue
            kind = session_pool.kinds.get(name) or kind
            if kind == "user":
                await self._sync_user_locked(
                    name, session_path, session_pool, scheduler, repository, after_upload, settings_hub
                )
                continue
            await self._register_worker(
                name, session_path, client, kind or "bot", session_pool, scheduler, repository, after_upload, settings_hub
            )

        for name in list(scheduler.worker_map):
            if name not in discovered:
                await self._unload_worker(name, reason="session file removed", in_flight_timeout=0)
                logger.info("已卸载 worker: %s", name)
                continue
            kind = self._known_kind(session_pool, name)
            if kind == "user":
                if self._user_accounts.closed(name) or not self._user_accounts.uploads(name):
                    await self._stop_upload(name, reason="user left upload")
                continue
            if name in self._disabled:
                await self._unload_worker(name, reason="worker disabled", in_flight_timeout=0)
                logger.info("已卸载 worker: %s", name)

        for name in list(session_pool.clients):
            if name in discovered:
                continue
            await self._disconnect_resident(name)

    def _known_kind(self, session_pool, name: str) -> str:
        kind = _session_kind(session_pool.session_dir, name)
        if kind == "unknown":
            kind = session_pool.kinds.get(name, "unknown")
        return kind

    async def _sync_user_locked(
        self, name, session_path, session_pool, scheduler, repository, after_upload, settings_hub
    ) -> None:
        """个人号默认只保持连接。upload 为真才注册成 Worker。"""
        if name in self._disabled:
            self._user_accounts.set_closed(name, True)
            self._disabled.discard(name)
        if self._user_accounts.closed(name):
            if name in scheduler.worker_map:
                await self._stop_upload(name, reason="user closed")
            await self._disconnect_resident(name)
            return
        client = await session_pool.ensure_client(name, session_path)
        if client is None:
            return
        if not self._channel_cache.has_account(name):
            try:
                await self._channel_cache.full_sync(name, client)
            except Exception:
                logger.exception("首次同步 Telegram 群组失败: %s", name)
        try:
            await self._channel_cache.attach_client(name, client)
        except Exception:
            logger.exception("注册 Telegram 群组事件失败: %s", name)
        try:
            attach_topic_event_handlers(client, name)
        except Exception:
            logger.exception("注册 Telegram 实时话题同步失败: %s", name)
        if name not in self._topic_prewarmed_accounts:
            self._topic_prewarmed_accounts.add(name)
            asyncio.create_task(
                sync_configured_chat_topics(
                    name,
                    client,
                    settings_hub,
                    topic_creator=getattr(self, "_topic_creator", None),
                )
            )
        if self._user_accounts.uploads(name):
            if name not in scheduler.worker_map:
                await self._register_worker(
                    name, session_path, client, "user", session_pool, scheduler, repository, after_upload, settings_hub
                )
            return
        if name in scheduler.worker_map:
            await self._stop_upload(name, reason="user left upload")

    async def _register_worker(
        self, name, session_path, client, kind, session_pool, scheduler, repository, after_upload, settings_hub
    ) -> None:
        if name in scheduler.worker_map:
            return
        sender_pool = SenderPool(client, max_senders=FAST_UPLOAD_WORKERS, idle_timeout=120.0)
        worker = UploadWorker(
            worker_name=name,
            task_repository=repository,
            transport=TelegramTransport(client, sender_pool=sender_pool),
            after_upload=after_upload,
            settings_hub=settings_hub,
            on_task_finished=scheduler.request_reschedule,
            progress_reporter=self.progress_reporter,
            session_pool=session_pool,
            session_path=session_path,
            account_kind=kind,
            on_slice_child=self._on_slice_child,
        )
        scheduler.register_worker(worker)
        if self._task_group is not None:
            self._task_group.create_task(worker.serve_forever())
        logger.info("已加载 worker: %s (%s)", name, kind)
        scheduler.request_reschedule()

    async def _stop_upload(self, name: str, *, reason: str) -> None:
        """退出上传队列，不断开个人号连接。"""
        scheduler = self._scheduler
        repository = self._repository
        if scheduler is None or repository is None:
            return
        worker = scheduler.worker_map.get(name)
        if worker is None:
            return
        scheduler.unregister_worker(name)
        await worker.abort_and_release(reason, in_flight_timeout=0)
        released = await repository.release_tasks_for_worker(name, reason)
        if released:
            self.progress_hub.forget(released)
        scheduler.request_reschedule()

    async def _disconnect_resident(self, name: str) -> None:
        session_pool = self._session_pool
        self._channel_cache.detach_client(name)
        if session_pool is not None:
            await session_pool.remove_client(name)

    async def _unload_worker(self, name: str, *, reason: str, in_flight_timeout: float) -> None:
        """从调度器移除 Worker，释放其排队/在途任务，再断开 Telegram 客户端。"""
        scheduler = self._scheduler
        session_pool = self._session_pool
        repository = self._repository
        if scheduler is None or session_pool is None or repository is None:
            return
        worker = scheduler.worker_map.get(name)
        if worker is not None:
            scheduler.unregister_worker(name)
            await worker.abort_and_release(reason, in_flight_timeout=in_flight_timeout)
        self._channel_cache.detach_client(name)
        released = await repository.release_tasks_for_worker(name, reason)
        if released:
            self.progress_hub.forget(released)
            logger.info("[%s] 已释放挂起任务 %s 条", name, len(released))
        await session_pool.remove_client(name)
        scheduler.request_reschedule()

    def _require_session(self, name: str):
        pool = self._session_pool
        if pool is None or name not in pool.list_files():
            raise KeyError(name)
        return pool

    async def _apply_user_change(self, pool) -> None:
        after_upload = self._after_upload
        repository = self._repository
        settings_hub = self._settings_hub
        scheduler = self._scheduler
        if after_upload is None or repository is None or settings_hub is None or scheduler is None:
            return
        await self._sync_sessions(pool, scheduler, repository, after_upload, settings_hub)

    async def close_user(self, name: str) -> None:
        if name.startswith("_tmp_"):
            raise ValueError("不能操作临时登录 session")
        pool = self._require_session(name)
        self._user_accounts.set_closed(name, True)
        await self._apply_user_change(pool)
        logger.info("已关闭个人号: %s", name)

    async def open_user(self, name: str) -> None:
        if name.startswith("_tmp_"):
            raise ValueError("不能操作临时登录 session")
        pool = self._require_session(name)
        self._user_accounts.set_closed(name, False)
        await self._apply_user_change(pool)
        logger.info("已打开个人号: %s", name)

    async def join_upload(self, name: str) -> None:
        if name.startswith("_tmp_"):
            raise ValueError("不能操作临时登录 session")
        pool = self._require_session(name)
        self._user_accounts.set_upload(name, True)
        await self._apply_user_change(pool)
        logger.info("个人号加入上传: %s", name)

    async def leave_upload(self, name: str) -> None:
        if name.startswith("_tmp_"):
            raise ValueError("不能操作临时登录 session")
        pool = self._require_session(name)
        self._user_accounts.set_upload(name, False)
        await self._apply_user_change(pool)
        logger.info("个人号移出上传: %s", name)

    async def disable_worker(self, name: str) -> None:
        if name.startswith("_tmp_"):
            raise ValueError("不能操作临时登录 session")
        pool = self._session_pool
        if pool is None or (name not in pool.list_files() and (self._scheduler is None or name not in self._scheduler.worker_map)):
            raise KeyError(name)
        if self._known_kind(pool, name) == "user":
            await self.close_user(name)
            return
        async with self._session_lock:
            self._disabled.add(name)
            await self._unload_worker(name, reason="worker disabled", in_flight_timeout=20)
            logger.info("已禁用 worker: %s", name)

    async def enable_worker(self, name: str) -> None:
        if name.startswith("_tmp_"):
            raise ValueError("不能操作临时登录 session")
        pool = self._session_pool
        if pool is None or name not in pool.list_files():
            raise KeyError(name)
        if self._known_kind(pool, name) == "user":
            await self.open_user(name)
            return
        self._disabled.discard(name)
        await self._apply_user_change(pool)
        logger.info("已启用 worker: %s", name)

    async def delete_worker(self, name: str) -> None:
        if name.startswith("_tmp_"):
            raise ValueError("不能删除临时登录 session")
        pool = self._session_pool
        if pool is None:
            raise KeyError(name)
        files = pool.list_files()
        if name not in files and (self._scheduler is None or name not in self._scheduler.worker_map):
            raise KeyError(name)
        async with self._session_lock:
            await self._unload_worker(name, reason="worker deleted", in_flight_timeout=20)
            self._disabled.discard(name)
            self._user_accounts.discard(name)
            session_path = files.get(name) or (pool.session_dir / name)
            unlink_session(session_path)
            meta_path = pool.session_dir / f"{name}.json"
            if meta_path.is_file():
                meta_path.unlink()
            logger.info("已删除 session 文件: %s", name)

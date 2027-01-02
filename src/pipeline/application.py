"""进程总装配：把发现、入库、调度、上传、session 池、控制台 API 接在一起。

本文件不包含「怎么发 Telegram」的业务，只负责生命周期：

1. 启动：建库 → 对账幽灵任务 → 开监听/扫盘 → 加载 session → 起 FastAPI
2. 运行：约 2 秒热更新 upload.toml，并按 sessions/ 增删 Worker
3. 退出：先停发现，再停调度，排空在途上传，最后断开 Telegram

文件只从监听目录进入（watchdog + 启动扫盘），没有 HTTP 投喂。
SQLite 是任务真相源。内存队列在进程被杀后会丢，所以启动必须对账。
TaskGroup 里任一子任务非取消异常会带崩整组，各循环内部应自行吞掉业务异常。
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..adapters.after_upload import ConfigurableAfterUpload
from ..adapters.disabled_workers import DisabledWorkers
from ..adapters.user_accounts import UserAccountPrefs
from ..adapters.progress import FanoutReporter, LogProgressBar, ProgressHub
from ..adapters.session_login import unlink_session
from ..adapters.telegram_channel_cache import TelegramChannelCache


from .runtime_sync import ApplicationRuntimeMixin, _session_kind
from ..adapters.db.shared_settings import bootstrap_shared_settings, sync_hub_from_pg_if_newer
from ..adapters.sessions import SessionPool
from ..adapters.telegram.chats import resolve_chat_title
from ..adapters.telegram.topic_admin import TopicAdmin
from ..adapters.telegram.topic_sync import attach_topic_event_handlers, sync_configured_chat_topics
from ..adapters.task_store import TaskRepository
from ..adapters.telegram_transport import FAST_UPLOAD_WORKERS, TelegramTransport
from ..adapters.go_upload_client import GoEngineManager
from ..api.app import create_api
from ..api.workers import snapshot_workers
from ..config import (
    API_HOST,
    API_PORT,
    PROJECT_DIR,
    SESSION_DIR,
    TELEGRAM_PROXY,
    TRUST_PROXY,
    get_node_display_name,
    get_node_id,
)
from ..database.connection import close_pool
from ..database.init import init_db, register_node_heartbeat
from ..domain.settings_hub import SettingsHub, ensure_upload_config
from ..domain.telegram_credentials import TelegramCredentials, load_telegram_credentials
from ..domain.slices import phase_blocks_user
from ..domain.task import task_from_row
from ..logger import get_logger
from ..utils.sender_pool import SenderPool
from ..utils.topic_creactor import TopicCreator
from ..utils.video_preview import set_upload_busy_checker
from .discover import FolderWatcher, iter_existing_files, iter_existing_files_many
from .schedule.duty import idle_duty_public
from .ingest import FileIngestor, PreviewJob, PreviewPool
from .schedule import UploadScheduler
from .slicer import SliceService
from .worker import UploadWorker

logger = get_logger(__name__)


class UploaderApplication(ApplicationRuntimeMixin):
    """装配各阶段并管生命周期，本身不含上传业务。"""

    def __init__(self) -> None:
        # 同一时刻只允许一轮 session 增删，避免重复 connect 或卸到一半又被调度
        self._session_lock = asyncio.Lock()
        # TaskGroup 进入 async with 之后才能给后加入的 session 挂 serve_forever
        self._task_group: asyncio.TaskGroup | None = None
        self.progress_hub = ProgressHub()
        self.progress_reporter = FanoutReporter(self.progress_hub, LogProgressBar())
        self._scheduler = None
        self._session_pool = None
        self._settings_hub = None
        self._repository = None
        self._after_upload = None
        self._disabled = DisabledWorkers(PROJECT_DIR / "data" / "disabled_workers.json")
        self._user_accounts = UserAccountPrefs(PROJECT_DIR / "data" / "user_accounts.json")
        self._stop = asyncio.Event()
        self._watcher = None
        self._file_queue = None
        self._ingestor = None
        self._preview_pool = None
        self._slicer = None
        self._uvicorn = None
        self._shutting_down = False
        self._finished = False
        self._bg_tasks: list[asyncio.Task] = []
        self._logged_no_session = False
        self._logged_unconfigured = False
        self._session_login = None
        self._channel_cache = TelegramChannelCache()
        self._last_active_routes: set[Path] = set()
        self._scan_tasks: set[asyncio.Task] = set()
        self._go_engine = GoEngineManager()

    def _schedule_scan(self, roots, extensions, label: str) -> None:
        """后台把已有文件喂进入库队列，不阻塞启动或运行循环。"""
        roots = list(roots)
        if not roots or self._file_queue is None or self._stop.is_set():
            return
        task = asyncio.create_task(self._run_scan(roots, extensions, label), name=f"scan:{label}")
        self._scan_tasks.add(task)
        task.add_done_callback(self._scan_tasks.discard)

    async def _run_scan(self, roots: list[Path], extensions, label: str) -> None:
        queue = self._file_queue
        if queue is None:
            return
        try:
            paths = await asyncio.to_thread(lambda: list(iter_existing_files_many(roots, extensions)))
            queued = 0
            for path in paths:
                if self._stop.is_set():
                    break
                await queue.put(path)
                queued += 1
            logger.info("%s 已入队文件数=%s", label, queued)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("%s 失败", label)

    async def run(self) -> None:
        """启动整条流水线，直到收到 SIGINT/SIGTERM。

        第一次信号：按顺序停发现 → 入库 → 调度 → 排空上传 → 关 HTTP。
        第二次信号：不再等排空，强制退出。
        不把 TaskGroup 取消当作第一退出路径，避免把在途 send_file 直接掐掉。
        """
        logger.info("正在启动")
        from ..utils.FastTelethon import active_crypto_backend

        crypto_backend = active_crypto_backend()
        if crypto_backend == "cryptg":
            logger.info("上传加密走 cryptg")
        else:
            logger.warning(
                "上传加密没有 cryptg，正在用纯 Python（%s）。小机器上这会把速度卡在几百 KB/s",
                crypto_backend,
            )
        self._install_stop_signals()
        await init_db()
        await register_node_heartbeat(get_node_id(), get_node_display_name())
        from ..adapters.admin_auth import ensure_initial_admin
        await ensure_initial_admin()
        await self._go_engine.start()
        await self._channel_cache.load_from_db()
        settings_hub = SettingsHub(ensure_upload_config(PROJECT_DIR), PROJECT_DIR)
        await bootstrap_shared_settings(settings_hub, get_node_id())
        self._settings_hub = settings_hub
        settings = settings_hub.get()
        repository = TaskRepository()
        self._repository = repository
        recovered = await repository.reconcile_stale_tasks()
        if recovered:
            logger.warning("启动时回收未完成任务: %s", recovered)

        credentials = load_telegram_credentials(PROJECT_DIR)
        logger.info("Telegram 凭据来源: %s", credentials.source)
        session_pool = SessionPool(
            SESSION_DIR, credentials.api_id, credentials.api_hash, proxy_url=TELEGRAM_PROXY
        )
        scheduler = UploadScheduler(repository, settings_hub)
        self._session_pool = session_pool
        self._scheduler = scheduler
        set_upload_busy_checker(
            lambda: sum(len(w._inflight) for w in scheduler.worker_map.values()) >= 2
        )
        after_upload = ConfigurableAfterUpload(settings_hub)
        self._after_upload = after_upload
        # 自动按文件夹建话题：查群话题优先走个人号，建话题谁先连上就用谁。
        topic_creator = TopicCreator(
            session_pool.any_client,
            repository,
            get_user_client=self._user_client,
        )
        self._topic_creator = topic_creator
        self._topic_prewarmed_accounts: set[str] = set()
        file_queue: asyncio.Queue[Path | None] = asyncio.Queue(maxsize=200)
        slicer = SliceService(repository, settings_hub, scheduler, after_upload, PROJECT_DIR)
        self._slicer = slicer
        await slicer.recover()
        preview_pool = PreviewPool(
            repository, scheduler, settings_hub, on_settled=slicer.offer_auto
        )
        slicer.preview_pool = preview_pool
        ingestor = FileIngestor(
            repository,
            scheduler,
            settings_hub,
            topic_creator,
            preview_pool=preview_pool,
            on_oversized=slicer.offer_auto,
        )
        self._preview_pool = preview_pool
        watcher = FolderWatcher(
            file_queue.put,
            on_dir_moved=lambda path: self._schedule_scan(
                [path], settings_hub.get().watch_extensions, f"移入目录扫描 {path}"
            ),
        )
        if not settings.watch_enabled:
            usable = []
        elif settings.observer_roots:
            usable = [root.path for root in settings.observer_roots if root.enabled and root.path.is_dir()]
        else:
            usable = [path for path in settings.observer_paths if path.is_dir()]
        watcher.apply_paths(usable)
        self._ingestor = ingestor
        self._watcher = watcher
        self._file_queue = file_queue
        self._last_active_routes = {
            route.path.resolve() for route in settings.routes if route.enabled and route.path.is_dir()
        } if settings.watch_enabled else set()

        try:
            async with asyncio.TaskGroup() as task_group:
                self._task_group = task_group

                def spawn(coro, name: str) -> None:
                    self._bg_tasks.append(task_group.create_task(coro, name=name))

                spawn(watcher.run_forever(), "watcher")
                spawn(ingestor.consume(file_queue), "ingest")
                spawn(preview_pool.run_forever(), "preview")
                spawn(scheduler.run_forever(), "scheduler")
                spawn(slicer.run_forever(), "slicer")
                for row in await repository.fetch_preparing_tasks():
                    preview_pool.submit(
                        PreviewJob(
                            task_id=int(row["id"]),
                            file_path=Path(row["file_path"]),
                            need_single=bool(row.get("single_page")),
                            need_content=bool(row.get("content_page")),
                        )
                    )
                spawn(
                    self._runtime_loop(settings_hub, session_pool, scheduler, repository, after_upload),
                    "runtime",
                )
                spawn(self._serve_api(), "http")
                self._schedule_scan(usable, settings.watch_extensions, "启动扫描")
                logger.info("已启动  控制台 http://%s:%s/", API_HOST, API_PORT)
                await self._stop.wait()
                await self._shutdown_gracefully()
                for task in self._bg_tasks:
                    if not task.done():
                        task.cancel()
        except asyncio.CancelledError:
            if not self._stop.is_set():
                logger.info("任务被取消，开始停止")
                await self._shutdown_gracefully()
        except BaseExceptionGroup as group:
            if not all(isinstance(item, asyncio.CancelledError) for item in group.exceptions):
                logger.exception("子任务异常退出")
                await self._shutdown_gracefully()
                raise
        finally:
            self._finished = True
            self._task_group = None
            logger.info("已退出")

    async def _runtime_loop(
        self,
        settings_hub: SettingsHub,
        session_pool: SessionPool,
        scheduler: UploadScheduler,
        repository: TaskRepository,
        after_upload: ConfigurableAfterUpload,
    ) -> None:
        """定期热加载配置（含 PG 多机共享策略同步）并同步 session。"""
        tick = 0
        try:
            while not self._stop.is_set():
                tick += 1
                if tick % 5 == 0:
                    await sync_hub_from_pg_if_newer(settings_hub)
                if tick % 30 == 0:
                    try:
                        await register_node_heartbeat(get_node_id(), get_node_display_name())
                    except Exception:
                        logger.debug("刷新节点心跳失败", exc_info=True)
                settings_hub.reload_if_changed()
                await self._sync_watch_paths()
                await self._sync_sessions(
                    session_pool, scheduler, repository, after_upload, settings_hub
                )
                if not session_pool.configured:
                    self._logged_no_session = False
                    if not self._logged_unconfigured and not self._stop.is_set():
                        logger.info("尚未配置 Telegram 凭据，控制台已就绪，保存后会自动连接")
                        self._logged_unconfigured = True
                elif not scheduler.worker_map and not self._stop.is_set():
                    self._logged_unconfigured = False
                    if not self._logged_no_session:
                        logger.info("sessions/ 下暂无可用 session，放入 *.session 后会自动加载")
                        self._logged_no_session = True
                else:
                    self._logged_unconfigured = False
                    self._logged_no_session = False
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=2)
                    break
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            pass

    def _install_stop_signals(self) -> None:
        """注册优雅停止信号；第二次信号或超时由强制退出线程兜底。"""
        loop = asyncio.get_running_loop()

        def ask_stop(*_args) -> None:
            # 必须在信号处理函数里就能二次退出：循环卡住时 call_soon 根本跑不起来
            if self._stop.is_set():
                os._exit(1)
            logger.info("收到退出信号，开始停止")
            self._stop.set()
            try:
                loop.call_soon_threadsafe(lambda: None)
            except Exception:
                os._exit(1)
            threading.Thread(target=self._force_exit_if_stuck, daemon=True).start()

        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, ask_stop)
        except NotImplementedError:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, ask_stop)
                except (ValueError, OSError):
                    pass

    def _force_exit_if_stuck(self) -> None:
        """监视优雅停机是否卡住，超过十秒仍未完成则终止进程。"""
        time.sleep(10)
        if not self._finished:
            logger.warning("停止超时，强制退出")
            os._exit(1)

    async def dispatch_oversized_to_user(self, task_id: int) -> str:
        """把 oversized 交给当前最空闲的个人号。

        返回 ok / not_found / not_oversized / missing_file / no_user / not_ready。
        """
        repository = self._repository
        scheduler = self._scheduler
        settings_hub = self._settings_hub
        if repository is None or scheduler is None or settings_hub is None:
            return "not_ready"
        row = await repository.get_task_by_id(task_id)
        if row is None:
            return "not_found"
        if str(row.get("status")) != "oversized":
            return "not_oversized"
        if phase_blocks_user(row.get("slice_phase"), row.get("error_msg")) or await repository.has_slice_plan(task_id):
            return "slicing"
        file_path = str(row.get("file_path") or "")
        if not file_path or not Path(file_path).exists():
            return "missing_file"
        candidates = [
            worker
            for worker in scheduler.worker_map.values()
            if getattr(worker, "account_kind", "unknown") == "user" and worker.is_accepting()
        ]
        if not candidates:
            return "no_user"
        counts = await repository.count_active_by_workers()
        chosen = min(
            candidates,
            key=lambda worker: (int(counts.get(worker.worker_name, 0)), worker.worker_name),
        )
        token = await repository.claim_oversized(task_id, chosen.worker_name)
        if not token:
            return "not_oversized"
        fresh = await repository.get_task_by_id(task_id) or row
        fresh["claim_token"] = token
        try:
            await chosen.enqueue_task(task_from_row(fresh, settings_hub.policy_for_row(fresh)))
        except Exception:
            logger.exception("个人号入队失败 task=%s", task_id)
            await repository.park_oversized(task_id, "个人号入队失败")
            self.progress_hub.forget([task_id])
            return "not_ready"
        logger.info("过大文件交给个人号 task=%s worker=%s", task_id, chosen.worker_name)
        return "ok"

    async def _on_slice_child(self, task, outcome: str) -> None:
        slicer = self._slicer
        if slicer is None:
            return
        await slicer.on_child(task, outcome)

    async def _list_chats(self) -> dict:
        """只读个人号的内存快照；首次无缓存时才触发一次 Telegram 全量同步。"""
        account_name, client, reason = await self._user_client()
        if client is None or account_name is None:
            return {"items": [], "online": False, "reason": reason}
        try:
            if not self._channel_cache.has_account(account_name):
                await self._channel_cache.full_sync(account_name, client)
            items = self._channel_cache.snapshot(account_name)
        except Exception:
            logger.exception("同步群/频道缓存失败")
            return {"items": [], "online": False, "reason": "同步群列表失败"}
        return {"items": items, "online": True, "reason": ""}

    async def _sync_chats(self) -> dict:
        """手动强制同步当前个人号的 Telegram 会话并刷新本地缓存。"""
        account_name, client, reason = await self._user_client()
        if client is None or account_name is None:
            return {"items": [], "online": False, "reason": reason}
        try:
            items = await self._channel_cache.full_sync(account_name, client)
        except Exception:
            logger.exception("手动同步群/频道失败")
            return {"items": [], "online": False, "reason": "同步群列表失败"}
        return {"items": items, "online": True, "reason": ""}

    async def _user_client(self):
        pool = self._session_pool
        if pool is None or not pool.clients:
            return None, None, "请先在监控页用个人账号登录"
        users = []
        unknown = []
        has_any_user_session = False
        for name, client in list(pool.clients.items()):
            kind = _session_kind(pool.session_dir, name)
            if kind == "user":
                has_any_user_session = True
            if not client.is_connected() or pool.is_reconnecting(name):
                continue
            if kind == "user":
                users.append((name, client))
            elif kind == "unknown":
                unknown.append((name, client))
        if users:
            return users[0][0], users[0][1], ""
        for name, client in unknown:
            try:
                me = await client.get_me()
            except Exception:
                continue
            if me is not None and not getattr(me, "bot", False):
                return name, client, ""
        if has_any_user_session:
            return None, None, "个人账号正在重连中，请稍后再试"
        if pool.clients:
            return None, None, "当前在线的是 Bot，请用个人账号登录后再选群"
        return None, None, "请先在监控页用个人账号登录"

    async def _resolve_chat_title(self, chat_id: int) -> str:
        cached_title = self._channel_cache.find_title(chat_id)
        if cached_title:
            return cached_title

        pool = self._session_pool
        if pool is None or not pool.clients:
            return ""
        client = next(iter(pool.clients.values()), None)
        if client is None:
            return ""
        title = await resolve_chat_title(client, chat_id)
        if title:
            account_name = next(iter(pool.clients.keys()), "default")
            await self._channel_cache.upsert(
                account_name,
                {"id": chat_id, "title": title, "type": "group", "username": "", "is_active": True},
            )
        return title

    async def apply_credentials(self, credentials: TelegramCredentials) -> str:
        """把新凭据注入会话池和登录服务。值没变则不断开；从空到有则立刻连；换了 API 则卸掉旧客户端。"""
        login = self._session_login
        pool = self._session_pool
        if pool is None:
            if login is not None:
                login.replace_credentials(credentials.api_id, credentials.api_hash)
            return "same"
        pending = pool.classify_credentials(credentials.api_id, credentials.api_hash)
        scheduler = self._scheduler
        async with self._session_lock:
            if login is not None:
                login.replace_credentials(credentials.api_id, credentials.api_hash)
            if pending == "replaced" and scheduler is not None:
                for name in list(scheduler.worker_map):
                    await self._unload_worker(name, reason="credentials replaced", in_flight_timeout=0)
                logger.warning("该会话属于旧的 API_ID，需要重新登录")
            outcome = await pool.replace_credentials(credentials.api_id, credentials.api_hash)
            if outcome == "activated":
                logger.info("Telegram 凭据已生效，开始连接会话")
            if outcome != "same":
                repository = self._repository
                after_upload = self._after_upload
                settings_hub = self._settings_hub
                if (
                    scheduler is not None
                    and repository is not None
                    and after_upload is not None
                    and settings_hub is not None
                ):
                    await self._sync_sessions_locked(
                        pool, scheduler, repository, after_upload, settings_hub
                    )
        if outcome == "replaced" and login is not None:
            await login.discard_pending()
        return outcome

    async def _serve_api(self) -> None:
        """在流水线进程内启动 FastAPI，向 Vue 暴露控制、看板和 SSE 数据。"""
        import uvicorn

        def workers_provider() -> list[dict]:
            if self._scheduler is None or self._session_pool is None:
                return []
            return snapshot_workers(
                self._scheduler, self._session_pool, self._disabled, self._user_accounts
            )

        def duty_status() -> dict:
            scheduler = self._scheduler
            if scheduler is None:
                return idle_duty_public()
            return scheduler.duty_public()

        async def refresh_duty() -> dict:
            scheduler = self._scheduler
            if scheduler is None:
                return idle_duty_public()
            counts: dict[str, int] = {}
            if self._repository is not None:
                counts = await self._repository.count_active_by_workers()
            scheduler.apply_duty(counts)
            if scheduler.is_running:
                scheduler.request_reschedule()
            return scheduler.duty_public()

        api = create_api(
            self.progress_hub,
            workers_provider,
            self._settings_hub,
            disable_worker=self.disable_worker,
            enable_worker=self.enable_worker,
            delete_worker=self.delete_worker,
            close_user=self.close_user,
            open_user=self.open_user,
            join_upload=self.join_upload,
            leave_upload=self.leave_upload,
            task_repository=self._repository,
            reschedule=self._scheduler.request_reschedule if self._scheduler is not None else None,
            dispatch_oversized=self.dispatch_oversized_to_user,
            slice_service=self._slicer,
            restart_process=self.request_restart,
            chats_provider=self._list_chats,
            chats_sync=self._sync_chats,
            duty_status=duty_status,
            refresh_duty=refresh_duty,
            chat_resolver=self._resolve_chat_title,
            topic_admin=TopicAdmin(self._user_client, self._settings_hub),
            ingestor=self._ingestor,
        )
        self._session_login = api.state.session_login
        pool = self._session_pool
        if pool is not None and self._session_login is not None:
            self._session_login.replace_credentials(pool.api_id, pool.api_hash)
        api.state.apply_credentials = self.apply_credentials
        config = uvicorn.Config(
            api,
            host=API_HOST,
            port=API_PORT,
            log_level="warning",
            proxy_headers=TRUST_PROXY,
            forwarded_allow_ips="*" if TRUST_PROXY else None,
        )
        server = uvicorn.Server(config)
        # 信号由 Application 处理，避免 uvicorn 再抢 Ctrl+C
        server.install_signal_handlers = False
        self._uvicorn = server
        await server.serve()

    def request_restart(self) -> None:
        """异步安排重启；先停发现/调度再拉起新进程，让当前 HTTP 请求先返回。"""
        asyncio.get_running_loop().create_task(self._restart_soon())

    async def _restart_soon(self) -> None:
        await asyncio.sleep(0.35)
        logger.info("重启前停止发现与调度")
        try:
            if self._watcher is not None:
                await self._watcher.stop()
            if self._ingestor is not None:
                await self._ingestor.stop()
            if self._preview_pool is not None:
                await self._preview_pool.stop()
            if self._slicer is not None:
                await self._slicer.stop()
            if self._scheduler is not None:
                await self._scheduler.stop()
            if self._uvicorn is not None:
                self._uvicorn.should_exit = True
            await self._go_engine.stop()
            await close_pool()
        except Exception:
            logger.exception("重启前停机失败，仍将拉起新进程")
        self._spawn_and_exit()

    def _spawn_and_exit(self) -> None:
        if os.environ.get("WATCHFILES_MANAGED"):
            logger.info("由外部进程管理器托管，直接退出")
            os._exit(0)
        # 在 Docker 容器内（PID 1）直接退出交由 restart policy 拉起，避免子进程被内核随 PID 1 SIGKILL
        if hasattr(os, "getpid") and os.getpid() == 1:
            logger.info("检测到容器 PID 1，退出并交由容器重启策略拉起")
            os._exit(1)
        argv = list(getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv])
        kwargs: dict = {"cwd": str(PROJECT_DIR)}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        logger.info("即将重启进程: %s", argv)
        subprocess.Popen(argv, **kwargs)
        os._exit(0)

    async def _shutdown_gracefully(self) -> None:
        """按发现、入库、调度、上传、HTTP 的顺序停止各子系统并释放资源。"""
        if self._shutting_down:
            return
        self._shutting_down = True
        self._stop.set()
        watcher = self._watcher
        scheduler = self._scheduler
        session_pool = self._session_pool
        ingestor = self._ingestor
        pending = 0
        if scheduler is not None:
            pending = sum(
                worker.task_queue.qsize() + len(worker.background_tasks)
                for worker in scheduler.worker_map.values()
            )
        logger.info("正在立即停止，在途任务约 %s（不等待上传结束）", pending)
        if watcher is not None:
            await watcher.stop()
        scans = list(self._scan_tasks)
        for scan in scans:
            scan.cancel()
        if scans:
            await asyncio.gather(*scans, return_exceptions=True)
        if ingestor is not None:
            await ingestor.stop()
        if self._preview_pool is not None:
            await self._preview_pool.stop()
        if self._slicer is not None:
            await self._slicer.stop()
        if scheduler is not None:
            await scheduler.stop()
            names = list(scheduler.worker_map)
            if names:
                results = await asyncio.gather(
                    *(
                        self._unload_worker(name, reason="process stopping", in_flight_timeout=0)
                        for name in names
                    ),
                    return_exceptions=True,
                )
                for name, result in zip(names, results, strict=True):
                    if isinstance(result, BaseException):
                        logger.exception("卸载 worker 失败: %s", name, exc_info=result)
        if self._uvicorn is not None:
            self._uvicorn.should_exit = True
        if session_pool is not None:
            await session_pool.disconnect_all()
        await self._go_engine.stop()
        await close_pool()
        logger.info("资源已释放")

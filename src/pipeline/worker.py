"""单个 Telegram 账号的上传执行器。

调度器只负责把任务塞进本 worker 的内存队列。这里负责：
- 用信号量限制本账号并发（上限跟 upload.toml 的 concurrency 走）
- 调 Transport 发送
- FloodWait：任务回 pending、不增加失败次数，本 worker 暂停接新活
- 普通失败：retry_count+1，超限才 failed
- 源文件已不在，或仍是下载分轨：一次记 failed，不再回队列占名额
- 短暂停线：任务留在本账号，卡片保持上传中；多次重连仍失败才回等待队列
- 成功后按任务自己的 policy 做本地收尾（删/留/归档）

serve_forever 只分发、不等上传结束；Queue.join() 等的是 process_single_task 里的 task_done。
"""

import asyncio
import time
from pathlib import Path
from typing import Awaitable, Callable

from ..adapters.task_store import TaskRepository
from .ingest.filters import check_transient_file
from .ingest.policy import _hidden_roots
from ..domain import limits
from ..domain.concurrency import ConcurrencyGate
from ..domain.progress import make_progress
from ..domain.settings_hub import SettingsHub
from ..domain.task import Task
from ..logger import get_logger
from ..ports.after_upload import AfterUpload
from ..ports.progress import ProgressReporter
from ..adapters.sessions import RECONNECT_MAX_ATTEMPTS, SessionPool
from ..ports.transport import (
    SendDisconnected,
    SendFailed,
    SendOk,
    SendOversized,
    SendRetryLater,
    Transport,
)

logger = get_logger(__name__)


class UploadWorker:
    """从内存队列取 Task，交给 Transport；成功后走 AfterUpload。"""

    def __init__(
        self,
        worker_name: str,
        task_repository: TaskRepository,
        transport: Transport,
        after_upload: AfterUpload,
        settings_hub: SettingsHub,
        on_task_finished: Callable[[], None] | None = None,
        progress_reporter: ProgressReporter | None = None,
        session_pool: SessionPool | None = None,
        session_path: Path | None = None,
        account_kind: str = "unknown",
        on_slice_child: Callable[[Task, str], Awaitable[None]] | None = None,
    ):
        self.worker_name = worker_name
        self.account_kind = account_kind
        self.task_repository = task_repository
        self.transport = transport
        self.after_upload = after_upload
        self.settings_hub = settings_hub
        self.on_task_finished = on_task_finished
        self.progress_reporter = progress_reporter
        self.concurrency_gate = ConcurrencyGate(lambda: self.settings_hub.get().concurrency)
        self.task_queue: asyncio.Queue[Task | None] = asyncio.Queue()
        self.background_tasks: set[asyncio.Task] = set()
        self.is_running = True
        self.flood_wait_until = 0.0
        self._aborting = False
        self._abort_reason = ""
        self.session_pool = session_pool
        self.session_path = session_path
        self.on_slice_child = on_slice_child
        self._watch_task: asyncio.Task | None = None
        # task_id -> (已传字节, 总字节)。断线时用它保持进度，不发 0/1。
        self._byte_progress: dict[int, tuple[float, float]] = {}
        self._inflight: dict[int, asyncio.Task] = {}

    def is_accepting(self) -> bool:
        """调度器用：停机、FloodWait 或正在重连时不要再往这个账号塞任务。"""
        if not self.is_running or time.monotonic() < self.flood_wait_until:
            return False
        if self.session_pool is not None and self.session_pool.is_reconnecting(self.worker_name):
            return False
        return True

    async def enqueue_task(self, task: Task) -> None:
        """接收调度器已 CAS 认领的任务；真正上传由 serve_forever 异步派发。"""
        await self.task_queue.put(task)
        logger.info("[%s] 任务已加入队列: %s", self.worker_name, task.file_name)

    async def serve_forever(self) -> None:
        """一直从队列取任务并后台执行。None 是停止哨兵。"""
        if self.session_pool is not None:
            self._watch_task = asyncio.create_task(self._watch_connection())
        while self.is_running:
            try:
                await self._wait_if_flooded()
                task = await self.task_queue.get()
            except asyncio.CancelledError:
                break
            if task is None:
                self.task_queue.task_done()
                break
            # 只分发不等待：真正完成时 process_single_task 里 task_done，join() 才准
            child_task = asyncio.create_task(self.process_single_task(task))
            self.background_tasks.add(child_task)
            self._inflight[task.id] = child_task
            child_task.add_done_callback(self.background_tasks.discard)
            child_task.add_done_callback(lambda _done, task_id=task.id: self._inflight.pop(task_id, None))

    def cancel_inflight(self, task_ids: list[int]) -> None:
        """超时回收已经作废租约。取消还在发送的协程，避免它稍后把成功写回去。"""
        for task_id in task_ids:
            self._byte_progress.pop(task_id, None)
            self._forget_progress(task_id)
            job = self._inflight.get(task_id)
            if job is not None and not job.done():
                job.cancel()

    async def abort_and_release(self, reason: str, in_flight_timeout: float = 0) -> None:
        """停接新活。队列里未开传的立刻 release；在途可短等，超时则取消后再 release。

        不把剩余任务继续 send_file。retry_count 不增加。
        """
        self._aborting = True
        self._abort_reason = reason
        self.is_running = False
        if self._watch_task is not None:
            self._watch_task.cancel()
        # 先清空队列中的待处理任务
        while True:
            try:
                queued_item = self.task_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if queued_item is None:
                self.task_queue.task_done()
                continue
            await self.task_repository.release_task(
                queued_item.id, reason, claim_token=queued_item.claim_token
            )
            self._forget_progress(queued_item.id)
            self.task_queue.task_done()
        # 清空后队列必有空位，放入停止哨兵
        try:
            self.task_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        try:
            if self.background_tasks:
                pending = set(self.background_tasks)
                if in_flight_timeout > 0:
                    _, pending = await asyncio.wait(self.background_tasks, timeout=in_flight_timeout)
                for unfinished in pending:
                    unfinished.cancel()
                if self.background_tasks:
                    await asyncio.wait(self.background_tasks, timeout=2.0)
        finally:
            if hasattr(self.transport, "close"):
                try:
                    await self.transport.close()
                except Exception:
                    logger.debug("[%s] 关闭 transport 失败", self.worker_name, exc_info=True)

    async def process_single_task(self, task: Task) -> None:
        """执行单任务发送，并按 Transport 结果更新数据库、进度和重试状态。"""
        try:
            await self._wait_if_flooded()
            # 开工重读：拿到入库后才回填的 page_path，policy 仍用队列里那份快照
            fresh = await self.task_repository.get_task_by_id(task.id)
            if fresh:
                task = task.merge_row(fresh)
            if self.account_kind != "user" and limits.telegram_bot_blocked(
                task.file_size, task.destination.platform
            ):
                await self.task_repository.park_oversized(task.id, limits.OVERSIZED_REASON)
                self._forget_progress(task.id)
                logger.warning("[%s] 超过 2GB，不由 Bot 上传: %s", self.worker_name, task.file_path)
                return
            transient = check_transient_file(
                Path(task.artifacts.video_path or task.file_path),
                relative_to=_hidden_roots(self.settings_hub.get()),
            )
            if transient.is_transient:
                reason = transient.reason or "临时文件，不上传"
                logger.warning("[%s] 跳过临时文件，不再重试: %s (%s)", self.worker_name, task.file_path, reason)
                if not limits.telegram_bot_blocked(task.file_size, task.destination.platform):
                    self._emit_progress(task, 0, 1, "failed", reason)
                else:
                    self._forget_progress(task.id)
                await self._handle_upload_failure(task, reason, retryable=False)
                return
            media_path = Path(task.artifacts.video_path or task.file_path)
            try:
                too_small = media_path.is_file() and media_path.stat().st_size < limits.MIN_PLAYABLE_BYTES
            except OSError:
                too_small = False
            if too_small:
                reason = limits.EMPTY_MEDIA_REASON
                logger.warning(
                    "[%s] 跳过过小文件，不再重试: %s",
                    self.worker_name,
                    task.file_path,
                )
                self._emit_progress(task, 0, 1, "failed", reason)
                await self._handle_upload_failure(task, reason, retryable=False)
                return
            settings = self.settings_hub.get()
            async with self.concurrency_gate:
                started = await self.task_repository.mark_task_uploading(
                    task.id, claim_token=task.claim_token
                )
                if started is False:
                    logger.warning("[%s] 租约已失效，放弃上传: %s", self.worker_name, task.file_name)
                    return
                self._emit_progress(task, 0, max(task.file_size, 1), "uploading")
                last_hb_at = time.monotonic()
                last_hb_bytes = 0.0
                hb_tasks: set[asyncio.Task] = set()

                def on_upload_progress(current: float, total: float) -> None:
                    nonlocal last_hb_at, last_hb_bytes
                    self._emit_progress(task, current, total, "uploading")
                    now = time.monotonic()
                    if current > last_hb_bytes and now - last_hb_at >= 30.0:
                        last_hb_at = now
                        last_hb_bytes = float(current)
                        touch = getattr(self.task_repository, "touch_uploading", None)
                        if touch is not None:
                            hb_task = asyncio.create_task(
                                self._safe_touch_uploading(touch, task.id, task.claim_token)
                            )
                            hb_tasks.add(hb_task)
                            hb_task.add_done_callback(hb_tasks.discard)

                resume_failures = 0
                send_kwargs: dict[str, object] = {"on_progress": on_upload_progress}
                if getattr(self.transport, "_supports_engine_tuning", False):
                    send_kwargs["engine_tuning"] = getattr(settings, "engine", None)
                result = await self.transport.send(
                    task,
                    settings.upload_timeout_seconds,
                    **send_kwargs,
                )
                while isinstance(result, SendDisconnected):
                    resume_failures += 1
                    if await self._hold_through_disconnect(task, result.reason, resume_failures):
                        return
                    result = await self.transport.send(
                        task,
                        settings.upload_timeout_seconds,
                        **send_kwargs,
                    )
                if isinstance(result, SendOk):
                    owned = await self.task_repository.mark_task_succeeded(
                        task.id, result.message_id, claim_token=task.claim_token
                    )
                    if owned is False:
                        logger.warning(
                            "[%s] 租约已失效，丢弃成功回执: %s",
                            self.worker_name,
                            task.file_name,
                        )
                        return
                    self._emit_progress(task, 1, 1, "success", "上传成功")
                    try:
                        await self.after_upload.handle(task)
                    except Exception:
                        logger.exception("[%s] 上传后收尾失败: %s", self.worker_name, task.file_path)
                    if task.parent_id:
                        await self._notify_slice(task, "success")
                    logger.info("[%s] 上传成功: %s", self.worker_name, task.file_path)
                elif isinstance(result, SendRetryLater):
                    self.flood_wait_until = time.monotonic() + result.seconds
                    # 回 pending 且不 +retry_count；调度器会跳过 is_accepting()==False 的 worker
                    await self.task_repository.release_task(
                        task.id, f"FloodWait {result.seconds}s", claim_token=task.claim_token
                    )
                    self._forget_progress(task.id)
                    if not limits.telegram_bot_blocked(task.file_size, task.destination.platform):
                        self._emit_progress(
                            task, 0, 1, "flood_wait", f"FloodWait {result.seconds}s"
                        )
                    logger.warning(
                        "[%s] FloodWait %ss，任务回队列且不计失败: %s",
                        self.worker_name,
                        result.seconds,
                        task.file_path,
                    )
                elif isinstance(result, SendOversized):
                    if task.parent_id:
                        self._emit_progress(task, 0, 1, "failed", result.reason)
                        await self.task_repository.mark_task_failed(
                            task.id,
                            task.policy.max_retries,
                            task.policy.max_retries,
                            result.reason,
                        )
                        await self._notify_slice(task, "failed")
                    else:
                        await self.task_repository.park_oversized(task.id, result.reason)
                        self._forget_progress(task.id)
                    logger.warning(
                        "[%s] 超过分片上限，停在过大: %s (%s)",
                        self.worker_name,
                        task.file_path,
                        result.reason,
                    )
                elif isinstance(result, SendFailed):
                    logger.error("[%s] 上传失败: %s (%s)", self.worker_name, task.file_path, result.reason)
                    if not result.retryable:
                        logger.warning("[%s] 不再重试: %s", self.worker_name, result.reason)
                    if not limits.telegram_bot_blocked(task.file_size, task.destination.platform):
                        self._emit_progress(task, 0, 1, "failed", result.reason)
                    else:
                        self._forget_progress(task.id)
                    await self._handle_upload_failure(task, result.reason, retryable=result.retryable)
                    await self._notify_slice_if_exhausted(task)
        except asyncio.CancelledError:
            if self._aborting:
                await self.task_repository.release_task(
                    task.id, self._abort_reason or "worker aborted", claim_token=task.claim_token
                )
                self._forget_progress(task.id)
            raise
        except Exception as error:
            logger.exception("[%s] 上传失败: %s", self.worker_name, task.file_path)
            if not limits.telegram_bot_blocked(task.file_size, task.destination.platform):
                self._emit_progress(task, 0, 1, "failed", str(error))
            else:
                self._forget_progress(task.id)
            await self._handle_upload_failure(task, str(error))
            await self._notify_slice_if_exhausted(task)
        finally:
            self._byte_progress.pop(task.id, None)
            self.task_queue.task_done()
            if self.on_task_finished is not None:
                try:
                    self.on_task_finished()
                except Exception:
                    logger.exception("[%s] 唤醒调度器失败", self.worker_name)

    def _upload_anchor(self, task: Task) -> tuple[float, float]:
        saved = self._byte_progress.get(task.id)
        if saved is not None:
            return saved
        return 0.0, float(max(task.file_size, 1))

    def _client_is_connected(self) -> bool:
        pool = self.session_pool
        if pool is None:
            return False
        client = pool.clients.get(self.worker_name)
        return (
            client is not None
            and client.is_connected()
            and not pool.is_reconnecting(self.worker_name)
        )

    async def _wait_until_connected(self) -> bool:
        """等到这个账号重新连上。一轮次数用尽或没有 session 时返回 False。"""
        pool = self.session_pool
        path = self.session_path
        if pool is None or path is None:
            return False
        failures = 0
        while self.is_running and failures < RECONNECT_MAX_ATTEMPTS:
            if self._client_is_connected():
                return True
            if not pool.can_retry_now(self.worker_name):
                status = pool.reconnect.get(self.worker_name)
                wait = 0.3
                if status is not None:
                    wait = max(0.2, min(5.0, status.next_at - time.monotonic()))
                await asyncio.sleep(wait)
                failures += 1
                continue
            restored = await pool.ensure_client(self.worker_name, path)
            if (
                restored is not None
                and restored.is_connected()
                and not pool.is_reconnecting(self.worker_name)
            ):
                return True
            failures += 1
            await asyncio.sleep(0.2)
        return False

    async def _hold_through_disconnect(self, task: Task, reason: str, failures: int) -> bool:
        """断线后留在本账号续传。返回 True 表示已经放弃并放回等待队列。"""
        client_up = self._client_is_connected()
        if not client_up and self.session_pool is not None:
            self.session_pool.mark_disconnected(self.worker_name, reason)
        if not client_up and hasattr(self.transport, "invalidate_pool"):
            await self.transport.invalidate_pool()
        current, total = self._upload_anchor(task)
        if not limits.telegram_bot_blocked(task.file_size, task.destination.platform):
            self._emit_progress(task, current, total, "uploading", "正在重连")
        logger.warning(
            "[%s] 连接断开，保持上传并等待重连: %s (%s)",
            self.worker_name,
            task.file_path,
            reason,
        )
        if failures >= RECONNECT_MAX_ATTEMPTS or not await self._wait_until_connected():
            await self.task_repository.release_task(
                task.id, f"disconnected: {reason}", claim_token=task.claim_token
            )
            self._forget_progress(task.id)
            if not limits.telegram_bot_blocked(task.file_size, task.destination.platform):
                self._emit_progress(task, current, total, "flood_wait", "重连失败，已回队列")
            logger.warning("[%s] 重连多次失败，任务回队列: %s", self.worker_name, task.file_path)
            return True
        return False

    async def _safe_touch_uploading(self, touch, task_id: int, claim_token: str | None) -> None:
        try:
            await touch(task_id, claim_token=claim_token)
        except Exception:
            logger.debug("[%s] 续租心跳失败 task=%s", self.worker_name, task_id, exc_info=True)

    def _emit_progress(
        self,
        task: Task,
        current: float,
        total: float,
        stage: str,
        message: str = "",
    ) -> None:
        """同步上报。Telethon progress_callback 也可能从这里进来，不要 await。"""
        if stage == "uploading" and total > 32:
            self._byte_progress[task.id] = (float(current), float(total))
        elif stage in {"success", "failed"}:
            self._byte_progress.pop(task.id, None)
        report_message = message
        if task.parent_id and task.part_index and task.part_count and stage == "uploading":
            label = f"第 {task.part_index}/{task.part_count} 段"
            report_message = f"{label} · {message}" if message else label
        if self.progress_reporter is None:
            return
        try:
            self.progress_reporter.report(
                make_progress(
                    task_id=task.id,
                    worker_name=self.worker_name,
                    file_name=task.file_name,
                    current=current,
                    total=total,
                    stage=stage,
                    message=report_message,
                    part_index=task.part_index,
                    part_count=task.part_count,
                )
            )
        except Exception:
            logger.exception("[%s] 进度上报失败", self.worker_name)

    def _forget_progress(self, task_id: int) -> None:
        """任务已经离开上传。内存进度不再留给下一次 SSE 快照。"""
        reporter = self.progress_reporter
        if reporter is None:
            return
        forget = getattr(reporter, "forget", None)
        if forget is None:
            return
        try:
            forget([task_id])
        except Exception:
            logger.exception("[%s] 清理进度失败", self.worker_name)

    async def _watch_connection(self) -> None:
        """监听 SessionPool 的断线状态，重连期间暂停接单并让任务回队列重试。"""
        pool = self.session_pool
        path = self.session_path
        if pool is None or path is None:
            return
        while self.is_running:
            try:
                client = pool.clients.get(self.worker_name)
                if client is not None and client.is_connected() and not pool.is_reconnecting(self.worker_name):
                    disconnected = getattr(client, "disconnected", None)
                    # 旧连接留下的已完成 Future 会立刻返回，不能无 sleep 地 continue
                    if disconnected is None or disconnected.done():
                        await asyncio.sleep(5)
                        continue
                    try:
                        await asyncio.wait_for(disconnected, timeout=5)
                    except TimeoutError:
                        continue
                    if not self.is_running:
                        break
                    if client.is_connected():
                        await asyncio.sleep(1)
                        continue
                    pool.mark_disconnected(self.worker_name, "Telegram 连接已断开")
                    logger.warning("[%s] Telegram 连接已断开，开始重连", self.worker_name)
                    if hasattr(self.transport, "invalidate_pool"):
                        await self.transport.invalidate_pool()
                if not pool.can_retry_now(self.worker_name):
                    status = pool.reconnect.get(self.worker_name)
                    wait = 1.0
                    if status is not None:
                        wait = max(0.2, status.next_at - time.monotonic())
                    await asyncio.sleep(min(wait, 5.0))
                    continue
                restored = await pool.ensure_client(self.worker_name, path)
                if restored is not None and restored.is_connected() and self.on_task_finished is not None:
                    self.on_task_finished()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("[%s] 连接守卫异常", self.worker_name)
                await asyncio.sleep(2)

    async def _wait_if_flooded(self) -> None:
        """FloodWait 未结束就睡在队列外侧，避免占着并发闸门空转。"""
        remaining = self.flood_wait_until - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _handle_upload_failure(
        self,
        task: Task,
        error_message: str,
        *,
        retryable: bool = True,
    ) -> None:
        """业务失败才 +1。未超限回 pending 清空归属，超限才 failed。

        源文件已不在、或仍是下载分轨时直接记 failed，避免占着这个账号连试多次。
        """
        next_retry = task.retry_count + 1
        if not retryable:
            next_retry = max(next_retry, task.policy.max_retries)
        await self.task_repository.mark_task_failed(
            task.id,
            next_retry,
            task.policy.max_retries,
            error_message,
            claim_token=task.claim_token,
        )

    async def _notify_slice(self, task: Task, outcome: str) -> None:
        if not task.parent_id or self.on_slice_child is None:
            return
        try:
            await self.on_slice_child(task, outcome)
        except Exception:
            logger.exception("[%s] 切片后续处理失败: %s", self.worker_name, task.file_path)

    async def _notify_slice_if_exhausted(self, task: Task) -> None:
        if not task.parent_id or self.on_slice_child is None:
            return
        fresh = await self.task_repository.get_task_by_id(task.id)
        if fresh is not None and str(fresh.get("status")) == "failed":
            await self._notify_slice(task, "failed")

"""独立预览池：入库后异步截图，不堵 FileIngestor。

封面和上传抢同一台机器的 CPU。默认只跑 1 路，再配合 ffmpeg 单线程，
把另一颗核留给分块加密和发包。
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path

from ...adapters.task_store import TaskRepository
from ...domain import limits
from ...domain.caption import resolve_grid_layout
from ...domain.settings_hub import SettingsHub
from ...logger import get_logger
from ...ports.rescheduler import Rescheduler
from ...utils.video_preview import FirstFramePreview, GridPreview, NoVideoStreamError, VideoThumbnail

logger = get_logger(__name__)

def _default_preview_concurrency() -> int:
    raw = os.getenv("TGUP_PREVIEW_CONCURRENCY", "").strip()
    if not raw:
        return 2
    try:
        return max(1, int(raw))
    except ValueError:
        return 2


PREVIEW_CONCURRENCY = _default_preview_concurrency()


@dataclass(frozen=True)
class PreviewJob:
    task_id: int
    file_path: Path
    need_single: bool
    need_content: bool


class PreviewPool:
    def __init__(
        self,
        task_repository: TaskRepository,
        rescheduler: Rescheduler,
        settings_hub: SettingsHub,
        concurrency: int = PREVIEW_CONCURRENCY,
        on_settled=None,
        video_stream_retries: int = 3,
        retry_delays: tuple[float, ...] = (3.0, 6.0, 10.0),
    ):
        self.task_repository = task_repository
        self.rescheduler = rescheduler
        self.settings_hub = settings_hub
        self.concurrency = max(1, concurrency)
        self.queue: asyncio.Queue[PreviewJob | None] = asyncio.Queue()
        self._running = True
        self._inflight: set[asyncio.Task] = set()
        self._gate = asyncio.Semaphore(self.concurrency)
        self.on_settled = on_settled
        self.video_stream_retries = max(1, video_stream_retries)
        self.retry_delays = retry_delays

    def submit(self, job: PreviewJob) -> None:
        self.queue.put_nowait(job)

    async def run_forever(self) -> None:
        workers = [
            asyncio.create_task(self._worker_loop(), name=f"preview-worker-{idx}")
            for idx in range(self.concurrency)
        ]
        self._inflight.update(workers)
        try:
            await asyncio.gather(*workers)
        except asyncio.CancelledError:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        finally:
            for worker in workers:
                self._inflight.discard(worker)

    async def _worker_loop(self) -> None:
        while self._running:
            job = await self.queue.get()
            if job is None:
                self.queue.task_done()
                break
            await self._run_guarded(job)

    async def stop(self) -> None:
        self._running = False
        for _ in range(self.concurrency):
            try:
                self.queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
        for task in list(self._inflight):
            task.cancel()
        if self._inflight:
            await asyncio.wait(self._inflight, timeout=3)

    async def _run_guarded(self, job: PreviewJob) -> None:
        shutting_down = False
        try:
            async with self._gate:
                await self._run_with_retry(job)
        except asyncio.CancelledError:
            if not self._running:
                shutting_down = True
                raise
            await self.task_repository.update_preview(job.task_id, None, False, "preview cancelled")
        except NoVideoStreamError as error:
            await self._reject_unplayable(job.task_id, str(error))
            logger.warning("没有视频流，不再上传 task=%s: %s", job.task_id, error)
        except FileNotFoundError as error:
            await self.task_repository.update_preview(job.task_id, None, False, str(error))
            logger.warning("预览跳过 task=%s: %s", job.task_id, error)
        except Exception as error:
            await self.task_repository.update_preview(job.task_id, None, False, str(error))
            logger.exception("预览生成失败 task=%s", job.task_id)
        finally:
            if not shutting_down and self.on_settled is not None:
                try:
                    await self.on_settled(job.task_id)
                except Exception:
                    logger.exception("预览结束后的切片检查失败 task=%s", job.task_id)
            self.queue.task_done()
            current = asyncio.current_task()
            if current is not None:
                self._inflight.discard(current)
            if not shutting_down:
                self.rescheduler.request_reschedule()

    async def _reject_unplayable(self, task_id: int, reason: str) -> None:
        """没有画面的文件停在失败，不再放进上传队列。"""
        row = await self.task_repository.get_task_by_id(task_id)
        max_retries = int((row or {}).get("max_retries") or 1)
        await self.task_repository.mark_task_failed(task_id, max_retries, max_retries, reason)

    async def _run_with_retry(self, job: PreviewJob) -> None:
        """执行预览生成。对媒体流尚未写入完成的情况进行有限次退避重试。"""
        retries = self.video_stream_retries
        for attempt in range(retries):
            try:
                await self._run(job)
                return
            except NoVideoStreamError as error:
                if limits.EMPTY_MEDIA_REASON in str(error):
                    raise
                if attempt < retries - 1:
                    delay = (
                        self.retry_delays[attempt]
                        if attempt < len(self.retry_delays)
                        else self.retry_delays[-1]
                    )
                    logger.warning(
                        "预览检测到媒体无视频流（可能正在写入容器尾部），%s 秒后进行第 %s/%s 次重试 task=%s: %s",
                        delay,
                        attempt + 2,
                        retries,
                        job.task_id,
                        error,
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.warning(
                        "预览重试已耗尽 (%s 次)，媒体确认无可用视频流 task=%s: %s",
                        retries,
                        job.task_id,
                        error,
                    )
                    raise

    async def _run(self, job: PreviewJob) -> None:
        try:
            size = job.file_path.stat().st_size
        except OSError:
            size = None
        if size is not None and size < limits.MIN_PLAYABLE_BYTES:
            raise NoVideoStreamError(f"{limits.EMPTY_MEDIA_REASON}: {job.file_path.name}")
        page_dir = self.settings_hub.get().page_dir
        page_path = None
        if job.need_single:
            page_path = await FirstFramePreview(
                page_dir=page_dir, task_id=job.task_id
            ).extract_first_frame_async(job.file_path, None)
        if job.need_content:
            settings = self.settings_hub.get()
            grid_layout = resolve_grid_layout(job.file_path, settings)
            page_path = await GridPreview(
                grid_layout=grid_layout,
                show_timestamp=settings.grid_timestamp,
                show_metadata=settings.grid_metadata,
                page_dir=page_dir,
                task_id=job.task_id,
            ).build_content_page_async(job.file_path, None)
        try:
            await VideoThumbnail(page_dir=page_dir, task_id=job.task_id).ensure_thumbnail_async(
                job.file_path, Path(page_path) if page_path else None
            )
        except Exception:
            logger.debug("生成视频缩略图失败（不影响主流程）", exc_info=True)
        try:
            final_size = job.file_path.stat().st_size
        except OSError:
            final_size = size
        try:
            await self.task_repository.update_preview(
                job.task_id, str(page_path) if page_path else None, True, actual_size=final_size
            )
        except TypeError:
            await self.task_repository.update_preview(
                job.task_id, str(page_path) if page_path else None, True
            )
        logger.info("预览完成 task=%s", job.task_id)

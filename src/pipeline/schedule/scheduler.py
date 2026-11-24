"""调度器：只从 SQLite 里捞 pending，原子认领后再塞给 worker。

不监听目录、不上传。负载以数据库里 assigned+uploading 为准，
这样进程崩溃后启动对账，不会出现「库里占着槽、内存队列却是空的」假忙。

认领必须带 status 条件（CAS）。只 fetch 再入队会在并发下把同一行发给两个人。
FloodWait 中的 worker 通过 is_accepting() 跳过，避免限流连坐。
机器人轮换打开时，只有当班的 bot 能接新任务。个人号不进轮换。
"""

import asyncio
import time
from dataclasses import replace

from ...adapters.task_store import TaskRepository
from ...domain.settings_hub import SettingsHub
from ...domain.task import TaskStatus, task_from_row
from ...logger import get_logger
from .duty import BotDuty, DutyView, duty_config_from_settings

logger = get_logger(__name__)

COALESCE_SECONDS = 0.05
# 传输超时先由 Worker 自己结束。数据库回收再晚一分钟，避免和同一次超时抢着改行。
LEASE_GRACE_SECONDS = 60


def _worker_busy(worker, counts: dict[str, int]) -> bool:
    if int(counts.get(worker.worker_name, 0)) > 0:
        return True
    queue = getattr(worker, "task_queue", None)
    if queue is not None and queue.qsize() > 0:
        return True
    if getattr(worker, "_inflight", None):
        return True
    if getattr(worker, "background_tasks", None):
        return True
    return False


def pick_least_loaded(loads: dict[str, int], concurrency: int, rr: int) -> tuple[str | None, int]:
    """负载最低的号；并列时按名字排序再轮转，避免永远点名第一个。"""
    eligible = [(name, load) for name, load in loads.items() if load < concurrency]
    if not eligible:
        return None, rr
    min_load = min(load for _name, load in eligible)
    tied = sorted(name for name, load in eligible if load == min_load)
    return tied[rr % len(tied)], rr + 1


class UploadScheduler:
    """DB pending -> 原子抢占 -> 有空槽且未在 FloodWait 的 Worker。"""

    def __init__(
        self,
        task_repository: TaskRepository,
        settings_hub: SettingsHub,
        poll_interval_seconds: int = 5,
        coalesce_seconds: float = COALESCE_SECONDS,
    ):
        self.wakeup_event = asyncio.Event()
        self.task_repository = task_repository
        self.settings_hub = settings_hub
        self.poll_interval_seconds = poll_interval_seconds
        self.coalesce_seconds = max(0.0, coalesce_seconds)
        self.worker_map: dict = {}
        self.is_running = True
        self.timeout_task = None
        self._rr = 0
        self.duty = BotDuty()
        self._duty_seen: tuple[tuple[str, ...], bool] | None = None

    def request_reschedule(self) -> None:
        """唤醒调度循环；重复唤醒会合并，丢失时仍由定时轮询兜底。"""
        self.wakeup_event.set()

    def register_worker(self, worker) -> None:
        """session 加载成功后挂上。worker_name 即 session 文件名。"""
        self.worker_map[worker.worker_name] = worker

    def unregister_worker(self, worker_name: str) -> None:
        """session 文件消失时先摘掉，避免还往已断开的账号派活。"""
        self.worker_map.pop(worker_name, None)

    async def run_forever(self) -> None:
        """事件唤醒 + 定时轮询。丢一次唤醒最多隔 poll_interval 再跑。"""
        self.request_reschedule()
        self.timeout_task = asyncio.create_task(self.check_timeout_loop())
        try:
            while self.is_running:
                try:
                    await asyncio.wait_for(self.wakeup_event.wait(), timeout=self.poll_interval_seconds)
                except TimeoutError:
                    pass
                self.wakeup_event.clear()
                if self.is_running and self.coalesce_seconds > 0:
                    await asyncio.sleep(self.coalesce_seconds)
                    self.wakeup_event.clear()
                try:
                    await self.schedule_once()
                except Exception as error:
                    logger.exception("调度异常: %s", error)
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass
        finally:
            timeout_task = self.timeout_task
            if timeout_task is not None:
                timeout_task.cancel()

    async def stop(self) -> None:
        """唤醒阻塞中的 wait，停掉超时回收循环。"""
        self.is_running = False
        self.request_reschedule()
        timeout_task = self.timeout_task
        if timeout_task is not None:
            timeout_task.cancel()
            try:
                await timeout_task
            except (asyncio.CancelledError, Exception):
                pass

    def apply_duty(self, counts: dict[str, int]) -> set[str] | None:
        """按当前配置推进一轮值班。返回可以接新任务的 bot；None 表示不限制。"""
        config = duty_config_from_settings(self.settings_hub.get())
        views: list[DutyView] = []
        for name, worker in self.worker_map.items():
            if getattr(worker, "account_kind", "") != "bot":
                continue
            views.append(
                DutyView(
                    name=name,
                    accepting=bool(worker.is_accepting()),
                    busy=_worker_busy(worker, counts),
                )
            )
        before = list(self.duty.active)
        closing_before = self.duty.closing
        allowed = self.duty.tick(views, config, time.monotonic())
        seen = (tuple(self.duty.active), self.duty.closing)
        if seen != self._duty_seen and (before or self.duty.active or closing_before or self.duty.closing):
            logger.info(
                "机器人值班变更: %s -> %s%s",
                ",".join(before) or "-",
                ",".join(self.duty.active) or "-",
                "，交班中" if self.duty.closing else "",
            )
        self._duty_seen = seen
        return allowed

    def duty_public(self) -> dict:
        config = duty_config_from_settings(self.settings_hub.get())
        return self.duty.snapshot(config, time.monotonic())

    def duty_phase(self, worker_name: str) -> tuple[str, int]:
        config = duty_config_from_settings(self.settings_hub.get())
        return self.duty.phase_for(worker_name, config, time.monotonic())

    async def schedule_once(self) -> None:
        """把 Telegram pending 分给当前负载最低且仍接活的 Session。并列则轮转。
        不接活：停机、FloodWait、正在重连，以及轮换里没当班的 bot。
        空槽 = concurrency - (assigned + uploading)。
        """
        settings = self.settings_hub.get()
        counts = await self.task_repository.count_active_by_workers()
        allowed = self.apply_duty(counts)
        loads: dict[str, int] = {}
        for worker_name, worker in list(self.worker_map.items()):
            if not worker.is_accepting():
                continue
            if allowed is not None and getattr(worker, "account_kind", "") == "bot" and worker_name not in allowed:
                continue
            loads[worker_name] = int(counts.get(worker_name, 0))
        if not loads:
            return
        free_total = sum(max(0, settings.concurrency - load) for load in loads.values())
        if free_total <= 0:
            return
        order = getattr(settings, "schedule_order", "oldest")
        for row in await self.task_repository.fetch_pending_tasks(free_total, order=order):
            chosen, self._rr = pick_least_loaded(loads, settings.concurrency, self._rr)
            if chosen is None:
                return
            worker = self.worker_map.get(chosen)
            if worker is None or not worker.is_accepting():
                continue
            token = await self.task_repository.claim_task(row["id"], chosen)
            if token:
                policy = self.settings_hub.policy_for_row(row)
                task = replace(
                    task_from_row(row, policy),
                    claim_token=token,
                    assigned_worker=chosen,
                    status=TaskStatus.ASSIGNED,
                )
                await worker.enqueue_task(task)
                loads[chosen] = loads.get(chosen, 0) + 1

    async def check_timeout_loop(self) -> None:
        """把挂太久的 assigned / uploading 打回 pending，防止槽位被幽灵任务占死。"""
        try:
            while self.is_running:
                await asyncio.sleep(60)
                settings = self.settings_hub.get()
                recovered = await self.task_repository.recover_timed_out_tasks(
                    uploading_timeout_seconds=settings.upload_timeout_seconds + LEASE_GRACE_SECONDS,
                    assigned_timeout_seconds=settings.assigned_timeout_seconds,
                )
                if recovered:
                    logger.warning("已回收超时任务: %s", recovered)
                    for worker in list(self.worker_map.values()):
                        cancel = getattr(worker, "cancel_inflight", None)
                        if cancel is not None:
                            cancel(recovered)
                self.request_reschedule()
        except asyncio.CancelledError:
            pass

import asyncio
import hashlib
import inspect
import math
import os
import time
from typing import Any, Awaitable, BinaryIO, Callable, Optional, Union

from telethon import TelegramClient, helpers
from telethon.errors import FloodWaitError
from telethon.network import MTProtoSender
from telethon.tl.functions.upload import (
    SaveBigFilePartRequest,
    SaveFilePartRequest,
)
from telethon.tl.types import (
    InputFile,
    InputFileBig,
    TypeInputFile,
)

from ..logger import get_logger

logger = get_logger(__name__)

# MTProto 规范中单块的最大物理上限：512 KB
CHUNK_SIZE = 512 * 1024
# 同一条连接上同时在飞的分片。默认 3 块约 1.5MB。TGUP_PARTS_PER_CONNECTION 可覆盖。
PART_ACK_TIMEOUT_SECONDS = 25.0
# 进度回调走控制台和 SSE，不必每个 512KB 都打一次。
PROGRESS_INTERVAL_SECONDS = 0.2
# 每顺序读取 16MB 释放一次 Linux Page Cache，避免大视频把进程内存挤进 Swap。
_FADVISE_RELEASE_INTERVAL = 16 * 1024 * 1024


def _advise_file(handle: BinaryIO, offset: int, length: int, advice_name: str) -> None:
    """在支持 posix_fadvise 的系统（Linux）上给出内核页缓存提示；Windows 等平台静默跳过。"""
    fadvise = getattr(os, "posix_fadvise", None)
    advice = getattr(os, advice_name, None)
    if fadvise is None or advice is None:
        return
    try:
        fd = handle.fileno()
    except (OSError, ValueError, AttributeError):
        return
    try:
        fadvise(fd, max(0, int(offset)), max(0, int(length)), advice)
    except OSError:
        pass


def _parts_per_connection() -> int:
    raw = os.getenv("TGUP_PARTS_PER_CONNECTION", "").strip()
    if not raw:
        return 3
    try:
        value = int(raw)
    except ValueError:
        logger.warning("TGUP_PARTS_PER_CONNECTION=%s 不是整数，改用 3", raw)
        return 3
    return max(1, value)


def _inline_flood_max_seconds() -> float:
    raw = os.getenv("TGUP_INLINE_FLOOD_MAX_SECONDS", "").strip()
    if not raw:
        return 15.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 15.0


PARTS_PER_CONNECTION = _parts_per_connection()
INLINE_FLOOD_WAIT_MAX_SECONDS = _inline_flood_max_seconds()
INLINE_FLOOD_MAX_EVENTS = 20
_FLOOD_BACKOFF_BUFFER_SECONDS = 0.5
_FLOOD_ADJUST_DEBOUNCE_SECONDS = 3.0
_INITIAL_SAFE_PART_INTERVAL = 0.032  # 首次触发短 FloodWait 后约 31 片/s ≈ 15.5 MB/s
_MAX_PART_INTERVAL = 0.25            # 下限约 4 片/s ≈ 2 MB/s
_MIN_PART_INTERVAL_CLEAR = 0.015     # 恢复到 <15ms/片时解除节流回归满速


class _AccountUploadPacer:
    """单账号维度的 AIMD 自适应平滑发包器 + 共享 FloodWait 退避屏障。"""

    def __init__(self) -> None:
        self.depth: int = PARTS_PER_CONNECTION
        self.part_interval: float = 0.0
        self.flood_until: float = 0.0
        self.next_send_at: float = 0.0
        self._last_adjust_at: float = 0.0
        self._slot_lock: asyncio.Lock | None = None
        self._slot_lock_loop: asyncio.AbstractEventLoop | None = None

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._slot_lock is None or self._slot_lock_loop is not loop:
            self._slot_lock = asyncio.Lock()
            self._slot_lock_loop = loop
        return self._slot_lock

    def current_depth(self) -> int:
        return max(1, min(PARTS_PER_CONNECTION, self.depth))

    def on_short_flood(self, wait_seconds: float) -> tuple[float, int, float]:
        """收到短 FloodWait 时推进共享退避屏障，并按防抖窗口温和降速。"""
        now = time.monotonic()
        target_until = now + max(0.0, float(wait_seconds)) + _FLOOD_BACKOFF_BUFFER_SECONDS
        if target_until > self.flood_until:
            self.flood_until = target_until
        if self.flood_until > self.next_send_at:
            self.next_send_at = self.flood_until

        # 同一波并发在飞连接可能同时返回 FloodWait，3 秒防抖避免连降多档
        if (now - self._last_adjust_at) >= _FLOOD_ADJUST_DEBOUNCE_SECONDS:
            self._last_adjust_at = now
            if self.depth > 1:
                self.depth = max(1, self.depth - 1)
            if self.part_interval <= 0.0:
                self.part_interval = _INITIAL_SAFE_PART_INTERVAL
            else:
                self.part_interval = min(_MAX_PART_INTERVAL, self.part_interval * 1.25)

        return max(0.0, self.flood_until - now), self.depth, self.part_interval

    def on_file_success(self, *, total_parts: int, had_flood: bool) -> None:
        """大文件全程 0 限流完成时，温和放宽速率并恢复并发深度（AIMD 加性增）。"""
        if had_flood or total_parts < 10:
            return
        if self.part_interval > 0.0:
            next_interval = self.part_interval * 0.90
            self.part_interval = 0.0 if next_interval < _MIN_PART_INTERVAL_CLEAR else next_interval
        if self.depth < PARTS_PER_CONNECTION:
            self.depth += 1

    async def acquire_send_slot(self) -> None:
        """所有上传连接发片前经过此处：先过共享退避屏障，再按平滑节拍领发片时间片。"""
        while True:
            now = time.monotonic()
            wait_flood = self.flood_until - now
            if wait_flood > 0:
                await asyncio.sleep(wait_flood)
                continue

            interval = self.part_interval
            if interval <= 0.0:
                return

            async with self._lock():
                now = time.monotonic()
                if self.flood_until > now:
                    continue
                slot = max(now, self.next_send_at)
                self.next_send_at = slot + interval
            delay = slot - now
            if delay > 0:
                await asyncio.sleep(delay)
            return


_ACCOUNT_PACERS: dict[str, _AccountUploadPacer] = {}


def _get_account_pacer(client: Any) -> _AccountUploadPacer:
    session = getattr(client, "session", None)
    filename = getattr(session, "filename", None)
    key = str(filename) if filename else f"client:{id(client)}"
    pacer = _ACCOUNT_PACERS.get(key)
    if pacer is None:
        pacer = _AccountUploadPacer()
        _ACCOUNT_PACERS[key] = pacer
    return pacer


def reset_account_pacers() -> None:
    """重置所有账号的上传平滑限速状态（供单测调用）。"""
    _ACCOUNT_PACERS.clear()


def active_crypto_backend() -> str:
    """Telethon 有 cryptg 就用 C 做 AES-IGE，否则退回纯 Python pyaes。"""
    try:
        import cryptg  # noqa: F401
    except ImportError:
        return "pyaes"
    return "cryptg"

def _extract_flood_wait(error: BaseException) -> "FloodWaitError | None":
    """从异常（含嵌套 ExceptionGroup）里取出等待最久的 FloodWaitError。"""
    if isinstance(error, FloodWaitError):
        return error
    if isinstance(error, BaseExceptionGroup):
        found = [
            item
            for item in (_extract_flood_wait(child) for child in error.exceptions)
            if item is not None
        ]
        if found:
            return max(found, key=lambda item: getattr(item, "seconds", 0) or 0)
    return None


def describe_taskgroup_error(error: BaseException) -> str:
    """TaskGroup 把真实原因包进 ExceptionGroup，日志里要展开子异常。"""
    if isinstance(error, BaseExceptionGroup):
        parts = [describe_taskgroup_error(item) for item in error.exceptions]
        return "; ".join(parts) or str(error)
    text = str(error).strip()
    name = type(error).__name__
    return f"{name}: {text}" if text else name


def _consume_future_exception(future: asyncio.Future) -> None:
    """连接断开时 Telethon 会把异常写进 Future。取消上传任务时要把这个异常读出来。"""

    def _read(item: asyncio.Future) -> None:
        if item.cancelled():
            return
        item.exception()

    if future.done():
        _read(future)
    else:
        future.add_done_callback(_read)


def _is_connection_failure(error: BaseException) -> bool:
    seen: set[int] = set()
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)
        if isinstance(current, ConnectionError):
            return True
        text = str(current).lower()
        if any(
            item in text
            for item in (
                "disconnect",
                "not connected",
                "connection reset",
                "connection closed",
                "server closed",
            )
        ):
            return True
        cause = current.__cause__
        if isinstance(cause, BaseException):
            stack.append(cause)
        context = current.__context__
        if isinstance(context, BaseException):
            stack.append(context)
        nested = getattr(current, "exceptions", None)
        if nested:
            stack.extend(item for item in nested if isinstance(item, BaseException))
    return False


class UploadInterrupted(Exception):
    """分块传到一半连接断了。file_id 和已完成分片可以在同一账号上接着传。"""

    def __init__(
        self,
        file_id: int,
        total_parts: int,
        file_size: int,
        done: set[int],
        cause: BaseException,
    ) -> None:
        super().__init__(describe_taskgroup_error(cause))
        self.file_id = file_id
        self.total_parts = total_parts
        self.file_size = file_size
        self.done = set(done)
        # 仅保留文本摘要，避免异常栈帧长期钉死多连接上传中的分块缓冲区。
        self.cause = describe_taskgroup_error(cause)


async def _create_parallel_sender(client: TelegramClient) -> MTProtoSender:
    """同一 DC 上再建一条独立 TCP，复用当前 session 的 auth_key。"""
    dc_id = client.session.dc_id
    dc = await client._get_dc(dc_id)
    sender = MTProtoSender(
        client.session.auth_key,
        loggers=client._log,
        auto_reconnect=False,
    )
    await sender.connect(
        client._connection(
            dc.ip_address,
            dc.port,
            dc.id,
            loggers=client._log,
            proxy=client._proxy,
            local_addr=getattr(client, "_local_addr", None),
        )
    )
    return sender


async def _open_upload_senders(client: TelegramClient, count: int) -> tuple[list[MTProtoSender], list[MTProtoSender]]:
    """尽量打开 count 条额外连接；一条都建不出时退回主连接，不要 disconnect 主连接。"""
    extra: list[MTProtoSender] = []
    try:
        for index in range(max(1, count)):
            try:
                extra.append(await _create_parallel_sender(client))
            except Exception as error:
                logger.warning("额外上传连接建立失败 (%s/%s): %s", index + 1, count, error)
                break
    except BaseException:
        for sender in extra:
            try:
                await sender.disconnect()
            except Exception:
                pass
        raise
    if extra:
        return extra, extra
    main = getattr(client, "_sender", None)
    if main is None:
        raise RuntimeError("Telegram client 没有可用的上传连接")
    return [main], []


class FastTelethon:
    @staticmethod
    async def upload_file(
        client: TelegramClient,
        file: Union[str, BinaryIO],
        progress_callback: Optional[Callable[[int, int], Awaitable[None]]] = None,
        max_workers: int = 6,
        sender_pool: Optional[Any] = None,
        file_id: Optional[int] = None,
        skip_parts: Optional[set[int]] = None,
    ) -> TypeInputFile:
        """
        极速多连接并发分块上传
        """
        file_handle = None
        should_close = False
        senders: list[MTProtoSender] = []
        owned_senders: list[MTProtoSender] = []
        is_from_pool = False
        try:
            # 处理传入的是文件路径还是文件对象
            if isinstance(file, str):
                file_size = os.path.getsize(file)
                file_name = os.path.basename(file)
                file_handle = open(file, "rb")
                should_close = True
            else:
                file.seek(0, os.SEEK_END)
                file_size = file.tell()
                file.seek(0)
                file_name = getattr(file, "name", "file")
                file_handle = file
                should_close = False

            _advise_file(file_handle, 0, 0, "POSIX_FADV_SEQUENTIAL")

            total_parts = math.ceil(file_size / CHUNK_SIZE) if file_size else 1
            is_big = file_size > 10 * 1024 * 1024  # > 10MB，InputFileBig 不需要 MD5
            if is_big:
                done_parts = {index for index in (skip_parts or set()) if 0 <= index < total_parts}
            else:
                done_parts = set()
            if file_id is None or not done_parts:
                file_id = helpers.generate_random_long()
                done_parts = set()
            completed: set[int] = set(done_parts)
            hash_md5 = hashlib.md5()

            desired_workers = min(total_parts, max(1, int(max_workers)))

            if sender_pool is not None:
                # 池子被别的文件占满时等待空位。退回主连接会和 send_file、心跳抢同一条链路。
                for _ in range(40):
                    senders = await sender_pool.acquire(desired_workers)
                    if senders:
                        break
                    await asyncio.sleep(0.05)
                if not senders:
                    raise RuntimeError("上传连接都在忙")
                is_from_pool = True
            else:
                senders, owned_senders = await _open_upload_senders(client, desired_workers)
        except BaseException:
            if should_close and file_handle is not None:
                file_handle.close()
            if is_from_pool and sender_pool is not None and senders:
                await sender_pool.release(senders)
            else:
                for sender in owned_senders:
                    try:
                        await sender.disconnect()
                    except Exception:
                        logger.debug("关闭额外上传连接失败", exc_info=True)
            raise

        pacer = _get_account_pacer(client)
        worker_count = len(senders)
        logger.info(
            "FastTelethon 分块上传 name=%s size=%s parts=%s connections=%s depth=%s interval=%.0fms crypto=%s (pool=%s)",
            file_name,
            file_size,
            total_parts,
            worker_count,
            pacer.current_depth(),
            pacer.part_interval * 1000.0,
            active_crypto_backend(),
            is_from_pool,
        )
        queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(
            maxsize=worker_count * PARTS_PER_CONNECTION
        )
        uploaded_bytes = 0
        file_flood_events = 0
        lock = asyncio.Lock()
        last_report_at = 0.0
        last_reported = -1

        async def report_progress(current: int) -> None:
            if progress_callback is None:
                return
            if inspect.iscoroutinefunction(progress_callback):
                await progress_callback(current, file_size)
            else:
                progress_callback(current, file_size)

        async def maybe_report(current: int, *, force: bool = False) -> None:
            """进度节流。锁里只改计数，回调放到锁外，避免堵住正在发包的连接。"""
            nonlocal last_report_at, last_reported
            if progress_callback is None:
                return
            async with lock:
                if current == last_reported:
                    return
                now = time.monotonic()
                if (
                    not force
                    and last_reported >= 0
                    and (now - last_report_at) < PROGRESS_INTERVAL_SECONDS
                ):
                    return
                last_report_at = now
                last_reported = current
            await report_progress(current)

        async def upload_worker(sender: MTProtoSender) -> None:
            nonlocal uploaded_bytes, file_flood_events
            inflight: dict[asyncio.Future, tuple[int, bytes, float]] = {}
            retry_parts: list[tuple[int, bytes]] = []
            queue_exhausted = False

            def enqueue_send(part_idx: int, chunk_data: bytes) -> None:
                if is_big:
                    request = SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        file_total_parts=total_parts,
                        bytes=chunk_data,
                    )
                else:
                    request = SaveFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        bytes=chunk_data,
                    )
                pending = asyncio.ensure_future(sender.send(request))
                inflight[pending] = (part_idx, chunk_data, time.monotonic())

            async def ack_any() -> None:
                nonlocal uploaded_bytes, file_flood_events
                now = time.monotonic()
                _, (oldest_part, _, oldest_sent_at) = min(
                    inflight.items(), key=lambda kv: kv[1][2]
                )
                remaining = max(0.01, PART_ACK_TIMEOUT_SECONDS - (now - oldest_sent_at))
                done, _ = await asyncio.wait(
                    list(inflight.keys()),
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    raise ConnectionError(
                        f"disconnect timeout: 分块 {oldest_part}/{total_parts} 等待回执超过 "
                        f"{PART_ACK_TIMEOUT_SECONDS:.0f} 秒"
                    )
                latest_bytes: int | None = None
                for fut in done:
                    part_idx, chunk_data, _ = inflight.pop(fut)
                    try:
                        result = fut.result()
                    except FloodWaitError as fw:
                        wait_s = max(0.0, float(getattr(fw, "seconds", 1)))
                        if wait_s <= INLINE_FLOOD_WAIT_MAX_SECONDS:
                            async with lock:
                                file_flood_events += 1
                                events_so_far = file_flood_events
                            if events_so_far <= INLINE_FLOOD_MAX_EVENTS:
                                actual_wait, new_depth, new_interval = pacer.on_short_flood(wait_s)
                                logger.info(
                                    "分块 %s/%s 遇短时 FloodWait %.1fs，共享退避 %.1fs 后原地重发 "
                                    "(depth=%s interval=%.0fms count=%s/%s)",
                                    part_idx,
                                    total_parts,
                                    wait_s,
                                    actual_wait,
                                    new_depth,
                                    new_interval * 1000.0,
                                    events_so_far,
                                    INLINE_FLOOD_MAX_EVENTS,
                                )
                                retry_parts.append((part_idx, chunk_data))
                                continue
                        raise
                    if not result:
                        raise RuntimeError(f"分块 {part_idx}/{total_parts} 上传失败")
                    async with lock:
                        completed.add(part_idx)
                        uploaded_bytes += len(chunk_data)
                        latest_bytes = uploaded_bytes
                if latest_bytes is not None:
                    await maybe_report(latest_bytes)

            try:
                while True:
                    while len(inflight) < pacer.current_depth() and (
                        retry_parts or not queue_exhausted
                    ):
                        if retry_parts:
                            part_idx, chunk_data = retry_parts.pop(0)
                        else:
                            item = await queue.get()
                            queue.task_done()
                            if item is None:
                                queue_exhausted = True
                                break
                            part_idx, chunk_data = item
                        await pacer.acquire_send_slot()
                        enqueue_send(part_idx, chunk_data)
                    if inflight:
                        await ack_any()
                        continue
                    if retry_parts:
                        continue
                    if queue_exhausted:
                        async with lock:
                            current = uploaded_bytes
                        await maybe_report(current, force=True)
                        return
            finally:
                for pending in list(inflight.keys()):
                    if not pending.done():
                        pending.cancel()
                    _consume_future_exception(pending)

        async def produce() -> None:
            nonlocal uploaded_bytes
            must_seek = False
            fadvise_from = 0
            for part_index in range(total_parts):
                if part_index in done_parts:
                    part_bytes = min(CHUNK_SIZE, max(0, file_size - part_index * CHUNK_SIZE))
                    async with lock:
                        uploaded_bytes += part_bytes
                        current = uploaded_bytes
                    await maybe_report(current)
                    must_seek = True
                    continue
                if must_seek:
                    await asyncio.to_thread(file_handle.seek, part_index * CHUNK_SIZE)
                    must_seek = False
                    fadvise_from = part_index * CHUNK_SIZE
                # 磁盘读放进线程，事件循环才能继续收应答、把下一块发出去。
                chunk = await asyncio.to_thread(file_handle.read, CHUNK_SIZE)
                if not chunk and file_size:
                    raise OSError("读取文件分块失败")
                end_offset = part_index * CHUNK_SIZE + len(chunk)
                if end_offset - fadvise_from >= _FADVISE_RELEASE_INTERVAL:
                    _advise_file(file_handle, fadvise_from, end_offset - fadvise_from, "POSIX_FADV_DONTNEED")
                    fadvise_from = end_offset
                if not is_big and chunk:
                    hash_md5.update(chunk)
                await queue.put((part_index, chunk or b""))
            for _ in range(worker_count):
                await queue.put(None)

        try:
            try:
                async with asyncio.TaskGroup() as group:
                    for sender in senders:
                        group.create_task(upload_worker(sender))
                    group.create_task(produce())
            except BaseExceptionGroup as error:
                flood = _extract_flood_wait(error)
                if flood is not None:
                    raise flood from error
                if _is_connection_failure(error):
                    raise UploadInterrupted(
                        file_id,
                        total_parts,
                        file_size,
                        completed,
                        error,
                    ) from error
                raise RuntimeError(describe_taskgroup_error(error)) from error
        finally:
            if should_close and file_handle is not None:
                _advise_file(file_handle, 0, 0, "POSIX_FADV_DONTNEED")
                file_handle.close()
            if is_from_pool and sender_pool is not None:
                await sender_pool.release(senders)
            else:
                for sender in owned_senders:
                    try:
                        await sender.disconnect()
                    except Exception:
                        logger.debug("关闭额外上传连接失败", exc_info=True)

        pacer.on_file_success(total_parts=total_parts, had_flood=file_flood_events > 0)

        # 返回 Telegram 官方需要的 InputFile 凭证对象
        if is_big:
            return InputFileBig(id=file_id, parts=total_parts, name=file_name)
        else:
            return InputFile(
                id=file_id,
                parts=total_parts,
                name=file_name,
                md5_checksum=hash_md5.hexdigest(),
            )

# 便捷别名导出，方便直接 import
upload_file = FastTelethon.upload_file
create_parallel_sender = _create_parallel_sender
describe_error = describe_taskgroup_error

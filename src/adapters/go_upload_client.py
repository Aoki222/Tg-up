"""Python 侧 Go 上传引擎守护进程与 Unix Socket 客户端。

职责：
1. 管理 `/usr/local/bin/tgup-engine` 子进程生命周期（启动、健康检查、优雅退出）。
2. 从 Telethon `TelegramClient` 内存 session 提取 `(api_id, api_hash, dc_id, dc_ip, dc_port, auth_key)`，
   通过 Unix Domain Socket (`/tmp/tgup-engine.sock`) 将 >10MB 文件的分片读盘、MTProto 加密与并发发送委托给 Go。
3. 流式读取 Go 返回的 NDJSON 事件，映射为进度回调、`InputFileBig`、`UploadInterrupted` 或 `FloodWaitError`。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from telethon.errors import FloodWaitError
from telethon.tl.types import InputFileBig

from ..logger import get_logger
from ..utils.FastTelethon import UploadInterrupted

logger = get_logger(__name__)

DEFAULT_SOCKET_PATH = "/tmp/tgup-engine.sock"
DEFAULT_ENGINE_BIN = "/usr/local/bin/tgup-engine"
GO_BIG_FILE_THRESHOLD = 10 * 1024 * 1024  # 10 MiB，对齐 Telegram InputFileBig 阈值
_CHUNK_SIZE = 512 * 1024


class GoFloodWaitError(FloodWaitError):
    """Go 引擎在分片阶段触发长 FloodWait 或超过内联重试上限，附带已完成分片用于续传。"""

    def __init__(self, seconds: int, interrupted: UploadInterrupted):
        super().__init__(request=None, capture=max(1, int(seconds)))
        self.interrupted = interrupted


def get_upload_engine_mode() -> str:
    """读取上传引擎模式：'go'（默认）或 'python'。"""
    mode = os.getenv("UPLOAD_ENGINE", "go").strip().lower()
    return mode if mode in {"go", "python"} else "go"


def get_engine_socket_path() -> str:
    return os.getenv("TGUP_ENGINE_SOCK", DEFAULT_SOCKET_PATH).strip() or DEFAULT_SOCKET_PATH


def get_engine_binary_path() -> str:
    return os.getenv("TGUP_ENGINE_BIN", DEFAULT_ENGINE_BIN).strip() or DEFAULT_ENGINE_BIN


@dataclass(slots=True)
class GoSessionCredentials:
    api_id: int
    api_hash: str
    account_key: str
    dc_id: int
    dc_ip: str
    dc_port: int
    auth_key_b64: str


def extract_session_credentials(client) -> GoSessionCredentials:
    """从已连接的 Telethon client 内存 session 提取 Go 所需的 DC 与 auth_key。"""
    session = getattr(client, "session", None)
    if session is None:
        raise RuntimeError("Telethon client 缺少 session")
    auth_key = getattr(session, "auth_key", None)
    key_bytes = getattr(auth_key, "key", None)
    if not key_bytes or len(key_bytes) != 256:
        raise RuntimeError("Telethon session auth_key 尚未就绪")
    dc_id = int(getattr(session, "dc_id", 0) or 0)
    dc_ip = str(getattr(session, "server_address", "") or "").strip()
    dc_port = int(getattr(session, "port", 443) or 443)
    if dc_id <= 0 or not dc_ip:
        raise RuntimeError(f"Telethon session DC 信息无效: dc_id={dc_id}, dc_ip={dc_ip!r}")
    api_id = int(getattr(client, "api_id", 0) or 0)
    api_hash = str(getattr(client, "api_hash", "") or "").strip()
    if api_id <= 0 or not api_hash:
        raise RuntimeError("Telethon client 缺少 api_id / api_hash")
    key_digest = hashlib.sha256(key_bytes).hexdigest()[:16]
    return GoSessionCredentials(
        api_id=api_id,
        api_hash=api_hash,
        account_key=f"dc{dc_id}:{key_digest}",
        dc_id=dc_id,
        dc_ip=dc_ip,
        dc_port=dc_port,
        auth_key_b64=base64.b64encode(key_bytes).decode("ascii"),
    )


class GoEngineManager:
    """管理 `tgup-engine` 子进程及其 Unix Socket 就绪状态。"""

    def __init__(
        self,
        binary_path: str | None = None,
        socket_path: str | None = None,
    ):
        self.binary_path = binary_path or get_engine_binary_path()
        self.socket_path = socket_path or get_engine_socket_path()
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        _register_active_manager(self)

    def is_available(self) -> bool:
        if get_upload_engine_mode() != "go":
            return False
        if os.name == "nt":
            return False
        return bool(shutil.which(self.binary_path) or Path(self.binary_path).is_file())

    async def start(self) -> bool:
        """启动 Go 上传引擎并等待 `/health` 就绪；不可用时降级返回 False。"""
        if not self.is_available():
            logger.info("Go 上传引擎不可用或已禁用（mode=%s, bin=%s），使用 Python FastTelethon", get_upload_engine_mode(), self.binary_path)
            return False
        async with self._lock:
            if await self.health_check():
                return True
            sock = Path(self.socket_path)
            if sock.exists():
                try:
                    sock.unlink()
                except OSError:
                    pass
            logger.info("正在启动 Go 上传引擎: %s (sock=%s)", self.binary_path, self.socket_path)
            self._process = await asyncio.create_subprocess_exec(
                self.binary_path,
                "--sock",
                self.socket_path,
                stdout=subprocess.DEVNULL,
                stderr=None,
            )
            for _ in range(40):
                if self._process.returncode is not None:
                    logger.error("Go 上传引擎启动即退出: code=%s", self._process.returncode)
                    self._process = None
                    return False
                if await self.health_check():
                    logger.info("Go 上传引擎已就绪: pid=%s", self._process.pid)
                    return True
                await asyncio.sleep(0.1)
            logger.error("等待 Go 上传引擎就绪超时: %s", self.socket_path)
            await self.stop()
            return False

    async def health_check(self) -> bool:
        if not hasattr(asyncio, "open_unix_connection"):
            return False
        if not Path(self.socket_path).exists():
            return False
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.socket_path), timeout=1.0
            )
            try:
                writer.write(b"GET /health HTTP/1.0\r\nHost: localhost\r\n\r\n")
                await writer.drain()
                status_line = await asyncio.wait_for(reader.readline(), timeout=1.0)
                return b"200" in status_line
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
        except Exception:
            return False

    async def stop(self) -> None:
        async with self._lock:
            proc = self._process
            self._process = None
            if proc is None:
                return
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            logger.info("Go 上传引擎已停止")

    async def ensure_running(self) -> bool:
        """检测引擎是否存活，若已意外崩溃则自动拉起。"""
        if not self.is_available():
            return False
        if self._process is not None and self._process.returncode is None and await self.health_check():
            return True
        logger.warning("检测到 Go 上传引擎未运行或已退出，尝试自动重启...")
        return await self.start()


_active_manager: GoEngineManager | None = None


def _register_active_manager(manager: GoEngineManager) -> None:
    global _active_manager
    _active_manager = manager


async def ensure_go_engine_running() -> bool:
    """供上传调用前进行轻量自愈检查。"""
    if _active_manager is None:
        return Path(get_engine_socket_path()).exists()
    return await _active_manager.ensure_running()


async def go_upload_file(
    client,
    file_path: str | Path,
    *,
    socket_path: str | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    max_workers: int = 6,
    file_id: int | None = None,
    skip_parts: set[int] | None = None,
    tuning: dict | None = None,
) -> InputFileBig:
    """通过 Unix Socket 调用 Go `tgup-engine` 上传大文件，返回 Telethon `InputFileBig`。

    与 `FastTelethon.upload_file` 保持一致的异常语义：
    - 断连或部分完成被中止 -> 抛出 `UploadInterrupted(file_id, total_parts, file_size, done_set, cause)`
    - FloodWait / >20 次 FloodWait -> 抛出 `GoFloodWaitError(seconds, interrupted)`
    - 其他错误 -> 抛出 `RuntimeError`
    """
    if not hasattr(asyncio, "open_unix_connection"):
        raise RuntimeError("当前平台不支持 Unix Domain Socket")

    path = Path(file_path)
    file_size = path.stat().st_size
    creds = extract_session_credentials(client)
    sock = socket_path or get_engine_socket_path()

    effective_file_id = int(file_id) if file_id else (secrets.randbits(63) or 1)
    payload = {
        "api_id": creds.api_id,
        "api_hash": creds.api_hash,
        "account_key": creds.account_key,
        "dc_id": creds.dc_id,
        "dc_ip": creds.dc_ip,
        "dc_port": creds.dc_port,
        "auth_key_b64": creds.auth_key_b64,
        "file_path": str(path),
        "file_id": effective_file_id,
        "skip_parts": sorted(skip_parts) if skip_parts else [],
        "workers": max(1, int(max_workers)),
    }
    if isinstance(tuning, dict) and tuning:
        payload["tuning"] = {
            "go_big_file_threshold_mb": int(tuning.get("go_big_file_threshold_mb", 10)),
            "go_initial_part_interval_ms": int(tuning.get("go_initial_part_interval_ms", 32)),
            "go_min_part_interval_ms": int(tuning.get("go_min_part_interval_ms", 15)),
            "go_max_part_interval_ms": int(tuning.get("go_max_part_interval_ms", 250)),
            "go_inline_flood_max_seconds": int(tuning.get("go_inline_flood_max_seconds", 15)),
            "go_inline_flood_max_events": int(tuning.get("go_inline_flood_max_events", 20)),
        }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request_head = (
        f"POST /upload HTTP/1.0\r\n"
        f"Host: localhost\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")

    try:
        reader, writer = await asyncio.open_unix_connection(sock)
    except OSError:
        if socket_path is None and _active_manager is not None and await _active_manager.ensure_running():
            reader, writer = await asyncio.open_unix_connection(sock)
        else:
            raise
    try:
        writer.write(request_head)
        writer.write(body)
        await writer.drain()

        status_line = await reader.readline()
        if not status_line:
            raise RuntimeError("Go 上传引擎返回空响应")
        status_text = status_line.decode("utf-8", errors="replace").strip()
        while True:
            header_line = await reader.readline()
            if not header_line or header_line in (b"\r\n", b"\n"):
                break
        if " 200 " not in status_text:
            err_body = (await reader.read()).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Go 上传引擎 HTTP 异常 ({status_text}): {err_body}")

        total_parts = (file_size + _CHUNK_SIZE - 1) // _CHUNK_SIZE
        while True:
            raw_line = await reader.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            event = json.loads(line)
            ev_type = event.get("type")
            if ev_type == "progress":
                if progress_callback is not None:
                    progress_callback(int(event.get("uploaded", 0)), int(event.get("total", file_size)))
            elif ev_type == "done":
                done_file_id = int(event.get("file_id") or effective_file_id)
                done_total_parts = int(event.get("total_parts") or total_parts)
                if progress_callback is not None:
                    progress_callback(file_size, file_size)
                return InputFileBig(done_file_id, done_total_parts, path.name)
            elif ev_type == "flood_wait":
                done_set = {int(p) for p in (event.get("done_parts") or [])}
                ev_file_id = int(event.get("file_id") or effective_file_id)
                ev_parts = int(event.get("total_parts") or total_parts)
                seconds = max(1, int(event.get("seconds") or 15))
                err_msg = str(event.get("error") or f"FloodWait {seconds}s")
                interrupted = UploadInterrupted(
                    ev_file_id, ev_parts, file_size, done_set, RuntimeError(err_msg)
                )
                raise GoFloodWaitError(seconds, interrupted)
            elif ev_type == "interrupted":
                done_set = {int(p) for p in (event.get("done_parts") or [])}
                ev_file_id = int(event.get("file_id") or effective_file_id)
                ev_parts = int(event.get("total_parts") or total_parts)
                err_msg = str(event.get("error") or "Go upload interrupted")
                raise UploadInterrupted(
                    ev_file_id, ev_parts, file_size, done_set, RuntimeError(err_msg)
                )
            elif ev_type == "error":
                raise RuntimeError(str(event.get("error") or "Go 上传失败"))

        raise RuntimeError("Go 上传引擎提前关闭连接，未收到完成事件")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

"""阶段一 P0 修复的回归测试。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError

from src.adapters import sessions as sessions_module
from src.adapters.session_login import parse_proxy
from src.adapters.sessions import SessionPool
from src.adapters.task_store import TaskRepository
from src.adapters.telegram_transport import TelegramTransport
from src.database.connection import POOL_SIZE, close_pool, get_db, open_pool
from src.database.init import SCHEMA
from src.domain.settings_hub import load_upload_settings, render_upload_toml
from src.domain.task import AfterSuccess, Task, TaskArtifacts, TaskDestination, TaskPolicy, TaskStatus
from src.pipeline.application import UploaderApplication
from src.pipeline.ingest.filters import check_transient_file, is_transient_file
from src.pipeline.worker import UploadWorker
from src.ports.transport import SendRetryLater
from src.utils.FastTelethon import _extract_flood_wait


# ── 步骤 1：扫盘不再被满队列卡死 ───────────────────────────────


async def test_background_scan_drains_into_small_queue(tmp_path: Path) -> None:
    for index in range(25):
        (tmp_path / f"clip{index}.mp4").write_bytes(b"x")
    app = UploaderApplication()
    app._file_queue = asyncio.Queue(maxsize=5)
    app._schedule_scan([tmp_path], frozenset({".mp4"}), "测试扫描")

    received: list[Path] = []

    async def consume() -> None:
        while len(received) < 25:
            received.append(await app._file_queue.get())

    await asyncio.wait_for(consume(), timeout=10)
    assert len(received) == 25
    await asyncio.gather(*app._scan_tasks, return_exceptions=True)


# ── 步骤 2：FloodWait 不再被包成 RuntimeError ──────────────────


def test_extract_flood_wait_from_nested_group() -> None:
    small = FloodWaitError(request=None, capture=3)
    big = FloodWaitError(request=None, capture=9)
    group = ExceptionGroup("tg", [RuntimeError("x"), ExceptionGroup("inner", [small, big])])
    found = _extract_flood_wait(group)
    assert found is big
    assert _extract_flood_wait(ExceptionGroup("tg", [RuntimeError("x")])) is None


async def test_flood_wait_from_fast_upload_becomes_retry_later(tmp_path: Path, monkeypatch) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video-bytes")

    async def flooded(*_args, **_kwargs):
        raise FloodWaitError(request=None, capture=7)

    monkeypatch.setattr("src.adapters.telegram_transport.fast_upload_file", flooded)
    task = Task(
        id=1,
        file_path=str(video),
        file_name=video.name,
        file_size=video.stat().st_size,
        destination=TaskDestination(chat_id=-100, dest_id="-100"),
        artifacts=TaskArtifacts(video_path=str(video), page_path=None),
        policy=TaskPolicy(need_preview=False, after_success=AfterSuccess.KEEP, max_retries=3),
        status=TaskStatus.UPLOADING,
    )

    class _Client:
        def is_connected(self) -> bool:
            return True

    result = await TelegramTransport(_Client()).send(task, timeout_seconds=30)
    assert isinstance(result, SendRetryLater)
    assert result.seconds == 7


# ── 步骤 3：SessionPool 使用代理 ───────────────────────────────


def test_parse_proxy_keeps_plain_and_adds_auth() -> None:
    assert parse_proxy("http://127.0.0.1:7890") == ("http", "127.0.0.1", 7890)
    assert parse_proxy("http://u:p@10.0.0.1:8080") == ("http", "10.0.0.1", 8080, True, "u", "p")
    assert parse_proxy(None) is None


async def test_session_pool_passes_proxy_to_client(tmp_path: Path, monkeypatch) -> None:
    seen: dict = {}

    class _FakeClient:
        def __init__(self, session, api_id, api_hash, **kwargs) -> None:
            seen["kwargs"] = kwargs
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self):
            return SimpleNamespace(username="tester", bot=False)

    monkeypatch.setattr(sessions_module, "TelegramClient", _FakeClient)
    pool = SessionPool(tmp_path, 12345, "a" * 32, proxy_url="http://127.0.0.1:7890")
    client = await pool.ensure_client("worker", tmp_path / "worker")
    assert client is not None
    assert seen["kwargs"]["proxy"] == ("http", "127.0.0.1", 7890)


# ── 步骤 5：隐藏目录只看监听根之下 ─────────────────────────────


def test_hidden_ancestor_of_root_does_not_block(tmp_path: Path) -> None:
    root = tmp_path / ".local" / "videos"
    (root / ".metube").mkdir(parents=True)
    normal = root / "movie.mp4"
    hidden_dir = root / ".metube" / "movie.mp4"
    hidden_file = root / ".movie.mp4"
    for path in (normal, hidden_dir, hidden_file):
        path.write_bytes(b"x")

    # 旧行为：祖先带点就整体拦截
    assert is_transient_file(normal) is True
    assert is_transient_file(normal, relative_to=[root]) is False
    assert check_transient_file(hidden_dir, relative_to=[root]).is_transient is True
    assert is_transient_file(hidden_file, relative_to=[root]) is True


# ── 步骤 6：取消不会耗尽连接池 ─────────────────────────────────


async def test_cancelled_borrowers_do_not_exhaust_pool(tmp_path: Path) -> None:
    await open_pool(tmp_path / "app.db")
    try:
        async with get_db() as db:
            await db.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
            await db.execute("DELETE FROM t")
            await db.commit()

        for _ in range(POOL_SIZE + 2):
            started = asyncio.Event()

            async def hold() -> None:
                async with get_db() as db:
                    await db.execute("INSERT INTO t VALUES (1)")
                    started.set()
                    await asyncio.sleep(30)

            task = asyncio.create_task(hold())
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        async def query() -> int:
            async with get_db() as db:
                cursor = await db.execute("SELECT COUNT(*) FROM t")
                return (await cursor.fetchone())[0]

        assert await asyncio.wait_for(query(), timeout=10) == 0
    finally:
        async with get_db() as db:
            await db.execute("DROP TABLE IF EXISTS t")
            await db.commit()
        await close_pool()


# ── 步骤 7：多行说明模板可以写入 toml ──────────────────────────


def test_multiline_caption_roundtrip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    caption = '第一行 "引号" \\ 反斜杠\r\n第二行\t制表符\n{file_name}'
    route_caption = "A\nB"
    text = render_upload_toml(
        {
            "chat_id": -100,
            "observer_paths": [str(tmp_path / "download")],
            "preview": "off",
            "caption_template": caption,
            "routes": [
                {
                    "name": "r",
                    "path": str(tmp_path / "movies"),
                    "chat_id": -100111,
                    "caption_template": route_caption,
                }
            ],
        }
    )
    config = tmp_path / "upload.toml"
    config.write_text(text, encoding="utf-8")
    settings = load_upload_settings(config, tmp_path)
    assert settings.caption_template == caption
    assert settings.routes[0].caption_template == route_caption


# ── 步骤 8：停机释放带租约 ─────────────────────────────────────


async def test_abort_release_does_not_steal_new_owner(tmp_path: Path) -> None:
    await open_pool(tmp_path / "app.db")
    try:
        async with get_db() as database:
            await database.executescript(SCHEMA)
            await database.commit()
        repo = TaskRepository()
        task_id = await repo.add_task(
            file_path=str(tmp_path / "clip.mp4"),
            file_name="clip.mp4",
            file_size=100,
            folder_name="d",
            chat_id=-100,
            status="pending",
        )
        old_token = await repo.claim_task(task_id, "worker_a")
        assert old_token
        await repo.release_task(task_id, "timeout", claim_token=old_token)
        new_token = await repo.claim_task(task_id, "worker_b")
        assert new_token and new_token != old_token
        assert await repo.mark_task_uploading(task_id, claim_token=new_token) is True

        hub = SimpleNamespace(get=lambda: SimpleNamespace(concurrency=1, upload_timeout_seconds=30))
        worker = UploadWorker("worker_a", repo, SimpleNamespace(), SimpleNamespace(), hub)
        stale = Task(
            id=task_id,
            file_path=str(tmp_path / "clip.mp4"),
            file_name="clip.mp4",
            file_size=100,
            destination=TaskDestination(chat_id=-100, dest_id="-100"),
            artifacts=TaskArtifacts(video_path=str(tmp_path / "clip.mp4"), page_path=None),
            policy=TaskPolicy(need_preview=False, after_success=AfterSuccess.KEEP, max_retries=3),
            status=TaskStatus.ASSIGNED,
            claim_token=old_token,
        )
        worker.task_queue.put_nowait(stale)
        await worker.abort_and_release("disabled")

        row = await repo.get_task_by_id(task_id)
        assert row is not None
        assert row["status"] == "uploading"
        assert row["claim_token"] == new_token
    finally:
        await close_pool()

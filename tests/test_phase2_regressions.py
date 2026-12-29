"""阶段二 P1 修复的回归测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.adapters.after_upload import ConfigurableAfterUpload
from src.adapters.progress import ProgressHub
from src.adapters.sessions import SessionPool
from src.adapters.task_store import TaskRepository
from src.api.app import create_api
from src.api.fs_browser import FsBrowserService
from src.database.connection import close_pool, get_db, open_pool
from src.database.init import SCHEMA, init_db
from src.domain.settings_hub import SettingsHub, ensure_upload_config
from src.domain.task import AfterSuccess, Task, TaskArtifacts, TaskDestination, TaskPolicy, TaskStatus
from src.domain.upload_settings import FolderRoute, PreviewMode, UploadSettings
from src.pipeline.ingest.ingestor import wait_until_file_stable
from src.pipeline.ingest.policy import IngestPolicy
from src.pipeline.ingest.preview import PreviewJob, PreviewPool
from src.utils import video_preview
from src.utils.FastTelethon import FastTelethon
from src.utils.topic_creactor import TopicCreator
from tests.test_admin_auth import _call


async def test_auth_status_hides_username_when_unauthenticated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "app.db"
    monkeypatch.setattr("src.config.DATABASE_PATH", db_path)
    monkeypatch.setattr("src.database.connection.DATABASE_PATH", db_path)
    await close_pool()
    await open_pool(db_path)
    try:
        await init_db()
        from src.adapters.admin_auth import ensure_initial_admin

        await ensure_initial_admin()
        app = create_api(ProgressHub())
        status, payload, _ = await _call(app, "GET", "/api/auth/status")
        assert status == 200
        assert payload == {
            "owner_exists": True,
            "authenticated": False,
            "username": None,
            "must_change_password": False,
        }
    finally:
        await close_pool()


def test_settings_hub_rejects_internal_data_and_sessions_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "sessions").mkdir()
    (tmp_path / "data" / "upload.toml").write_text('chat_id = -100\nobserver_paths = ["download"]\n', encoding="utf-8")
    hub = SettingsHub(ensure_upload_config(tmp_path), tmp_path)
    snap = hub.public_dict()
    for bad in (tmp_path / "data", tmp_path / "sessions", tmp_path / "data" / "slices"):
        payload = {**snap, "observer_roots": [{"path": str(bad), "enabled": True}]}
        with pytest.raises(ValueError, match="data|sessions"):
            hub.save_from_payload(payload, expected_revision=snap["revision"])


def test_ingest_policy_blocks_archive_and_page_subdirs(tmp_path: Path) -> None:
    watch = tmp_path / "watch"
    archive = watch / "uploaded"
    pages = watch / "page"
    archive.mkdir(parents=True)
    pages.mkdir(parents=True)
    video_in_archive = archive / "done.mp4"
    video_in_pages = pages / "cover.mp4"
    video_normal = watch / "fresh.mp4"
    for item in (video_in_archive, video_in_pages, video_normal):
        item.write_bytes(b"v")

    settings = UploadSettings(
        chat_id=-100,
        observer_paths=(watch,),
        page_dir=pages,
        archive_dir=archive,
        preview=PreviewMode.OFF,
        topic_creation_enabled=False,
        after_success=AfterSuccess.MOVE_TO_ARCHIVE,
        concurrency=1,
        max_retries=3,
        upload_timeout_seconds=1200,
        assigned_timeout_seconds=600,
        stable_timeout_seconds=30,
        watch_extensions=frozenset({".mp4"}),
        routes=(FolderRoute(path=watch, chat_id=-100, dest_id="-100"),),
    )
    policy = IngestPolicy()
    assert policy.decide(video_in_archive, settings).allowed is False
    assert policy.decide(video_in_pages, settings).allowed is False
    assert policy.decide(video_normal, settings).allowed is True


async def test_fs_browser_root_cache_keys_by_roots(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    browser = FsBrowserService(ttl_seconds=60.0)
    roots_a = await browser.list_roots([dir_a])
    roots_b = await browser.list_roots([dir_b])
    assert [item.name for item in roots_a] == ["a"]
    assert [item.name for item in roots_b] == ["b"]


async def test_db_indexes_and_utc_today_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "app.db"
    monkeypatch.setattr("src.config.DATABASE_PATH", db_path)
    monkeypatch.setattr("src.database.connection.DATABASE_PATH", db_path)
    await close_pool()
    await open_pool(db_path)
    try:
        await init_db()
        async with get_db() as db:
            async with db.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            ) as cursor:
                indexes = {str(row[0]) for row in await cursor.fetchall()}
        assert "idx_assigned_worker_status" in indexes
        assert "idx_upload_slices_child" in indexes

        repo = TaskRepository()
        today_id = await repo.add_task(
            file_path=str(tmp_path / "today.mp4"),
            file_name="today.mp4",
            file_size=100,
            folder_name="d",
            chat_id=-100,
            status="pending",
        )
        old_id = await repo.add_task(
            file_path=str(tmp_path / "old.mp4"),
            file_name="old.mp4",
            file_size=100,
            folder_name="d",
            chat_id=-100,
            status="pending",
        )
        token_today = await repo.claim_task(today_id, "bot")
        await repo.mark_task_uploading(today_id, claim_token=token_today)
        await repo.mark_task_succeeded(today_id, 1, claim_token=token_today)

        token_old = await repo.claim_task(old_id, "bot")
        await repo.mark_task_uploading(old_id, claim_token=token_old)
        await repo.mark_task_succeeded(old_id, 2, claim_token=token_old)
        past_utc = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        async with get_db() as db:
            await db.execute("UPDATE upload_tasks SET finished_at = ? WHERE id = ?", (past_utc, old_id))
            await db.commit()

        counts = await repo.count_board_statuses()
        assert counts["success"] == 2
        assert counts["success_today"] == 1
        items, total = await repo.list_success_page(scope="today", page=1, page_size=10)
        assert total == 1
        assert [int(row["id"]) for row in items] == [today_id]
    finally:
        await close_pool()


async def test_ffmpeg_timeout_kills_process(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = {"flag": False}

    class _HungProcess:
        returncode: int | None = None

        async def communicate(self):
            await asyncio.sleep(5)
            return b"", b""

        def kill(self) -> None:
            killed["flag"] = True
            self.returncode = -9

        async def wait(self) -> int:
            return -9

    async def fake_exec(*_args, **_kwargs):
        return _HungProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(RuntimeError, match="超时"):
        await video_preview.run_ffmpeg_command(["-version"], timeout=0.05)
    assert killed["flag"] is True


async def test_preview_task_id_isolation_and_shutdown_preserves_preparing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out1 = video_preview.resolve_page_output(tmp_path / "a" / "01.mp4", "_single.jpg", page_dir=tmp_path, task_id=7)
    out2 = video_preview.resolve_page_output(tmp_path / "b" / "01.mp4", "_single.jpg", page_dir=tmp_path, task_id=8)
    assert out1.name == "7_01_single.jpg"
    assert out2.name == "8_01_single.jpg"
    assert out1 != out2

    video = tmp_path / "01.mp4"
    video.write_bytes(b"v" * 8192)
    started = asyncio.Event()
    updated: list[tuple] = []

    class _Repo:
        async def update_preview(self, *args, **kwargs):
            updated.append((args, kwargs))

    class _Wake:
        def request_reschedule(self) -> None:
            pass

    async def slow_preview(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(10)
        return tmp_path / "never.jpg"

    monkeypatch.setattr(
        "src.utils.video_preview.FirstFramePreview.extract_first_frame_async",
        slow_preview,
    )
    hub = SimpleNamespace(get=lambda: SimpleNamespace(page_dir=tmp_path))
    pool = PreviewPool(_Repo(), _Wake(), hub)
    runner = asyncio.create_task(pool.run_forever())
    pool.submit(PreviewJob(task_id=7, file_path=video, need_single=True, need_content=False))
    await started.wait()
    await pool.stop()
    await runner
    assert updated == []


async def test_after_upload_unique_archive_and_cleans_previews(tmp_path: Path) -> None:
    watch = tmp_path / "watch"
    archive = tmp_path / "archive"
    pages = tmp_path / "page"
    watch.mkdir()
    archive.mkdir()
    pages.mkdir()

    existing = archive / "clip.mp4"
    existing.write_bytes(b"old-archive")

    video = watch / "clip.mp4"
    video.write_bytes(b"new-video")
    cover = pages / "12_clip_single.jpg"
    cover.write_bytes(b"cover")
    thumb = pages / "12_clip_thumb.jpg"
    thumb.write_bytes(b"thumb")

    settings = UploadSettings(
        chat_id=-100,
        observer_paths=(watch,),
        page_dir=pages,
        archive_dir=archive,
        preview=PreviewMode.FIRST_FRAME,
        topic_creation_enabled=False,
        after_success=AfterSuccess.MOVE_TO_ARCHIVE,
        concurrency=1,
        max_retries=3,
        upload_timeout_seconds=1200,
        assigned_timeout_seconds=600,
        stable_timeout_seconds=30,
        watch_extensions=frozenset({".mp4"}),
    )
    hub = SimpleNamespace(get=lambda: settings)
    task = Task(
        id=12,
        file_path=str(video),
        file_name="clip.mp4",
        file_size=video.stat().st_size,
        destination=TaskDestination(chat_id=-100, dest_id="-100"),
        artifacts=TaskArtifacts(video_path=str(video), page_path=str(cover)),
        policy=TaskPolicy(need_preview=True, after_success=AfterSuccess.MOVE_TO_ARCHIVE, max_retries=3),
        status=TaskStatus.SUCCESS,
    )
    await ConfigurableAfterUpload(hub).handle(task)

    assert existing.read_bytes() == b"old-archive"
    assert (archive / "clip (1).mp4").read_bytes() == b"new-video"
    assert not video.exists()
    assert not cover.exists()
    assert not thumb.exists()


async def test_wait_until_file_stable_detects_mtime_changes(tmp_path: Path) -> None:
    file = tmp_path / "prealloc.mp4"
    file.write_bytes(b"\x00" * 1024)

    stop = asyncio.Event()

    async def bump_mtime() -> None:
        step = 1.0
        while not stop.is_set():
            await asyncio.sleep(0.015)
            now = os.stat(file).st_mtime + step
            os.utime(file, (now, now))

    bumper = asyncio.create_task(bump_mtime())
    try:
        # 总超时 0.08s，如果只检查大小（不变）会误放行；检查 mtime 则会重置轮数直至超时返回 None
        result = await wait_until_file_stable(file, check_interval=0.025, stable_rounds=3, timeout_seconds=0.08)
    finally:
        stop.set()
        await bumper
    assert result is None


async def test_any_client_none_when_disconnected_and_non_forum_fallback(tmp_path: Path) -> None:
    pool = SessionPool(tmp_path, 12345, "a" * 32)
    pool.clients["bot"] = SimpleNamespace(is_connected=lambda: False)
    assert pool.any_client() is None

    class _NonForumClient:
        def __init__(self) -> None:
            self.called_create = False

        async def get_entity(self, _chat_id):
            return SimpleNamespace(forum=False)

        async def __call__(self, _request):
            self.called_create = True
            raise AssertionError("should not create topic for non-forum chat")

    repo = SimpleNamespace(get_chat_topic=lambda *_a: asyncio.sleep(0, result=None))
    client = _NonForumClient()
    creator = TopicCreator(lambda: client, repo)
    topic_id = await creator.get_or_create_topic(str(tmp_path), "movies", -100123)
    assert topic_id is None
    assert client.called_create is False


async def test_fast_telethon_closes_file_when_sender_pool_busy(tmp_path: Path) -> None:
    file = tmp_path / "busy.mp4"
    file.write_bytes(b"hello" * 100)

    class _BusyPool:
        async def acquire(self, _desired: int):
            return []

    async def fast_fail():
        with pytest.raises(RuntimeError, match="上传连接都在忙"):
            await FastTelethon.upload_file(SimpleNamespace(), str(file), sender_pool=_BusyPool())

    # 若未关闭文件句柄，Windows 下 unlink 会抛 PermissionError (WinError 32)
    import unittest.mock as mock

    with mock.patch("src.utils.FastTelethon.asyncio.sleep", return_value=None):
        await fast_fail()
    file.unlink()
    assert not file.exists()


async def test_touch_uploading_extends_lease(tmp_path: Path) -> None:
    await open_pool(tmp_path / "app.db")
    try:
        async with get_db() as db:
            await db.executescript(SCHEMA)
            await db.commit()
        repo = TaskRepository()
        task_id = await repo.add_task(
            file_path=str(tmp_path / "slow.mp4"),
            file_name="slow.mp4",
            file_size=100,
            folder_name="d",
            chat_id=-100,
            status="pending",
        )
        token = await repo.claim_task(task_id, "bot")
        assert token
        assert await repo.mark_task_uploading(task_id, claim_token=token) is True
        stale_time = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        async with get_db() as db:
            await db.execute(
                "UPDATE upload_tasks SET started_at = ? WHERE id = ?",
                (stale_time, task_id),
            )
            await db.commit()

        assert await repo.touch_uploading(task_id, claim_token=token) is True
        recovered = await repo.recover_timed_out_tasks(
            uploading_timeout_seconds=60,
            assigned_timeout_seconds=60,
        )
        assert task_id not in recovered
    finally:
        await close_pool()

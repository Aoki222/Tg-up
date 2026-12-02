import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

from src.adapters.session_login import (
    LoginResult,
    SessionLoginService,
    _FINISHED_TTL_SECONDS,
    _MAX_FINISHED_CACHE,
)
from src.adapters.sessions import SessionPool
from src.adapters.telegram_transport import (
    TelegramTransport,
    _MAX_PARTIAL_ENTRIES,
    _PARTIAL_TTL_SECONDS,
)
from src.domain.settings_hub import SettingsHub
from src.domain.task import AfterSuccess, TaskPolicy
from src.pipeline.application import UploaderApplication
from src.utils.FastTelethon import UploadInterrupted


def test_session_login_cleans_all_tmp_sessions_and_prunes_finished(tmp_path: Path) -> None:
    tmp_user = tmp_path / "_tmp_abc.session"
    tmp_user_journal = tmp_path / "_tmp_abc.session-journal"
    tmp_qr = tmp_path / "_tmp_qr_xyz.session"
    real_session = tmp_path / "alice.session"
    for target in (tmp_user, tmp_user_journal, tmp_qr, real_session):
        target.write_bytes(b"data")

    service = SessionLoginService(tmp_path, 1, "hash")

    assert not tmp_user.exists()
    assert not tmp_user_journal.exists()
    assert not tmp_qr.exists()
    assert real_session.exists()

    expired = LoginResult(done=True, step="done", login_id="expired")
    service._finished["expired"] = (time.monotonic() - _FINISHED_TTL_SECONDS - 10.0, expired)
    base_time = time.monotonic()
    for idx in range(_MAX_FINISHED_CACHE + 5):
        login_id = f"login-{idx}"
        service._finished[login_id] = (
            base_time + idx,
            LoginResult(done=True, step="done", login_id=login_id),
        )

    service._prune_finished()

    assert "expired" not in service._finished
    assert len(service._finished) == _MAX_FINISHED_CACHE
    assert "login-0" not in service._finished
    polled = service.poll(f"login-{_MAX_FINISHED_CACHE + 4}")
    assert polled.done is True
    assert polled.login_id == f"login-{_MAX_FINISHED_CACHE + 4}"


def test_settings_hub_remember_policy_caps_cache(tmp_path: Path) -> None:
    cfg = tmp_path / "upload.toml"
    cfg.write_text('chat_id = -100123456\nobserver_paths = ["watch"]\n', encoding="utf-8")
    (tmp_path / "watch").mkdir()

    hub = SettingsHub(cfg, tmp_path)
    policy = TaskPolicy(need_preview=False, after_success=AfterSuccess.KEEP, max_retries=3)

    for task_id in range(2100):
        hub.remember_policy(task_id, policy)

    assert len(hub._policies) == 2048
    assert 0 not in hub._policies
    assert 2099 in hub._policies


def test_upload_interrupted_stores_string_cause_and_partial_cache_is_bounded(monkeypatch) -> None:
    group = ExceptionGroup("upload errors", [ConnectionResetError("socket reset")])
    interrupted = UploadInterrupted(file_id=1, total_parts=4, file_size=2048, done={0, 1}, cause=group)
    assert isinstance(interrupted.cause, str)
    assert "ConnectionResetError" in interrupted.cause
    assert "socket reset" in interrupted.cause

    clock = [10_000.0]

    def fake_monotonic() -> float:
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr("src.adapters.telegram_transport.time.monotonic", fake_monotonic)

    transport = TelegramTransport(SimpleNamespace(is_connected=lambda: True))
    transport._partial["stale.mp4"] = interrupted
    transport._partial_at["stale.mp4"] = clock[0] - _PARTIAL_TTL_SECONDS - 5.0

    for idx in range(_MAX_PARTIAL_ENTRIES + 4):
        key = f"video_{idx}.mp4"
        transport._remember_partial(key, interrupted)

    assert "stale.mp4" not in transport._partial
    assert len(transport._partial) == _MAX_PARTIAL_ENTRIES
    assert "video_0.mp4" not in transport._partial
    assert f"video_{_MAX_PARTIAL_ENTRIES + 3}.mp4" in transport._partial


async def test_session_pool_remove_client_pops_unlocked_name_lock(tmp_path: Path) -> None:
    pool = SessionPool(tmp_path, 1, "hash")
    unlocked_name = "user_unlocked"
    locked_name = "user_locked"

    pool._name_locks[unlocked_name] = asyncio.Lock()
    locked_lock = asyncio.Lock()
    await locked_lock.acquire()
    pool._name_locks[locked_name] = locked_lock

    await pool.remove_client(unlocked_name)
    await pool.remove_client(locked_name)
    locked_lock.release()

    assert unlocked_name not in pool._name_locks
    assert locked_name in pool._name_locks


async def test_application_user_client_skips_disconnected_or_reconnecting_users(tmp_path: Path) -> None:
    app = UploaderApplication()
    pool = SessionPool(tmp_path, 1, "hash")
    pool.clients["user_disconnected"] = SimpleNamespace(is_connected=lambda: False)
    pool.clients["user_reconnecting"] = SimpleNamespace(is_connected=lambda: True)
    pool.reconnect["user_reconnecting"] = SimpleNamespace(attempt=1, auth_failed=False)
    app._session_pool = pool

    name, client, reason = await app._user_client()
    assert name is None
    assert client is None
    assert reason == "个人账号正在重连中，请稍后再试"

    ready_client = SimpleNamespace(is_connected=lambda: True)
    pool.clients["user_ready"] = ready_client
    name, client, reason = await app._user_client()
    assert name == "user_ready"
    assert client is ready_client
    assert reason == ""

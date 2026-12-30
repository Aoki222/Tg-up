from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl.types import InputFileBig

from src.adapters.go_upload_client import GoFloodWaitError, extract_session_credentials
from src.adapters.telegram_transport import TelegramTransport
from src.domain.engine_tuning import default_engine_tuning, engine_schema_list, normalize_engine_tuning
from src.domain.settings_hub import SettingsHub, ensure_upload_config
from src.domain.task import Task, TaskArtifacts, TaskDestination, TaskPolicy
from src.ports.transport import SendFailed, SendOk, SendRetryLater
from src.utils.FastTelethon import UploadInterrupted


def _make_fake_client(key_byte: int = 0xAB):
    raw_key = bytes([key_byte]) * 256
    return SimpleNamespace(
        api_id=2496,
        api_hash="8da85b0d5bfe62527e5b244c209159c3",
        session=SimpleNamespace(
            dc_id=5,
            server_address="91.108.56.130",
            port=443,
            auth_key=SimpleNamespace(key=raw_key),
        ),
        is_connected=lambda: True,
    )


def _make_large_task(tmp_path: Path, size_bytes: int = 25 * 1024 * 1024) -> tuple[Task, Path]:
    video = tmp_path / "sample.mp4"
    with video.open("wb") as fh:
        fh.seek(size_bytes - 1)
        fh.write(b"\x00")
    task = Task(
        id=101,
        file_path=str(video),
        file_name=video.name,
        file_size=size_bytes,
        destination=TaskDestination(chat_id="-100123456"),
        artifacts=TaskArtifacts(video_path=str(video)),
        policy=TaskPolicy(max_retries=3, need_preview=False, after_success="keep"),
    )
    return task, video


def test_extract_session_credentials():
    client = _make_fake_client(0x42)
    creds = extract_session_credentials(client)
    assert creds.api_id == 2496
    assert creds.dc_id == 5
    assert creds.dc_ip == "91.108.56.130"
    assert creds.dc_port == 443
    assert base64.b64decode(creds.auth_key_b64) == bytes([0x42]) * 256
    assert creds.account_key.startswith("dc5:")


@pytest.mark.asyncio
async def test_transport_3_plus_3_go_to_python_fallback_preserves_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task, video = _make_large_task(tmp_path)
    client = _make_fake_client()
    transport = TelegramTransport(client)

    monkeypatch.setattr(transport, "_can_use_go_engine", lambda size, vp, tuning=None: transport._go_failures.get(vp, 0) < 3)
    monkeypatch.setattr("src.adapters.telegram_transport.extract_video_attributes", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        transport,
        "_submit_media",
        lambda *_args, **_kwargs: _async_return(SendOk(message_id=999)),
    )

    go_calls = []
    py_calls = []

    async def fake_go_upload(_client, _path, *, progress_callback=None, max_workers=6, file_id=None, skip_parts=None, tuning=None):
        go_calls.append((file_id, set(skip_parts or ())))
        if len(go_calls) == 1:
            raise GoFloodWaitError(
                1,
                UploadInterrupted(777888, 50, task.file_size, {0, 1, 2}, RuntimeError("flood 1")),
            )
        raise RuntimeError(f"go failure #{len(go_calls)}")

    async def fake_fast_upload(_client, _path, *, progress_callback=None, max_workers=6, sender_pool=None, file_id=None, skip_parts=None):
        py_calls.append((file_id, set(skip_parts or ())))
        if len(py_calls) < 2:
            raise RuntimeError(f"py transient #{len(py_calls)}")
        return InputFileBig(file_id or 777888, 50, video.name)

    monkeypatch.setattr("src.adapters.telegram_transport.go_upload_file", fake_go_upload)
    monkeypatch.setattr("src.adapters.telegram_transport.fast_upload_file", fake_fast_upload)

    # 第 1 次：Go 触发 FloodWait，返回 SendRetryLater 且保留 {0, 1, 2}
    res1 = await transport.send(task, timeout_seconds=60)
    assert isinstance(res1, SendRetryLater)
    assert res1.seconds == 1

    # 第 2 次进入 send()：Go 第 2 次、第 3 次失败后自动切到 Python，
    # Python 第 1 次失败，第 2 次成功，且必须拿到 Go 保留的 file_id=777888 和 skip_parts={0,1,2}
    res2 = await transport.send(task, timeout_seconds=60)
    assert isinstance(res2, SendOk)
    assert res2.message_id == 999
    assert len(go_calls) == 3
    assert go_calls[1] == (777888, {0, 1, 2})
    assert len(py_calls) == 2
    assert py_calls[0] == (777888, {0, 1, 2})
    assert py_calls[1] == (777888, {0, 1, 2})
    assert str(video) not in transport._partial


@pytest.mark.asyncio
async def test_transport_exhausts_3_go_and_3_python_marks_manual_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task, _video = _make_large_task(tmp_path)
    transport = TelegramTransport(_make_fake_client())

    monkeypatch.setattr(transport, "_can_use_go_engine", lambda size, vp, tuning=None: transport._go_failures.get(vp, 0) < 3)
    monkeypatch.setattr("src.adapters.telegram_transport.extract_video_attributes", lambda *_args, **_kwargs: [])

    go_calls = 0
    py_calls = 0

    async def fake_go_upload(*_args, **_kwargs):
        nonlocal go_calls
        go_calls += 1
        raise RuntimeError("go dead")

    async def fake_fast_upload(*_args, **_kwargs):
        nonlocal py_calls
        py_calls += 1
        raise RuntimeError("py dead")

    monkeypatch.setattr("src.adapters.telegram_transport.go_upload_file", fake_go_upload)
    monkeypatch.setattr("src.adapters.telegram_transport.fast_upload_file", fake_fast_upload)

    res = await transport.send(task, timeout_seconds=60)
    assert isinstance(res, SendFailed)
    assert res.retryable is False
    assert go_calls == 3
    assert py_calls == 3


def test_settings_hub_allows_concurrency_above_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TARGET_CHAT_ID", "-100123")
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    (project_dir / "upload.toml.example").write_text(
        '[upload]\nconcurrency = 1\nchat_id = "-100123"\n',
        encoding="utf-8",
    )
    cfg = ensure_upload_config(project_dir)
    hub = SettingsHub(cfg, project_dir)
    snapshot = hub.public_dict()
    snapshot["concurrency"] = 4
    snapshot["engine"] = {**default_engine_tuning(), "go_initial_part_interval_ms": 20, "fast_upload_workers": 8}
    hub.save_from_payload(snapshot)
    assert hub.get().concurrency == 4
    assert hub.get().engine["go_initial_part_interval_ms"] == 20
    assert hub.get().engine["fast_upload_workers"] == 8
    reloaded = SettingsHub(cfg, project_dir).get()
    assert reloaded.concurrency == 4
    assert reloaded.engine["go_initial_part_interval_ms"] == 20
    assert len(hub.public_dict()["engine_schema"]) == 10


def test_engine_tuning_clamps_out_of_bounds():
    normalized = normalize_engine_tuning({
        "upload_engine": "invalid",
        "fast_upload_workers": 99,
        "go_big_file_threshold_mb": 1,
        "go_initial_part_interval_ms": -5,
    })
    assert normalized["upload_engine"] == "go"
    assert normalized["fast_upload_workers"] == 8
    assert normalized["go_big_file_threshold_mb"] == 10
    assert normalized["go_initial_part_interval_ms"] == 0
    assert len(engine_schema_list()) == 10


@pytest.mark.asyncio
async def test_transport_respects_custom_engine_tuning_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task, _video = _make_large_task(tmp_path)
    transport = TelegramTransport(_make_fake_client())
    monkeypatch.setattr(
        transport,
        "_can_use_go_engine",
        lambda size, vp, tuning=None: transport._go_failures.get(vp, 0) < int((tuning or {}).get("go_upload_attempts", 3)),
    )
    monkeypatch.setattr("src.adapters.telegram_transport.extract_video_attributes", lambda *_args, **_kwargs: [])

    go_calls = 0
    py_calls = 0

    async def fake_go(*_args, **_kwargs):
        nonlocal go_calls
        go_calls += 1
        raise RuntimeError("go err")

    async def fake_py(*_args, **_kwargs):
        nonlocal py_calls
        py_calls += 1
        raise RuntimeError("py err")

    monkeypatch.setattr("src.adapters.telegram_transport.go_upload_file", fake_go)
    monkeypatch.setattr("src.adapters.telegram_transport.fast_upload_file", fake_py)

    custom = {**default_engine_tuning(), "go_upload_attempts": 2, "py_upload_attempts": 1}
    res = await transport.send(task, timeout_seconds=60, engine_tuning=custom)
    assert isinstance(res, SendFailed)
    assert res.retryable is False
    assert go_calls == 2
    assert py_calls == 1


async def _async_return(value):
    return value

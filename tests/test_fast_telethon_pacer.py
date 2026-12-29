"""FastTelethon 短 FloodWait 分片级原地续传 + AIMD 平滑发包测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError

from src.utils import FastTelethon as ft


def _make_flood(seconds: int) -> FloodWaitError:
    err = FloodWaitError(request=None, capture=seconds)
    err.seconds = seconds
    return err


class _FakePool:
    def __init__(self, senders):
        self._senders = list(senders)

    async def acquire(self, desired: int):
        return self._senders[:desired]

    async def release(self, _senders):
        return None


async def test_short_flood_wait_retries_inline_and_preserves_file_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ft.reset_account_pacers()
    monkeypatch.setattr(ft, "_FLOOD_BACKOFF_BUFFER_SECONDS", 0.01)

    target = tmp_path / "clip.bin"
    # 3 个 512KB 分块
    target.write_bytes(b"a" * (ft.CHUNK_SIZE * 2 + 1024))

    seen_parts: list[tuple[int, int]] = []
    failed_once = {"flag": False}

    class FakeSender:
        async def send(self, req):
            if req.file_part == 1 and not failed_once["flag"]:
                failed_once["flag"] = True
                raise _make_flood(0)
            seen_parts.append((req.file_id, req.file_part))
            return True

    client = SimpleNamespace(session=SimpleNamespace(filename="bot_a.session"))
    pool = _FakePool([FakeSender(), FakeSender()])

    result = await ft.upload_file(client, str(target), max_workers=2, sender_pool=pool)

    # 3 个分片全部在同一个 file_id 上完成，未向外抛出 FloodWait
    assert len(seen_parts) == 3
    assert {part for _, part in seen_parts} == {0, 1, 2}
    assert {fid for fid, _ in seen_parts} == {result.id}

    # 账号级 pacer 记住了一次温和降速（depth 降一档，part_interval 开启）
    pacer = ft._get_account_pacer(client)
    assert pacer.depth == max(1, ft.PARTS_PER_CONNECTION - 1)
    assert pacer.part_interval == pytest.approx(ft._INITIAL_SAFE_PART_INTERVAL)


async def test_long_flood_wait_still_propagates_for_bot_switch(
    tmp_path: Path,
) -> None:
    ft.reset_account_pacers()
    target = tmp_path / "long_fw.bin"
    target.write_bytes(b"b" * 1024)

    class LongFloodSender:
        async def send(self, _req):
            raise _make_flood(60)

    client = SimpleNamespace(session=SimpleNamespace(filename="bot_b.session"))
    pool = _FakePool([LongFloodSender()])

    with pytest.raises(FloodWaitError) as exc_info:
        await ft.upload_file(client, str(target), max_workers=1, sender_pool=pool)
    assert exc_info.value.seconds == 60


def test_pacer_debounce_and_aimd_recovery() -> None:
    ft.reset_account_pacers()
    client = SimpleNamespace(session=SimpleNamespace(filename="bot_c.session"))
    pacer = ft._get_account_pacer(client)

    assert pacer.depth == ft.PARTS_PER_CONNECTION
    assert pacer.part_interval == 0.0

    # 同一波突发连续触发 3 次短 FloodWait：防抖窗口内只降一档
    pacer.on_short_flood(1.0)
    pacer.on_short_flood(1.0)
    pacer.on_short_flood(2.0)
    assert pacer.depth == max(1, ft.PARTS_PER_CONNECTION - 1)
    assert pacer.part_interval == pytest.approx(ft._INITIAL_SAFE_PART_INTERVAL)

    # 小文件（<10 块，例如封面图）不影响 AIMD 恢复
    pacer.on_file_success(total_parts=1, had_flood=False)
    assert pacer.part_interval == pytest.approx(ft._INITIAL_SAFE_PART_INTERVAL)

    # 大文件 0 限流完成：温和提速并恢复并发深度
    pacer.on_file_success(total_parts=20, had_flood=False)
    assert pacer.depth == ft.PARTS_PER_CONNECTION
    assert pacer.part_interval == pytest.approx(ft._INITIAL_SAFE_PART_INTERVAL * 0.90)

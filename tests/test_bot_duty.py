"""机器人轮换：人数和时长由配置决定，空闲等待不消耗值班时间。"""

import asyncio
from pathlib import Path

from src.domain.settings_hub import SettingsHub, render_upload_toml
from src.domain.task import AfterSuccess
from src.domain.upload_settings import PreviewMode, UploadSettings
from src.pipeline.schedule.duty import BotDuty, DutyConfig, DutyView
from src.pipeline.schedule.scheduler import UploadScheduler


def _bots(*names: str, busy: set[str] | None = None, quiet: set[str] | None = None) -> list[DutyView]:
    working = busy or set()
    stopped = quiet or set()
    return [
        DutyView(name=name, accepting=name not in stopped, busy=name in working)
        for name in names
    ]


def _config(**over) -> DutyConfig:
    base = dict(enabled=True, active_count=3, shift_seconds=480, rest_seconds=480)
    base.update(over)
    return DutyConfig(**base)


def test_disabled_duty_does_not_filter() -> None:
    duty = BotDuty()
    duty.tick(_bots("a", "b"), _config(enabled=True, active_count=1), now=0)
    assert duty.tick(_bots("a", "b"), _config(enabled=False), now=10) is None
    assert duty.active == []
    assert duty.phase_for("a", _config(enabled=False), 10) == ("off", 0)


def test_shift_waits_for_real_work_then_rotates() -> None:
    duty = BotDuty()
    bots = ("a", "b", "c", "d", "e", "f")
    assert duty.tick(_bots(*bots), _config(), now=0) == {"a", "b", "c"}

    # 队列是空的，过了很久也不换班，也不开始计时。
    assert duty.tick(_bots(*bots), _config(), now=10_000) == {"a", "b", "c"}
    assert duty.worked is False

    # 接到文件后才计时。时间没到继续接。
    assert duty.tick(_bots(*bots, busy={"a"}), _config(), now=10_100) == {"a", "b", "c"}
    assert duty.tick(_bots(*bots, busy={"a"}), _config(), now=10_200) == {"a", "b", "c"}

    # 干满 480 秒后不再派新任务，当前文件还在就先不换班。
    allowed = duty.tick(_bots(*bots, busy={"b"}), _config(), now=10_100 + 480)
    assert allowed == set()
    assert duty.closing is True
    assert duty.phase_for("b", _config(), now=10_100 + 480)[0] == "closing"

    # 都空了才交给下一组，上一组进入休息。
    assert duty.tick(_bots(*bots), _config(), now=10_700) == {"d", "e", "f"}
    phase, rest = duty.phase_for("a", _config(), now=10_700)
    assert phase == "resting"
    assert rest > 0
    assert duty.phase_for("d", _config(), now=10_700)[0] == "active"


def test_resting_bots_are_not_called_back_early() -> None:
    duty = BotDuty()
    bots = ("a", "b", "c", "d")
    duty.tick(_bots(*bots), _config(active_count=2, shift_seconds=0, rest_seconds=100), now=0)
    duty.tick(_bots(*bots, busy={"a", "b"}), _config(active_count=2, shift_seconds=0, rest_seconds=100), now=1)
    assert duty.tick(_bots(*bots), _config(active_count=2, shift_seconds=0, rest_seconds=100), now=2) == {"c", "d"}
    # 下一班立刻也干完，前一班还在休息，于是谁也不接。
    duty.tick(_bots(*bots, busy={"c", "d"}), _config(active_count=2, shift_seconds=0, rest_seconds=100), now=3)
    assert duty.tick(_bots(*bots), _config(active_count=2, shift_seconds=0, rest_seconds=100), now=4) == set()
    assert duty.snapshot(_config(active_count=2, shift_seconds=0, rest_seconds=100), now=4)["phase"] == "waiting"
    assert duty.tick(_bots(*bots), _config(active_count=2, shift_seconds=0, rest_seconds=100), now=200) == {"a", "b"}


def test_flooded_slot_is_borrowed_from_the_rested_ring() -> None:
    duty = BotDuty()
    bots = ("a", "b", "c", "d", "e", "f")
    duty.tick(_bots(*bots), _config(active_count=3, shift_seconds=480, rest_seconds=50), now=0)
    allowed = duty.tick(
        _bots(*bots, quiet={"b"}),
        _config(active_count=3, shift_seconds=480, rest_seconds=50),
        now=10,
    )
    assert allowed == {"a", "c", "d"}
    assert duty.phase_for("b", _config(rest_seconds=50), now=10)[0] == "resting"
    # 休息没结束，不能把 b 立刻借回来。
    assert "b" not in duty.tick(
        _bots(*bots, quiet={"a"}),
        _config(active_count=3, shift_seconds=480, rest_seconds=50),
        now=20,
    )


def test_lowering_the_cap_stops_new_work_without_dropping_a_busy_bot() -> None:
    duty = BotDuty()
    duty.tick(_bots("a", "b", "c"), _config(active_count=3, shift_seconds=480), now=0)
    allowed = duty.tick(
        _bots("a", "b", "c", busy={"c"}),
        _config(active_count=2, shift_seconds=480),
        now=5,
    )
    assert allowed == {"a", "b"}
    assert duty.phase_for("c", _config(active_count=2), now=5)[0] == "closing"
    assert duty.tick(_bots("a", "b", "c"), _config(active_count=2, shift_seconds=480), now=6) == {"a", "b"}
    assert duty.phase_for("c", _config(active_count=2), now=6)[0] == "resting"


def _settings(**over) -> UploadSettings:
    base = dict(
        chat_id=1,
        observer_paths=(Path("d"),),
        page_dir=Path("p"),
        archive_dir=Path("a"),
        preview=PreviewMode.OFF,
        topic_creation_enabled=False,
        after_success=AfterSuccess.KEEP,
        concurrency=1,
        max_retries=3,
        upload_timeout_seconds=1,
        assigned_timeout_seconds=1,
        stable_timeout_seconds=1,
        watch_extensions=frozenset(),
    )
    base.update(over)
    return UploadSettings(**base)


class _Hub:
    def __init__(self, settings: UploadSettings):
        self._settings = settings

    def get(self) -> UploadSettings:
        return self._settings


class _Worker:
    def __init__(self, name: str, kind: str):
        self.worker_name = name
        self.account_kind = kind
        self.task_queue: asyncio.Queue = asyncio.Queue()
        self.background_tasks: set = set()
        self._inflight: dict = {}

    def is_accepting(self) -> bool:
        return True


class _Repo:
    def __init__(self):
        self.counts: dict[str, int] = {}
        self.fetch_limit: int | None = None

    async def count_active_by_workers(self) -> dict[str, int]:
        return self.counts

    async def fetch_pending_tasks(self, limit: int, order: str = "oldest") -> list[dict]:
        del order
        self.fetch_limit = limit
        return []


async def test_scheduler_keeps_user_accounts_outside_the_rotation() -> None:
    settings = _settings(bot_duty_enabled=True, bot_duty_active=2, bot_duty_shift_seconds=480, bot_duty_rest_seconds=60)
    repo = _Repo()
    scheduler = UploadScheduler(repo, _Hub(settings))
    for name in ("a", "b", "c"):
        scheduler.register_worker(_Worker(name, "bot"))
    scheduler.register_worker(_Worker("person", "user"))
    await scheduler.schedule_once()
    assert set(scheduler.duty.active) == {"a", "b"}
    # 两个当班 bot，加上个人号，各 1 个空槽。
    assert repo.fetch_limit == 3


def test_duty_settings_round_trip(tmp_path: Path) -> None:
    text = render_upload_toml({
        "chat_id": -100,
        "observer_roots": [{"path": str(tmp_path), "enabled": True}],
        "bot_duty_enabled": True,
        "bot_duty_active": 2,
        "bot_duty_shift_seconds": 90,
        "bot_duty_rest_seconds": 120,
    })
    path = tmp_path / "upload.toml"
    path.write_text(text, encoding="utf-8")
    hub = SettingsHub(path, tmp_path)
    assert hub.get().bot_duty_enabled is True
    assert hub.get().bot_duty_active == 2
    assert hub.get().bot_duty_shift_seconds == 90
    assert hub.get().bot_duty_rest_seconds == 120

    def apply(current: dict) -> None:
        current["bot_duty_active"] = 4
        current["bot_duty_shift_seconds"] = 30

    saved = hub.mutate(apply)
    assert saved["bot_duty_enabled"] is True
    assert saved["bot_duty_active"] == 4
    assert saved["bot_duty_shift_seconds"] == 30
    assert hub.get().bot_duty_rest_seconds == 120


def test_missing_duty_keys_stay_off(tmp_path: Path) -> None:
    text = render_upload_toml({
        "chat_id": -100,
        "observer_roots": [{"path": str(tmp_path), "enabled": True}],
    })
    assert "bot_duty_enabled = false" in text
    path = tmp_path / "upload.toml"
    path.write_text("chat_id = -100\n", encoding="utf-8")
    loaded = SettingsHub(path, tmp_path).get()
    assert loaded.bot_duty_enabled is False
    assert loaded.bot_duty_active == 3
    assert loaded.bot_duty_shift_seconds == 480


async def test_put_duty_updates_the_running_shift(tmp_path: Path) -> None:
    from src.adapters.progress import ProgressHub
    from src.api.app import create_api
    from src.api.routes.workers import DutyPayload

    text = render_upload_toml({
        "chat_id": -100,
        "observer_roots": [{"path": str(tmp_path), "enabled": True}],
    })
    path = tmp_path / "upload.toml"
    path.write_text(text, encoding="utf-8")
    hub = SettingsHub(path, tmp_path)
    scheduler = UploadScheduler(_Repo(), hub)
    for name in ("a", "b", "c", "d"):
        scheduler.register_worker(_Worker(name, "bot"))

    async def refresh() -> dict:
        scheduler.apply_duty({})
        return scheduler.duty_public()

    app = create_api(
        ProgressHub(),
        workers_provider=lambda: [],
        settings_hub=hub,
        duty_status=scheduler.duty_public,
        refresh_duty=refresh,
    )
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/api/workers/duty" and "PUT" in getattr(route, "methods", set())
    )
    saved = await endpoint(DutyPayload(enabled=True, active_count=2, shift_seconds=60, rest_seconds=90))
    assert saved["enabled"] is True
    assert saved["active_count"] == 2
    assert saved["shift_seconds"] == 60
    assert saved["rest_seconds"] == 90
    assert set(saved["active"]) == {"a", "b"}
    assert hub.get().bot_duty_enabled is True
    assert "bot_duty_active = 2" in path.read_text(encoding="utf-8")

"""机器人轮换。人数和时长来自配置，这里只记当前这一班。

个人号不进这个环。正在传的文件不在这里取消，调度器只是不再把新任务交给下班的号。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DutyConfig:
    enabled: bool
    active_count: int
    shift_seconds: int
    rest_seconds: int


@dataclass(frozen=True)
class DutyView:
    name: str
    accepting: bool
    busy: bool


def idle_duty_public() -> dict:
    return {
        "enabled": False,
        "active_count": 3,
        "shift_seconds": 480,
        "rest_seconds": 480,
        "phase": "off",
        "shift_remaining_seconds": 0,
        "active": [],
        "next_rest_seconds": 0,
        "clock_started": False,
    }


def duty_config_from_settings(settings: object) -> DutyConfig:
    active = int(getattr(settings, "bot_duty_active", 3) or 3)
    shift = int(getattr(settings, "bot_duty_shift_seconds", 480) or 0)
    rest = int(getattr(settings, "bot_duty_rest_seconds", 480) or 0)
    return DutyConfig(
        enabled=bool(getattr(settings, "bot_duty_enabled", False)),
        active_count=min(64, max(1, active)),
        shift_seconds=min(86400, max(0, shift)),
        rest_seconds=min(86400, max(0, rest)),
    )


class BotDuty:
    """按名字排成环。一班干满设定时间后休息，下一班从环上接着点。"""

    def __init__(self) -> None:
        self.active: list[str] = []
        self.rest_until: dict[str, float] = {}
        self.closing = False
        self.worked = False
        self.accrued = 0.0
        self.slots = 0
        self._mark = 0.0
        self._has_mark = False
        self._cursor = 0
        self._ring: list[str] = []

    def reset(self) -> None:
        self.active.clear()
        self.rest_until.clear()
        self.closing = False
        self.worked = False
        self.accrued = 0.0
        self.slots = 0
        self._mark = 0.0
        self._has_mark = False
        self._cursor = 0
        self._ring = []

    def tick(self, bots: list[DutyView], config: DutyConfig, now: float) -> set[str] | None:
        """返回可以接新任务的 bot。配置关掉时返回 None，表示不限制。"""
        if not config.enabled:
            self.reset()
            return None
        by = {bot.name: bot for bot in bots}
        self._ring = sorted(by)
        self.slots = config.active_count
        self.active = [name for name in self.active if name in by]

        if not self.active and not self.closing:
            self._start_shift(by, config, now)
            return set(self.active)

        self._advance_clock(by, now)
        if not self.closing and self.worked and self.accrued >= config.shift_seconds:
            self.closing = True

        if self.closing:
            if self.active and all(not by[name].busy for name in self.active):
                self._park(list(self.active), config, now)
                self.active = []
                self.closing = False
                self._start_shift(by, config, now)
            if self.closing:
                return set()
            return set(self.active)

        self._drop_vacant(by, config, now)
        self._trim(by, config, now)
        self._fill(by, config, now)
        return set(self.active[: config.active_count])

    def phase_for(self, name: str, config: DutyConfig, now: float) -> tuple[str, int]:
        if not config.enabled:
            return "off", 0
        if name in self.active:
            index = self.active.index(name)
            if self.closing or index >= config.active_count:
                return "closing", 0
            return "active", 0
        remaining = self.rest_until.get(name, 0.0) - now
        if remaining > 0:
            return "resting", max(1, int(remaining))
        return "standby", 0

    def snapshot(self, config: DutyConfig, now: float) -> dict:
        if not config.enabled:
            phase = "off"
        elif self.closing:
            phase = "closing"
        elif self.active:
            phase = "active"
        else:
            phase = "waiting"
        if phase == "active" and self.worked:
            remaining = max(0, int(config.shift_seconds - self.accrued + 0.999))
        elif phase == "active":
            remaining = config.shift_seconds
        else:
            remaining = 0
        future = [until - now for until in self.rest_until.values() if until > now]
        if not config.enabled:
            shown: list[str] = []
        elif self.closing:
            shown = list(self.active)
        else:
            shown = list(self.active[: config.active_count])
        return {
            "enabled": config.enabled,
            "active_count": config.active_count,
            "shift_seconds": config.shift_seconds,
            "rest_seconds": config.rest_seconds,
            "phase": phase,
            "shift_remaining_seconds": remaining,
            "active": shown,
            "next_rest_seconds": max(0, int(min(future))) if future else 0,
            "clock_started": self.worked and not self.closing and config.enabled,
        }

    def _advance_clock(self, by: dict[str, DutyView], now: float) -> None:
        busy = any(by[name].busy for name in self.active if name in by)
        if not self._has_mark:
            self._mark = now
            self._has_mark = True
        if busy and not self.worked:
            self.worked = True
            self._mark = now
            return
        elapsed = max(0.0, now - self._mark)
        self._mark = now
        if self.worked and not self.closing:
            self.accrued += elapsed

    def _start_shift(self, by: dict[str, DutyView], config: DutyConfig, now: float) -> None:
        self.closing = False
        self.worked = False
        self.accrued = 0.0
        self._mark = now
        self._has_mark = True
        self.slots = config.active_count
        self.active = self._take(by, config, now, config.active_count)

    def _drop_vacant(self, by: dict[str, DutyView], config: DutyConfig, now: float) -> None:
        kept: list[str] = []
        parked: list[str] = []
        for name in self.active:
            bot = by.get(name)
            if bot is None or (not bot.accepting and not bot.busy):
                parked.append(name)
                continue
            kept.append(name)
        if parked:
            self._park(parked, config, now)
        self.active = kept

    def _trim(self, by: dict[str, DutyView], config: DutyConfig, now: float) -> None:
        """人数调小后，多出来的空闲号先下班。还在传的留在队尾，不再接新文件。"""
        while len(self.active) > config.active_count:
            if by[self.active[-1]].busy:
                return
            self._park([self.active.pop()], config, now)

    def _fill(self, by: dict[str, DutyView], config: DutyConfig, now: float) -> None:
        room = config.active_count - len(self.active)
        if room <= 0:
            return
        self.active.extend(self._take(by, config, now, room))

    def _take(self, by: dict[str, DutyView], config: DutyConfig, now: float, count: int) -> list[str]:
        del config
        if count <= 0 or not self._ring:
            return []
        start = self._cursor % len(self._ring)
        order = self._ring[start:] + self._ring[:start]
        picked: list[str] = []
        occupied = set(self.active)
        for name in order:
            if name in occupied or name in picked or name not in by:
                continue
            if self.rest_until.get(name, 0.0) > now:
                continue
            if not by[name].accepting:
                continue
            picked.append(name)
            if len(picked) >= count:
                break
        if picked:
            self._cursor = (self._ring.index(picked[-1]) + 1) % len(self._ring)
        return picked

    def _park(self, names: list[str], config: DutyConfig, now: float) -> None:
        if config.rest_seconds <= 0:
            for name in names:
                self.rest_until.pop(name, None)
            return
        until = now + config.rest_seconds
        for name in names:
            self.rest_until[name] = max(self.rest_until.get(name, 0.0), until)

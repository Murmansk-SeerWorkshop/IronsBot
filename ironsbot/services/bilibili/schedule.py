from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ironsbot.core.bilibili import BiliBoostWindow, BiliEditsConfig, BiliPollingConfig
from ironsbot.core.time import TZ_CN, clock_window_contains, second_of_day

POLLING_WINDOW_TIME_ERROR = "bilibili.polling.windows time must use HH:MM"
_SECONDS_PER_DAY = 24 * 60 * 60


@dataclass(slots=True)
class AutoCheckState:
    last_checked_at: datetime | None = None
    completed_boost_slots: dict[str, datetime] = field(default_factory=dict)
    last_tick_at: datetime | None = None
    pending_regular_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BoostSlot:
    window_index: int
    starts_at: datetime

    @property
    def key(self) -> str:
        return f"{self.window_index}:{self.starts_at.isoformat()}"


@dataclass(frozen=True, slots=True)
class BoostScheduleEntry:
    hour: int
    minute: int
    second: int

    @property
    def job_suffix(self) -> str:
        return f"boost_{self.hour:02d}{self.minute:02d}{self.second:02d}"


def window_contains(now: datetime, *, start: str, end: str) -> bool:
    return clock_window_contains(
        now,
        start=start,
        end=end,
        error_message=POLLING_WINDOW_TIME_ERROR,
    )


def _polling_slot(
    polling: BiliPollingConfig,
    now: datetime,
) -> tuple[int, int]:
    for window in polling.windows:
        if window_contains(now, start=window.start, end=window.end):
            return window.minutes, second_of_day(
                window.start, error_message=POLLING_WINDOW_TIME_ERROR
            )
    return polling.default_minutes, 0


def current_interval_minutes(polling: BiliPollingConfig, now: datetime) -> int:
    return _polling_slot(polling, now)[0]


def edit_review_hours(
    polling: BiliPollingConfig, edits: BiliEditsConfig
) -> tuple[int, ...]:
    """Beijing wall-clock hours in the configured half-open review windows."""
    windows = polling.windows if edits.windows is None else edits.windows
    midnight = datetime.now(TZ_CN).replace(hour=0, minute=0, second=0, microsecond=0)
    return tuple(
        hour
        for hour in range(24)
        if any(
            window_contains(midnight.replace(hour=hour), start=w.start, end=w.end)
            for w in windows
        )
    )


def auto_check_due(
    state: AutoCheckState,
    polling: BiliPollingConfig,
    now: datetime,
) -> bool:
    if state.last_checked_at is None:
        return True

    interval, anchor = _polling_slot(polling, now)
    # A daily wall-clock anchor cannot represent multi-day intervals.
    if interval * 60 >= _SECONDS_PER_DAY:
        return (now - state.last_checked_at).total_seconds() >= interval * 60
    # A window crossing midnight retains the previous day's anchor.
    elapsed = (
        now.hour * 3600 + now.minute * 60 + now.second - anchor
    ) % _SECONDS_PER_DAY
    slot = now.replace(microsecond=0) - timedelta(seconds=elapsed % (interval * 60))
    return state.last_checked_at < slot


def mark_auto_check(state: AutoCheckState, now: datetime) -> None:
    state.last_checked_at = now


def boost_schedule_entries(
    polling: BiliPollingConfig,
) -> tuple[BoostScheduleEntry, ...]:
    """Return the finite daily cron entries configured for release bursts."""
    entries: set[BoostScheduleEntry] = set()
    for window in polling.boost_windows:
        error_message = "bilibili.polling.boost_windows time must use HH:MM:SS"
        start_second = second_of_day(window.start, error_message=error_message)
        end_second = second_of_day(window.end, error_message=error_message)
        duration = (end_second - start_second) % _SECONDS_PER_DAY
        for slot_second in _boost_slot_seconds(window):
            elapsed = (slot_second - start_second) % _SECONDS_PER_DAY
            for offset in window.offset_seconds:
                if elapsed + offset >= duration:
                    continue
                tick_second = (slot_second + offset) % _SECONDS_PER_DAY
                hour, remaining = divmod(tick_second, 60 * 60)
                minute, second = divmod(remaining, 60)
                entries.add(BoostScheduleEntry(hour, minute, second))
    return tuple(
        sorted(entries, key=lambda item: (item.hour, item.minute, item.second))
    )


def boost_slots_at(
    polling: BiliPollingConfig,
    now: datetime,
) -> tuple[BoostSlot, ...]:
    """Find configured release-burst slots matching this exact second."""
    current_second = (now.hour * 60 + now.minute) * 60 + now.second
    slots: list[BoostSlot] = []
    for index, window in enumerate(polling.boost_windows):
        start_second = second_of_day(
            window.start,
            error_message="bilibili.polling.boost_windows time must use HH:MM:SS",
        )
        end_second = second_of_day(
            window.end,
            error_message="bilibili.polling.boost_windows time must use HH:MM:SS",
        )
        duration = (end_second - start_second) % _SECONDS_PER_DAY
        elapsed = (current_second - start_second) % _SECONDS_PER_DAY
        if elapsed >= duration:
            continue
        interval_seconds = window.interval_minutes * 60
        # +60 can coincide with +0 of the next slot in a one-minute window.
        for offset in window.offset_seconds:
            if elapsed >= offset and (elapsed - offset) % interval_seconds == 0:
                starts_at = now.replace(microsecond=0) - timedelta(seconds=offset)
                slots.append(BoostSlot(index, starts_at))
    return tuple(slots)


def boost_slots_due(
    state: AutoCheckState,
    slots: tuple[BoostSlot, ...],
) -> tuple[BoostSlot, ...]:
    return tuple(slot for slot in slots if slot.key not in state.completed_boost_slots)


def mark_boost_slots_completed(
    state: AutoCheckState,
    slots: tuple[BoostSlot, ...],
    now: datetime,
) -> None:
    cutoff = now - timedelta(days=2)
    state.completed_boost_slots = {
        key: completed_at
        for key, completed_at in state.completed_boost_slots.items()
        if completed_at >= cutoff
    }
    state.completed_boost_slots.update({slot.key: now for slot in slots})


def _boost_slot_seconds(window: BiliBoostWindow) -> tuple[int, ...]:
    error_message = "bilibili.polling.boost_windows time must use HH:MM:SS"
    start_second = second_of_day(window.start, error_message=error_message)
    end_second = second_of_day(window.end, error_message=error_message)
    duration = (end_second - start_second) % _SECONDS_PER_DAY
    if duration == 0:
        return ()
    interval_seconds = window.interval_minutes * 60
    return tuple(
        (start_second + elapsed) % _SECONDS_PER_DAY
        for elapsed in range(0, duration, interval_seconds)
    )

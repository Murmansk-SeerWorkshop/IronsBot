from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, cast

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from ironsbot.app.lifecycle import TaskOwner
from ironsbot.core.bilibili import (
    BiliBoostWindow,
    BiliConfig,
    BiliEditWindow,
    BiliPollingConfig,
)
from ironsbot.core.time import TZ_CN
from ironsbot.integrations.storage.bilibili_revisions import SqliteBiliRevisionStore
from ironsbot.services.bilibili import monitor as monitor_module
from ironsbot.services.bilibili.edit_monitor import BiliEditMonitor
from ironsbot.services.bilibili.monitor import (
    SEER_OFFICIAL_UID,
    MonitorCheckResult,
    run_monitor_check,
)
from ironsbot.services.bilibili.runtime import (
    BILIBILI_REFRESH_BUSY,
    BILIBILI_REFRESH_COMPLETED,
    BILIBILI_REFRESH_FAILED,
    BilibiliMonitorService,
)
from ironsbot.services.bilibili.service import BiliFeedResponse
from tests.helpers.bilibili import build_test_bilibili_service

BOOST_OFFSETS = (5, 20, 60)
BOOST_ATTEMPT_COUNT = len(BOOST_OFFSETS)

if TYPE_CHECKING:
    from pathlib import Path

    from pytest import MonkeyPatch

    from ironsbot.services.bilibili.target_models import BiliPushTargets
    from ironsbot.services.operations.scheduler import Scheduler


class FakeScheduler:
    def __init__(self) -> None:
        self.jobs: list[dict[str, object]] = []

    def add_job(self, func: object, trigger: str, **kwargs: object) -> None:
        self.jobs.append({"func": func, "trigger": trigger, **kwargs})


async def _ignore_auth_invalid(_reason: str) -> None:
    return None


async def _ignore_push(
    _item: dict[str, Any],
    _pub_ts: int,
    _author_mid: int,
    _targets: BiliPushTargets,
    _categories: tuple[str, ...],
) -> None:
    return None


@pytest.mark.parametrize(
    ("result", "expected"),
    (
        (MonitorCheckResult(), BILIBILI_REFRESH_BUSY),
        (
            MonitorCheckResult(executed=True, valid_response=False),
            BILIBILI_REFRESH_FAILED,
        ),
        (
            MonitorCheckResult(executed=True, valid_response=True),
            BILIBILI_REFRESH_COMPLETED,
        ),
    ),
)
def test_manual_refresh_classifies_monitor_result(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    result: MonitorCheckResult,
    expected: str,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    monitor = BilibiliMonitorService(service, _ignore_auth_invalid, _ignore_push)
    calls: list[tuple[bool, bool]] = []

    async def check(
        _self: BilibiliMonitorService,
        *,
        is_startup_check: bool = False,
        force: bool = False,
    ) -> MonitorCheckResult:
        calls.append((is_startup_check, force))
        return result

    monkeypatch.setattr(BilibiliMonitorService, "check", check)

    assert asyncio.run(monitor.manual_refresh()) == expected
    assert calls == [(True, True)]


def test_bili_monitor_service_registers_second_precision_scheduler_job(
    tmp_path: Path,
) -> None:
    scheduler = FakeScheduler()
    service = build_test_bilibili_service(tmp_path)
    service.config = service.config.model_copy(
        update={"polling": BiliPollingConfig(boost_windows=[])}
    )
    monitor = BilibiliMonitorService(
        service,
        _ignore_auth_invalid,
        _ignore_push,
    )

    asyncio.run(monitor.register_job(cast("Scheduler", scheduler)))

    job = scheduler.jobs[0]
    func = job.pop("func")
    assert func == monitor.check
    assert job == {
        "trigger": "cron",
        "id": "bilibili_monitor_auto_check",
        "replace_existing": True,
        "minute": "*",
        "second": 5,
        "timezone": TZ_CN,
    }


def test_bili_monitor_registers_extra_release_burst_jobs(tmp_path: Path) -> None:
    scheduler = FakeScheduler()
    service = build_test_bilibili_service(tmp_path)
    service.config = service.config.model_copy(
        update={
            "polling": BiliPollingConfig(
                boost_windows=[
                    BiliBoostWindow(
                        start="10:00:00",
                        end="11:00:00",
                        interval_minutes=60,
                        offset_seconds=[0, 5, 10, 15],
                    )
                ]
            )
        }
    )
    monitor = BilibiliMonitorService(service, _ignore_auth_invalid, _ignore_push)

    asyncio.run(monitor.register_job(cast("Scheduler", scheduler)))

    boost_job_times = [
        (job["hour"], job["minute"], job["second"]) for job in scheduler.jobs[1:]
    ]
    assert boost_job_times == [
        (10, 0, 0),
        (10, 0, 10),
        (10, 0, 15),
    ]
    assert all(job["timezone"] == TZ_CN for job in scheduler.jobs[1:])


def test_bili_monitor_registers_default_half_hour_bursts_once(tmp_path: Path) -> None:
    scheduler = FakeScheduler()
    service = build_test_bilibili_service(tmp_path)
    monitor = BilibiliMonitorService(service, _ignore_auth_invalid, _ignore_push)

    asyncio.run(monitor.register_job(cast("Scheduler", scheduler)))

    boost_job_times = [
        (job["hour"], job["minute"], job["second"]) for job in scheduler.jobs[1:]
    ]
    assert len(boost_job_times) == 21 * 2
    assert boost_job_times[:2] == [(10, 0, 20), (10, 1, 0)]
    assert boost_job_times[-2:] == [(20, 0, 20), (20, 1, 0)]
    assert all(
        second != service.config.polling.check_second
        for _, _, second in boost_job_times
    )


@pytest.mark.parametrize("uid", [None, 912345678, SEER_OFFICIAL_UID])
def test_only_seer_discovery_stops_the_rest_of_its_release_burst(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    uid: int | None,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    service.config = service.config.model_copy(update={"polling": BiliPollingConfig()})
    calls = 0

    async def fake_check_logic(*_args: object, **_kwargs: object) -> MonitorCheckResult:
        nonlocal calls
        calls += 1
        return MonitorCheckResult(
            executed=True,
            valid_response=True,
            discovered_new=uid is not None,
            discovered_uids=frozenset((uid,)) if uid is not None else frozenset(),
        )

    monkeypatch.setattr(monitor_module, "_do_check_logic", fake_check_logic)

    async def scenario() -> None:
        for index, second in enumerate(BOOST_OFFSETS):
            now = datetime(2026, 1, 1, 2, tzinfo=timezone.utc) + timedelta(
                seconds=second
            )
            result = await run_monitor_check(
                service,
                on_auth_invalid=_ignore_auth_invalid,
                send_push=_ignore_push,
                now=now,
            )
            assert result.executed == (index == 0 or uid != SEER_OFFICIAL_UID)

    asyncio.run(scenario())
    assert calls == (1 if uid == SEER_OFFICIAL_UID else BOOST_ATTEMPT_COUNT)


def test_overlapping_burst_checks_preserve_pending_and_future_offsets(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    calls = 0

    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def check(*_args: object, **_kwargs: object) -> MonitorCheckResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return MonitorCheckResult(
                executed=True,
                valid_response=True,
                discovered_new=True,
                discovered_uids=frozenset(
                    (SEER_OFFICIAL_UID if calls == BOOST_ATTEMPT_COUNT else 912345678,)
                ),
            )

        monkeypatch.setattr(monitor_module, "_do_check_logic", check)

        async def at(second: int) -> MonitorCheckResult:
            return await run_monitor_check(
                service,
                on_auth_invalid=_ignore_auth_invalid,
                send_push=_ignore_push,
                now=datetime(2026, 1, 1, 2, tzinfo=timezone.utc)
                + timedelta(seconds=second),
            )

        first = asyncio.create_task(at(5))
        overlapping_checks = 2
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert not (await at(5)).executed
            assert not (await at(20)).executed
        finally:
            release.set()
        await asyncio.wait_for(first, 1)
        assert calls == overlapping_checks
        assert not service.pending_boost_slots
        assert (await at(60)).executed
        assert not (await at(60)).executed
        assert calls == BOOST_ATTEMPT_COUNT

    asyncio.run(scenario())


def test_empty_release_burst_response_keeps_later_offsets(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    service.config = service.config.model_copy(update={"polling": BiliPollingConfig()})
    calls = 0

    async def fake_check_logic(*_args: object, **_kwargs: object) -> MonitorCheckResult:
        nonlocal calls
        calls += 1
        return MonitorCheckResult(executed=True, valid_response=False)

    monkeypatch.setattr(monitor_module, "_do_check_logic", fake_check_logic)

    async def scenario() -> None:
        for second in BOOST_OFFSETS:
            result = await run_monitor_check(
                service,
                on_auth_invalid=_ignore_auth_invalid,
                send_push=_ignore_push,
                now=datetime(2026, 1, 1, 2, tzinfo=timezone.utc)
                + timedelta(seconds=second),
            )
            assert result.executed

    asyncio.run(scenario())
    assert calls == BOOST_ATTEMPT_COUNT


@pytest.mark.asyncio
async def test_review_cron_uses_beijing_hours_independent_of_regular_and_boost(
    tmp_path: Path,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    service.edits = BiliEditMonitor(
        service,
        SqliteBiliRevisionStore(tmp_path / "revisions.sqlite"),
        _ignore_push,
        _ignore_auth_invalid,
    )
    monitor = BilibiliMonitorService(service, _ignore_auth_invalid, _ignore_push)

    async def scheduled_times() -> list[datetime]:
        scheduler = AsyncIOScheduler(timezone=timezone.utc)
        await monitor.register_job(cast("Scheduler", scheduler))
        job = scheduler.get_job("bilibili_monitor_edit_review")
        if job is None:
            return []
        assert job.func == monitor.review_edits
        start = datetime(2026, 12, 15, tzinfo=TZ_CN)
        current = job.trigger.get_next_fire_time(None, start)
        result = []
        while current is not None and current.date() == start.date():
            result.append(current)
            current = job.trigger.get_next_fire_time(current, current)
        return result

    assert await scheduled_times() == [
        datetime(2026, 12, 15, h, tzinfo=TZ_CN) for h in range(7, 23)
    ]
    service.config.edits.windows = [
        BiliEditWindow(start="22:45", end="01:01"),
        BiliEditWindow(start="00:00", end="01:00"),
    ]
    assert await scheduled_times() == [
        datetime(2026, 12, 15, h, tzinfo=TZ_CN) for h in (0, 1, 23)
    ]
    service.config.edits.windows = []
    assert await scheduled_times() == []


@pytest.mark.asyncio
async def test_monitor_feed_routing_keeps_regular_due_after_extra_checks(
    tmp_path: Path,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    events: list[bool | None] = []
    response = BiliFeedResponse(200, {"code": 0, "data": {"items": []}})

    async def original(_cookie: str) -> BiliFeedResponse:
        events.append(None)
        return response

    async def automatic(
        cookie: str, *, uids: set[int], regular: bool
    ) -> BiliFeedResponse:
        assert cookie == ""
        assert uids == set(service.targets.monitored_uids())
        events.append(regular)
        return response

    service.fetch_feed = original
    service.monitor_feed = automatic
    start = datetime(2026, 12, 15, 10, tzinfo=TZ_CN)

    async def at(offset: float, **kwargs: bool) -> MonitorCheckResult:
        return await run_monitor_check(
            service,
            on_auth_invalid=_ignore_auth_invalid,
            send_push=_ignore_push,
            now=start + timedelta(seconds=offset),
            **kwargs,
        )

    assert (await at(5.8)).valid_response
    assert not await at(5.9)
    assert (await at(20)).valid_response
    assert (await at(60)).valid_response
    assert not await at(65)
    assert (await at(305)).valid_response
    assert (await at(306, is_startup_check=True)).valid_response
    assert (await at(307, force=True)).valid_response
    assert events == [True, False, False, True, None, None]


@pytest.mark.asyncio
async def test_early_completion_cancels_only_boost_part_of_queued_regular_poll(
    tmp_path: Path,
) -> None:
    service = build_test_bilibili_service(
        tmp_path,
        config=BiliConfig.model_validate(
            {
                "accounts": {"official": {"uid": SEER_OFFICIAL_UID}},
                "push": {"accounts": ["official"]},
                "polling": {"check_second": 0},
            }
        ),
    )
    started = asyncio.Event()
    release = asyncio.Event()
    events: list[bool] = []
    start = datetime(2026, 12, 15, 10, tzinfo=TZ_CN)
    published = int(start.timestamp())
    service.auto_check_state.last_checked_at = start - timedelta(minutes=4)
    service.history.save_checkpoints({SEER_OFFICIAL_UID: published - 1})
    official = {
        "id_str": "9387",
        "type": "DYNAMIC_TYPE_WORD",
        "modules": {
            "module_author": {"mid": SEER_OFFICIAL_UID, "pub_ts": published},
            "module_dynamic": {"desc": {"text": "published"}},
        },
    }

    async def automatic(
        cookie: str, *, uids: set[int], regular: bool
    ) -> BiliFeedResponse:
        assert cookie == "" and uids == {SEER_OFFICIAL_UID}
        events.append(regular)
        if not regular:
            started.set()
            await release.wait()
        return BiliFeedResponse(200, {"code": 0, "data": {"items": [official]}})

    async def at(offset: int) -> MonitorCheckResult:
        return await run_monitor_check(
            service,
            on_auth_invalid=_ignore_auth_invalid,
            send_push=_ignore_push,
            now=start + timedelta(seconds=offset),
        )

    service.monitor_feed = automatic
    first = asyncio.create_task(at(5))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not await at(20)
        assert not await at(60)
        assert not await at(60)
    finally:
        release.set()
        await asyncio.wait_for(first, 2)
    assert events == [False, True]
    assert service.auto_check_state.completed_boost_slots
    assert service.auto_check_state.last_checked_at == start + timedelta(minutes=1)
    assert not service.pending_check
    assert not await at(60)


@pytest.mark.asyncio
async def test_socket_runner_belongs_to_startup_not_individual_bot_connections(
    tmp_path: Path,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    owner = TaskOwner()
    service.spawn = owner.create
    started = asyncio.Event()
    stopped = asyncio.Event()
    calls: list[str] = []

    async def run_sockets() -> None:
        task = asyncio.current_task()
        assert task is not None
        calls.append(task.get_name())
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def feed(_cookie: str) -> BiliFeedResponse:
        return BiliFeedResponse(200, {"code": 0, "data": {"items": []}})

    service.fetch_feed = feed
    scheduler = cast("Scheduler", FakeScheduler())
    await BilibiliMonitorService(
        service, _ignore_auth_invalid, _ignore_push
    ).register_job(scheduler)
    assert not owner.tasks
    monitor = BilibiliMonitorService(
        service, _ignore_auth_invalid, _ignore_push, run_live_sockets=run_sockets
    )
    try:
        await monitor.register_job(scheduler)
        await asyncio.wait_for(started.wait(), 1)
        await monitor.register_job(scheduler)
        await asyncio.gather(
            monitor.check_on_connect("a"), monitor.check_on_connect("b")
        )
        assert calls == ["bilibili.live.sockets"]
        assert len(owner.tasks) == 1
    finally:
        await owner.cancel_all()
    assert stopped.is_set()

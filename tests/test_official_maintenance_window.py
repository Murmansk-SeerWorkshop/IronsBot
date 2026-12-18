from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from ironsbot.app.lifecycle import TaskOwner
from ironsbot.integrations.headless_seer.game import SeerGame
from ironsbot.integrations.storage.maintenance_reopening import SqliteGameRecoveryStore
from ironsbot.services.messaging.admin_notice import (
    AdminNoticeSendSummary,
    AdminNoticeService,
)
from ironsbot.services.operations.headless import in_headless_notice_quiet_window
from ironsbot.services.operations.headless_activity import HeadlessOperationTracker
from ironsbot.services.operations.headless_maintenance import (
    GameRecoveryService,
    HeadlessMaintenanceEvent,
)
from ironsbot.services.operations.maintenance_window import MaintenanceMonitor
from ironsbot.services.operations.server_status import LOCAL_TZ
from tests.test_headless_notice_runtime import build_service

if TYPE_CHECKING:
    from pathlib import Path

START = datetime(2026, 12, 31, 10, tzinfo=LOCAL_TZ)
NOTICE = "赛尔号正在进行停服维护\n计划维护时间：12月31日 10:00—15:00"


@pytest.mark.asyncio
async def test_announced_short_outage_uses_original_subscription_once(
    tmp_path: Path,
) -> None:
    owner = TaskOwner()
    now = START - timedelta(seconds=1)
    offline = True
    monitor = MaintenanceMonitor(None, lambda: now, owner.create, lambda: offline)
    monitor.announced(START)
    monitor.observe_pool()
    now = START
    offline = False
    monitor.observe_pool()
    assert monitor.stable(START, now) is None
    offline = True
    monitor.observe_pool()
    login = START + timedelta(seconds=12)
    now = login + timedelta(seconds=60)
    assert monitor.stable(login, now - timedelta(seconds=1)) is None
    assert monitor.stable(login, now) == START
    assert monitor.stable(login, now) is None
    notices = Mock(spec=AdminNoticeService)
    send = notices.send_feature_notice = AsyncMock(
        return_value=AdminNoticeSendSummary((), (), ())
    )
    store = SqliteGameRecoveryStore(tmp_path / "runtime.sqlite", spawn=owner.create)
    service = GameRecoveryService(store, notices, scope="pool", now=lambda: now)
    await service.game_logged_in(login)
    await service.game_stable(login, now, START)
    await service.game_stable(login, now, START)
    await service.start()
    await service.game_logged_in(login)
    await service.game_stable(login, now)
    await service.game_stable(login, now, START)
    send.assert_awaited_once()
    assert send.call_args.kwargs["subscription_key"] == "seer_maintenance_notice"


@pytest.mark.asyncio
async def test_start_during_live_notice_without_prior_countdown() -> None:
    now = START + timedelta(hours=2)
    source = AsyncMock()
    owner = TaskOwner()
    offline = False
    monitor = MaintenanceMonitor(source, lambda: now, owner.create, lambda: offline)
    source.fetch.return_value = NOTICE
    await monitor.refresh()
    assert monitor.active()
    offline = True
    monitor.observe_pool()
    await monitor.refresh()
    offline = False
    source.fetch.return_value = None
    await monitor.refresh()
    login = now + timedelta(seconds=5)
    now = login + timedelta(seconds=60)
    assert monitor.stable(login, now) == START
    assert monitor.stable(login, now) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["online", "network", "expired", "rescheduled"])
async def test_boot_requires_current_offline_evidence(case: str) -> None:
    now = START + timedelta(hours=2)
    source = AsyncMock()
    source.fetch.return_value = NOTICE
    offline = False
    monitor = MaintenanceMonitor(
        source, lambda: now, TaskOwner().create, lambda: offline
    )
    await monitor.refresh()
    offline = case != "online"
    monitor.observe_pool()
    if case == "network":
        source.fetch.side_effect = TimeoutError
    await monitor.refresh()
    if case == "expired":
        now = START + timedelta(hours=6)
    if case == "rescheduled":
        source.fetch.return_value = NOTICE.replace("10:00", "14:00")
        await monitor.refresh()
    login = now + timedelta(seconds=1)
    now = login + timedelta(seconds=60)
    assert monitor.stable(login, now) is None


def test_no_reopening_for_pre_start_disconnect_or_restart() -> None:
    now = START - timedelta(seconds=1)
    monitor = MaintenanceMonitor(None, lambda: now, TaskOwner().create, lambda: True)
    monitor.announced(START)
    monitor.observe_pool()
    now = START + timedelta(minutes=2)
    assert monitor.stable(START + timedelta(seconds=1), now) is None
    monitor = MaintenanceMonitor(None, lambda: now, TaskOwner().create, lambda: True)
    monitor.observe_pool()
    now += timedelta(minutes=2)
    assert monitor.stable(START + timedelta(minutes=3), now) is None


@pytest.mark.asyncio
async def test_official_window_replaces_friday_and_tracks_extensions() -> None:
    now = START - timedelta(hours=1)
    source = AsyncMock()
    source.fetch.return_value = NOTICE
    monitor = MaintenanceMonitor(source, lambda: now, TaskOwner().create)
    await monitor.refresh()
    assert not monitor.active()
    now = START
    await monitor.refresh()
    assert monitor.active()
    source.fetch.return_value = NOTICE.replace("15:00", "17:00")
    await monitor.refresh()
    now = START.replace(hour=15)
    source.fetch.side_effect = TimeoutError
    await monitor.refresh()
    assert monitor.active()
    now = START.replace(hour=17)
    assert not monitor.active()
    now += timedelta(hours=17)
    assert not monitor.active()
    assert not in_headless_notice_quiet_window(now)
    assert in_headless_notice_quiet_window(now.replace(hour=0))
    source.fetch.side_effect = None
    source.fetch.return_value = "12月31日 10:00—1月1日 11:00"
    await monitor.refresh()
    assert monitor.active()
    source.fetch.return_value = None
    await monitor.refresh()
    assert not monitor.active()


@pytest.mark.asyncio
async def test_pre_shutdown_login_cannot_release_window_or_stale_notice_reopen_it() -> (
    None
):
    now = START + timedelta(minutes=2)
    source = AsyncMock()
    source.fetch.return_value = NOTICE
    monitor = MaintenanceMonitor(source, lambda: now, TaskOwner().create)
    await monitor.refresh()
    monitor.stable(START - timedelta(seconds=35), now)
    assert monitor.active()
    monitor.stable(now - timedelta(seconds=59), now)
    assert monitor.active()
    monitor.stable(now - timedelta(seconds=60), now)
    await monitor.refresh()
    assert not monitor.active()


@pytest.mark.asyncio
async def test_announced_disconnect_is_normal_even_before_website_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = START - timedelta(minutes=10)
    service = build_service(now=lambda: now)
    admin = AsyncMock()
    monkeypatch.setattr(AdminNoticeService, "send", admin)
    public = AsyncMock(return_value=Mock(unattempted=()))
    monkeypatch.setattr(AdminNoticeService, "send_feature_notice", public)
    await service.mark_available(source="initial", notify=False)
    await service.handle_maintenance_notice(HeadlessMaintenanceEvent(1, START))
    public.assert_awaited_once()
    assert service.maintenance_active()
    owner = TaskOwner()
    game = SeerGame(
        123456,
        "test",
        login_server_url="https://example.invalid",
        maintenance_active=service.maintenance_active,
        state_notifier=service.mark_game_state,
        operations=HeadlessOperationTracker(),
        spawn=owner.create,
    )
    retry = Mock()
    monkeypatch.setattr(game, "schedule_reconnect", retry)
    await game._handle_disconnect()
    retry.assert_called_once()
    await service.mark_available(source="reconnect")
    admin.assert_not_awaited()
    now += timedelta(days=1)
    await service.mark_unavailable("ordinary", source="test")
    admin.assert_awaited_once()

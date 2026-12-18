import asyncio
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from ironsbot.app.lifecycle import TaskOwner
from ironsbot.core.outbound import DeliveryFailureKind, SendResult
from ironsbot.core.platform import ActorRef, Platform
from ironsbot.integrations.storage.maintenance_reopening import SqliteGameRecoveryStore
from ironsbot.integrations.storage.proactive_tasks import SqliteProactiveTasks
from ironsbot.services.messaging.admin_notice import (
    AdminNoticeSendSummary,
    AdminNoticeService,
)
from ironsbot.services.messaging.admin_notice_delivery import OutboundAdminNoticeSender
from ironsbot.services.operations.headless_maintenance import (
    GameRecoveryService,
    VerifiedGameUnavailable,
)
from tests.test_proactive_delivery import GROUP, FakeFeatures, _delivery

BASE = datetime(2026, 12, 4, 2, tzinfo=UTC)
MIDPOINT = 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", [DeliveryFailureKind.TRANSPORT_UNAVAILABLE, DeliveryFailureKind.RETRYABLE]
)
async def test_recovery_retries_once_through_real_outbox(
    tmp_path: Path, kind: DeliveryFailureKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    features = FakeFeatures(enabled_groups={(GROUP, "server_status_query")})
    delivery, messenger, _ = _delivery(features=features)
    outbox = SqliteProactiveTasks(tmp_path / "outbox.sqlite")
    claim = outbox.claim

    def foreground_claim(task_id: str) -> bool:
        assert not outbox.due()
        return claim(task_id)

    monkeypatch.setattr(outbox, "claim", foreground_claim)
    sender = OutboundAdminNoticeSender(replace(delivery, outbox=outbox))
    targets = Mock()
    targets.private_actors_for_feature.return_value = ()
    targets.conversations_for_feature.return_value = (GROUP,)
    notices = AdminNoticeService(targets, sender)
    failure = SendResult(
        delivered=False, attempted=False, failure_kind=kind, error_code="offline"
    )
    responses = [failure, failure]
    messenger.scripted_results.extend(responses)
    owner = TaskOwner()
    store = SqliteGameRecoveryStore(tmp_path / "runtime.sqlite", spawn=owner.create)
    now = datetime.fromtimestamp(time.time(), UTC)
    service = GameRecoveryService(store, notices, scope="pool", now=lambda: now)
    for offset in (12, 7, 2):
        await service.observe_unavailable(
            VerifiedGameUnavailable(now - timedelta(minutes=offset))
        )
    logged = now - timedelta(minutes=1)
    await service.game_logged_in(logged)
    await service.game_stable(logged, now)
    await service.game_stable(logged, now)
    assert len(messenger.calls) == len(responses)
    with outbox.db.connect() as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT position,state FROM proactive_tasks ORDER BY position"
            )
        ] == [(0, "permanent"), (1, "permanent")]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["retry", "expired", "settle_error", "unknown"])
async def test_recovery_claim_and_recipient_settlement(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "runtime.sqlite"
    owner = TaskOwner()
    store = SqliteGameRecoveryStore(path, spawn=owner.create)
    sent, unknown, busy = (ActorRef(Platform.ONEBOT, str(i)) for i in range(1, 4))
    logged = BASE + timedelta(minutes=11)
    checked = logged + timedelta(minutes=1)
    now = checked

    async def deliver(*_args: object, **kwargs: object) -> AdminNoticeSendSummary:
        nonlocal now
        if case == "unknown":
            raise TimeoutError
        if case == "expired":
            now += timedelta(minutes=15)
        if kwargs["recipients"] is None:
            return AdminNoticeSendSummary((sent,), (unknown, busy), (busy,))
        assert kwargs["recipients"] == (busy,)
        return AdminNoticeSendSummary((), (busy,), (busy,))

    notices = Mock(spec=AdminNoticeService)
    send = notices.send_feature_notice = AsyncMock(side_effect=deliver)
    service = GameRecoveryService(store, notices, scope="pool", now=lambda: now)
    other = GameRecoveryService(
        SqliteGameRecoveryStore(path, spawn=owner.create),
        notices,
        scope="pool",
        now=lambda: now,
    )
    for offset in (0, 5, 10):
        await service.observe_unavailable(
            VerifiedGameUnavailable(BASE + timedelta(minutes=offset))
        )
    await service.game_logged_in(logged)
    if case == "settle_error":
        monkeypatch.setattr(store, "settle", AsyncMock(side_effect=OSError))
    if case in {"unknown", "settle_error"}:
        with pytest.raises(TimeoutError if case == "unknown" else OSError):
            await service.game_stable(logged, checked)
    else:
        await asyncio.gather(
            service.game_stable(logged, checked), other.game_stable(logged, checked)
        )
    await other.game_stable(logged, checked)
    assert send.await_count == (2 if case == "retry" else 1)
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute(
            "SELECT attempt,outcome FROM game_recovery_receipt ORDER BY attempt,outcome"
        ).fetchall()
    if case in {"unknown", "settle_error"}:
        assert not rows
    else:
        expected = [(1, "failed_or_unknown"), (1, "succeeded"), (1, "unattempted")]
        if case == "retry":
            expected.append((2, "unattempted"))
        assert rows == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "break_chain", ["none", "missing", "sparse", "login", "stale", "failed_again"]
)
async def test_recovery_requires_a_continuous_evidence_chain(
    tmp_path: Path, break_chain: str
) -> None:
    now = BASE
    owner = TaskOwner()
    path = tmp_path / "runtime.sqlite"
    notices = Mock(spec=AdminNoticeService)
    send = notices.send_feature_notice = AsyncMock(
        return_value=AdminNoticeSendSummary((), ())
    )

    def service(scope: str = "pool") -> GameRecoveryService:
        return GameRecoveryService(
            SqliteGameRecoveryStore(path, spawn=owner.create),
            notices,
            scope=scope,
            now=lambda: now,
        )

    offsets = {
        "missing": (0,),
        "sparse": (0, 10),
        "login": (0, 5, 10),
        "stale": (0, 5, 10),
        "failed_again": (0, 5, 10),
        "none": (0, 5, 10),
    }[break_chain]
    for minutes in offsets:
        now = BASE + timedelta(minutes=minutes)
        await service().observe_unavailable(VerifiedGameUnavailable(now))
        if break_chain == "login" and minutes == MIDPOINT:
            now += timedelta(seconds=1)
            await service().game_logged_in(now)

    now = BASE + timedelta(minutes=11)
    if break_chain == "stale":
        now += timedelta(minutes=6)
    await service().game_logged_in(now)
    now += timedelta(seconds=5)
    await service().game_stable(now - timedelta(seconds=5), now)
    send.assert_not_awaited()

    if break_chain == "failed_again":
        await service().observe_unavailable(VerifiedGameUnavailable(now))
    now += timedelta(seconds=55)
    logged_at = now
    await service().game_logged_in(logged_at)
    now += timedelta(seconds=60)
    await service("other").game_stable(logged_at, now)
    send.assert_not_awaited()
    restarted = service()
    await asyncio.gather(*(restarted.game_stable(logged_at, now) for _ in range(4)))
    if break_chain == "none":
        send.assert_awaited_once()
        assert send.call_args.args == (
            "✅ 赛尔号服务已恢复\n确认时间：2026-12-04 10:13:00（北京时间）",
        )
        assert send.call_args.kwargs["subscription_key"] == "seer_maintenance_notice"
    else:
        send.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_discards_pending_notice_and_previous_outage_evidence(
    tmp_path: Path,
) -> None:
    now = BASE
    owner = TaskOwner()
    path = tmp_path / "runtime.sqlite"
    notices = Mock(spec=AdminNoticeService)
    send = notices.send_feature_notice = AsyncMock(side_effect=RuntimeError)

    def service(scope: str = "pool") -> GameRecoveryService:
        return GameRecoveryService(
            SqliteGameRecoveryStore(path, spawn=owner.create),
            notices,
            scope=scope,
            now=lambda: now,
        )

    for minutes in (0, 5, 10):
        now = BASE + timedelta(minutes=minutes)
        await service().observe_unavailable(VerifiedGameUnavailable(now))
        await service("other").observe_unavailable(VerifiedGameUnavailable(now))
    now += timedelta(seconds=1)
    logged = now
    await service().game_logged_in(logged)
    now += timedelta(seconds=60)
    with pytest.raises(RuntimeError):
        await service().game_stable(logged, now)
    assert send.call_args.kwargs["intent"].discard_on_restart
    send.reset_mock(side_effect=True)
    for scope in ("pool", "other"):
        restarted = service(scope)
        await restarted.start()
        await restarted.game_logged_in(now)
        logged = now
        now += timedelta(seconds=60)
        await restarted.game_stable(logged, now)
    send.assert_not_awaited()

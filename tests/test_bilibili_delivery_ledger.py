from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from ironsbot.core.outbound import (
    DeliveryFailureKind,
    ExecutionIdentity,
    OutboundMessage,
    RemoteImagePart,
    SendResult,
    TextPart,
)
from ironsbot.core.platform import ActorRef, ConversationRef, Platform
from ironsbot.integrations.storage.bilibili_delivery_ledger import (
    SqliteDynamicDeliveryLedger,
)
from ironsbot.integrations.storage.bilibili_revisions import SqliteBiliRevisionStore
from ironsbot.integrations.storage.proactive_tasks import SqliteProactiveTasks
from ironsbot.integrations.storage.sqlite import SqliteDatabase
from ironsbot.services.bilibili.delivery_ledger import StageMessenger
from ironsbot.services.bilibili.delivery_recovery import BiliDeliveryRecovery
from ironsbot.services.bilibili.outbound_delivery import BilibiliDynamicOutboundSender
from ironsbot.services.bilibili.target_models import BiliPushTargets
from ironsbot.services.messaging.admin_notice import AdminNoticeService
from ironsbot.services.messaging.admin_notice_delivery import OutboundAdminNoticeSender
from tests.test_bilibili_outbound_delivery import _item
from tests.test_proactive_delivery import FakeFeatures, FakeMessenger, _delivery

if TYPE_CHECKING:
    from pathlib import Path

    from ironsbot.core.outbound import OutboundMessenger
    from ironsbot.services.bilibili.targets import BiliTargetService

TARGET = ConversationRef(Platform.ONEBOT, "group", "100")


@pytest.mark.parametrize("late", [False, True])
def test_confirmed_edit_cancels_only_old_images(tmp_path: Path, *, late: bool) -> None:
    path = tmp_path / "delivery.sqlite"
    ledger = SqliteDynamicDeliveryLedger(path)
    revisions = SqliteBiliRevisionStore(path)
    item = _item()
    key = item["id_str"]
    now = int(time.time())
    targets = BiliPushTargets([TARGET], [], [], [])
    revisions.observe(item, now, 123)
    if not late:
        assert ledger.prepare(item, now, 123, targets, ())
        assert ledger.image_units(key, TARGET, 2)
        assert revisions.observe(item, now, 123) is None
        assert ledger.stage_state(key, TARGET, "image:1") == "pending"
    assert revisions.observe(_item(text="edited"), now, 123)
    ledger = SqliteDynamicDeliveryLedger(path)
    if not late:
        assert ledger.stage_state(key, TARGET, "image:1") == "pending"
    assert revisions.observe(_item(text="edited", include_image=False), now, 123)
    if late:
        assert ledger.prepare(item, now, 123, targets, ())
        assert not ledger.image_units(key, TARGET, 2)
    ledger = SqliteDynamicDeliveryLedger(path)
    ledger.recover()
    assert not ledger.prepare(item, now, 123, targets, ())
    for stage in ("image",) if late else ("image:1", "image:2"):
        assert ledger.stage_state(key, TARGET, stage) == "skipped"
        assert not ledger.claim(key, TARGET, stage)
    assert ledger.stage_state(key, TARGET, "link") == "pending"
    assert ledger.stage_state(key, TARGET, "text") == "pending"


def test_edit_blocks_late_image_retry(tmp_path: Path) -> None:
    path = tmp_path / "delivery.sqlite"
    ledger = SqliteDynamicDeliveryLedger(path)
    revisions = SqliteBiliRevisionStore(path)
    item = _item()
    key = item["id_str"]
    now = int(time.time())
    revisions.observe(item, now, 123)
    assert ledger.prepare(item, now, 123, BiliPushTargets([TARGET], [], [], []), ())
    assert ledger.claim(key, TARGET, "image")
    assert revisions.observe(_item(include_image=False), now, 123)
    assert ledger.stage_state(key, TARGET, "image") == "sending"
    ledger.finish(
        key,
        TARGET,
        "image",
        SendResult(
            delivered=False,
            error_code="upload_failed",
            failure_kind=DeliveryFailureKind.RETRYABLE,
        ),
    )
    assert ledger.stage_state(key, TARGET, "image") == "skipped"


@pytest.mark.asyncio
async def test_recovery_excludes_new_targets_and_does_not_touch_new_inflight(
    tmp_path: Path,
) -> None:
    ledger = prepare(tmp_path / "delivery.sqlite")
    sender = Mock(ledger=ledger, send=AsyncMock())
    targets = Mock()
    new_target = ConversationRef(Platform.ONEBOT, "group", "101")
    targets.push_targets_for_dynamic.return_value = BiliPushTargets(
        [TARGET, new_target], [], [], []
    )
    recovery = BiliDeliveryRecovery(
        cast("BilibiliDynamicOutboundSender", sender),
        cast("BiliTargetService", targets),
    )
    assert ledger.claim("1", TARGET, "link")
    await recovery("bot1")
    assert sender.send.await_count == 1
    assert sender.send.await_args.args[3].full_group_conversations == [TARGET]
    assert sender.send.await_args.kwargs == {"resume": True}
    with SqliteDatabase(ledger.path).connect() as db:
        assert (
            db.execute("SELECT state FROM stages WHERE stage='link'").fetchone()[0]
            == "sending"
        )
    await recovery("bot1")
    assert sender.send.await_count == len(("first", "reconnected"))


@pytest.mark.asyncio
async def test_concurrent_stage_claim_sends_only_once(tmp_path: Path) -> None:
    ledger = prepare(tmp_path / "delivery.sqlite")
    messenger = AsyncMock()
    messenger.send.return_value = SendResult(delivered=True, message_id="1")
    stage = StageMessenger(cast("OutboundMessenger", messenger), ledger, "1", "link")
    await asyncio.gather(
        stage.send(TARGET, OutboundMessage.from_text("link")),
        stage.send(TARGET, OutboundMessage.from_text("link")),
    )
    messenger.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_recovery_respects_account_backoff_and_reconnect(tmp_path: Path) -> None:
    ledger = prepare(tmp_path / "delivery.sqlite")
    assert ledger.claim("1", TARGET, "link")
    ledger.finish(
        "1",
        TARGET,
        "link",
        SendResult(
            delivered=False,
            error_code="bot_unavailable",
            failure_kind=DeliveryFailureKind.TRANSPORT_UNAVAILABLE,
        ),
    )
    accounts = SqliteProactiveTasks(tmp_path / "tasks.sqlite")
    sender = Mock(ledger=ledger, send=AsyncMock())
    targets = Mock()
    targets.push_targets_for_dynamic.return_value = BiliPushTargets(
        [TARGET], [], [], []
    )
    recovery = BiliDeliveryRecovery(
        cast("BilibiliDynamicOutboundSender", sender),
        cast("BiliTargetService", targets),
        accounts=accounts,
    )
    accounts.account_failed(TARGET)
    await recovery("scan")
    sender.send.assert_not_awaited()
    accounts.wake(platform=Platform.ONEBOT)
    await recovery("reconnected")
    sender.send.assert_awaited_once()
    assert not accounts.account_ready(TARGET)
    await recovery("scan")
    sender.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_dynamic_fast_group_reaches_image_while_other_link_waits(
    tmp_path: Path,
) -> None:
    slow = TARGET
    fast = ConversationRef(Platform.ONEBOT, "group", "101")
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    fast_image_sent = asyncio.Event()

    class BlockingMessenger(FakeMessenger):
        async def send(
            self, conversation: ConversationRef, message: OutboundMessage
        ) -> SendResult:
            self.calls.append((conversation, message))
            if conversation == slow and any(
                isinstance(part, TextPart) and "传送门：" in part.text
                for part in message.parts
            ):
                slow_started.set()
                await release_slow.wait()
            if conversation == fast and any(
                isinstance(part, RemoteImagePart) for part in message.parts
            ):
                fast_image_sent.set()
            return SendResult(delivered=True, message_id="sent")

    messenger = BlockingMessenger()
    delivery, _, subscriptions = _delivery(messenger=messenger)
    ledger = SqliteDynamicDeliveryLedger(tmp_path / "delivery.sqlite")
    sender = BilibiliDynamicOutboundSender(
        delivery,
        cast("Any", subscriptions),
        ledger=ledger,
    )
    item = _item()
    targets = BiliPushTargets([slow, fast], [], [], [])
    task = asyncio.create_task(sender.send(item, int(time.time()), 1310714247, targets))
    try:
        await asyncio.wait_for(slow_started.wait(), 1)
        await asyncio.wait_for(fast_image_sent.wait(), 1)
        assert len([call for call in messenger.calls if call[0] == slow]) == 1
    finally:
        release_slow.set()
        await task

    def stages(conversation: ConversationRef) -> list[str]:
        return [
            (
                "image"
                if any(isinstance(part, RemoteImagePart) for part in message.parts)
                else "link"
                if any(
                    isinstance(part, TextPart) and "传送门：" in part.text
                    for part in message.parts
                )
                else "text"
            )
            for target, message in messenger.calls
            if target == conversation
        ]

    assert stages(slow) == ["link", "text", "image"]
    assert stages(fast) == ["link", "text", "image"]
    count = len(messenger.calls)
    ledger.recover()
    await sender.send(item, int(time.time()), 1310714247, targets, resume=True)
    assert len(messenger.calls) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before", "success", "uncertain"])
async def test_terminal_notice_recovers_without_replaying_dynamic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    messenger = FakeMessenger(
        scripted_results=[
            SendResult(delivered=True, message_id="link"),
            SendResult(
                delivered=False,
                error_code="rejected",
                failure_kind=DeliveryFailureKind.PERMANENT,
            ),
        ]
    )
    if boundary == "uncertain":
        messenger.scripted_results.append(
            SendResult(
                delivered=False,
                error_code="timeout",
                failure_kind=DeliveryFailureKind.UNCERTAIN,
            )
        )
    features = Mock()
    features.private_admin_notice_actors.return_value = (
        ActorRef(Platform.ONEBOT, "200"),
    )
    targets = BiliPushTargets([TARGET], [], [], [])
    routes = Mock()
    routes.push_targets_for_dynamic.return_value = targets
    path = tmp_path / "delivery.sqlite"

    def sender() -> BilibiliDynamicOutboundSender:
        delivery, _, subscriptions = _delivery(
            messenger=messenger,
            features=FakeFeatures(
                enabled_actors={(ActorRef(Platform.ONEBOT, "200"), "admin_notice")}
            ),
        )
        tasks = SqliteProactiveTasks(tmp_path / "tasks.sqlite")
        tasks.recover()
        delivery = replace(delivery, outbox=tasks)
        return BilibiliDynamicOutboundSender(
            delivery,
            cast("Any", subscriptions),
            ledger=SqliteDynamicDeliveryLedger(path),
            admin_notices=AdminNoticeService(
                features, OutboundAdminNoticeSender(delivery)
            ),
        )

    original = AdminNoticeService.send_private_to_superusers

    async def interrupt(service: AdminNoticeService, *args: Any, **kwargs: Any) -> None:
        if boundary != "before":
            await original(service, *args, **kwargs)
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(AdminNoticeService, "send_private_to_superusers", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await sender().send(
                _item(include_image=False), int(time.time()), 123, targets
            )

    # A hard stop can leave a stale queue row even after the last receipt.
    with SqliteDatabase(path).connect() as db:
        db.execute("UPDATE conversation_queue SET state='running'")
    restarted = sender()
    recovery = BiliDeliveryRecovery(restarted, routes)
    await recovery()
    await recovery("reconnected")
    assert [target for target, _ in messenger.calls] == [
        TARGET,
        TARGET,
        ConversationRef(Platform.ONEBOT, "private", "200"),
    ]
    assert restarted.ledger is not None
    assert not restarted.ledger.pending()


def prepare(path: Path) -> SqliteDynamicDeliveryLedger:
    ledger = SqliteDynamicDeliveryLedger(path)
    item = {
        "id_str": "1",
        "modules": {"module_dynamic": {"desc": {"text": "body"}}},
    }
    assert ledger.prepare(
        item,
        int(time.time()),
        123,
        BiliPushTargets([TARGET], [], [], []),
        (),
    )
    assert not ledger.prepare(
        item, int(time.time()), 123, BiliPushTargets([], [], [], []), ()
    )
    return ledger


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["success", "failed", "uncertain"])
async def test_attempted_stage_never_replays(tmp_path: Path, state: str) -> None:
    path = tmp_path / "stages.sqlite"
    ledger = prepare(path)
    identity = ExecutionIdentity(Platform.ONEBOT, "200", "executor")
    result = (
        SendResult(delivered=True, message_id="9", execution_identity=identity)
        if state == "success"
        else SendResult(
            delivered=False,
            error_code="failed",
            execution_identity=identity,
            failure_kind=(
                DeliveryFailureKind.UNCERTAIN
                if state == "uncertain"
                else DeliveryFailureKind.RETRYABLE
            ),
        )
    )
    messenger = AsyncMock()
    messenger.send.return_value = result
    stage = StageMessenger(cast("OutboundMessenger", messenger), ledger, "1", "link")
    await stage.send(TARGET, OutboundMessage.from_text("link"))
    restarted = SqliteDynamicDeliveryLedger(path)
    restarted.recover()
    await StageMessenger(
        cast("OutboundMessenger", messenger), restarted, "1", "link"
    ).send(
        TARGET,
        OutboundMessage.from_text("link"),
    )
    messenger.send.assert_awaited_once()
    assert restarted.claim("1", TARGET, "text") is (state == "success")
    with SqliteDatabase(path).connect() as db:
        stored = db.execute("SELECT result FROM stages WHERE stage='link'").fetchone()[
            0
        ]
    assert '"account_id": "200"' in stored


def test_restart_abandons_inflight_and_expires_old_work(tmp_path: Path) -> None:
    path = tmp_path / "stages.sqlite"
    ledger = prepare(path)
    assert ledger.claim("1", TARGET, "link")
    ledger.recover()
    assert not ledger.claim("1", TARGET, "link")
    assert len(ledger.pending()) == 1
    with SqliteDatabase(path).connect() as db:
        db.execute("UPDATE deliveries SET created=?", (time.time() - 86401,))
    ledger.recover()
    assert ledger.pending() == []
    assert not ledger.claim("1", TARGET, "text")


def test_offline_does_not_consume_unsent_stage(tmp_path: Path) -> None:
    ledger = prepare(tmp_path / "stages.sqlite")
    assert ledger.claim("1", TARGET, "link")
    ledger.finish(
        "1", TARGET, "link", SendResult(delivered=False, error_code="bot_unavailable")
    )
    ledger.skip_remaining("1")
    ledger.recover()
    assert ledger.claim("1", TARGET, "link")
    assert not ledger.claim("1", TARGET, "text")


@pytest.mark.asyncio
async def test_complete_dynamic_retries_failed_image_without_repeating_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ironsbot.services.bilibili.outbound_delivery.DYNAMIC_PUSH_INTERVAL_SECONDS", 0
    )
    executor = ExecutionIdentity(Platform.ONEBOT, "200", "任务机器人")
    messenger = FakeMessenger(
        scripted_results=[
            SendResult(delivered=True, message_id="link", execution_identity=executor),
            SendResult(delivered=True, message_id="text", execution_identity=executor),
            SendResult(
                delivered=False,
                error_code="image_failed",
                failure_kind=DeliveryFailureKind.RETRYABLE,
                execution_identity=executor,
            ),
        ]
    )
    delivery, _, subscriptions = _delivery(messenger=messenger)
    notices = AsyncMock()
    ledger = SqliteDynamicDeliveryLedger(tmp_path / "delivery.sqlite")
    sender = BilibiliDynamicOutboundSender(
        delivery,
        cast("Any", subscriptions),
        admin_notices=notices,
        ledger=ledger,
    )
    item = _item()
    targets = BiliPushTargets([TARGET], [], [], [])
    await sender.send(item, int(time.time()), 1310714247, targets, ("preview",))
    count = len(messenger.calls)
    assert count == len(("link", "text", "image", "image_retry"))
    await sender.send(item, int(time.time()), 1310714247, targets)
    ledger.recover()
    await sender.send(item, int(time.time()), 1310714247, targets, resume=True)
    assert len(messenger.calls) == count
    notices.send_private_to_superusers.assert_not_awaited()

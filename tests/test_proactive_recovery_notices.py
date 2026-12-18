# SPDX-License-Identifier: MIT
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from ironsbot.core.outbound import DeliveryFailureKind, SendResult
from ironsbot.core.platform import ConversationRef, Platform
from ironsbot.integrations.storage.proactive_tasks import SqliteProactiveTasks
from ironsbot.services.error_diagnostics import DiagnosticFormatter
from ironsbot.services.messaging.delivery_recovery import ProactiveRecovery, _summary
from ironsbot.services.messaging.delivery_tasks import DeliveryChange
from tests.test_proactive_delivery import _delivery
from tests.test_proactive_recovery import record, spawn

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_recovery_summary_uses_reported_rows_only_once(tmp_path: Path) -> None:
    store = SqliteProactiveTasks(tmp_path / "tasks.sqlite")
    target = ConversationRef(
        Platform.QQ_OFFICIAL, "private", "opaque-user", account_id="opaque-bot"
    )
    store.prepare(replace(record(), conversation=target, action="每日推送"))
    assert store.claim("task")
    store.finish(
        "task",
        SendResult(
            delivered=False,
            error_code="offline",
            error_message="opaque-user token=secret123",
            failure_kind=DeliveryFailureKind.TRANSPORT_UNAVAILABLE,
        ),
    )
    notify = AsyncMock()
    delivery, _, _ = _delivery()
    recovery = ProactiveRecovery(
        delivery,
        store,
        spawn,
        notify=notify,
        diagnostics=DiagnosticFormatter(bot_names={"opaque-bot": "测试账号"}),
    )
    await recovery.scan()
    await recovery.scan()
    notify.assert_awaited_once()
    assert notify.await_args is not None
    text = notify.await_args.args[0]
    assert "业务：每日推送" in text and "目标：" in text
    assert "测试账号" not in text and "原因：offline" in text
    assert "处理结果：等待恢复" in text
    assert "opaque-" not in text and "secret123" not in text


@pytest.mark.asyncio
async def test_rejected_activity_identifies_reminder_and_stop_reason(
    tmp_path: Path,
) -> None:
    store = SqliteProactiveTasks(tmp_path / "tasks.sqlite")
    store.prepare(replace(record(), action="activity ending reminder 11h"))
    assert store.claim("task")
    store.finish(
        "task",
        SendResult(
            delivered=False,
            error_code="recipient_rejected",
            failure_kind=DeliveryFailureKind.PERMANENT,
        ),
    )
    notify = AsyncMock()
    delivery, _, _ = _delivery()
    await ProactiveRecovery(delivery, store, spawn, notify=notify).scan()
    assert notify.await_args is not None
    text = notify.await_args.args[0]
    assert "活动结束提醒（提前11小时）" in text
    assert "该会话已关闭主动消息接收，停止重试" in text


def test_recovery_groups_maintenance_failures_without_success_targets() -> None:
    target = ConversationRef(Platform.ONEBOT, "group", "1234", account_id="99999")
    failed = DeliveryChange("expired", "headless maintenance notice", target, None)
    success = replace(failed, state="success", target=replace(target, id="5678"))
    text = _summary([failed, failed, success], DiagnosticFormatter())
    assert "错误编号：" in text and "赛尔号停服维护提醒" in text
    assert "已过期：2" in text and "已送达：1" in text
    assert text.count("原因：超过有效期") == text.count("失败目标：") == 1
    assert "编号：1234" in text and "账号：" not in text and "编号：5678" not in text
    assert "账号：" not in text and "阶段" not in text

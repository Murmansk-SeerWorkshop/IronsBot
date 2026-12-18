# SPDX-License-Identifier: MIT
"""Lifecycle-owned recovery of already-created proactive delivery units."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ironsbot.core.failure_text import safe_platform_message
from ironsbot.core.outbound import DeliveryFailureKind, SendResult
from ironsbot.services.error_diagnostics import (
    MAX_NOTICE_TEXT,
    DiagnosticFormatter,
    ErrorDiagnostic,
)
from ironsbot.services.messaging.proactive_delivery import ProactiveDeliveryRequest

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ironsbot.core.outbound import OutboundMessage
    from ironsbot.core.platform import BotAccountRef
    from ironsbot.core.tasks import TaskSpawner
    from ironsbot.services.messaging.delivery_tasks import (
        DeliveryChange,
        DeliveryTaskStore,
        StoredDelivery,
    )
    from ironsbot.services.messaging.proactive_delivery import ProactiveMessageDelivery

logger = logging.getLogger(__name__)

_RESULTS = {
    "success": "已送达",
    "retry": "正在重试",
    "waiting": "等待恢复",
    "permanent": "失败或已停止",
    "uncertain": "结果不确定，待确认",
    "expired": "已过期",
    "blocked": "等待前序处理，已停止续传",
}


def _change_detail(change: DeliveryChange) -> tuple[str, str]:
    result = change.result
    target = change.target
    identity = result.execution_identity if result else None
    secrets = (
        target.id,
        target.account_id or "",
        identity.account_id if identity else "",
    )
    action = safe_platform_message(change.action, secrets=secrets)
    if action == "headless maintenance notice":
        action = "赛尔号停服维护提醒"
    hours = action.removeprefix("activity ending reminder ").removesuffix("h")
    if hours.isdecimal() and action == f"activity ending reminder {hours}h":
        action = f"活动结束提醒（提前{hours}小时）"
    reason = {
        "success": "恢复发送成功",
        "expired": "超过有效期",
        "blocked": "前序消息未送达",
    }.get(change.state)
    if reason is None:
        code = result.error_code if result else None
        reason = {
            "recipient_rejected": "该会话已关闭主动消息接收，停止重试",
            "current_policy_rejected": "当前策略不允许发送",
            "current_business_state_rejected": "业务状态已变更",
            "frozen_media_unavailable": "已保存的媒体不可用",
        }.get(code or "", code or "未提供错误码")
        if result and result.error_message and code != "recipient_rejected":
            reason += "：" + result.error_message
        reason = safe_platform_message(reason, secrets=secrets)
    return action, reason


def _summary(changes: list[DeliveryChange], diagnostics: DiagnosticFormatter) -> str:
    counts = Counter(change.state for change in changes)
    diagnostic = ErrorDiagnostic.background("主动推送恢复", "send")
    lines = [
        "主动推送恢复汇总",
        f"错误编号：{diagnostic.error_id}",
        "；".join(
            f"{_RESULTS.get(key, '未知')}：{count}" for key, count in counts.items()
        ),
    ]
    groups: dict[tuple[str, str, str], list[str]] = {}
    for change in changes:
        action, reason = _change_detail(change)
        label = diagnostics.target_label(change.target)
        identity = change.result.execution_identity if change.result else None
        logger.info(
            "Recovery error_id=%s action=%s target=%s bot=%s state=%s reason=%s",
            diagnostic.error_id,
            action,
            label,
            identity.describe()
            if identity and identity.account_id.isdecimal()
            else "未确定",
            change.state,
            reason,
        )
        groups.setdefault((action, reason, change.state), []).append(
            label.partition("｜账号：")[0]
        )
    for (action, reason, state), labels in groups.items():
        outcome = _RESULTS.get(state, "未知")
        lines.append(
            f"业务：{action}｜原因：{reason}｜处理结果：{outcome}（{len(labels)} 条）"
        )
        if state != "success":
            lines.extend(f"失败目标：{label}" for label in dict.fromkeys(labels))
    text = "\n".join(lines)
    if len(text) > MAX_NOTICE_TEXT:
        suffix = f"\n其余详情见错误编号：{diagnostic.error_id}"
        return text[: MAX_NOTICE_TEXT - len(suffix)].rsplit("\n", 1)[0] + suffix
    return text


@dataclass(slots=True)
class ProactiveRecovery:
    delivery: ProactiveMessageDelivery
    store: DeliveryTaskStore
    spawn: TaskSpawner
    notify: Callable[[str], Awaitable[None]] | None = None
    additional: Callable[[str], Awaitable[None]] | None = None
    validate: Callable[[StoredDelivery], bool] | None = None
    ready: Callable[[StoredDelivery], Awaitable[bool | None]] | None = None
    prepare: Callable[[StoredDelivery], Awaitable[OutboundMessage]] | None = None
    finished: Callable[[StoredDelivery, OutboundMessage, SendResult], None] | None = (
        None
    )
    _wake: asyncio.Event = field(default_factory=asyncio.Event)
    diagnostics: DiagnosticFormatter = field(default_factory=DiagnosticFormatter)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _task: asyncio.Task[None] | None = None
    _additional_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.store.recover()
        self.store.set_waker(self._wake.set)
        if self._task is None:
            self._task = self.spawn(self.run(), name="push.recovery")

    async def stop(self) -> None:
        self.store.set_waker(None)
        tasks = tuple(
            task for task in (self._task, self._additional_task) if task is not None
        )
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = self._additional_task = None

    async def connected(self, account: BotAccountRef) -> None:
        self.store.wake(account.id, platform=account.platform)
        self._wake.set()

    async def run(self) -> None:
        while True:
            try:
                await self.scan()
            except Exception:
                logger.exception("proactive recovery scan failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=30)
                self._wake.clear()
            except TimeoutError:
                pass

    def _allowed(self, task: StoredDelivery) -> bool:
        from ironsbot.services.messaging.proactive_prepare import allowed_request

        return (self.validate is None or self.validate(task)) and allowed_request(
            self.delivery,
            ProactiveDeliveryRequest(
                task.conversation, task.message, task.id, task.intent
            ),
            task.subscription,
        )

    async def scan(self) -> None:
        async with self._lock:
            tasks = self.store.due()
            # Targets progress independently; units within one target stay ordered.
            groups: dict[str, list[StoredDelivery]] = {}
            for task in tasks:
                groups.setdefault(str(task.conversation), []).append(task)
            limit = self.delivery.policy.max_parallel_targets
            semaphore = asyncio.Semaphore(limit) if limit > 0 else None

            async def target_units(units: list[StoredDelivery]) -> None:
                if semaphore is None:
                    await self._send_units(units)
                else:
                    async with semaphore:
                        await self._send_units(units)

            results = await asyncio.gather(
                *(target_units(units) for units in groups.values()),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    logger.warning(
                        "proactive target recovery interrupted: error_type=%s",
                        type(result).__name__,
                    )
            if self.additional is not None and (
                self._additional_task is None or self._additional_task.done()
            ):
                self._additional_task = self.spawn(
                    self._recover_additional(),
                    name="push.bilibili-recovery",
                )
            changes = self.store.changes()
            if changes and self.notify is not None:
                try:
                    await self.notify(_summary(changes, self.diagnostics))
                except Exception:
                    logger.exception("proactive recovery summary failed")

    async def _recover_additional(self) -> None:
        try:
            if self.additional is not None:
                await self.additional("scan")
        except Exception:
            logger.exception("Bilibili background recovery failed")

    async def _send_units(self, tasks: list[StoredDelivery]) -> None:
        for task in tasks:
            if not self.store.account_ready(task.conversation):
                continue
            if not self._allowed(task):
                self.store.skip(task.id, "current_policy_rejected")
                continue
            readiness = await self.ready(task) if self.ready is not None else True
            if readiness is None:
                continue
            if not readiness:
                self.store.skip(task.id, "current_business_state_rejected")
                continue
            message = (
                await self.prepare(task) if self.prepare is not None else task.message
            )
            summary = await self.delivery.send_many(
                (
                    ProactiveDeliveryRequest(
                        task.conversation, message, task.id, task.intent
                    ),
                ),
                action_name=task.action,
                subscription_key=task.subscription,
                max_attempts=1,
            )
            result = dict(summary.results).get(task.conversation)
            if self.finished is not None:
                self.finished(
                    task,
                    message,
                    result
                    or SendResult(
                        delivered=False,
                        error_code="policy_skipped",
                        attempted=False,
                        failure_kind=DeliveryFailureKind.PERMANENT,
                    ),
                )
            if result is not None and result.delivered:
                self.store.wake(
                    task.conversation.account_id or "",
                    platform=task.conversation.platform,
                )
            elif result is not None and result.failure_kind in {
                DeliveryFailureKind.TRANSPORT_UNAVAILABLE,
                DeliveryFailureKind.RETRYABLE,
            }:
                self.store.account_failed(task.conversation)

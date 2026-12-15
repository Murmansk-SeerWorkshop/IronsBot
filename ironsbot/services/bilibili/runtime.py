# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ironsbot.core.time import TZ_CN
from ironsbot.services.bilibili.monitor import run_monitor_check
from ironsbot.services.bilibili.schedule import (
    boost_schedule_entries,
    edit_review_hours,
)
from ironsbot.services.operations.scheduler import JobRegistry

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from typing import Any

    from ironsbot.services.bilibili.monitor import (
        AuthInvalidHandler,
        DynamicPushSender,
        MonitorCheckResult,
    )
    from ironsbot.services.bilibili.service import BilibiliService
    from ironsbot.services.operations.scheduler import Scheduler

logger = logging.getLogger(__name__)
BILIBILI_MONITOR_JOB_PREFIX = "bilibili_monitor_"
BILIBILI_REFRESH_COMPLETED = "✅ 动态刷新完成。"
BILIBILI_REFRESH_BUSY = "⏳ 动态刷新正在进行中，请稍后再试。"
BILIBILI_REFRESH_FAILED = "❌ 动态刷新失败。"


@dataclass(frozen=True, slots=True)
class BilibiliMonitorService:
    service: BilibiliService
    _on_auth_invalid: AuthInvalidHandler
    _send_push: DynamicPushSender
    check_second: int | None = None
    delivery_recovery: Callable[[str], Awaitable[None]] | None = None
    run_live_sockets: Callable[[], Coroutine[Any, Any, None]] | None = None
    _socket_tasks: set[asyncio.Task[None]] = field(
        default_factory=set, init=False, compare=False, repr=False
    )

    async def notify_auth_invalid(self, reason: str) -> None:
        await self._on_auth_invalid(reason)

    async def manual_refresh(self, *, authorized: bool = False) -> str:
        """Only a permission-checked command may request the manual detail policy."""

        if authorized:
            result = await self.check(force=True, manual_refresh=True)
        else:
            result = await self.check(is_startup_check=True, force=True)
        if not result.executed:
            return BILIBILI_REFRESH_BUSY
        if not result.valid_response:
            return BILIBILI_REFRESH_FAILED
        return BILIBILI_REFRESH_COMPLETED

    async def check(
        self,
        *,
        is_startup_check: bool = False,
        force: bool = False,
        manual_refresh: bool = False,
    ) -> MonitorCheckResult:
        result = await run_monitor_check(
            self.service,
            on_auth_invalid=self._on_auth_invalid,
            send_push=self._send_push,
            is_startup_check=is_startup_check,
            force=force,
            manual_refresh=manual_refresh,
            check_second=self.check_second,
        )
        if self.service.live is not None:
            try:
                await self.service.live.tick(
                    shared_due=result.executed,
                    startup=is_startup_check or force,
                )
            except Exception:
                logger.exception("Bilibili live monitoring interrupted")
        return result

    async def review_edits(self) -> None:
        if self.service.edits is not None:
            await self.service.edits.tick(set(), review=True)

    async def register_job(self, scheduler: Scheduler) -> None:
        jobs = JobRegistry(scheduler, prefix=BILIBILI_MONITOR_JOB_PREFIX)
        check_second = (
            self.service.config.polling.check_second
            if self.check_second is None
            else self.check_second
        )
        jobs.add(
            self.check,
            "cron",
            minute="*",
            second=check_second,
            timezone=TZ_CN,
            job_id="auto_check",
        )
        for entry in boost_schedule_entries(self.service.config.polling):
            if entry.second == check_second:
                continue
            jobs.add(
                self.check,
                "cron",
                hour=entry.hour,
                minute=entry.minute,
                second=entry.second,
                timezone=TZ_CN,
                job_id=entry.job_suffix,
            )
        config = self.service.config
        hours = edit_review_hours(config.polling, config.edits)
        if self.service.edits is not None and config.edits.uids and hours:
            jobs.add(
                self.review_edits,
                "cron",
                hour=",".join(map(str, hours)),
                minute=0,
                second=0,
                timezone=TZ_CN,
                job_id="edit_review",
            )
        if self.run_live_sockets is not None and not self._socket_tasks:
            task = self.service.spawn(
                self.run_live_sockets(), name="bilibili.live.sockets"
            )
            self._socket_tasks.add(task)
            task.add_done_callback(self._socket_tasks.discard)

    async def check_on_connect(self, bot_id: str) -> None:
        logger.info("Bilibili monitor saw bot connected: %s", bot_id)
        await asyncio.sleep(2)
        if self.delivery_recovery is not None:
            await self.delivery_recovery(bot_id)
        await self.check(is_startup_check=True)

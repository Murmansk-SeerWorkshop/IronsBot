# SPDX-License-Identifier: MIT
"""Official maintenance windows and same-run shutdown observations."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from ironsbot.services.operations.headless_maintenance import RECOVERY_STABLE
from ironsbot.services.operations.server_status import (
    LOCAL_TZ,
    parse_maintenance_window,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from ironsbot.core.tasks import TaskSpawner
    from ironsbot.services.operations.server_status import (
        MaintenanceWindow,
        ServerNoticeSource,
    )

logger = logging.getLogger(__name__)
PREPARATION = timedelta(minutes=10)


class MaintenanceMonitor:
    def __init__(
        self,
        source: ServerNoticeSource | None,
        now: Callable[[], datetime],
        spawn: TaskSpawner,
        offline: Callable[[], bool] | None = None,
    ) -> None:
        self.source = source
        self.now = now
        self.spawn = spawn
        self._offline = offline
        self._outage: datetime | None = None
        self._completed: datetime | None = None
        self._observed_until: datetime | None = None
        self.window: MaintenanceWindow | None = None
        self.deadline: datetime | None = None
        self.recovered: datetime | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def announced(self, deadline: datetime) -> None:
        if deadline != self.deadline:
            self.deadline = deadline
            self._outage = None
            self._wake.set()

    def observe_pool(
        self, now: datetime | None = None, *, verified: bool = False
    ) -> None:
        now = now or self.now()
        if self.source is not None and not verified:
            if self._offline and self._offline() and self._outage is None:
                self._wake.set()
            return
        if (
            self.deadline
            and self.deadline <= now
            and self.deadline != self._completed
            and self._offline
            and self._offline()
            and self._outage is None
            and (
                self.window.start <= self.deadline <= now < self.window.end
                if self.window
                else self.source is None and now - self.deadline < PREPARATION
            )
        ):
            self._outage = now
            self._observed_until = self.window.end if self.window else None
            logger.info("Observed offline game pool for maintenance: %s", self.deadline)

    def active(self, at: datetime | None = None) -> bool:
        now = at or self.now()
        if self.deadline and now < self.deadline:
            return True
        window = self.window
        return bool(
            window
            and window.start != self.recovered
            and window.start - PREPARATION <= now < window.end
        )

    def stable(self, login: datetime, checked: datetime) -> datetime | None:
        window = self.window
        if (
            window
            and window.start <= login < window.end
            and login + RECOVERY_STABLE <= checked <= self.now()
        ):
            self.recovered = window.start
        if (
            self.deadline
            and self.deadline < login
            and login + RECOVERY_STABLE <= checked <= self.now()
        ):
            self._completed = self.deadline
            if (
                self._outage
                and self._outage < login
                and (
                    self.source is None
                    or (self._observed_until and login < self._observed_until)
                )
            ):
                self._outage = None
                return self.deadline
        return None

    async def refresh(self) -> None:
        if self.source is None:
            return
        try:
            text = await self.source.fetch()
        except Exception as exc:  # noqa: BLE001 - retain the last verified end on transport failure
            logger.warning(
                "Maintenance announcement unavailable: %s", type(exc).__name__
            )
            return
        if not text:
            self.window = None
            return
        window = parse_maintenance_window(text, self.now().astimezone(LOCAL_TZ))
        if window is None:
            logger.warning("No valid maintenance range in official notice")
            return
        if self.window != window:
            logger.info(
                "Official maintenance window: %s to %s", window.start, window.end
            )
            self.window = window
        now = self.now()
        if self.deadline != window.start:
            self._outage = None
            self.deadline = None
        if window.start <= now < window.end:
            self.deadline = window.start
            self._observed_until = window.end
            self.observe_pool(now, verified=True)

    async def _watch(self) -> None:
        while True:
            self._wake.clear()
            await self.refresh()
            delay = 60.0 if self.active() else 300.0
            if self.deadline and self.deadline > self.now():
                delay = min(delay, (self.deadline - self.now()).total_seconds())
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                continue

    def start(self) -> None:
        if self.source is not None and self._task is None:
            self._task = self.spawn(self._watch(), name="headless.maintenance")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

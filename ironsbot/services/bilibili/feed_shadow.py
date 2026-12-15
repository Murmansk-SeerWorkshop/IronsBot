# SPDX-License-Identifier: MIT
"""Only sample the counter; the ordinary feed remains the sole publisher."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .feed_study import STUDY_SECONDS
from .http_stats import BiliRequestOutcome

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ironsbot.core.bilibili import BiliFollowFeedConfig
    from ironsbot.core.tasks import TaskSpawner

    from .service import BiliFeedResponse

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FeedShadow:
    update: Callable[[str, str], Awaitable[BiliFeedResponse]]
    spawn: TaskSpawner
    _scope: str = ""
    _cursor: str = ""
    _next: float = 0
    _stopped: bool = False

    def observe(
        self,
        cookie: str,
        result: BiliFeedResponse,
        sample: dict[str, Any],
        cfg: BiliFollowFeedConfig,
    ) -> None:
        at = sample["at"]
        if self._stopped or at < self._next:
            return
        payload = result.data.get("data") if isinstance(result.data, dict) else None
        cursor = payload.get("update_baseline") if isinstance(payload, dict) else None
        if not isinstance(cursor, str) or not cursor.isdecimal():
            return
        if self._scope and self._scope != sample["scope"]:
            self._stopped = True
            logger.warning("Bili comparison suspended: viewer or roster changed")
            return
        previous = self._cursor
        self._scope = sample["scope"]
        self._cursor = cursor
        self._next = at + cfg.comparison_minutes * 60
        if previous:
            end = sample["start"] + STUDY_SECONDS
            self.spawn(
                self._compare(cookie, previous, cursor, end),
                name="bilibili-feed-counter-comparison",
            )

    async def _compare(self, cookie: str, previous: str, cursor: str, end: int) -> None:
        remaining = end - time.time()
        if remaining <= 0:
            return
        try:
            result = await asyncio.wait_for(self.update(cookie, previous), remaining)
        except Exception as error:  # noqa: BLE001 - a sample cannot interrupt polling
            logger.warning("Bili counter sample failed: %s", type(error).__name__)
            return
        outcome = result.detail_outcome
        if outcome in (
            BiliRequestOutcome.RISK_CONTROL,
            BiliRequestOutcome.AUTH_EXPIRED,
        ):
            self._stopped = True
        payload = result.data.get("data") if isinstance(result.data, dict) else None
        count = (
            payload.get("update_num")
            if outcome is BiliRequestOutcome.SUCCESS and isinstance(payload, dict)
            else None
        )
        logger.info(
            "Bili counter sample outcome=%s count=%s cursor_changed=%s suspended=%s",
            outcome.value if outcome else "unknown",
            count,
            previous != cursor,
            self._stopped,
        )

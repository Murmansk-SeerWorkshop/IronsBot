# SPDX-License-Identifier: MIT
"""Circuit state and bounded recovery probes for asset sources."""

from __future__ import annotations

import asyncio
from contextvars import Context
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ironsbot.core.tasks import TaskSpawner

_FAILURE_THRESHOLD = 3


@dataclass
class _Source:
    failures: int = 0
    delay: int = 0
    retry_at: float = 0
    probing: bool = False


class AssetHealth:
    def __init__(self) -> None:
        self._sources: dict[str, _Source] = {}
        self._lock = Lock()
        self.spawn: TaskSpawner | None = None
        self._checks: dict[str, Callable[[], Awaitable[bool | None]]] = {}
        self._scheduled: set[str] = set()

    def remember(self, label: str, check: Callable[[], Awaitable[bool | None]]) -> None:
        self._checks[label] = check

    async def _recover(self, label: str) -> None:
        try:
            while self.degraded(label):
                source = self._sources[label]
                await asyncio.sleep(max(1, source.retry_at - monotonic()))
                if not self.degraded(label) or not self.begin(label):
                    continue
                success = None
                try:
                    success = await self._checks[label]()
                finally:
                    self.finish(label, success=success)
                if success is None:
                    self._checks.pop(label, None)
                    return
        finally:
            self._scheduled.discard(label)

    def degraded(self, label: str) -> bool:
        with self._lock:
            source = self._sources.get(label)
            return source is not None and source.delay > 0

    def begin(self, label: str) -> bool:
        """Admit normal requests or reserve the one due probe."""
        with self._lock:
            source = self._sources.get(label)
            if not source or not source.delay:
                return True
            if source.probing or monotonic() < source.retry_at:
                return False
            source.probing = True
            return True

    def finish(self, label: str, *, success: bool | None) -> None:
        """True for validated data, False for transient errors, None otherwise."""
        with self._lock:
            if success is True:
                self._sources.pop(label, None)
                return
            source = self._sources.setdefault(label, _Source())
            if success is None:
                source.probing = False
                return
            if source.probing:
                source.probing = False
                source.delay = min(600, source.delay * 2)
            elif source.delay:
                # Late failures from normal requests must not extend cooldown.
                return
            else:
                source.failures += 1
                if source.failures < _FAILURE_THRESHOLD:
                    return
                source.delay = 60
            source.retry_at = monotonic() + source.delay
        if self.spawn and label in self._checks and label not in self._scheduled:
            self._scheduled.add(label)
            # Do not keep the originating render session or its deadlines alive.
            Context().run(self.spawn, self._recover(label), name="asset-recovery")

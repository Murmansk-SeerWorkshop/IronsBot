# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared verified cache for Seer image assets."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ironsbot.services.seer.asset_diagnostics import (
    AssetProgress,
    asset_source,
    asset_stage,
    asset_wait,
    current_asset_progress,
    safe_asset_identity,
    shared_asset_progress,
)
from ironsbot.services.seer.images import (
    ImageKind,
    ImageSourceError,
    ImageSourceStatusError,
)
from ironsbot.services.seer.render_assets import asset_group
from ironsbot.services.seer.render_pipeline import current_render

from .verified_file_cache import VerifiedFileCache

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from ironsbot.config.models.seer import RenderConfig
    from ironsbot.core.tasks import TaskSpawner
    from ironsbot.services.seer.images import (
        AssetFetch,
        PreparedImageRequest,
        SeerImageRequestSource,
        SeerImageSource,
    )


_NEGATIVE_STATUS_CODES = frozenset({404, 410})
_MAX_MISSING_ASSETS = 4096
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SeerAssetStoreLimits:
    memory_max_size_bytes: int
    disk_max_size_bytes: int
    max_network_concurrent: int
    negative_ttl_seconds: float


@dataclass(eq=False, slots=True)
class _Ticket:
    groups: set[object]
    basic: bool
    request: PreparedImageRequest
    ready: asyncio.Future[None] | None = None


class _AssetQueue:
    def __init__(self, limit: int) -> None:
        self._free = limit
        self._pending: OrderedDict[object, dict[_Ticket, None]] = OrderedDict()
        self._last: object | None = None
        self._basic_turn = True

    def join(self, ticket: _Ticket, group: object) -> None:
        if ticket.ready is None:
            ticket.groups.add(group)
        elif not ticket.ready.done():
            ticket.groups.add(group)
            self._pending.setdefault(group, {})[ticket] = None

    def _remove(self, ticket: _Ticket) -> None:
        for group in ticket.groups:
            queue = self._pending[group]
            del queue[ticket]
            if not queue:
                del self._pending[group]

    def _dispatch(self) -> None:
        while self._free and self._pending:
            if self._last in self._pending:
                self._pending.move_to_end(self._last)
            group = next(iter(self._pending))
            tickets = self._pending[group]
            ticket = next(
                (t for t in tickets if t.basic == self._basic_turn), next(iter(tickets))
            )
            self._basic_turn = not ticket.basic
            # A shared flight can win on any render's turn, but only once.
            self._remove(ticket)
            self._last = group
            self._free -= 1
            assert ticket.ready is not None
            ticket.ready.set_result(None)

    @asynccontextmanager
    async def slot(self, ticket: _Ticket) -> AsyncIterator[None]:
        ready = ticket.ready = asyncio.get_running_loop().create_future()
        for group in ticket.groups:
            self._pending.setdefault(group, {})[ticket] = None
        self._dispatch()
        try:
            await asyncio.shield(ready)
            yield
        finally:
            if ready.done():
                self._free += 1
            else:
                self._remove(ticket)
                ready.cancel()
            self._dispatch()


@dataclass(frozen=True, slots=True)
class _SharedAsset:
    task: asyncio.Task[bytes]
    progress: AssetProgress
    ticket: _Ticket


class SeerAssetStore:
    """Cache image fetches with bounded memory, verified disk, and singleflight."""

    def __init__(
        self,
        source: SeerImageRequestSource,
        cache_dir: Path,
        limits: SeerAssetStoreLimits,
        *,
        spawn: TaskSpawner,
    ) -> None:
        self._source = source
        self._spawn = spawn
        self._memory = _MemoryAssetCache(limits.memory_max_size_bytes)
        self._disk = VerifiedFileCache(cache_dir, limits.disk_max_size_bytes)
        self._queue = _AssetQueue(limits.max_network_concurrent)
        self._negative_ttl_seconds = limits.negative_ttl_seconds
        self._negative: OrderedDict[str, float] = OrderedDict()
        self._inflight: dict[str, _SharedAsset] = {}

    async def fetch(
        self,
        kind: ImageKind,
        key: str,
        *,
        fallback: bool = True,
    ) -> bytes:
        return await self._fetch_from(self._source, kind, key, fallback=fallback)

    def bind(self, source: SeerImageRequestSource) -> SeerImageSource:
        """Reuse storage and concurrency limits with an immutable request source."""
        return _BoundAssetSource(self, source)

    async def _fetch_from(
        self,
        source: SeerImageRequestSource,
        kind: ImageKind,
        key: str,
        *,
        fallback: bool,
    ) -> bytes:
        request = source.prepare(kind, key, fallback=fallback)
        started = time.monotonic()
        try:
            if request.resolve:
                request = await request.resolve()
            cache_key = _cache_key(
                "prepared-image-v3-decoded", request.identity, kind, key
            )
            data, route = await self._get_or_fetch(cache_key, request, kind)
        except ImageSourceError:
            if request.fallback is None:
                raise
            return request.fallback()
        if kind in {"pet_body", "pet_head", "mintmark"}:
            render = current_render.get()
            logger.info(
                "Seer asset ready: render=%s kind=%s key=%s source=%s elapsed=%.3fs",
                render.trace_id if render is not None else "-",
                *safe_asset_identity(kind, key),
                route,
                time.monotonic() - started,
            )
        return data

    async def _get_or_fetch(
        self,
        cache_key: str,
        request: PreparedImageRequest,
        kind: ImageKind,
    ) -> tuple[bytes, str]:
        if (asset := self._memory.get(cache_key)) is not None:
            return asset, "memory-cache"
        if self._is_negative(cache_key):
            asset_stage("缺失缓存")
            raise ImageSourceStatusError(404, "cached missing image")
        return await self._await_shared_fetch(cache_key, request, kind)

    async def _await_shared_fetch(
        self,
        cache_key: str,
        request: PreparedImageRequest,
        kind: ImageKind,
    ) -> tuple[bytes, str]:
        flight_policy = request.flight_policy
        flight_key = f"{cache_key}:{flight_policy}" if flight_policy else cache_key
        shared = self._inflight.get(flight_key)
        render = current_render.get()
        group = render.trace_id if render is not None else asset_group.get() or "direct"
        if shared is None:
            ticket = _Ticket({group}, kind in {"element_type", "common"}, request)
            progress = AssetProgress(cache_key[:12])
            token = shared_asset_progress.set(progress)
            waiter_token = asset_wait.set(None)
            try:
                task = self._spawn(
                    self._load_or_fetch(cache_key, ticket),
                    name=f"seer-asset:{cache_key}",
                )
            finally:
                asset_wait.reset(waiter_token)
                shared_asset_progress.reset(token)
            shared = _SharedAsset(task, progress, ticket)
            self._inflight[flight_key] = shared
            task.add_done_callback(lambda done: self._finish_fetch(flight_key, done))
        else:
            self._queue.join(shared.ticket, group)
        if (waiter := asset_wait.get()) is not None:
            waiter.progress = shared.progress
            waiter.task = shared.task
        return await asyncio.shield(shared.task), shared.progress.source

    def _finish_fetch(self, cache_key: str, task: asyncio.Task[bytes]) -> None:
        shared = self._inflight.get(cache_key)
        if shared is not None and shared.task is task:
            self._inflight.pop(cache_key)
        if not task.cancelled():
            task.exception()

    async def _load_or_fetch(
        self,
        cache_key: str,
        ticket: _Ticket,
    ) -> bytes:
        asset_stage("磁盘缓存读取")
        asset = await asyncio.to_thread(self._disk.get, cache_key)
        digest = ticket.request.sha256
        if asset is not None and (
            digest is None or hashlib.sha256(asset).hexdigest() == digest
        ):
            if (progress := current_asset_progress()) is not None:
                progress.source = "disk-cache"
            self._memory.put(cache_key, asset)
            return asset
        return await self._fetch_and_store(cache_key, ticket)

    async def _fetch_and_store(
        self,
        cache_key: str,
        ticket: _Ticket,
    ) -> bytes:
        async def admitted(fetch: AssetFetch) -> bytes:
            asset_stage("下载名额排队")
            async with self._queue.slot(ticket):
                asset_stage("上游请求")
                return await fetch()

        request = ticket.request
        token = asset_source.set("unknown")
        try:
            asset = (
                await request.scheduled(admitted)
                if request.scheduled
                else await admitted(request.fetch)
            )
            if (progress := current_asset_progress()) is not None:
                progress.source = asset_source.get()
        except ImageSourceStatusError as error:
            if (
                error.status_code in _NEGATIVE_STATUS_CODES
                and self._negative_ttl_seconds > 0
            ):
                self._negative[cache_key] = (
                    time.monotonic() + self._negative_ttl_seconds
                )
                self._negative.move_to_end(cache_key)
                if len(self._negative) > _MAX_MISSING_ASSETS:
                    self._negative.popitem(last=False)
            raise
        finally:
            asset_source.reset(token)
        if not asset:
            raise ImageSourceError("图片响应为空")
        self._negative.pop(cache_key, None)
        self._memory.put(cache_key, asset)
        asset_stage("缓存写入")
        try:
            await asyncio.to_thread(self._disk.put, cache_key, asset)
        except BlockingIOError:
            logger.warning(
                "Asset cache writer busy; keeping downloaded image in memory"
            )
        return asset

    def _is_negative(self, cache_key: str) -> bool:
        # A fixed TTL keeps expiry order identical to insertion order.
        now = time.monotonic()
        while self._negative and next(iter(self._negative.values())) <= now:
            self._negative.popitem(last=False)
        return cache_key in self._negative


@dataclass(frozen=True, slots=True)
class _BoundAssetSource:
    store: SeerAssetStore
    source: SeerImageRequestSource

    async def fetch(self, kind: ImageKind, key: str, *, fallback: bool = True) -> bytes:
        return await self.store._fetch_from(self.source, kind, key, fallback=fallback)


class _MemoryAssetCache:
    def __init__(self, max_size_bytes: int) -> None:
        self._max_size_bytes = max_size_bytes
        self._size_bytes = 0
        self._entries: OrderedDict[str, bytes] = OrderedDict()

    def get(self, key: str) -> bytes | None:
        value = self._entries.pop(key, None)
        if value is not None:
            self._entries[key] = value
        return value

    def put(self, key: str, value: bytes) -> None:
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._size_bytes -= len(previous)
        if len(value) > self._max_size_bytes:
            return
        self._entries[key] = value
        self._size_bytes += len(value)
        while self._size_bytes > self._max_size_bytes:
            _key, evicted = self._entries.popitem(last=False)
            self._size_bytes -= len(evicted)


def _cache_key(*parts: str) -> str:
    encoded = "\0".join(parts).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_seer_asset_store(
    source: SeerImageRequestSource,
    cache_dir: Path,
    render_config: RenderConfig,
    *,
    spawn: TaskSpawner,
) -> SeerAssetStore:
    """Build the shared Seer image asset port from application configuration."""
    return SeerAssetStore(
        source,
        cache_dir,
        SeerAssetStoreLimits(
            memory_max_size_bytes=(
                render_config.asset_memory_max_size_mb * 1024 * 1024
            ),
            disk_max_size_bytes=(render_config.asset_cache_max_size_mb * 1024 * 1024),
            max_network_concurrent=render_config.asset_fetch_max_concurrent,
            negative_ttl_seconds=render_config.asset_negative_ttl_seconds,
        ),
        spawn=spawn,
    )

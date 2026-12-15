# SPDX-License-Identifier: MIT
"""Observe revisions before history replacement and project their durable outbox."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from ironsbot.core.time import TZ_CN

from .categories import classify_dynamic
from .detail_coordinator import (
    FEED_SIGNATURE,
    feed_snapshot_matches,
    snapshot_matches_identity,
)
from .parser import dynamic_id, dynamic_suppression_reason, item_author_mid
from .push import build_dynamic_history_snapshot_for_item
from .revisions import (
    REVISION_RETENTION,
    complete_revision,
    delivery_key,
    revision_meta,
    visible_signature,
)
from .schedule import edit_review_hours
from .service import DetailPurpose

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from .dynamic_history import DynamicHistoryRecord
    from .monitor import DynamicPushSender
    from .service import BilibiliService
    from .target_models import BiliPushTargets

_LOGGER = logging.getLogger(__name__)


class RevisionStore(Protocol):
    def sync_uids(self, uids: set[int]) -> None: ...
    def observe(
        self,
        item: dict[str, Any],
        pub_ts: int,
        uid: int,
        *,
        clock: float | None = None,
        baseline_only: bool = False,
    ) -> str | None: ...
    def pending(self, *, clock: float | None = None) -> list[dict[str, Any]]: ...
    def acknowledge(self, key: str) -> None: ...
    def due(
        self,
        excluded: set[str],
        *,
        clock: float | None = None,
        limits: Mapping[int, int] | None = None,
    ) -> list[tuple[str, int]]: ...
    def prune(self, *, clock: float | None = None) -> None: ...


@dataclass(slots=True)
class BiliEditMonitor:
    service: BilibiliService
    store: RevisionStore
    send: DynamicPushSender
    on_auth_invalid: Callable[[str], Awaitable[None]]
    clock: Callable[[], float] = time.time
    _last_review: datetime | None = field(default=None, init=False)
    _budget: asyncio.Semaphore = field(init=False)
    _allowed: set[int] = field(default_factory=set, init=False)
    _flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        self._budget = asyncio.Semaphore(self.service.config.edits.concurrency)
        self.sync_uids()

    def limits(self) -> dict[int, int]:
        return self.service.config.edits.limits_for(
            set(self.service.targets.monitored_uids())
        )

    def sync_uids(self, *, if_changed: bool = False) -> dict[int, int]:
        limits = self.limits()
        allowed = set(limits)
        if if_changed and allowed == self._allowed:
            return limits
        self.store.sync_uids(allowed)
        added = allowed - self._allowed
        self._allowed = allowed
        if not added:
            return limits
        now = self.clock()
        for record in self.service.history.list(
            limit=self.service.config.storage.history_max_items, uids=added
        ):
            if record.uid in added and 0 <= now - record.pub_ts < REVISION_RETENTION:
                self.store.observe(
                    record.item,
                    record.pub_ts,
                    record.uid,
                    clock=now,
                    baseline_only=True,
                )
        return limits

    def eligible(self, uid: int, pub_ts: int) -> bool:
        return uid in self.limits() and 0 <= self.clock() - pub_ts < REVISION_RETENTION

    def observe(self, item: dict[str, Any], pub_ts: int, uid: int) -> None:
        if self.eligible(uid, pub_ts) and item_author_mid(item) == uid:
            self.store.observe(item, pub_ts, uid, clock=self.clock())

    async def _deliver(
        self,
        item: dict[str, Any],
        published: int,
        uid: int,
        targets: BiliPushTargets,
        categories: tuple[str, ...],
    ) -> None:
        await self.send(item, published, uid, targets, categories)

    async def flush(self) -> None:
        async with self._flush_lock:
            for item in self.store.pending(clock=self.clock()):
                key, uid = delivery_key(item), item_author_mid(item)
                published = int(revision_meta(item)["published_at"])
                if not self.eligible(uid, published) or dynamic_suppression_reason(
                    item, self.service.targets.suppress_patterns_for_uid(uid)
                ):
                    self.store.acknowledge(key)
                    continue
                categories = classify_dynamic(
                    item, self.service.targets.category_config_for_uid(uid)
                )
                targets = self.service.targets.push_targets_for_dynamic(
                    uid, categories=categories
                )
                if not targets.has_targets:
                    self.store.acknowledge(key)
                    continue
                if self.service.register_delivery is None:
                    continue
                self.service.register_delivery(
                    item, published, uid, targets, categories
                )
                if not self.service.delivery_in_progress(key):
                    self.service.spawn_delivery(
                        key, self._deliver(item, published, uid, targets, categories)
                    )
                self.store.acknowledge(key)

    async def check_feed_item(
        self,
        record: DynamicHistoryRecord,
        item: dict[str, Any],
        *,
        cookie: str,
        manual_refresh: bool = False,
    ) -> bool:
        """Return False when a required verification failed, not on a policy skip."""
        if not self.eligible(record.uid, record.pub_ts):
            return True
        signature = visible_signature(item)
        if feed_snapshot_matches(record.item, signature, cookie):
            self.service.stats.event("cache_hit")
            return True
        return await self._refresh(
            record,
            purpose=(
                DetailPurpose.MANUAL_REFRESH
                if manual_refresh
                else DetailPurpose.EDIT_CHANGED
            ),
            cookie=cookie,
            signature=signature,
        )

    async def _refresh(
        self,
        record: DynamicHistoryRecord,
        *,
        purpose: DetailPurpose,
        cookie: str | None = None,
        signature: str | None = None,
        auth_failed: asyncio.Event | None = None,
    ) -> bool:
        async with self._budget:
            if (auth_failed is not None and auth_failed.is_set()) or not self.eligible(
                record.uid, record.pub_ts
            ):
                return False
            token = self.service.cookie_store.load() if cookie is None else cookie
            result = await self.service.request_dynamic_detail(
                record.dynamic_id, author_uid=record.uid, cookie=token, purpose=purpose
            )
            if result.reason == "auth_expired":
                if auth_failed is None or not auth_failed.is_set():
                    if auth_failed is not None:
                        auth_failed.set()
                    await self.on_auth_invalid("B站动态编辑复查登录已失效")
                return False
            if result.item is None or not snapshot_matches_identity(result.item, token):
                return False
            return self._save_detail(record, result.item, signature, token)

    def _save_detail(
        self,
        record: DynamicHistoryRecord,
        detail: dict[str, Any],
        signature: str | None,
        cookie: str,
    ) -> bool:
        uid, published = record.uid, record.pub_ts
        if (
            not self.eligible(uid, published)
            or dynamic_id(detail) != record.dynamic_id
            or item_author_mid(detail) != uid
            or not complete_revision(detail)
        ):
            return False
        current = self.service.history.get(record.dynamic_id)
        if (
            current is None
            or current.uid != uid
            or current.pub_ts != published
            or current.item != record.item
        ):
            return False
        # A review can change the detail while the short list preview stays stale.
        # Keep comparing future list previews to the last list, not to this detail.
        feed_signature = (
            signature
            or current.item.get(FEED_SIGNATURE)
            or visible_signature(current.item)
        )
        item = {**detail, FEED_SIGNATURE: feed_signature}
        snapshot = build_dynamic_history_snapshot_for_item(
            item,
            pub_ts=published,
            suppress_patterns=self.service.targets.suppress_patterns_for_uid(uid),
        )
        if snapshot is None:
            return False
        self.observe(item, published, uid)
        self.service.history.save_snapshot(snapshot)
        if current.summary and (
            not snapshot_matches_identity(current.item, cookie)
            or visible_signature(current.item) != visible_signature(item)
        ):
            self.service.history.clear_summary(record.dynamic_id)
        self.service.observe_live_preview(item)
        return True

    async def tick(self, seen: set[str], *, review: bool) -> None:
        if not review:
            await self.flush()
            return
        now = self.clock()
        local = datetime.fromtimestamp(now, TZ_CN)
        slot = local.replace(minute=0, second=0, microsecond=0)
        config = self.service.config
        if (
            local.minute != 0
            or local.hour not in edit_review_hours(config.polling, config.edits)
            or self._last_review == slot
        ):
            return
        self._last_review = slot
        limits = self.sync_uids()
        await self.flush()
        auth_failed = asyncio.Event()

        async def refresh(source_id: str, uid: int) -> None:
            try:
                record = self.service.history.get(source_id)
                if record is not None and record.uid == uid:
                    await self._refresh(
                        record,
                        purpose=DetailPurpose.EDIT_REVIEW,
                        auth_failed=auth_failed,
                    )
            except Exception as error:  # noqa: BLE001 - preserve prior snapshot
                _LOGGER.warning(
                    "Bilibili edit detail unavailable: id=%s error=%s",
                    source_id,
                    type(error).__name__,
                )

        # A list hit is not a verified detail, even at the top of the hour.
        del seen
        due = self.store.due(set(), clock=now, limits=limits)
        await asyncio.gather(*(refresh(key, uid) for key, uid in due if uid in limits))
        await self.flush()
        self.store.prune(clock=now)

# SPDX-License-Identifier: MIT
"""Single-flight dynamic details and in-process Bilibili backoff."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

from .http_stats import BiliRequestOutcome, classify_bili_response
from .hydration import detail_item, display_detail, opus_body_without_media
from .parser import dynamic_id, item_author_mid
from .revisions import complete_revision, visible_signature

if TYPE_CHECKING:
    from collections.abc import Callable

    from ironsbot.core.bilibili import BiliDetailBackoffConfig

    from .service import BilibiliService

logger = logging.getLogger(__name__)
_DETAIL_IDENTITY = "_ironsbot_detail_identity"
FEED_SIGNATURE = "_ironsbot_feed_signature"


class DetailPurpose(Enum):
    FEED = auto()
    HISTORY = auto()
    EDIT_CHANGED = auto()
    EDIT_REVIEW = auto()
    MANUAL_REFRESH = auto()


@dataclass(frozen=True, slots=True)
class DetailResult:
    item: dict[str, Any] | None
    reason: str
    # Old draw feeds can supply their own media; this is never an edit snapshot.
    body_only: tuple[int, str] | None = None
    display_item: dict[str, Any] | None = None


@dataclass(slots=True)
class _Failure:
    count: int
    until: float


@dataclass(slots=True)
class _Identity:
    failures: dict[str, _Failure] = field(default_factory=dict)
    recent: dict[str, float] = field(default_factory=dict)
    server_until: float = 0
    pause_until: float = 0
    probe_key: str | None = None
    manual_keys: set[str] = field(default_factory=set)

    def blocked(
        self, key: str, now: float, purpose: DetailPurpose, *, enabled: bool
    ) -> str | None:
        if self.server_until > now:
            return "retry_after"
        if not enabled:
            return None
        if self.pause_until > now or self.probe_key is not None:
            return "identity_pause"
        failure = self.failures.get(key)
        if (
            failure
            and failure.until > now
            and purpose is not DetailPurpose.MANUAL_REFRESH
        ):
            return "item_cooldown"
        return None

    def reserve(self, key: str, purpose: DetailPurpose, *, enabled: bool) -> None:
        if enabled and self.pause_until:
            self.probe_key = key
        if purpose is DetailPurpose.MANUAL_REFRESH:
            self.manual_keys.add(key)

    def restricted(self, key: str, now: float, config: BiliDetailBackoffConfig) -> None:
        from ironsbot.core.time import TZ_CN

        last = self.failures.get(key)
        count = 1 if last is None else last.count + 1
        if count > len(config.cooldown_seconds):
            tomorrow = datetime.fromtimestamp(now, TZ_CN) + timedelta(days=1)
            until = tomorrow.replace(
                hour=0, minute=0, second=0, microsecond=0
            ).timestamp()
        else:
            until = now + config.cooldown_seconds[count - 1]
        self.failures[key] = _Failure(count, until)
        self.recent = {
            k: ts
            for k, ts in self.recent.items()
            if now - ts < config.identity_window_seconds
        }
        self.recent[key] = now
        if self.probe_key == key:
            self.pause_until = now + config.identity_retry_seconds
        elif len(self.recent) >= config.identity_distinct_limit:
            self.pause_until = max(
                self.pause_until, now + config.identity_pause_seconds
            )

    def interrupted(self, key: str) -> None:
        self.recent.clear()
        if previous := self.failures.get(key):
            # Break the streak, but an unsuccessful manual request must not
            # release the existing automatic cooldown early.
            previous.count = 0

    def finish_probe(
        self, key: str, now: float, config: BiliDetailBackoffConfig
    ) -> None:
        if self.probe_key == key:
            self.probe_key = None
            if self.pause_until and self.pause_until <= now:
                self.pause_until = now + config.identity_retry_seconds


def _identity_key(cookie: str) -> str:
    identity = f"session:{cookie}"
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "DedeUserID" and value.isdecimal():
            identity = f"uid:{value}"
            break
    return hashlib.sha256(f"ironsbot:bili-detail:v1:{identity}".encode()).hexdigest()


def snapshot_matches_identity(item: dict[str, Any], cookie: str) -> bool:
    """Unmarked history cannot establish which login verified the data."""
    return item.get(_DETAIL_IDENTITY) == _identity_key(cookie)


def snapshot_for_identity(item: dict[str, Any], cookie: str) -> dict[str, Any]:
    return {**item, _DETAIL_IDENTITY: _identity_key(cookie)}


def public_detail(item: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v for k, v in item.items() if k not in (_DETAIL_IDENTITY, FEED_SIGNATURE)
    }


def feed_snapshot_matches(
    snapshot: dict[str, Any], signature: str, cookie: str
) -> bool:
    return (
        snapshot_matches_identity(snapshot, cookie)
        and complete_revision(snapshot)
        and (snapshot.get(FEED_SIGNATURE) or visible_signature(snapshot)) == signature
    )


@dataclass(slots=True)
class DetailCoordinator:
    clock: Callable[[], float] = time.time
    _identities: dict[str, _Identity] = field(default_factory=dict, repr=False)
    _tasks: dict[tuple[str, str], asyncio.Task[DetailResult]] = field(
        default_factory=dict, repr=False
    )
    _snapshots: dict[tuple[str, str], dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _previews: dict[tuple[str, str], str] = field(
        default_factory=dict, init=False, repr=False
    )

    def note_preview(self, cookie: str, item: dict[str, Any], *, limit: int) -> None:
        """Retain list evidence for selection without replacing a verified post."""
        key = _identity_key(cookie), dynamic_id(item)
        self._previews.pop(key, None)
        self._previews[key] = visible_signature(item)
        while len(self._previews) > limit:
            self._previews.pop(next(iter(self._previews)))

    def preview_signature(self, cookie: str, key: str) -> str | None:
        return self._previews.get((_identity_key(cookie), key))

    def allow_supplement(self, cookie: str, key: str) -> bool:
        """Recheck an already admitted detail immediately before its next HTTP hop."""
        state = self._identities.get(_identity_key(cookie))
        if state is None:
            return True
        now = self.clock()
        if state.server_until > now or state.pause_until > now:
            return False
        if state.pause_until and state.probe_key != key:
            return False
        failure = state.failures.get(key)
        return failure is None or failure.until <= now or key in state.manual_keys

    def remember(self, cookie: str, item: dict[str, Any], *, limit: int) -> None:
        """Bridge repeated previews before their caller persists the snapshot."""
        cache_key = _identity_key(cookie), dynamic_id(item)
        self._snapshots[cache_key] = item
        while len(self._snapshots) > limit:
            self._snapshots.pop(next(iter(self._snapshots)))

    def snapshot(self, cookie: str, key: str) -> dict[str, Any] | None:
        return self._snapshots.get((_identity_key(cookie), key))

    async def request(
        self,
        service: BilibiliService,
        key: str,
        *,
        author_uid: int,
        cookie: str,
        purpose: DetailPurpose,
    ) -> DetailResult:
        identity = _identity_key(cookie)
        task_key = identity, key
        task = self._tasks.get(task_key)
        if task is None:
            state = self._identities.setdefault(identity, _Identity())
            enabled = service.config.detail_backoff.enabled
            if blocked := state.blocked(key, self.clock(), purpose, enabled=enabled):
                service.stats.event("cooldown")
                return DetailResult(None, blocked)
            # An eager task factory may send its first HTTP hop inside spawn().
            state.reserve(key, purpose, enabled=enabled)
            request = self._run(service, state, key, author_uid, cookie)
            try:
                task = service.spawn(request, name=f"bilibili-dynamic-detail-{key}")
            except BaseException:
                request.close()
                state.manual_keys.discard(key)
                if state.probe_key == key:
                    state.probe_key = None
                raise
            self._tasks[task_key] = task

            def done(completed: asyncio.Task[DetailResult]) -> None:
                if self._tasks.get(task_key) is completed:
                    self._tasks.pop(task_key)
                    state.manual_keys.discard(key)
                    state.finish_probe(key, self.clock(), service.config.detail_backoff)

            if task.done():
                done(task)
            else:
                task.add_done_callback(done)
        else:
            service.stats.event("shared_wait")
        result = await asyncio.shield(task)
        detail = result.item or result.display_item
        if (detail and item_author_mid(detail) != author_uid) or (
            result.body_only and result.body_only[0] != author_uid
        ):
            return DetailResult(None, "author_mismatch")
        return result

    async def _run(
        self,
        service: BilibiliService,
        state: _Identity,
        key: str,
        author_uid: int,
        cookie: str,
    ) -> DetailResult:
        config = service.config.detail_backoff
        try:
            response = await service.fetch_detail(cookie, key)
        except Exception as exc:  # noqa: BLE001 - preserve list/history on transport errors
            state.interrupted(key)
            logger.warning(
                "Bilibili detail failed: id=%s error=%s", key, type(exc).__name__
            )
            return DetailResult(None, BiliRequestOutcome.NETWORK_ERROR.value)
        now = self.clock()
        retry = getattr(response, "retry_after_seconds", None)
        if retry is not None:
            state.server_until = max(state.server_until, now + retry)
        outcome = getattr(response, "detail_outcome", None) or classify_bili_response(
            response.status_code, response.data
        )
        if outcome is BiliRequestOutcome.RISK_CONTROL:
            if config.enabled:
                state.restricted(key, now, config)
            logger.warning(
                "Bilibili detail restricted: id=%s http=%s", key, response.status_code
            )
            return DetailResult(None, outcome.value)
        state.interrupted(key)
        if outcome is not BiliRequestOutcome.SUCCESS:
            return DetailResult(None, outcome.value)
        item = detail_item(response)
        if not item or dynamic_id(item) != key or item_author_mid(item) != author_uid:
            return DetailResult(None, "incomplete")
        if not complete_revision(item):
            display = display_detail(item)
            text = opus_body_without_media(item) if display else None
            return DetailResult(
                None,
                "incomplete",
                (author_uid, text) if text else None,
                display_item=snapshot_for_identity(display, cookie)
                if display
                else None,
            )
        state.failures.pop(key, None)
        self._snapshots.pop((_identity_key(cookie), key), None)
        if state.probe_key == key and state.pause_until <= now:
            state.pause_until = 0
        return DetailResult(snapshot_for_identity(item, cookie), "success")

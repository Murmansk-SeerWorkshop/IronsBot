import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ironsbot.core.time import TZ_CN
from ironsbot.services.bilibili.auth import is_bili_auth_invalid
from ironsbot.services.bilibili.categories import classify_dynamic
from ironsbot.services.bilibili.checkpoints import (
    DynamicItem,
    initialize_missing_checkpoints,
    mark_checkpoint,
)
from ironsbot.services.bilibili.detail_coordinator import (
    FEED_SIGNATURE,
    feed_snapshot_matches,
    snapshot_matches_identity,
)
from ironsbot.services.bilibili.dynamic_history import DynamicHistoryRecord
from ironsbot.services.bilibili.parser import (
    dynamic_id,
    item_author_mid,
    item_author_name,
    target_dynamics_from_response,
)
from ironsbot.services.bilibili.push import (
    DynamicHistorySnapshot,
    build_dynamic_history_snapshot_for_item,
    decide_dynamic_push_after_targets,
    decide_dynamic_push_before_targets,
    mark_history_snapshot_pushed,
)
from ironsbot.services.bilibili.revisions import complete_revision, visible_signature
from ironsbot.services.bilibili.schedule import (
    BoostSlot,
    auto_check_due,
    boost_slots_at,
    boost_slots_due,
    mark_auto_check,
    mark_boost_slots_completed,
)
from ironsbot.services.bilibili.service import (
    BilibiliService,
    BiliFeedResponse,
    DetailPurpose,
)
from ironsbot.services.bilibili.target_models import BiliPushTargets

logger = logging.getLogger(__name__)
HTTP_OK = 200
SEER_OFFICIAL_UID = 1310714247
AuthInvalidHandler = Callable[[str], Awaitable[None]]
DynamicPushSender = Callable[
    [dict[str, Any], int, int, BiliPushTargets, tuple[str, ...]],
    Awaitable[None],
]


@dataclass(frozen=True, slots=True)
class DynamicPushBatch:
    checkpoint_changed: bool
    discovered_new: bool = False
    delivery_tasks: tuple[asyncio.Task[None], ...] = ()
    discovered_uids: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class ClaimedDynamicDelivery:
    item: dict[str, Any]
    pub_ts: int
    author_mid: int
    targets: BiliPushTargets
    categories: tuple[str, ...]
    snapshot: DynamicHistorySnapshot
    history_id: str


def _start_claimed_dynamic(
    service: BilibiliService,
    send_push: DynamicPushSender,
    delivery: ClaimedDynamicDelivery,
) -> asyncio.Task[None]:
    if service.register_delivery is not None:
        try:
            service.register_delivery(
                delivery.item,
                delivery.pub_ts,
                delivery.author_mid,
                delivery.targets,
                delivery.categories,
            )
        except BaseException:
            service.history.release_delivery_claim(delivery.history_id)
            raise
    return service.spawn_delivery(
        delivery.history_id, _deliver_claimed_dynamic(service, send_push, delivery)
    )


async def _deliver_claimed_dynamic(
    service: BilibiliService,
    send_push: DynamicPushSender,
    delivery: ClaimedDynamicDelivery,
) -> None:
    try:
        await send_push(
            delivery.item,
            delivery.pub_ts,
            delivery.author_mid,
            delivery.targets,
            delivery.categories,
        )
    except BaseException:
        service.history.release_delivery_claim(delivery.history_id)
        raise
    service.history.save_snapshot(mark_history_snapshot_pushed(delivery.snapshot))
    service.history.advance_checkpoint(delivery.author_mid, delivery.pub_ts)


@dataclass(frozen=True, slots=True)
class MonitorCheckResult:
    executed: bool = False
    valid_response: bool = False
    discovered_new: bool = False
    discovered_uids: frozenset[int] = frozenset()

    def __bool__(self) -> bool:
        return self.executed


async def _is_valid_dynamic_response(
    feed: BiliFeedResponse,
    on_auth_invalid: AuthInvalidHandler,
) -> bool:
    if is_bili_auth_invalid(feed.status_code, feed.data):
        await on_auth_invalid("自动检查动态时发现 B 站登录失效")
        return False

    if feed.status_code != HTTP_OK:
        logger.warning(
            "Bilibili dynamic API returned HTTP %s",
            feed.status_code,
        )
        return False

    api_code = feed.data.get("code") if isinstance(feed.data, dict) else None
    if api_code != 0:
        logger.warning("Bilibili dynamic API returned code %s", api_code)
        return False
    return True


def _log_non_delivery_decision(
    status: str,
    snapshot: DynamicHistorySnapshot,
) -> None:
    if status == "suppressed":
        logger.info(
            "Bilibili dynamic push suppressed for "
            f"{snapshot.author_name} ({snapshot.author_mid}): "
            f"{snapshot.suppression_reason}"
        )
        return

    logger.info(
        "Bilibili dynamic saved without push target for "
        f"{snapshot.author_name} ({snapshot.author_mid})"
    )


def _observe_dynamic_name(
    service: BilibiliService, item: dict[str, Any], expected_uid: int, pub_ts: int
) -> int:
    uid = item_author_mid(item)
    if uid == expected_uid and pub_ts > 0:
        service.targets.account_names.observe(uid, item_author_name(item), pub_ts)
    return uid


@dataclass(slots=True)
class _FeedPass:
    checkpoints: dict[int, int]
    cookie: str
    manual_refresh: bool
    deferred: set[int] = field(default_factory=set)

    @property
    def purpose(self) -> DetailPurpose:
        return (
            DetailPurpose.MANUAL_REFRESH if self.manual_refresh else DetailPurpose.FEED
        )


async def _pending_detail(
    service: BilibiliService,
    record: DynamicHistoryRecord,
    item: dict[str, Any],
    batch: _FeedPass,
) -> dict[str, Any] | None:
    """A display fallback cannot authorize replacing or delivering a saved post."""
    signature = visible_signature(item)
    if feed_snapshot_matches(record.item, signature, batch.cookie):
        service.stats.event("cache_hit")
        return record.item
    result = await service.request_dynamic_detail(
        record.dynamic_id,
        author_uid=record.uid,
        cookie=batch.cookie,
        purpose=batch.purpose,
    )
    detail = result.item
    if (
        detail is None
        or not snapshot_matches_identity(detail, batch.cookie)
        or not complete_revision(detail)
        or service.history.get(record.dynamic_id) != record
    ):
        # The feed is oldest first. Do not let a newer publication for this UID
        # move its checkpoint past the unverified record in the same batch.
        batch.deferred.add(record.uid)
        return None
    if record.summary and (
        not snapshot_matches_identity(record.item, batch.cookie)
        or visible_signature(detail) != visible_signature(record.item)
    ):
        service.history.clear_summary(record.dynamic_id)
    return {**detail, FEED_SIGNATURE: signature}


async def _poll_item(
    service: BilibiliService,
    item: dict[str, Any],
    pub_ts: int,
    batch: _FeedPass,
) -> dict[str, Any] | None:
    uid = item_author_mid(item)
    if uid in batch.deferred:
        return None
    source_id = dynamic_id(item) or f"{uid}:{pub_ts}"
    record = service.history.get(source_id)
    if record is not None and record.uid != uid:
        return None
    if dynamic_id(item):
        service.details.note_preview(
            batch.cookie, item, limit=service.config.storage.history_max_items
        )
    # An updated list timestamp must never renew a known post's delivery window.
    known = record is not None and (record.pushed or record.pub_ts != pub_ts)
    if pub_ts <= batch.checkpoints.get(uid, 0) or known:
        if record is not None:
            _observe_dynamic_name(service, item, uid, record.pub_ts)
            service.observe_live_preview(item)
            verified = service.edits is None or await service.edits.check_feed_item(
                record, item, cookie=batch.cookie, manual_refresh=batch.manual_refresh
            )
            if record.pushed and verified:
                mark_checkpoint(batch.checkpoints, uid, record.pub_ts)
            elif not verified and record.pub_ts > batch.checkpoints.get(uid, 0):
                batch.deferred.add(uid)
            return None
        if service.edits is None or not service.edits.eligible(uid, pub_ts):
            # Seed history from the list only. No detail or edit request for old
            # posts outside the configured edit scope.
            return item
    if record is not None and complete_revision(record.item):
        return await _pending_detail(service, record, item, batch)
    return await service.resolve_dynamic_item(
        item, cookie=batch.cookie, purpose=batch.purpose
    )


def _save_polled_item(
    service: BilibiliService, item: dict[str, Any], uid: int, pub_ts: int
) -> DynamicHistorySnapshot | None:
    snapshot = build_dynamic_history_snapshot_for_item(
        item,
        pub_ts=pub_ts,
        suppress_patterns=service.targets.suppress_patterns_for_uid(uid),
    )
    if snapshot is not None:
        if service.edits is not None and service.edits.eligible(uid, pub_ts):
            service.observe_edit(item, pub_ts, uid)
        service.history.save_snapshot(snapshot)
    return snapshot


async def _push_new_dynamics(  # noqa: PLR0913 - feed processing boundary
    service: BilibiliService,
    valid_dynamics: list[DynamicItem],
    checkpoints: dict[int, int],
    send_push: DynamicPushSender,
    *,
    cookie: str = "",
    manual_refresh: bool = False,
) -> DynamicPushBatch:
    checkpoint_changed = False
    discovered_new = False
    discovered_uids: set[int] = set()
    delivery_tasks: list[asyncio.Task[None]] = []
    batch = _FeedPass(
        checkpoints, cookie or service.cookie_store.load(), manual_refresh
    )
    for pub_ts, feed_item in valid_dynamics:
        uid = item_author_mid(feed_item)
        last_saved_time = checkpoints.get(uid, 0)
        item = await _poll_item(service, feed_item, pub_ts, batch)
        if item is None:
            checkpoint_changed |= checkpoints.get(uid, 0) > last_saved_time
            continue
        service.observe_live_preview(item)
        author_mid = _observe_dynamic_name(service, item, uid, pub_ts)
        category_config = service.targets.category_config_for_uid(author_mid)
        categories = classify_dynamic(item, category_config)
        snapshot = _save_polled_item(service, item, author_mid, pub_ts)
        if snapshot is None:
            continue

        history_id = dynamic_id(item) or f"{author_mid}:{pub_ts}"
        previous = service.history.get(history_id)
        if previous is not None and previous.pushed:
            checkpoint_changed = (
                mark_checkpoint(checkpoints, author_mid, pub_ts) or checkpoint_changed
            )
            continue
        targets: BiliPushTargets | None = None
        decision = decide_dynamic_push_before_targets(
            pub_ts=pub_ts,
            last_saved_time=last_saved_time,
            suppression_reason=snapshot.suppression_reason,
        )
        if decision is None:
            targets = service.targets.push_targets_for_dynamic(
                author_mid,
                categories=categories,
            )
            decision = decide_dynamic_push_after_targets(
                has_targets=targets.has_targets
            )

        if decision.status == "skip_existing":
            continue

        discovered_new = True
        discovered_uids.add(author_mid)

        if decision.status in {"suppressed", "no_targets"}:
            _log_non_delivery_decision(decision.status, snapshot)
            service.history.save_snapshot(mark_history_snapshot_pushed(snapshot))
            checkpoint_changed = (
                mark_checkpoint(checkpoints, author_mid, pub_ts) or checkpoint_changed
            )
            continue

        if targets is None:
            targets = service.targets.push_targets_for_dynamic(
                author_mid,
                categories=categories,
            )

        if service.delivery_in_progress(
            history_id
        ) or not service.history.try_claim_delivery(history_id):
            continue
        delivery_tasks.append(
            _start_claimed_dynamic(
                service,
                send_push,
                ClaimedDynamicDelivery(
                    item, pub_ts, author_mid, targets, categories, snapshot, history_id
                ),
            )
        )

    return DynamicPushBatch(
        checkpoint_changed,
        discovered_new,
        tuple(delivery_tasks),
        frozenset(discovered_uids),
    )


async def _do_check_logic(
    service: BilibiliService,
    on_auth_invalid: AuthInvalidHandler,
    send_push: DynamicPushSender,
    *,
    regular: bool | None = None,
    manual_refresh: bool = False,
) -> MonitorCheckResult:
    result = MonitorCheckResult(executed=True)
    try:
        cookie = service.cookie_store.load()
        monitored = service.targets.monitored_uids()
        if service.edits is not None:
            service.edits.sync_uids(if_changed=True)
        if regular is not None and service.monitor_feed is not None:
            feed = await service.monitor_feed(
                cookie, uids=set(monitored), regular=regular
            )
        else:
            feed = await service.fetch_feed(cookie)
        if not await _is_valid_dynamic_response(
            feed,
            on_auth_invalid,
        ):
            return result

        result = MonitorCheckResult(executed=True, valid_response=True)

        valid_dynamics = target_dynamics_from_response(
            feed.data,
            monitored,
        )
        if not valid_dynamics:
            if service.edits is not None:
                await service.edits.flush()
            return result

        checkpoints = service.history.get_checkpoints()
        initialized_checkpoints = initialize_missing_checkpoints(
            checkpoints,
            valid_dynamics,
        )
        for checkpoint in initialized_checkpoints:
            logger.info(
                "Bilibili dynamic checkpoint initialized for "
                f"{checkpoint.author_name} "
                f"({checkpoint.author_mid}): {checkpoint.pub_ts}"
            )

        push_batch = await _push_new_dynamics(
            service,
            valid_dynamics,
            checkpoints,
            send_push,
            cookie=cookie,
            manual_refresh=manual_refresh,
        )
        if initialized_checkpoints or push_batch.checkpoint_changed:
            service.history.save_checkpoints(checkpoints)
            logger.info("Bilibili dynamic checkpoints updated")

        if service.edits is not None:
            await service.edits.flush()

        return MonitorCheckResult(
            executed=True,
            valid_response=True,
            discovered_new=push_batch.discovered_new,
            discovered_uids=push_batch.discovered_uids,
        )

    except Exception:
        logger.exception("Bilibili monitor check failed")
        return result


@dataclass(frozen=True, slots=True)
class _Poll:
    at: datetime
    slots: tuple[BoostSlot, ...]
    # None means a startup or forced check, which always uses the original feed.
    regular: bool | None
    manual_refresh: bool = False


def _queue_poll(service: BilibiliService, poll: _Poll) -> None:
    if poll.regular is None:
        return
    state = service.auto_check_state
    state.last_tick_at = poll.at
    if poll.regular and not service.pending_regular_check:
        state.pending_regular_at = poll.at
        service.pending_regular_check = True
    service.pending_boost_slots.update({slot.key: slot for slot in poll.slots})
    service.pending_check = True


def _take_pending(service: BilibiliService) -> _Poll | None:
    if not service.pending_check:
        return None
    state = service.auto_check_state
    slots = boost_slots_due(state, tuple(service.pending_boost_slots.values()))
    regular = service.pending_regular_check
    at = state.pending_regular_at or state.last_tick_at
    state.pending_regular_at = None
    service.pending_check = False
    service.pending_regular_check = False
    service.pending_boost_slots.clear()
    if at is None or not (regular or slots):
        return None
    return _Poll(at, slots, regular)


async def run_monitor_check(  # noqa: PLR0913 - monitor coordination boundary
    service: BilibiliService,
    *,
    on_auth_invalid: AuthInvalidHandler,
    send_push: DynamicPushSender,
    is_startup_check: bool = False,
    force: bool = False,
    manual_refresh: bool = False,
    check_second: int | None = None,
    now: datetime | None = None,
) -> MonitorCheckResult:
    at = (now or datetime.now(timezone.utc)).astimezone(TZ_CN).replace(microsecond=0)
    polling = service.config.polling
    state = service.auto_check_state
    active = boost_slots_at(polling, at)
    slots = boost_slots_due(state, active)
    regular = None
    if not (is_startup_check or force):
        if state.last_tick_at == at:
            return MonitorCheckResult()
        second = polling.check_second if check_second is None else check_second
        regular = (not active or at.second == second) and auto_check_due(
            state, polling, at
        )
        if not (regular or slots):
            return MonitorCheckResult()

    poll: _Poll | None = _Poll(at, slots, regular, force and manual_refresh)
    if service.check_lock.locked():
        _queue_poll(service, poll)
        return MonitorCheckResult()

    async with service.check_lock:
        state.last_tick_at = at
        result = MonitorCheckResult()
        while poll is not None:
            if poll.regular or (poll.regular is None and state.last_checked_at is None):
                mark_auto_check(state, poll.at)
            started = time.monotonic()
            logger.info(
                "Bilibili dynamic check started: boost_slots=%s regular=%s",
                [slot.starts_at.isoformat() for slot in poll.slots],
                poll.regular,
            )
            result = await _do_check_logic(
                service,
                on_auth_invalid,
                send_push,
                regular=poll.regular,
                manual_refresh=poll.manual_refresh,
            )
            logger.info(
                "Bilibili dynamic check finished: valid=%s discovered_uids=%s "
                "elapsed=%.3fs",
                result.valid_response,
                sorted(result.discovered_uids),
                time.monotonic() - started,
            )
            if SEER_OFFICIAL_UID in result.discovered_uids and poll.slots:
                mark_boost_slots_completed(state, poll.slots, poll.at)
            poll = _take_pending(service)
    return result

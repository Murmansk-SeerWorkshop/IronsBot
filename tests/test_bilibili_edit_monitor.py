from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest

from ironsbot.app.lifecycle import TaskOwner
from ironsbot.core.bilibili import (
    BiliConfig,
    BiliEditQuota,
    BiliEditsConfig,
    BiliEditWindow,
)
from ironsbot.core.platform import ConversationRef, Platform
from ironsbot.core.time import TZ_CN
from ironsbot.integrations.storage.bilibili_delivery_ledger import (
    SqliteDynamicDeliveryLedger,
)
from ironsbot.integrations.storage.bilibili_revisions import SqliteBiliRevisionStore
from ironsbot.services.bilibili.detail_coordinator import (
    FEED_SIGNATURE,
    snapshot_matches_identity,
)
from ironsbot.services.bilibili.edit_monitor import BiliEditMonitor
from ironsbot.services.bilibili.monitor import _push_new_dynamics, run_monitor_check
from ironsbot.services.bilibili.parser import dynamic_content
from ironsbot.services.bilibili.push import build_dynamic_history_snapshot_for_item
from ironsbot.services.bilibili.revisions import (
    FIRST_DELIVERY_RETENTION,
    REVISION_RETENTION,
    complete_revision,
    revision_meta,
    visible_signature,
)
from ironsbot.services.bilibili.runtime import BilibiliMonitorService
from ironsbot.services.bilibili.service import BiliFeedResponse, DetailPurpose
from ironsbot.services.bilibili.target_models import BiliPushTargets
from tests.helpers.bilibili import build_test_bilibili_service
from tests.test_bilibili_conversation_queue import drain
from tests.test_bilibili_revisions import UID, item

DETAIL_BUDGET = 10
CONCURRENCY = 2
AUTH_BAD = -101
REVIEW_TIME = int(datetime(2026, 12, 15, 10, tzinfo=TZ_CN).timestamp())
OTHER = UID + 1
OUTSIDE = UID + 2

if TYPE_CHECKING:
    from pathlib import Path

    from ironsbot.services.bilibili.service import BilibiliService


class Targets:
    def monitored_uids(self) -> tuple[int, ...]:
        return (UID,)

    def suppress_patterns_for_uid(self, _uid: int) -> list[str]:
        return []

    def category_config_for_uid(self, _uid: int) -> None:
        return None

    def push_targets_for_dynamic(
        self, _uid: int, *, categories: tuple = ()
    ) -> BiliPushTargets:
        del categories
        return BiliPushTargets(
            [ConversationRef(Platform.ONEBOT, "group", "test-group")], [], [], []
        )


def _edit_service(tmp_path: Path) -> BilibiliService:
    service = build_test_bilibili_service(tmp_path)
    service.config.edits = BiliEditsConfig(uids={UID: BiliEditQuota()})
    service.targets = cast("Any", Targets())
    return service


def _monitored_service(tmp_path: Path) -> BilibiliService:
    config = BiliConfig.model_validate(
        {
            "accounts": {
                "first": {"uid": UID},
                "second": {"uid": OTHER},
                "outside": {"uid": OUTSIDE},
            },
            "push": {"accounts": ["first", "second", "outside"]},
            "edits": {"limit_per_uid": 2, "uids": {UID: {"limit": 1}, OTHER: {}}},
        }
    )
    return build_test_bilibili_service(tmp_path, config=config)


def _post(key: str, uid: int, published: int, text: str = "first") -> dict[str, Any]:
    post = item(text)
    post["id_str"] = key
    post["modules"]["module_author"].update(mid=uid, pub_ts=published)
    return post


def _detail(post: dict[str, Any]) -> BiliFeedResponse:
    return BiliFeedResponse(200, {"code": 0, "data": {"item": post}})


def _preview(key: str, published: int, text: str, *, truncated: bool) -> dict[str, Any]:
    post = _post(key, UID, published)
    post["modules"]["module_dynamic"] = {
        "major": {
            "opus": {
                "pics": [{"url": "https://i0.hdslb.com/old.jpg"}],
                "summary": {"text": text, "has_more": truncated},
            }
        }
    }
    return post


async def _verified_post(
    service: BilibiliService,
    key: str,
    published: int,
    text: str,
    preview: dict[str, Any],
) -> dict[str, Any]:
    service.fetch_detail = AsyncMock(
        return_value=_detail(_post(key, UID, published, text))
    )
    result = await service.request_dynamic_detail(key, author_uid=UID, cookie="")
    assert result.item and snapshot_matches_identity(result.item, "")
    return {**result.item, FEED_SIGNATURE: visible_signature(preview)}


def save(service: Any, data: dict, published: int) -> None:
    snapshot = build_dynamic_history_snapshot_for_item(
        data, pub_ts=published, suppress_patterns=[]
    )
    assert snapshot is not None
    service.history.save_snapshot(snapshot)


@pytest.mark.asyncio
async def test_startup_baseline_and_transactional_outbox_without_history_dependency(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    service = _edit_service(tmp_path)
    owner = TaskOwner()
    service.spawn = owner.create
    save(service, item("already edited before upgrade"), now)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    ledger = SqliteDynamicDeliveryLedger(store.path)
    sent = AsyncMock()

    def register(*args: Any) -> None:
        ledger.prepare(*args)

    service.register_delivery = register
    monitor = BiliEditMonitor(service, store, sent, AsyncMock(), clock=lambda: now)
    assert store.pending(clock=now) == []
    monitor.observe(item("first online baseline"), now, UID)
    assert store.pending(clock=now) == []
    monitor.observe(item("new revision"), now, UID)
    # Projection does not need a still-retained row in the history UI store.
    await monitor.flush()
    await drain(owner)
    assert sent.await_count == 1
    assert store.pending(clock=now) == []
    await monitor.flush()
    assert sent.await_count == 1
    entry = ledger.queue_entry("123456:edit:1")
    assert entry["item"]["id_str"] == "123456"


@pytest.mark.asyncio
async def test_review_budget_concurrency_and_boost_does_not_review(
    tmp_path: Path,
) -> None:
    now = REVIEW_TIME
    service = _edit_service(tmp_path)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    for index in range(15):
        data = item()
        data["id_str"] = str(500 + index)
        save(service, data, now)
    monitor = BiliEditMonitor(
        service, store, AsyncMock(), AsyncMock(), clock=lambda: now
    )
    active = peak = calls = 0

    async def fetch(_cookie: str, source_id: str) -> BiliFeedResponse:
        nonlocal active, peak, calls
        calls += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        data = item()
        data["id_str"] = source_id
        return BiliFeedResponse(200, {"code": 0, "data": {"item": data}})

    service.fetch_detail = fetch
    await monitor.tick(set(), review=False)
    assert calls == 0
    await monitor.tick(set(), review=True)
    assert calls == DETAIL_BUDGET
    assert peak == CONCURRENCY
    await monitor.tick(set(), review=True)
    assert calls == DETAIL_BUDGET


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [AUTH_BAD, 1])
async def test_failed_detail_never_advances_revision(tmp_path: Path, code: int) -> None:
    now = REVIEW_TIME
    service = _edit_service(tmp_path)
    save(service, item(), now)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    notice = AsyncMock()
    monitor = BiliEditMonitor(service, store, AsyncMock(), notice, clock=lambda: now)
    service.fetch_detail = AsyncMock(return_value=BiliFeedResponse(200, {"code": code}))
    await monitor.tick(set(), review=True)
    assert store.pending(clock=now) == []
    assert notice.await_count == (1 if code == AUTH_BAD else 0)


@pytest.mark.asyncio
async def test_restart_after_registration_before_outbox_ack_is_idempotent(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    service = _edit_service(tmp_path)
    owner = TaskOwner()
    service.spawn = owner.create
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    ledger = SqliteDynamicDeliveryLedger(store.path)
    store.observe(item(), now, UID, clock=now)
    store.observe(item("new"), now, UID, clock=now)
    sent = AsyncMock()

    def interrupted(*args: Any) -> None:
        ledger.prepare(*args)
        raise RuntimeError

    service.register_delivery = interrupted
    monitor = BiliEditMonitor(service, store, sent, AsyncMock(), clock=lambda: now)
    with pytest.raises(RuntimeError):
        await monitor.flush()
    assert len(store.pending(clock=now)) == 1
    assert sent.await_count == 0

    def register(*args: Any) -> None:
        ledger.prepare(*args)

    service.register_delivery = register
    restarted = BiliEditMonitor(
        service,
        SqliteBiliRevisionStore(store.path),
        sent,
        AsyncMock(),
        clock=lambda: now,
    )
    await restarted.flush()
    await drain(owner)
    assert store.pending(clock=now) == []
    assert sent.await_count == 1
    assert ledger.queue_entry("123456:edit:1")["item"]["id_str"] == "123456"


@pytest.mark.asyncio
async def test_review_uses_independent_rotating_quotas_and_one_shared_budget(
    tmp_path: Path,
) -> None:
    service = _monitored_service(tmp_path)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    now = REVIEW_TIME - 1
    published = now - 2 * FIRST_DELIVERY_RETENTION
    posts = {
        str(uid * 10 + index): _post(str(uid * 10 + index), uid, published)
        for uid in (UID, OTHER, OUTSIDE)
        for index in range(4)
    }
    for post in posts.values():
        save(service, post, published)
    edits = BiliEditMonitor(service, store, AsyncMock(), AsyncMock(), clock=lambda: now)
    service.edits = edits
    active = peak = 0
    checked: list[str] = []

    async def fetch(_cookie: str, key: str) -> BiliFeedResponse:
        nonlocal active, peak
        checked.append(key)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return _detail(posts[key])

    service.fetch_detail = fetch
    await edits.tick(set(), review=True)
    assert not checked
    now += 1
    await edits.tick(set(posts), review=True)
    assert peak == CONCURRENCY
    assert set(checked) == {str(UID * 10), str(OTHER * 10), str(OTHER * 10 + 1)}
    checked.clear()
    await edits.tick(set(), review=True)
    assert not checked
    now += 3600
    await edits.tick(set(), review=True)
    assert set(checked) == {str(UID * 10 + 1), str(OTHER * 10 + 2), str(OTHER * 10 + 3)}
    assert store.pending(clock=now) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("manual_refresh", [False, True])
async def test_unlisted_old_items_never_request_detail_or_create_an_edit(
    tmp_path: Path,
    *,
    manual_refresh: bool,
) -> None:
    service = _monitored_service(tmp_path)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    published = REVIEW_TIME - 30
    save(service, _post("10", OUTSIDE, published), published)
    unchanged = _post("12", OUTSIDE, published)
    save(service, unchanged, published)
    edits = BiliEditMonitor(
        service, store, AsyncMock(), AsyncMock(), clock=lambda: REVIEW_TIME
    )
    service.edits = edits
    missing = _post("11", OUTSIDE, published)
    del missing["modules"]["module_dynamic"]["desc"]
    changed = _post("10", OUTSIDE, published, "edited")
    fetch = AsyncMock()
    service.fetch_detail = fetch
    batch = await _push_new_dynamics(
        service,
        [(published, changed), (published, missing), (published, unchanged)],
        {OUTSIDE: published},
        AsyncMock(),
        manual_refresh=manual_refresh,
    )
    assert not batch.discovered_new
    edits.observe(changed, published, OUTSIDE)
    await edits.tick(set(), review=True)
    fetch.assert_not_awaited()
    assert not store.due(set(), clock=REVIEW_TIME)
    assert not store.pending(clock=REVIEW_TIME)
    previous = service.history.get("10")
    assert previous and dynamic_content(previous.item) == "first"
    assert service.history.get("11") is not None


@pytest.mark.asyncio
async def test_unchanged_short_feed_does_not_mask_hourly_detail_changes(
    tmp_path: Path,
) -> None:
    service = _monitored_service(tmp_path)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    now = REVIEW_TIME
    published = now - 2 * FIRST_DELIVERY_RETENTION
    short = _post("34", UID, published, "short")
    full = await _verified_post(service, "34", published, "complete", short)
    save(service, full, published)
    store.observe(full, published, UID, clock=now - 1)
    service.history.save_checkpoints({UID: published})
    service.history.save_summary("34", "obsolete", generated_by_ai=False)
    edits = BiliEditMonitor(service, store, AsyncMock(), AsyncMock(), clock=lambda: now)
    service.edits = edits
    feed = BiliFeedResponse(200, {"code": 0, "data": {"items": [short]}})
    service.fetch_feed = AsyncMock(return_value=feed)
    detail = AsyncMock(return_value=_detail(_post("34", UID, published, "edited")))
    service.fetch_detail = detail

    async def poll(*, startup: bool = False) -> None:
        result = await run_monitor_check(
            service,
            on_auth_invalid=AsyncMock(),
            send_push=AsyncMock(),
            now=datetime.fromtimestamp(now, TZ_CN),
            is_startup_check=startup,
        )
        assert result.valid_response and not result.discovered_new

    await poll(startup=True)
    detail.assert_not_awaited()
    await edits.tick({"34"}, review=True)
    now += 5
    await poll()
    now += 15
    await poll()
    now += 40
    await poll()
    now += 245
    await poll()
    detail.assert_awaited_once_with("", "34")
    record = service.history.get("34")
    assert record and dynamic_content(record.item) == "edited"
    assert record.summary == ""
    assert record.pub_ts == published
    assert record.item[FEED_SIGNATURE] == visible_signature(short)


@pytest.mark.asyncio
async def test_changed_list_requires_valid_detail_and_only_authorized_retry(
    tmp_path: Path,
) -> None:
    service = _monitored_service(tmp_path)
    service.config.detail_backoff.enabled = True
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    published = REVIEW_TIME - 1
    original = _post("35", UID, published)
    save(service, original, published)
    store.observe(original, published, UID, clock=published)
    service.history.save_checkpoints({UID: published})
    service.edits = BiliEditMonitor(
        service, store, AsyncMock(), AsyncMock(), clock=lambda: REVIEW_TIME
    )
    monitor = BilibiliMonitorService(service, AsyncMock(), AsyncMock())
    short = _post("35", UID, published, "changed list")
    service.fetch_feed = AsyncMock(
        return_value=BiliFeedResponse(200, {"code": 0, "data": {"items": [short]}})
    )
    detail = AsyncMock(
        side_effect=[
            BiliFeedResponse(200, {"code": -352}),
            _detail(_post("35", UID, published, "verified change")),
        ]
    )
    service.fetch_detail = detail
    await monitor.check(is_startup_check=True)
    await monitor.manual_refresh()
    detail.assert_awaited_once_with("", "35")
    prior = service.history.get("35")
    assert prior and prior.item == original
    assert not store.pending(clock=REVIEW_TIME)
    await monitor.manual_refresh(authorized=True)
    await monitor.check(force=True)
    assert [call.args for call in detail.await_args_list] == [("", "35"), ("", "35")]
    record = service.history.get("35")
    assert record and dynamic_content(record.item) == "verified change"
    assert record.item[FEED_SIGNATURE] == visible_signature(short)


@pytest.mark.asyncio
async def test_remove_then_rejoin_seeds_online_version_without_replaying_old_edits(
    tmp_path: Path,
) -> None:
    service = _monitored_service(tmp_path)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    published = REVIEW_TIME - 60
    service.history.save_checkpoints({UID: published})
    original = _post("36", UID, published)
    save(service, original, published)
    edits = BiliEditMonitor(
        service, store, AsyncMock(), AsyncMock(), clock=lambda: REVIEW_TIME
    )
    service.edits = edits
    edits.observe(original, published, UID)
    edits.observe(_post("36", UID, published, "pending"), published, UID)
    assert len(store.pending(clock=REVIEW_TIME)) == 1

    async def poll(text: str) -> None:
        post = _post("36", UID, published, text)
        service.fetch_feed = AsyncMock(
            return_value=BiliFeedResponse(200, {"code": 0, "data": {"items": [post]}})
        )
        await run_monitor_check(
            service, on_auth_invalid=AsyncMock(), send_push=AsyncMock(), force=True
        )

    fetch = AsyncMock(return_value=_detail(_post("36", UID, published, "rejoined")))
    service.fetch_detail = fetch
    service.config.edits.uids = {}
    await poll("offline")
    fetch.assert_not_awaited()
    assert not store.pending(clock=REVIEW_TIME)
    service.config.edits.uids = {UID: BiliEditQuota()}
    await poll("rejoined")
    fetch.assert_awaited_once_with("", "36")
    assert not store.pending(clock=REVIEW_TIME)
    edits.observe(_post("36", UID, published, "next"), published, UID)
    (event,) = store.pending(clock=REVIEW_TIME)
    assert revision_meta(event)["key"] == "36:edit:2"
    assert dynamic_content(revision_meta(event)["before"]) == "rejoined"


@pytest.mark.asyncio
async def test_custom_window_and_original_publication_cutoff(tmp_path: Path) -> None:
    service = _monitored_service(tmp_path)
    service.config.edits.windows = [BiliEditWindow(start="10:30", end="12:00")]
    now = REVIEW_TIME
    published = now + 3600 - REVISION_RETENTION + 1
    old = _post("37", UID, published)
    save(service, old, published)
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    edits = BiliEditMonitor(service, store, AsyncMock(), AsyncMock(), clock=lambda: now)
    service.edits = edits
    fetch = AsyncMock(return_value=_detail(old))
    service.fetch_detail = fetch
    await edits.tick(set(), review=True)
    fetch.assert_not_awaited()
    now += 3600
    await edits.tick(set(), review=True)
    fetch.assert_awaited_once_with("", "37")
    now += 1
    revised = _post("37", UID, now, "not a new publication")
    batch = await _push_new_dynamics(
        service, [(now, revised)], {UID: published}, AsyncMock()
    )
    assert not batch.discovered_new
    record = service.history.get("37")
    assert record is not None and record.pub_ts == published
    assert dynamic_content(record.item) == "first"
    edits.observe(revised, published, UID)
    assert not store.pending(clock=now)
    fetch.assert_awaited_once_with("", "37")


@pytest.mark.asyncio
@pytest.mark.parametrize("truncated", [True, False])
async def test_changed_pending_post_waits_for_verified_detail_before_advancing(
    tmp_path: Path, *, truncated: bool
) -> None:
    service = _monitored_service(tmp_path)
    published = REVIEW_TIME - 60
    original = await _verified_post(
        service,
        "38",
        published,
        "body1",
        _preview("38", published, "cut1", truncated=True),
    )
    save(service, original, published)
    service.history.save_summary("38", "summary1", generated_by_ai=True)
    prior = service.history.get("38")
    assert prior and complete_revision(prior.item) and not prior.pushed
    service.history.save_checkpoints({UID: published - 1, OTHER: published - 1})
    preview = _preview("38", published, "cut2", truncated=truncated)
    items = [preview, _post("39", UID, published + 1), _post("40", OTHER, published)]
    service.fetch_feed = AsyncMock(
        return_value=BiliFeedResponse(200, {"code": 0, "data": {"items": items}})
    )
    fetch = AsyncMock(
        side_effect=[
            BiliFeedResponse(200, {"code": -352}),
            _detail(_post("38", UID, published, "body2")),
        ]
    )
    service.fetch_detail = fetch
    monitor = BilibiliMonitorService(service, AsyncMock(), AsyncMock())
    first = await monitor.check(force=True)
    assert service.history.get("38") == prior
    assert service.history.get("39") is None
    assert first.discovered_uids == {OTHER}
    assert service.history.get_checkpoints() == {UID: published - 1, OTHER: published}
    fetch.assert_awaited_once_with("", "38")

    second = await monitor.check(force=True)
    assert second.discovered_uids == {UID}
    saved = service.history.get("38")
    assert saved and complete_revision(saved.item) and saved.pushed
    assert dynamic_content(saved.item) == "body2"
    assert saved.item[FEED_SIGNATURE] == visible_signature(preview)
    assert snapshot_matches_identity(saved.item, "")
    assert not saved.summary
    assert service.history.get_checkpoints()[UID] == published + 1
    assert [call.args for call in fetch.await_args_list] == [("", "38"), ("", "38")]


@pytest.mark.asyncio
@pytest.mark.parametrize("pushed", [False, True])
@pytest.mark.parametrize("identity", ["same", "unknown", "different"])
async def test_same_preview_only_reuses_a_complete_current_identity_snapshot(
    tmp_path: Path, identity: str, *, pushed: bool
) -> None:
    service = _monitored_service(tmp_path)
    published = REVIEW_TIME - 1
    preview = _preview("41", published, "short", truncated=True)
    original = await _verified_post(service, "41", published, "body", preview)
    if identity == "unknown":
        original = {
            **_post("41", UID, published, "body"),
            FEED_SIGNATURE: visible_signature(preview),
        }
    snapshot = build_dynamic_history_snapshot_for_item(
        original, pub_ts=published, suppress_patterns=[], pushed=pushed
    )
    assert snapshot is not None
    service.history.save_snapshot(snapshot)
    service.history.save_summary("41", "keep", generated_by_ai=False)
    before = service.history.get("41")
    store = SqliteBiliRevisionStore(tmp_path / "ledger.sqlite")
    service.edits = BiliEditMonitor(
        service, store, AsyncMock(), AsyncMock(), clock=lambda: REVIEW_TIME
    )
    fetch = AsyncMock(return_value=BiliFeedResponse(200, {"code": -352}))
    service.fetch_detail = fetch
    checkpoints = {UID: published - 1}
    token = "synthetic-other" if identity == "different" else ""
    result = await _push_new_dynamics(
        service, [(published, preview)], checkpoints, AsyncMock(), cookie=token
    )
    if identity == "same":
        fetch.assert_not_awaited()
        assert result.checkpoint_changed and checkpoints == {UID: published}
        assert result.discovered_new is not pushed
        saved = service.history.get("41")
        assert saved and saved.item == original and saved.pushed
        assert saved.summary == "keep"
    else:
        fetch.assert_awaited_once_with(token, "41")
        assert not result.checkpoint_changed and not result.discovered_new
        assert checkpoints == {UID: published - 1}
        assert service.history.get("41") == before
        fetch.return_value = _detail(_post("41", UID, published, "body"))
        verified = await _push_new_dynamics(
            service, [(published, preview)], checkpoints, AsyncMock(), cookie=token
        )
        assert verified.checkpoint_changed and checkpoints == {UID: published}
        saved = service.history.get("41")
        assert saved and snapshot_matches_identity(saved.item, token)
        assert not saved.summary
    assert not store.pending(clock=REVIEW_TIME)


@pytest.mark.asyncio
async def test_poll_failure_keeps_new_list_evidence_for_later_history_selection(
    tmp_path: Path,
) -> None:
    service = _monitored_service(tmp_path)
    published = REVIEW_TIME - 1
    first = _preview("42", published, "cut1", truncated=True)
    latest = _preview("42", published, "cut2", truncated=False)
    original = await _verified_post(service, "42", published, "body1", first)
    save(service, original, published)
    service.details.note_preview(
        "", first, limit=service.config.storage.history_max_items
    )
    fetch = AsyncMock(
        side_effect=[
            BiliFeedResponse(200, {"code": -352}),
            _detail(_post("42", UID, published, "body2")),
        ]
    )
    service.fetch_detail = fetch
    checkpoints = {UID: published - 1}
    await _push_new_dynamics(service, [(published, latest)], checkpoints, AsyncMock())
    current = service.history.get("42")
    assert current and current.item == original and not current.pushed
    assert checkpoints == {UID: published - 1}
    selected = await service.resolve_dynamic_item(
        current.item, cookie="", purpose=DetailPurpose.HISTORY
    )
    assert dynamic_content(selected) == "body2"
    assert [call.args for call in fetch.await_args_list] == [("", "42"), ("", "42")]

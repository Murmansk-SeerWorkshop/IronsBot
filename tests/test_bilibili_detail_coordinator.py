# SPDX-License-Identifier: MIT
"""Offline coverage of the detail admission rules with real menu/history storage."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from ironsbot.config.models.features import FeatureConfig
from ironsbot.core.bilibili import BiliConfig
from ironsbot.core.platform import ActorRef, ConversationRef, Platform
from ironsbot.core.time import TZ_CN
from ironsbot.integrations.http.bilibili import (
    DYNAMIC_DETAIL_URL,
    OPUS_DETAIL_URL,
    fetch_bili_dynamic_detail,
)
from ironsbot.services.bilibili.content import DynamicContentCompactor
from ironsbot.services.bilibili.detail_coordinator import (
    FEED_SIGNATURE,
    snapshot_for_identity,
    snapshot_matches_identity,
)
from ironsbot.services.bilibili.http_stats import BiliRequestKind, BiliRequestOutcome
from ironsbot.services.bilibili.parser import dynamic_content, dynamic_image_urls
from ironsbot.services.bilibili.push import build_dynamic_history_snapshot
from ironsbot.services.bilibili.revisions import complete_revision, visible_signature
from ironsbot.services.bilibili.service import BiliFeedResponse, DetailPurpose
from tests.helpers.bilibili import build_test_bilibili_service

if TYPE_CHECKING:
    from pathlib import Path

    from ironsbot.services.bilibili.service import BilibiliService

pytestmark = pytest.mark.asyncio

_UID = 912345678
_START = datetime(2026, 12, 15, 22, tzinfo=TZ_CN).timestamp()
_MIDNIGHT = datetime(2026, 12, 16, tzinfo=TZ_CN).timestamp()
_RISK = BiliFeedResponse(200, {"code": -352})
_MANUAL = DetailPurpose.MANUAL_REFRESH


@dataclass
class _Clock:
    now: float = _START

    def __call__(self) -> float:
        return self.now


def _service(tmp_path: Path, clock: _Clock, **settings: Any) -> BilibiliService:
    config = BiliConfig.model_validate(
        {
            "accounts": {"test": {"uid": _UID}},
            "push": {"accounts": ["test"]},
            "detail_backoff": {"enabled": True, **settings},
        }
    )
    service = build_test_bilibili_service(
        tmp_path,
        config=config,
        feature_config=FeatureConfig(group_policy={"1001": ["bili_query"]}),
    )
    service.details.clock = clock
    return service


def _item(
    key: str = "1", text: str = "complete", *, truncated: bool = False, uid: int = _UID
) -> dict[str, Any]:
    return {
        "id_str": key,
        "modules": {
            "module_author": {"mid": uid, "pub_ts": int(_START), "name": "test"},
            "module_dynamic": {
                "major": {
                    "opus": {
                        "summary": {"text": text, "has_more": truncated},
                        "pics": [],
                    }
                }
            },
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", [DetailPurpose.FEED, _MANUAL])
@pytest.mark.parametrize("draw", [True, False])
async def test_feed_retains_images_when_detail_has_only_text(
    tmp_path: Path, purpose: DetailPurpose, *, draw: bool
) -> None:
    service = _service(tmp_path, _Clock())
    source = _item(text="cut", truncated=True)
    image = "https://example.com/1.jpg"
    pictures = [{"url": image, "width": 500}]
    source["modules"]["module_dynamic"]["major"]["opus"]["pics"] = pictures
    if draw:
        source["modules"]["module_dynamic"]["major"] = {
            "draw": {"items": [{"src": image, "width": 500}]}
        }
    detail = _item(text="complete body")
    del detail["modules"]["module_dynamic"]["major"]["opus"]["pics"]
    service.fetch_detail = AsyncMock(return_value=_detail(detail))
    result = await service.resolve_dynamic_item(source, purpose=purpose)
    assert dynamic_content(result) == "complete body"
    major = result["modules"]["module_dynamic"]["major"]
    if draw:
        assert major["draw"]["items"] == [{"src": image, "width": 500}]
    else:
        assert major["opus"]["pics"] == pictures
    assert dynamic_image_urls(result) == [image]
    assert not complete_revision(result)


def _detail(item: dict[str, Any]) -> BiliFeedResponse:
    return BiliFeedResponse(200, {"code": 0, "data": {"item": item}})


async def _menu(service: BilibiliService, item: dict[str, Any] | None) -> str:
    service.fetch_feed = AsyncMock(
        return_value=BiliFeedResponse(
            200, {"code": 0, "data": {"items": [item] if item else []}}
        )
    )
    result = await service.query_dynamic_menu(
        actor=ActorRef(Platform.ONEBOT, "2001"),
        conversation=ConversationRef(Platform.ONEBOT, "group", "1001"),
    )
    assert result.dynamic_ids == ("1",)
    return result.prompt


def _save(service: BilibiliService, item: dict[str, Any]) -> None:
    service.history.save_snapshot(
        build_dynamic_history_snapshot(item, pub_ts=int(_START), author_mid=_UID)
    )
    service.history.save_summary("1", "stale summary", generated_by_ai=False)


@pytest.mark.parametrize("legacy", [False, True])
async def test_unknown_or_other_login_cannot_reuse_persistent_snapshot(
    tmp_path: Path, *, legacy: bool
) -> None:
    service = _service(tmp_path, _Clock())
    a = "DedeUserID=8642075319; fake=first"
    b = "DedeUserID=8642075320; fake=second"
    source = _item(text="cut", truncated=True)
    original = _item(text="login A only")
    fetch = AsyncMock(return_value=_detail(original))
    service.fetch_detail = fetch
    resolved = await service.resolve_dynamic_item(source, cookie=a)
    fetch.assert_awaited_once_with(a, "1")
    assert visible_signature(resolved) == visible_signature(original)
    _save(service, original if legacy else resolved)
    record = service.history.get("1")
    assert record and dynamic_content(record.item) == "login A only"
    stored = json.dumps(record.item)
    assert "8642075319" not in stored and "fake" not in stored

    other = _service(tmp_path, _Clock())
    other.cookie_store.save(b)
    other_fetch = AsyncMock(side_effect=[_RISK, _detail(_item(text="login B only"))])
    other.fetch_detail = other_fetch
    assert "login A only" not in await _menu(other, None)
    assert "login A only" not in await _menu(other, source)
    failed = await other.prepare_dynamic_detail(record)
    assert failed.item == {"id_str": "1"}
    assert failed.content_override and "stale summary" not in failed.content_override
    assert other.history.get("1") == record
    assert not dynamic_content(await other.resolve_dynamic_item(source))
    other_fetch.assert_awaited_once_with(b, "1")
    clock = _Clock(_START + other.config.detail_backoff.cooldown_seconds[0])
    other.details.clock = clock
    assert (await other.prepare_dynamic_detail(record)).item == _item(
        text="login B only"
    )
    current = other.history.get("1")
    assert current and not current.summary and not current.pushed
    assert snapshot_matches_identity(current.item, b)
    assert not snapshot_matches_identity(current.item, a)
    assert (await other.prepare_dynamic_detail(record)).item == _item(
        text="login B only"
    )
    assert [call.args for call in other_fetch.await_args_list] == [(b, "1"), (b, "1")]


@pytest.mark.parametrize("truncated", [False, True])
async def test_changed_menu_requires_detail_before_replacing_complete_history(
    tmp_path: Path, *, truncated: bool
) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock)
    fetch = AsyncMock(
        side_effect=[_detail(_item(text="body1")), _RISK, _detail(_item(text="body2"))]
    )
    service.fetch_detail = fetch
    first = await service.resolve_dynamic_item(_item(text="cut1", truncated=True))
    _save(service, first)
    record = service.history.get("1")
    assert record
    changed = _item(text="cut2", truncated=truncated)
    assert "cut2" in await _menu(service, changed)
    fetch.assert_awaited_once()
    failure = await service.prepare_dynamic_detail(record)
    assert not dynamic_content(failure.item)
    assert failure.content_override and "stale summary" not in failure.content_override
    assert service.history.get("1") == record
    assert not dynamic_content(await service.resolve_dynamic_item(changed))
    assert [call.args for call in fetch.await_args_list] == [("", "1")] * 2
    clock.now += service.config.detail_backoff.cooldown_seconds[0]
    detail = await service.prepare_dynamic_detail(record)
    assert detail.item == _item(text="body2") and not detail.content_override
    after = service.history.get("1")
    assert after and after.item[FEED_SIGNATURE] == visible_signature(changed)
    assert not after.summary and not after.pushed
    await _menu(service, changed)
    assert (await service.prepare_dynamic_detail(record)).item == detail.item
    assert await service.resolve_dynamic_item(changed) == after.item
    assert [call.args for call in fetch.await_args_list] == [("", "1")] * 3


@pytest.mark.parametrize("truncated", [False, True])
async def test_changed_feed_refreshes_cache_even_without_has_more(
    tmp_path: Path, *, truncated: bool
) -> None:
    service = _service(tmp_path, _Clock())
    fetch = AsyncMock(
        side_effect=[_detail(_item(text="body1")), _detail(_item(text="body2"))]
    )
    service.fetch_detail = fetch
    first = await service.resolve_dynamic_item(
        _item(text="cut1", truncated=True), cookie="A"
    )
    _save(service, first)
    changed = _item(text="cut2", truncated=truncated)
    expected = await service.resolve_dynamic_item(changed, cookie="A")
    assert dynamic_content(expected) == "body2"
    assert await service.resolve_dynamic_item(changed, cookie="A") == expected
    assert [call.args for call in fetch.await_args_list] == [("A", "1")] * 2


@pytest.mark.parametrize("change", ["none", "login", "preview"])
async def test_shared_history_selection_cannot_commit_after_context_changed(
    tmp_path: Path, change: str
) -> None:
    service = _service(tmp_path, _Clock())
    _save(service, snapshot_for_identity(_item(text="original"), ""))
    record = service.history.get("1")
    assert record
    await _menu(service, _item(text="new preview", truncated=True))
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(_cookie: str, _key: str) -> BiliFeedResponse:
        entered.set()
        await release.wait()
        return _detail(_item(text="fresh"))

    service.fetch_detail = mocked = AsyncMock(side_effect=fetch)
    selections = [
        asyncio.create_task(service.prepare_dynamic_detail(record)) for _ in range(2)
    ]
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        if change == "login":
            service.cookie_store.save("DedeUserID=654321")
        elif change == "preview":
            await _menu(service, _item(text="newer preview"))
    finally:
        release.set()
    results = await asyncio.gather(*selections)
    mocked.assert_awaited_once_with("", "1")
    saved = service.history.get("1")
    if change == "none":
        assert all(result.item == _item(text="fresh") for result in results)
        assert saved and dynamic_content(saved.item) == "fresh" and not saved.summary
    else:
        assert all(result.item == {"id_str": "1"} for result in results)
        assert saved == record


async def test_fresh_detail_under_other_login_is_not_borrowed_from_sqlite(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path, _Clock())
    preview = _item(text="same cut", truncated=True)
    service.fetch_detail = mocked = AsyncMock(
        side_effect=[_detail(_item(text="body1")), _detail(_item(text="body2"))]
    )
    _save(service, await service.resolve_dynamic_item(preview, cookie="A"))
    second = await service.resolve_dynamic_item(preview, cookie="B")
    assert second == snapshot_for_identity(
        {**_item(text="body2"), FEED_SIGNATURE: visible_signature(preview)}, "B"
    )
    assert await service.resolve_dynamic_item(preview, cookie="B") == second
    assert [call.args for call in mocked.await_args_list] == [("A", "1"), ("B", "1")]


async def test_authorized_summary_reuse_hides_private_snapshot_metadata(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path, _Clock())
    service.cookie_store.save("DedeUserID=456123789; fake=marker")
    item = _item(text="完整正文" * 20)
    service.fetch_detail = fetch = AsyncMock(return_value=_detail(item))
    await _menu(service, _item(text="short", truncated=True))
    record = service.history.get("1")
    assert record is not None
    summarize = AsyncMock(return_value="摘要正文")
    service.content_compactor = DynamicContentCompactor(
        summarizer=summarize, content_max_chars=10, summary_max_chars=20, use_ai=True
    )
    first = await service.prepare_dynamic_detail(record)
    second = await service.prepare_dynamic_detail(record)
    assert first == second
    assert (
        first.item == item
        and first.content_override == "本条动态文本过长，AI总结如下：\n摘要正文"
    )
    summarize.assert_awaited_once_with(dynamic_content(item), max_chars=20)
    fetch.assert_awaited_once()
    saved = service.history.get("1")
    assert saved and saved.summary_generated_by_ai
    assert visible_signature(saved.item) == visible_signature(item)


async def test_item_cooldown_midnight_then_success_resets(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock)
    fetch = AsyncMock(
        side_effect=[_RISK, _RISK, _RISK, _detail(_item()), _RISK, _detail(_item())]
    )
    service.fetch_detail = fetch
    config = service.config.detail_backoff
    for seconds in config.cooldown_seconds:
        assert (
            await service.request_dynamic_detail("1", author_uid=_UID)
        ).reason == "risk_control"
        clock.now += seconds - 1
        for purpose in (
            DetailPurpose.FEED,
            DetailPurpose.HISTORY,
            DetailPurpose.EDIT_CHANGED,
            DetailPurpose.EDIT_REVIEW,
        ):
            result = await service.request_dynamic_detail(
                "1", author_uid=_UID, purpose=purpose
            )
            assert result.reason == "item_cooldown"
        clock.now += 1
    assert (
        await service.request_dynamic_detail("1", author_uid=_UID)
    ).reason == "risk_control"
    clock.now = _MIDNIGHT - 1
    assert (
        await service.request_dynamic_detail("1", author_uid=_UID)
    ).reason == "item_cooldown"
    clock.now += 1
    assert fetch.await_count == len(config.cooldown_seconds) + 1
    assert (
        await service.request_dynamic_detail("1", author_uid=_UID)
    ).item == snapshot_for_identity(_item(), "")
    assert (
        await service.request_dynamic_detail("1", author_uid=_UID)
    ).reason == "risk_control"
    clock.now += config.cooldown_seconds[0]
    assert (
        await service.request_dynamic_detail("1", author_uid=_UID)
    ).item == snapshot_for_identity(_item(), "")


async def test_manual_is_single_flight_and_never_overrides_identity(
    tmp_path: Path,
) -> None:
    clock = _Clock(_MIDNIGHT - 10)
    service = _service(tmp_path, clock)
    fetch = AsyncMock(return_value=_RISK)
    service.fetch_detail = fetch
    request = service.request_dynamic_detail
    await request("1", author_uid=_UID)
    await asyncio.gather(
        *(request("1", author_uid=_UID, purpose=_MANUAL) for _ in range(4))
    )
    assert [entry.args[1] for entry in fetch.await_args_list] == ["1", "1"]
    await request("1", author_uid=_UID, purpose=_MANUAL)
    await request("2", author_uid=_UID)
    await request("3", author_uid=_UID)
    clock.now = _MIDNIGHT
    for purpose in (_MANUAL, DetailPurpose.EDIT_REVIEW):
        assert (
            await request("1", author_uid=_UID, purpose=purpose)
        ).reason == "identity_pause"
    assert [entry.args[1] for entry in fetch.await_args_list] == [
        "1",
        "1",
        "1",
        "2",
        "3",
    ]
    assert "共享等待 3" in service.stats.format_status()


async def test_identity_probe_and_retry(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock)
    request = service.request_dynamic_detail
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_probe(_cookie: str, key: str) -> BiliFeedResponse:
        if key == "4":
            entered.set()
            await release.wait()
        return _RISK

    service.fetch_detail = blocked_probe
    for key in ("1", "2", "3"):
        await request(key, author_uid=_UID)
    assert not service.details.allow_supplement("", "4")
    clock.now += service.config.detail_backoff.identity_pause_seconds
    assert not service.details.allow_supplement("", "4")
    probe = asyncio.create_task(request("4", author_uid=_UID))
    await asyncio.wait_for(entered.wait(), timeout=2)
    try:
        assert service.details.allow_supplement("", "4")
        assert not service.details.allow_supplement("", "5")
        assert (
            await request("5", author_uid=_UID, purpose=_MANUAL)
        ).reason == "identity_pause"
        duplicate = asyncio.create_task(request("4", author_uid=_UID))
        await asyncio.sleep(0)
    finally:
        release.set()
    assert (await probe).reason == (await duplicate).reason == "risk_control"
    assert not service.details.allow_supplement("", "4")
    clock.now += service.config.detail_backoff.identity_retry_seconds - 1
    assert (await request("5", author_uid=_UID)).reason == "identity_pause"
    clock.now += 1
    service.fetch_detail = AsyncMock(
        side_effect=[_detail(_item("5")), _detail(_item("6"))]
    )
    for key in ("5", "6"):
        assert (await request(key, author_uid=_UID)).item == snapshot_for_identity(
            _item(key), ""
        )
    assert service.details.allow_supplement("", "6")


async def test_manual_permission_ends_with_request(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    allowed: list[bool] = []

    async def restricted(cookie: str, key: str) -> BiliFeedResponse:
        allowed.append(service.details.allow_supplement(cookie, key))
        return _RISK

    service.fetch_detail = restricted
    request = service.request_dynamic_detail
    assert (await request("1", author_uid=_UID)).reason == "risk_control"
    assert not service.details.allow_supplement("", "1")
    assert (
        await request("1", author_uid=_UID, purpose=_MANUAL)
    ).reason == "risk_control"
    assert not service.details.allow_supplement("", "1")
    assert allowed == [True, True]


async def test_failed_spawn_rolls_back_permit_before_next_check(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    service.fetch_detail = fetch = AsyncMock(return_value=_RISK)
    request = service.request_dynamic_detail
    await request("1", author_uid=_UID)

    def fail_spawn(_coroutine: object, *, name: str) -> asyncio.Task[Any]:
        assert name == "bilibili-dynamic-detail-1"
        assert service.details.allow_supplement("", "1")
        message = "test spawn failure"
        raise RuntimeError(message)

    original = service.spawn
    service.spawn = fail_spawn
    with pytest.raises(RuntimeError, match="test spawn failure"):
        await request("1", author_uid=_UID, purpose=_MANUAL)
    service.spawn = original
    assert not service.details.allow_supplement("", "1")
    assert (await request("1", author_uid=_UID)).reason == "item_cooldown"
    fetch.assert_awaited_once()


@pytest.mark.parametrize("redirect", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_retry_after_stops_inflight_detail_before_every_next_http_hop(
    tmp_path: Path, *, redirect: bool, enabled: bool
) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock, enabled=enabled)
    entered, release = asyncio.Event(), asyncio.Event()
    paths: list[tuple[str, str]] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        key = request.url.params.get("id", "")
        paths.append((str(request.url).split("?", 1)[0], key))
        if key == "2":
            return httpx.Response(
                429, headers={"Retry-After": "120"}, json={"code": -352}
            )
        entered.set()
        await release.wait()
        if redirect:
            return httpx.Response(302, headers={"Location": "/redirected"})
        return httpx.Response(200, json=_detail(_item(truncated=True)).data)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), trust_env=False
    ) as client:

        async def fetch(cookie: str, key: str) -> BiliFeedResponse:
            return await fetch_bili_dynamic_detail(
                client,
                cookie,
                key,
                stats=service.stats,
                allow_supplement=service.details.allow_supplement,
            )

        service.fetch_detail = fetch
        request = service.request_dynamic_detail
        first = asyncio.create_task(request("1", author_uid=_UID, purpose=_MANUAL))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert (await request("2", author_uid=_UID)).reason == "risk_control"
            assert (
                await request("3", author_uid=_UID, purpose=_MANUAL)
            ).reason == "retry_after"
            assert not service.details.allow_supplement("", "1")
            assert service.details.allow_supplement("another", "1")
        finally:
            release.set()
        assert (await first).item is None
    assert paths == [(DYNAMIC_DETAIL_URL, "1"), (DYNAMIC_DETAIL_URL, "2")]
    assert sum(service.stats.snapshot()[BiliRequestKind.DETAIL].values()) == len(paths)
    clock.now += 120
    assert service.details.allow_supplement("", "1")


async def test_identity_key_window_and_restart(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock)
    fetch = AsyncMock(return_value=_RISK)
    service.fetch_detail = fetch
    request = service.request_dynamic_detail
    first = "DedeUserID=17; other=a"
    second = "other=b; DedeUserID=17"
    await request("1", author_uid=_UID, cookie=first)
    assert (
        await request("1", author_uid=_UID, cookie=second)
    ).reason == "item_cooldown"
    assert (
        await request("1", author_uid=_UID, cookie="DedeUserID=18")
    ).reason == "risk_control"
    clock.now += service.config.detail_backoff.identity_window_seconds + 1
    for key in ("2", "3", "4"):
        assert (
            await request(key, author_uid=_UID, cookie=second)
        ).reason == "risk_control"
    assert (
        await request("5", author_uid=_UID, cookie=first)
    ).reason == "identity_pause"
    restarted = _service(tmp_path, clock)
    restarted.fetch_detail = fetch
    assert (
        await restarted.request_dynamic_detail("4", author_uid=_UID, cookie=first)
    ).reason == "risk_control"


@pytest.mark.parametrize("enabled", [False, True])
async def test_server_delay_always_applies(tmp_path: Path, *, enabled: bool) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock, enabled=enabled)
    fetch = AsyncMock(
        side_effect=[
            BiliFeedResponse(429, {}, retry_after_seconds=90),
            _detail(_item()),
        ]
    )
    service.fetch_detail = fetch
    request = service.request_dynamic_detail
    await request("1", author_uid=_UID)
    clock.now += 89
    assert (
        await request("2", author_uid=_UID, purpose=_MANUAL)
    ).reason == "retry_after"
    clock.now += 1
    assert (
        await request("1", author_uid=_UID, purpose=_MANUAL)
    ).item == snapshot_for_identity(_item(), "")
    assert [entry.args[1] for entry in fetch.await_args_list] == ["1", "1"]
    assert not service.stats.snapshot()[BiliRequestKind.DETAIL]


async def test_default_local_backoff_disabled(tmp_path: Path) -> None:
    service = build_test_bilibili_service(tmp_path)
    service.fetch_detail = AsyncMock(return_value=_RISK)
    for key in ("1", "1", "2", "3", "4"):
        result = await service.request_dynamic_detail(key, author_uid=_UID)
        assert result.reason == "risk_control"


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (BiliFeedResponse(200, {"code": -101}), "auth_expired"),
        (BiliFeedResponse(404, {}), "unavailable"),
        (TimeoutError(), "network_error"),
        (BiliFeedResponse(200, {"code": 0, "data": {}}), "incomplete"),
        (_detail(_item("other")), "incomplete"),
        (_detail(_item(uid=10)), "incomplete"),
        (_detail(_item(truncated=True)), "incomplete"),
    ],
)
async def test_non_risk_breaks_account_streak(
    tmp_path: Path, response: object, reason: str
) -> None:
    service = _service(tmp_path, _Clock(), identity_distinct_limit=2)
    service.fetch_detail = AsyncMock(
        side_effect=[_RISK, response, _RISK, _detail(_item("4"))]
    )
    request = service.request_dynamic_detail
    await request("2", author_uid=_UID)
    result = await request("1", author_uid=_UID)
    assert result.item is None and result.reason == reason
    await request("3", author_uid=_UID)
    assert (await request("4", author_uid=_UID)).item == snapshot_for_identity(
        _item("4"), ""
    )


async def test_nested_risk_precedes_ok_outer_response(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    service.fetch_detail = AsyncMock(
        return_value=BiliFeedResponse(
            200, _detail(_item()).data, BiliRequestOutcome.RISK_CONTROL
        )
    )
    result = await service.request_dynamic_detail("1", author_uid=_UID)
    assert result.item is None and result.reason == "risk_control"
    assert (
        await service.request_dynamic_detail("1", author_uid=_UID)
    ).reason == "item_cooldown"


async def test_cancelled_waiter_preserves_shared_request(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wait(_cookie: str, key: str) -> BiliFeedResponse:
        entered.set()
        await release.wait()
        return _detail(_item(key))

    fetch = AsyncMock(side_effect=wait)
    service.fetch_detail = fetch
    source = _item(text="cut", truncated=True)
    first = asyncio.create_task(service.resolve_dynamic_item(source))
    await asyncio.wait_for(entered.wait(), timeout=2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(service.request_dynamic_detail("1", author_uid=_UID))
    await asyncio.sleep(0)
    release.set()
    assert (await second).item == snapshot_for_identity(_item(), "")
    fetch.assert_awaited_once()
    fetch.reset_mock()
    assert (
        await service.request_dynamic_detail("1", author_uid=_UID)
    ).item == snapshot_for_identity(_item(), "")
    fetch.assert_awaited_once()


async def test_verified_snapshot_reused_across_restarts_not_edit_checks(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock)
    source = _item(text="cut", truncated=True)
    service.fetch_detail = AsyncMock(return_value=_detail(_item()))
    resolved = await service.resolve_dynamic_item(source)
    service.history.save_snapshot(
        build_dynamic_history_snapshot(
            resolved, pub_ts=int(_START), author_mid=_UID, pushed=True
        )
    )
    restarted = _service(tmp_path, clock)
    fetch = AsyncMock(return_value=_detail(_item(text="edited")))
    restarted.fetch_detail = fetch
    await _menu(restarted, source)
    record = restarted.history.get("1")
    assert record and record.pushed and record.item == resolved
    assert (await restarted.prepare_dynamic_detail(record)).item == _item()
    assert await restarted.resolve_dynamic_item(source) == resolved
    fetch.assert_not_awaited()
    purposes = (DetailPurpose.EDIT_CHANGED, DetailPurpose.EDIT_REVIEW)
    for purpose in purposes:
        observed = await restarted.request_dynamic_detail(
            "1", author_uid=_UID, purpose=purpose
        )
        assert observed.item == snapshot_for_identity(_item(text="edited"), "")
    assert fetch.await_count == len(purposes)


@pytest.mark.parametrize("changed", [False, True])
async def test_display_body_without_committing_missing_media(
    tmp_path: Path, *, changed: bool
) -> None:
    service = _service(tmp_path, _Clock())
    await _menu(service, _item(text="preview", truncated=True))
    record = service.history.get("1")
    assert record
    detail = _item(text="完整正文" * 20)
    del detail["modules"]["module_dynamic"]["major"]["opus"]["pics"]
    service.fetch_detail = AsyncMock(return_value=_detail(detail))

    async def summarize(text: str, *, max_chars: int) -> str:
        assert text == "完整正文" * 20
        assert len("真实正文摘要") <= max_chars
        if changed:
            service.cookie_store.save("DedeUserID=456123789")
        return "真实正文摘要"

    service.content_compactor = DynamicContentCompactor(
        summarizer=summarize, content_max_chars=10, summary_max_chars=20, use_ai=True
    )
    result = await service.prepare_dynamic_detail(record)
    assert service.history.get("1") == record
    if changed:
        assert result.item == {"id_str": "1"}
        assert result.content_override == "请刷新后重试。"
    else:
        assert result.item == detail
        assert "真实正文摘要" in (result.content_override or "")


@pytest.mark.parametrize("pics", [None, [{}], [{"url": ""}]])
async def test_partial_detail_is_display_only(tmp_path: Path, pics: object) -> None:
    service = _service(tmp_path, _Clock())
    detail = _item()
    detail["modules"]["module_dynamic"]["major"]["opus"]["pics"] = pics

    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_detail(detail).data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        response = await fetch_bili_dynamic_detail(client, "a", "1")
    assert response.detail_outcome is BiliRequestOutcome.SUCCESS
    fetch = AsyncMock(return_value=response)
    service.fetch_detail = fetch
    request = service.request_dynamic_detail
    result, other = await asyncio.gather(
        request("1", author_uid=_UID, cookie="a"),
        request("1", author_uid=_UID + 1, cookie="a"),
    )
    fetch.assert_awaited_once()
    assert other.reason == "author_mismatch" and other.display_item is None
    assert result.item is None and result.reason == "incomplete"
    display = result.display_item
    assert display and snapshot_matches_identity(display, "a")
    assert dynamic_content(display) == "complete" and not dynamic_image_urls(display)
    assert not complete_revision(display)


async def test_display_requires_complete_text(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    for detail in (_item(truncated=True), _item(text=""), _item()):
        if detail != _item():
            del detail["modules"]["module_dynamic"]["major"]["opus"]["pics"]
        service.fetch_detail = AsyncMock(return_value=_detail(detail))
        result = await service.request_dynamic_detail("1", author_uid=_UID)
        assert result.display_item is None
        assert (result.item is not None) == complete_revision(detail)


async def test_null_draw_uses_actual_opus_pictures(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    detail = _item(text="完整正文" * 120)
    major = detail["modules"]["module_dynamic"]["major"]
    major["draw"] = None
    image = "https://example.test/opus.png"
    major["opus"]["pics"] = [{"url": image}]
    service.fetch_detail = AsyncMock(return_value=_detail(detail))
    result = await service.request_dynamic_detail("1", author_uid=_UID)
    assert result.item is not None
    assert dynamic_image_urls(result.item) == [image]
    assert result.reason == "success"


async def test_missing_media_not_an_edit_or_removal(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    detail = _item()
    del detail["modules"]["module_dynamic"]["major"]["opus"]["pics"]
    service.fetch_detail = AsyncMock(return_value=_detail(detail))
    result = await service.request_dynamic_detail("1", author_uid=_UID)
    assert result.item is None and result.reason == "incomplete"
    source = _item()
    image = "https://example.test/source.png"
    source["modules"]["module_dynamic"]["major"] = {"draw": {"items": [{"src": image}]}}
    enriched = await service.resolve_dynamic_item(source)
    assert dynamic_content(enriched) == "complete"
    assert dynamic_image_urls(enriched) == [image]
    assert not dynamic_content(source)


async def test_preview_cache_before_persisting_history(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    fetch = AsyncMock(
        side_effect=[
            _detail(_item()),
            _detail(_item(text="another identity")),
            _detail(_item(text="edited")),
            _detail(_item(text="review")),
            _detail(_item(text="new after review")),
        ]
    )
    service.fetch_detail = fetch
    source = _item(text="cut", truncated=True)
    first = await service.resolve_dynamic_item(source, cookie="a")
    assert await service.resolve_dynamic_item(source, cookie="a") == first
    fetch.assert_awaited_once()
    other = await service.resolve_dynamic_item(source, cookie="b")
    assert dynamic_content(other) == "another identity"
    edited = _item(text="new preview", truncated=True)
    changed = await service.resolve_dynamic_item(edited, cookie="a")
    assert dynamic_content(changed) == "edited"
    reviewed = await service.request_dynamic_detail("1", author_uid=_UID, cookie="a")
    assert reviewed.item == snapshot_for_identity(_item(text="review"), "a")
    assert (
        dynamic_content(await service.resolve_dynamic_item(edited, cookie="a"))
        == "new after review"
    )


async def test_interrupted_item_streak_keeps_existing_deadline(tmp_path: Path) -> None:
    clock = _Clock()
    service = _service(tmp_path, clock)
    service.fetch_detail = AsyncMock(
        side_effect=[_RISK, _RISK, TimeoutError(), _RISK, _detail(_item())]
    )
    request = service.request_dynamic_detail
    for _ in range(2):
        await request("1", author_uid=_UID, purpose=_MANUAL)
    assert (
        await request("1", author_uid=_UID, purpose=_MANUAL)
    ).reason == "network_error"
    assert (await request("1", author_uid=_UID)).reason == "item_cooldown"
    clock.now += service.config.detail_backoff.cooldown_seconds[1]
    assert (await request("1", author_uid=_UID)).reason == "risk_control"
    clock.now += service.config.detail_backoff.cooldown_seconds[0]
    assert (await request("1", author_uid=_UID)).item == snapshot_for_identity(
        _item(), ""
    )


async def test_detail_and_opus_count_only_actual_http_requests(tmp_path: Path) -> None:
    service = _service(tmp_path, _Clock())
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(str(request.url).split("?", 1)[0])
        if paths[-1] == DYNAMIC_DETAIL_URL:
            return httpx.Response(200, json=_detail(_item(truncated=True)).data)
        return httpx.Response(429, headers={"Retry-After": "100"}, json={"code": -352})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), trust_env=False
    ) as client:

        async def fetch(cookie: str, key: str) -> BiliFeedResponse:
            return await fetch_bili_dynamic_detail(
                client, cookie, key, stats=service.stats
            )

        service.fetch_detail = fetch
        request = service.request_dynamic_detail
        results = await asyncio.gather(
            request("1", author_uid=_UID),
            request("1", author_uid=_UID, purpose=_MANUAL),
        )
        assert all(
            result.item is None and result.reason == "risk_control"
            for result in results
        )
        assert (
            await request("2", author_uid=_UID, purpose=_MANUAL)
        ).reason == "retry_after"
    assert paths == [DYNAMIC_DETAIL_URL, OPUS_DETAIL_URL]
    assert service.stats.snapshot()[BiliRequestKind.DETAIL] == {
        BiliRequestOutcome.SUCCESS: 1,
        BiliRequestOutcome.RISK_CONTROL: 1,
    }

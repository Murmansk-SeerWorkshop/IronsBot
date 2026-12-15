# SPDX-License-Identifier: MIT
"""No production requests: all upstream responses are provided by MockTransport."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from functools import partial
from pathlib import Path

import httpx
import pytest

from ironsbot.core.time import now
from ironsbot.integrations.http.bilibili import (
    DYNAMIC_DETAIL_URL,
    LIST_URL,
    fetch_bili_dynamic_detail,
    fetch_bili_feed,
    fetch_bili_space_feed,
)
from ironsbot.integrations.http.bilibili_live import fetch_live_status
from ironsbot.services.bilibili.detail_coordinator import DetailPurpose
from ironsbot.services.bilibili.http_stats import (
    BiliHttpStats,
    classify_bili_response,
)
from ironsbot.services.bilibili.http_stats import (
    BiliRequestKind as Kind,
)
from ironsbot.services.bilibili.http_stats import (
    BiliRequestOutcome as Outcome,
)
from ironsbot.services.bilibili.live_models import LiveStatusUnavailableError
from tests.helpers.bilibili import build_test_bilibili_service


@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (200, {"code": -352}, Outcome.RISK_CONTROL),
        (429, None, Outcome.RISK_CONTROL),
        (401, None, Outcome.AUTH_EXPIRED),
        (200, {"code": -101}, Outcome.AUTH_EXPIRED),
        (200, {"code": -404}, Outcome.UNAVAILABLE),
        (404, None, Outcome.UNAVAILABLE),
        (412, None, Outcome.OTHER_ERROR),
        (502, {"code": 0, "data": {}}, Outcome.OTHER_ERROR),
        (200, {"code": -500, "message": "风控"}, Outcome.OTHER_ERROR),
        (200, {"code": False, "data": {}}, Outcome.INCOMPLETE),
        (200, {"code": []}, Outcome.INCOMPLETE),
        (200, {"code": 0, "data": None}, Outcome.INCOMPLETE),
        (200, {"code": 0, "data": {}}, Outcome.SUCCESS),
    ],
)
def test_response_classification(
    status: int, payload: object, expected: Outcome
) -> None:
    assert classify_bili_response(status, payload) is expected


def test_status_is_process_local_and_does_not_keep_unbounded_event_names() -> None:
    before = now()
    stats = BiliHttpStats()
    assert before <= stats.started_at <= now()
    for name in ("cache_hit", "shared_wait", "cooldown", "ws_event", "private-value"):
        stats.event(name)
    stats.record(Kind.IMAGE, Outcome.RISK_CONTROL)
    stats.record(Kind.IMAGE, Outcome.SUCCESS)
    stats.snapshot()[Kind.IMAGE].clear()
    status = stats.format_status()
    assert stats.started_at.strftime("%Y-%m-%d %H:%M:%S") in status
    assert "北京时间" in status
    assert "图片：请求 2｜成功率 50.0%｜风控 1" in status
    assert "动态列表：请求 0｜成功率 暂无样本" in status
    assert "缓存命中 1｜共享等待 1｜冷却拦截 1｜直播事件 1" in status
    assert "private-value" not in status
    assert all(not c for c in BiliHttpStats().snapshot().values())


def _detail(major: dict[str, object]) -> httpx.Response:
    item = {
        "id_str": "12",
        "modules": {
            "module_author": {"mid": 34},
            "module_dynamic": {"major": major},
        },
    }
    return httpx.Response(200, json={"code": 0, "data": {"item": item}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "major",
    [
        {"article": {"id": 567, "desc": "short"}},
        {"opus": {"summary": {"text": "short", "has_more": True}}},
    ],
)
async def test_supplement_risk_is_visible_on_successful_base_detail(
    major: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    stats = BiliHttpStats()

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(DYNAMIC_DETAIL_URL):
            return _detail(major)
        return httpx.Response(
            200,
            json={"code": -352, "message": "private-value"},
            headers={"Retry-After": "45"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        detail = await fetch_bili_dynamic_detail(client, "", "12", stats=stats)
    assert detail.detail_outcome is Outcome.RISK_CONTROL
    assert detail.retry_after_seconds == pytest.approx(45)
    assert detail.data == _detail(major).json()
    assert "code=-352" in caplog.text
    assert "private-value" not in caplog.text
    assert stats.snapshot()[Kind.DETAIL] == {
        Outcome.SUCCESS: 1,
        Outcome.RISK_CONTROL: 1,
    }


@pytest.mark.asyncio
async def test_detail_rejections_and_incomplete_responses_are_not_successes() -> None:
    stats = BiliHttpStats()
    retry_at = format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)
    responses = iter(
        [
            httpx.Response(429, text="busy", headers={"Retry-After": retry_at}),
            httpx.Response(503, headers={"Retry-After": "invalid"}),
            httpx.Response(200, content=b"<html>error</html>"),
            httpx.Response(200, json={"code": 0, "data": {"item": {}}}),
            _detail({"article": {"id": 123, "desc": "short"}}),
            httpx.Response(200, json={"code": 0, "data": {"content": "short"}}),
        ]
    )
    transport = httpx.MockTransport(lambda _: next(responses))
    async with httpx.AsyncClient(transport=transport) as client:
        result = await fetch_bili_dynamic_detail(client, "", "12", stats=stats)
        assert result.detail_outcome is Outcome.RISK_CONTROL
        assert result.retry_after_seconds == pytest.approx(3600, abs=5)
        result = await fetch_bili_dynamic_detail(client, "", "12", stats=stats)
        assert result.detail_outcome is Outcome.OTHER_ERROR
        assert result.retry_after_seconds is None
        for _ in range(3):
            result = await fetch_bili_dynamic_detail(client, "", "12", stats=stats)
            assert result.detail_outcome is Outcome.INCOMPLETE
    assert stats.snapshot()[Kind.DETAIL] == {
        Outcome.SUCCESS: 1,
        Outcome.RISK_CONTROL: 1,
        Outcome.OTHER_ERROR: 1,
        Outcome.INCOMPLETE: 3,
    }


@pytest.mark.asyncio
async def test_timeout_and_cancellation_are_counted_without_leaking_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stats = BiliHttpStats()
    responses = iter(
        [
            _detail({"article": {"id": 123, "desc": "short"}}),
            httpx.ReadTimeout("private-value"),
            httpx.ConnectTimeout("private-value"),
            httpx.PoolTimeout("private-value"),
            asyncio.CancelledError(),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        response = next(responses)
        if isinstance(response, BaseException):
            raise response
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        detail = await fetch_bili_dynamic_detail(client, "", "12", stats=stats)
        assert detail.detail_outcome is Outcome.NETWORK_ERROR
        with pytest.raises(httpx.ConnectTimeout):
            await fetch_bili_feed(client, "", stats=stats)
        with pytest.raises(httpx.PoolTimeout):
            await fetch_bili_feed(client, "", stats=stats)
        with pytest.raises(asyncio.CancelledError):
            await fetch_bili_space_feed(client, "", 34, stats=stats)
    assert "private-value" not in caplog.text + stats.format_status()
    assert stats.snapshot()[Kind.FEED] == {Outcome.NETWORK_ERROR: 2}
    assert stats.snapshot()[Kind.DETAIL] == {
        Outcome.SUCCESS: 1,
        Outcome.NETWORK_ERROR: 1,
    }


@pytest.mark.asyncio
async def test_parallel_feed_and_live_requests_count_http_not_uids() -> None:
    stats = BiliHttpStats()

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(LIST_URL):
            return httpx.Response(200, json={"code": 0, "data": {"items": []}})
        if request.url.host == "api.live.bilibili.com":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "34": {"uid": 34, "room_id": 12, "live_status": 1},
                    },
                },
            )
        return httpx.Response(200, json={"code": 0, "data": {"items": [None]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await fetch_live_status(client, [], stats=stats) == {}
        await asyncio.gather(
            fetch_bili_feed(client, "", stats=stats),
            fetch_bili_space_feed(client, "", 34, stats=stats),
            fetch_live_status(client, [34], stats=stats),
        )
        partial = await fetch_live_status(client, [34, 56], stats=stats)
        assert set(partial) == {34}
    assert stats.snapshot()[Kind.FEED] == {Outcome.SUCCESS: 1, Outcome.INCOMPLETE: 1}
    assert stats.snapshot()[Kind.LIVE] == {Outcome.SUCCESS: 1, Outcome.INCOMPLETE: 1}


@pytest.mark.asyncio
async def test_failed_live_status_remains_unavailable() -> None:
    stats = BiliHttpStats()
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"code": -352}))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(LiveStatusUnavailableError):
            await fetch_live_status(client, [34], stats=stats)
    assert stats.snapshot()[Kind.LIVE] == {Outcome.RISK_CONTROL: 1}


@pytest.mark.asyncio
async def test_concurrent_detail_and_manual_retry_count_only_the_origin_request(
    tmp_path: Path,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    calls = []

    def busy(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "120"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(busy)) as client:
        service.fetch_detail = partial(
            fetch_bili_dynamic_detail, client, stats=service.stats
        )
        request = partial(
            service.request_dynamic_detail, "12", author_uid=34, cookie=""
        )
        first, second = await asyncio.gather(
            request(purpose=DetailPurpose.FEED),
            request(purpose=DetailPurpose.HISTORY),
        )
        assert first.reason == second.reason == Outcome.RISK_CONTROL.value
        manual = await request(purpose=DetailPurpose.MANUAL_REFRESH)
        assert manual.reason == "retry_after"

    assert calls == [httpx.URL(DYNAMIC_DETAIL_URL).path]
    assert service.stats.snapshot()[Kind.DETAIL] == {Outcome.RISK_CONTROL: 1}
    assert "共享等待 1｜冷却拦截 1" in service.stats.format_status()


@pytest.mark.asyncio
async def test_redirect_and_final_response_are_two_http_requests() -> None:
    stats = BiliHttpStats()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirected":
            return httpx.Response(200, json={"code": 0, "data": {"items": []}})
        return httpx.Response(302, headers={"Location": "/redirected"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await fetch_bili_feed(client, "", stats=stats)
    assert stats.snapshot()[Kind.FEED] == {Outcome.OTHER_ERROR: 1, Outcome.SUCCESS: 1}

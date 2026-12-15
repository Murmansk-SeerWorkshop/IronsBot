# SPDX-License-Identifier: MIT
"""Redirects, cookies and concurrent admission on a real HTTPX transport path."""

import asyncio
from functools import partial
from pathlib import Path

import httpx
import pytest

from ironsbot.integrations.http.bilibili import (
    DYNAMIC_DETAIL_URL,
    fetch_bili_dynamic_detail,
    fetch_bili_feed,
)
from ironsbot.integrations.http.clients import HttpClients
from ironsbot.integrations.image_collage import fetch_collage_image
from ironsbot.services.bilibili.http_stats import BiliHttpStats
from ironsbot.services.bilibili.http_stats import BiliRequestKind as Kind
from ironsbot.services.bilibili.http_stats import BiliRequestOutcome as Outcome
from ironsbot.services.messaging.image_collage import ImageCollageError
from tests.helpers.bilibili import build_test_bilibili_service


@pytest.mark.asyncio
async def test_no_cross_identity_cookie_on_followed_and_untrusted_redirects() -> None:
    received = []
    stats = BiliHttpStats()

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request.headers.get("cookie"))
        if request.url.path == "/next":
            return httpx.Response(200, json={"code": 0, "data": {"items": []}})
        return httpx.Response(
            302,
            headers={
                "Set-Cookie": "sid=inherited; Path=/",
                "Location": (
                    "https://other.example/next" if received[-1] == "sid=C" else "/next"
                ),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for identity in ("sid=A", "", "sid=B", "sid=C"):
            await fetch_bili_feed(client, identity, stats=stats)
    assert received == ["sid=A", "sid=A", None, None, "sid=B", "sid=B", "sid=C"]
    assert stats.snapshot()[Kind.FEED] == {Outcome.OTHER_ERROR: 4, Outcome.SUCCESS: 3}


@pytest.mark.asyncio
async def test_production_jar_does_not_persist_bili_logins() -> None:
    clients = HttpClients()
    try:
        response = httpx.Response(
            200,
            request=httpx.Request("GET", "https://api.bilibili.com/"),
            headers={"set-cookie": "sid=first; Path=/"},
        )
        clients.bilibili.cookies.extract_cookies(response)
        assert not clients.bilibili.cookies
    finally:
        await clients.close()
    assert all(
        client.is_closed for client in (clients.bilibili, clients.origin, clients.cache)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [httpx.ReadTimeout, httpx.PoolTimeout])
async def test_redirect_before_timeout_counts_each_sent_hop(
    timeout: type[httpx.TimeoutException],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/next":
            raise timeout("test")
        return httpx.Response(302, headers={"Location": "/next"})

    stats = BiliHttpStats()
    images = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(timeout):
            await fetch_bili_feed(client, "", stats=stats)
        with pytest.raises(ImageCollageError):
            await fetch_collage_image(
                client,
                "https://image.example/test",
                60,
                observe=lambda code, complete: images.append((code, complete)),
            )
    if timeout is httpx.PoolTimeout:
        assert stats.snapshot()[Kind.FEED] == {Outcome.OTHER_ERROR: 1}
        assert images == [(302, False)]
    else:
        assert stats.snapshot()[Kind.FEED] == {
            Outcome.OTHER_ERROR: 1,
            Outcome.NETWORK_ERROR: 1,
        }
        assert images == [(302, False), (0, False)]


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
async def test_empty_major_is_not_a_successful_detail() -> None:
    stats = BiliHttpStats()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: _detail({}))
    ) as client:
        response = await fetch_bili_dynamic_detail(client, "", "12", stats=stats)
    assert response.detail_outcome is Outcome.INCOMPLETE
    assert stats.snapshot()[Kind.DETAIL] == {Outcome.INCOMPLETE: 1}


@pytest.mark.asyncio
async def test_concurrent_retry_after_blocks_inflight_supplement(
    tmp_path: Path,
) -> None:
    service = build_test_bilibili_service(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    paths = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.params["id"] == "13":
            return httpx.Response(429, headers={"Retry-After": "120"})
        started.set()
        await release.wait()
        return _detail({"opus": {"summary": {"text": "short", "has_more": True}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service.fetch_detail = partial(
            fetch_bili_dynamic_detail,
            client,
            stats=service.stats,
            allow_supplement=service.details.allow_supplement,
        )
        request = partial(service.request_dynamic_detail, author_uid=34, cookie="sid=A")
        first = asyncio.create_task(request("12"))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert (await request("13")).reason == "risk_control"
        finally:
            release.set()
        assert (await first).item is None
    assert paths == [httpx.URL(DYNAMIC_DETAIL_URL).path] * 2
    assert service.stats.snapshot()[Kind.DETAIL] == {
        Outcome.SUCCESS: 1,
        Outcome.RISK_CONTROL: 1,
    }

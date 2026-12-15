# SPDX-License-Identifier: MIT
"""Count only HTTP attempts; partial detail expansion has its own outcome."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from httpx import AsyncClient, Headers, HTTPError, PoolTimeout, Response

from ironsbot.services.bilibili.http_stats import (
    BiliHttpStats,
    BiliRequestKind,
    BiliRequestOutcome,
    classify_bili_response,
)


@dataclass(frozen=True, slots=True)
class BiliResponse:
    status: int
    payload: Any
    outcome: BiliRequestOutcome
    retry_after_seconds: float | None


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        return max(
            0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        )
    except (ValueError, TypeError, OverflowError):
        return None


async def _fetch(
    client: AsyncClient,
    url: str,
    options: dict[str, Any],
    allowed: Callable[[], bool] | None,
    redirect: Callable[[], None] | None,
) -> Response | None:
    # HTTPX normally merges cookies from preceding responses and rebuilds the
    # header on redirects. Bind each hop to this identity, even for anonymous GETs.
    cookie = Headers(options.get("headers")).get("cookie")
    request = client.build_request("GET", url, **options)
    origin = request.url
    hop = 0
    while True:
        request.headers.pop("cookie", None)
        if cookie:
            request.headers["cookie"] = cookie
        if allowed is not None and not allowed():
            return None
        response = await client.send(request, auth=None, follow_redirects=False)
        target = response.next_request
        if redirect is None or target is None or hop == client.max_redirects:
            return response
        url_to = target.url
        if (
            url_to.scheme != "https"
            or url_to.host != origin.host
            or url_to.port != origin.port
            or url_to.userinfo
        ):
            return response
        redirect()
        request = target
        hop += 1


def _payload(response: Response) -> Any:
    try:
        return response.json()
    except (ValueError, TypeError):
        return None


async def request_json(  # noqa: PLR0913 - per-request policy and validation
    client: AsyncClient,
    url: str,
    kind: BiliRequestKind,
    stats: BiliHttpStats | None,
    valid: Callable[[Any], bool],
    *,
    allowed: Callable[[], bool] | None = None,
    follow_redirects: bool = False,
    **kwargs: Any,
) -> BiliResponse:
    def redirect() -> None:
        if stats is not None:
            stats.record(kind, BiliRequestOutcome.OTHER_ERROR)

    outcome: BiliRequestOutcome | None = None
    try:
        response = await _fetch(
            client, url, kwargs, allowed, redirect if follow_redirects else None
        )
        if response is None:
            if stats is not None:
                stats.event("cooldown")
            return BiliResponse(0, None, BiliRequestOutcome.INCOMPLETE, None)
        payload = _payload(response)
        outcome = classify_bili_response(response.status_code, payload)
        if outcome is BiliRequestOutcome.SUCCESS:
            outcome = BiliRequestOutcome.INCOMPLETE
            if valid(payload):
                outcome = BiliRequestOutcome.SUCCESS
        delay = _retry_after(response.headers.get("Retry-After"))
        return BiliResponse(response.status_code, payload, outcome, delay)
    except PoolTimeout:
        # No connection was acquired, so there was no upstream request.
        raise
    except (HTTPError, TimeoutError, OSError, asyncio.CancelledError):
        outcome = BiliRequestOutcome.NETWORK_ERROR
        raise
    finally:
        if stats is not None and outcome is not None:
            stats.record(kind, outcome)

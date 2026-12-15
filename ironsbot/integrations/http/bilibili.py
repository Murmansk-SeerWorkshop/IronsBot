import logging
from collections.abc import Callable
from typing import Any

from httpx import AsyncClient, HTTPError

from ironsbot.integrations.http.bilibili_body import (
    article_body,
    article_id,
    opus_body,
    opus_summary_is_truncated,
    replace_article_body,
    replace_opus_summary,
)
from ironsbot.integrations.http.bilibili_request import request_json
from ironsbot.services.bilibili.auth import (
    BiliLoginPollResponse,
    LoginQrRequest,
    parse_bili_login_qrcode_response,
)
from ironsbot.services.bilibili.http_stats import (
    BiliHttpStats,
    BiliRequestKind,
    BiliRequestOutcome,
)
from ironsbot.services.bilibili.hydration import opus_body_without_media
from ironsbot.services.bilibili.parser import dynamic_id as item_id
from ironsbot.services.bilibili.parser import item_author_mid
from ironsbot.services.bilibili.revisions import complete_revision
from ironsbot.services.bilibili.service import BiliFeedResponse

LIST_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/all"
SPACE_FEED_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"
DYNAMIC_DETAIL_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
OPUS_DETAIL_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/detail"
ARTICLE_DETAIL_URL = "https://api.bilibili.com/x/article/view"
ACCOUNT_CARD_URL = "https://api.bilibili.com/x/web-interface/card"
HTTP_OK = 200
OPUS_STYLE_FEATURE = "itemOpusStyle"
QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
logger = logging.getLogger(__name__)


def _feed_valid(payload: Any) -> bool:
    items = payload["data"].get("items")
    return isinstance(items, list) and all(
        isinstance(item, dict) and item_id(item) for item in items
    )


async def fetch_bili_feed(
    client: AsyncClient,
    cookie: str,
    *,
    stats: BiliHttpStats | None = None,
    offset: str = "",
) -> BiliFeedResponse:
    params = {"type": "all", "features": OPUS_STYLE_FEATURE}
    if offset:
        params["offset"] = offset
    result = await request_json(
        client,
        LIST_URL,
        BiliRequestKind.FEED,
        stats,
        _feed_valid,
        params=params,
        headers=_dynamic_headers(cookie, referer="https://t.bilibili.com/"),
        timeout=10.0,
        follow_redirects=True,
    )
    return BiliFeedResponse(result.status, result.payload)


async def fetch_bili_update(
    client: AsyncClient, cookie: str, baseline: str, *, stats: BiliHttpStats
) -> BiliFeedResponse:
    def valid(payload: Any) -> bool:
        count = payload["data"].get("update_num")
        return type(count) is int and count >= 0

    result = await request_json(
        client,
        f"{LIST_URL}/update",
        BiliRequestKind.FEED,
        stats,
        valid,
        params={"type": "all", "update_baseline": baseline},
        headers=_dynamic_headers(cookie, referer="https://t.bilibili.com/"),
        timeout=10.0,
        follow_redirects=False,
    )
    return BiliFeedResponse(result.status, result.payload, result.outcome)


async def _complete_body(  # noqa: PLR0913 - carries identity and the second-hop gate
    client: AsyncClient,
    cookie: str,
    dynamic_id: str,
    detail: BiliFeedResponse,
    stats: BiliHttpStats | None,
    allow_supplement: Callable[[str, str], bool] | None,
) -> BiliFeedResponse:
    article = article_id(detail.data)
    if article is None and not opus_summary_is_truncated(detail.data):
        return detail
    url = ARTICLE_DETAIL_URL if article else OPUS_DETAIL_URL
    referer = (
        f"https://www.bilibili.com/read/cv{article}"
        if article
        else f"https://www.bilibili.com/opus/{dynamic_id}"
    )
    extract = article_body if article else opus_body
    replace = replace_article_body if article else replace_opus_summary
    completed = detail.data

    def complete(payload: object) -> bool:
        nonlocal completed
        body = extract(payload)
        if not body:
            return False
        completed = replace(detail.data, body)
        return (
            completed is not detail.data
            and not opus_summary_is_truncated(completed)
            and _valid_detail(completed, dynamic_id, expandable=False)
        )

    try:
        result = await request_json(
            client,
            url,
            BiliRequestKind.DETAIL,
            stats,
            complete,
            allowed=(lambda: allow_supplement(cookie, dynamic_id))
            if allow_supplement is not None
            else None,
            params={"id": article or dynamic_id},
            headers=_dynamic_headers(cookie, referer=referer),
            timeout=10.0,
            follow_redirects=True,
        )
    except (HTTPError, TimeoutError, OSError) as exc:
        logger.warning(
            "Bilibili completion failed: id=%s error=%s", dynamic_id, type(exc).__name__
        )
        return BiliFeedResponse(
            detail.status_code, detail.data, BiliRequestOutcome.NETWORK_ERROR
        )
    if result.outcome is not BiliRequestOutcome.SUCCESS:
        code = result.payload.get("code") if isinstance(result.payload, dict) else None
        logger.warning(
            "Bilibili %s completion unavailable: id=%s http=%s code=%s outcome=%s",
            "article" if article else "opus",
            dynamic_id,
            result.status,
            code if type(code) is int else None,
            result.outcome.value,
        )
    return BiliFeedResponse(
        detail.status_code, completed, result.outcome, result.retry_after_seconds
    )


def _valid_detail(payload: Any, key: str, *, expandable: bool) -> bool:
    item = payload["data"].get("item")
    if not isinstance(item, dict) or item_id(item) != key or item_author_mid(item) <= 0:
        return False
    if expandable and (article_id(payload) or opus_summary_is_truncated(payload)):
        return True
    return complete_revision(item) or opus_body_without_media(item) is not None


async def fetch_bili_dynamic_detail(
    client: AsyncClient,
    cookie: str,
    dynamic_id: str,
    *,
    stats: BiliHttpStats | None = None,
    allow_supplement: Callable[[str, str], bool] | None = None,
) -> BiliFeedResponse:
    def valid(payload: Any) -> bool:
        return _valid_detail(payload, dynamic_id, expandable=True)

    result = await request_json(
        client,
        DYNAMIC_DETAIL_URL,
        BiliRequestKind.DETAIL,
        stats,
        valid,
        allowed=(lambda: allow_supplement(cookie, dynamic_id))
        if allow_supplement is not None
        else None,
        params={"id": dynamic_id, "features": OPUS_STYLE_FEATURE},
        headers=_dynamic_headers(
            cookie, referer=f"https://t.bilibili.com/{dynamic_id}"
        ),
        timeout=10.0,
        follow_redirects=True,
    )
    detail = BiliFeedResponse(
        result.status, result.payload, result.outcome, result.retry_after_seconds
    )
    if result.outcome is not BiliRequestOutcome.SUCCESS:
        return detail
    return await _complete_body(
        client, cookie, dynamic_id, detail, stats, allow_supplement
    )


async def fetch_bili_space_feed(
    client: AsyncClient,
    cookie: str,
    uid: int,
    offset: str = "",
    *,
    stats: BiliHttpStats | None = None,
) -> BiliFeedResponse:
    response = await request_json(
        client,
        SPACE_FEED_URL,
        BiliRequestKind.FEED,
        stats,
        _feed_valid,
        params={
            "host_mid": int(uid),
            "offset": offset,
            "features": OPUS_STYLE_FEATURE,
        },
        headers=_dynamic_headers(
            cookie,
            referer=f"https://space.bilibili.com/{int(uid)}/dynamic",
        ),
        timeout=10.0,
        follow_redirects=True,
    )
    return BiliFeedResponse(response.status, response.payload)


def _dynamic_headers(cookie: str, *, referer: str) -> dict[str, str]:
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": referer,
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


async def fetch_bili_account_name(
    client: AsyncClient,
    uid: int,
) -> str | None:
    response = await client.get(
        ACCOUNT_CARD_URL,
        params={"mid": int(uid), "photo": "true"},
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": f"https://space.bilibili.com/{int(uid)}/",
        },
        timeout=10.0,
        follow_redirects=True,
    )
    payload: Any = response.json()
    if (
        response.status_code != HTTP_OK
        or not isinstance(payload, dict)
        or payload.get("code") != 0
    ):
        return None
    data = payload.get("data")
    card = data.get("card") if isinstance(data, dict) else None
    if not isinstance(card, dict) or str(card.get("mid")) != str(int(uid)):
        return None
    name = str(card.get("name") or "").strip()
    return name or None


async def request_bili_login_qr(client: AsyncClient) -> LoginQrRequest:
    response = await client.get(
        QR_GENERATE_URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=10.0,
        follow_redirects=True,
    )
    return parse_bili_login_qrcode_response(response.json())


async def poll_bili_login_qr(
    client: AsyncClient,
    qrcode_key: str,
) -> BiliLoginPollResponse:
    response = await client.get(
        QR_POLL_URL,
        params={"qrcode_key": qrcode_key},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=10.0,
        follow_redirects=True,
    )
    payload = response.json()
    data = payload.get("data", {}) if isinstance(payload, dict) else {}
    return BiliLoginPollResponse(
        code=data.get("code"),
        login_url=str(data.get("url") or ""),
        cookies=dict(response.cookies.items()),
    )

# SPDX-License-Identifier: MIT
"""Logged-in Bilibili live web protocol v2, using public web field names.

The configured session supplies DedeUserID. /x/web-interface/nav
must confirm isLogin and mid. getDanmuInfo supplies host_list and token.
Only uid, buvid, roomid and the short-lived key enter the binary auth packet.
Protocol reference (offline implementation, not a live verification):
https://github.com/SocialSisterYi/bilibili-API-collect/blob/master/docs/live/message_stream.md
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import struct
import time
import zlib
from enum import IntEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
from websockets.asyncio.client import connect
from websockets.typing import Origin

from ironsbot.integrations.http.bilibili_request import request_json
from ironsbot.services.bilibili.http_stats import (
    BiliRequestKind,
    BiliRequestOutcome,
    classify_bili_response,
)
from ironsbot.services.bilibili.live_ws import LiveSocketUnavailableError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from httpx import AsyncClient

    from ironsbot.integrations.http.bilibili_request import BiliResponse
    from ironsbot.services.bilibili.http_stats import BiliHttpStats
    from ironsbot.services.bilibili.live_ws import LiveEvent
    from ironsbot.services.bilibili.service import BiliCookieStore

_NAV = "https://api.bilibili.com/x/web-interface/nav"
_INFO = "https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo"
_HEADER = struct.Struct(">IHHII")
_LIMIT = 2**20
_ZLIB = 2
_MAX_PORT = 65535
_AUTH_TIMEOUT = 10
_RISK_DELAY = 900
_LOG = logging.getLogger(__name__)
_TRANSPORT_LOG = logging.Logger("ironsbot.live.transport", level=logging.WARNING)
_TRANSPORT_LOG.addHandler(logging.NullHandler())


class DirectLiveSocket(connect):
    """Do not allow a server redirect to change the auth packet recipient."""

    def process_redirect(self, exc: Exception) -> Exception:
        return exc


class _Op(IntEnum):
    BEAT = 2
    ACK = 3
    MESSAGE = 5
    AUTH = 7
    ACCEPTED = 8


def _packet(op: _Op, body: bytes = b"") -> bytes:
    return _HEADER.pack(_HEADER.size + len(body), _HEADER.size, 1, op, 1) + body


def _frames(data: bytes | str, *, nested: bool = False) -> Iterator[tuple[int, bytes]]:
    if not isinstance(data, bytes):
        raise TypeError("expected_binary_live_frame")
    pos = 0
    while pos < len(data):
        if len(data) - pos < _HEADER.size:
            raise ValueError("invalid_live_header")
        size, header, version, op, _ = _HEADER.unpack_from(data, pos)
        if not _HEADER.size <= header <= size <= len(data) - pos:
            raise ValueError("invalid_live_frame")
        body = data[pos + header : pos + size]
        pos += size
        if version == _ZLIB and not nested:
            stream = zlib.decompressobj()
            plain = stream.decompress(body, _LIMIT)
            if not stream.eof or stream.unused_data:
                raise ValueError("invalid_compressed_live_frame")
            yield from _frames(plain, nested=True)
        elif version in (0, 1):
            yield op, body
        else:
            raise ValueError("unsupported_live_frame")


def _endpoint(data: dict[str, Any]) -> tuple[str, str] | None:
    token = data.get("token")
    hosts = data.get("host_list")
    if not isinstance(token, str) or not token or not isinstance(hosts, list):
        return None
    for entry in hosts:
        if not isinstance(entry, dict):
            continue
        host = entry.get("host")
        port = entry.get("wss_port")
        if (
            isinstance(host, str)
            and host.endswith((".bilivideo.com", ".bilibili.com"))
            and host.isascii()
            and all(
                part and part.replace("-", "").isalnum() for part in host.split(".")
            )
            and type(port) is int
            and 0 < port <= _MAX_PORT
        ):
            return f"wss://{host}:{port}/sub", token
    return None


def _viewer(cookie: str) -> tuple[int, str]:
    fields: dict[str, str] = {}
    if not cookie or not cookie.isascii() or not cookie.isprintable():
        raise LiveSocketUnavailableError("missing_login", _RISK_DELAY)
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name in {"SESSDATA", "DedeUserID", "buvid3"}:
            if name in fields or not value.strip():
                raise LiveSocketUnavailableError("invalid_login", _RISK_DELAY)
            fields[name] = value
    mid = fields.get("DedeUserID", "")
    if not fields.get("SESSDATA") or not mid.isdecimal() or int(mid) <= 0:
        raise LiveSocketUnavailableError("missing_login", _RISK_DELAY)
    return int(mid), fields.get("buvid3", "")


def _diagnose(endpoint: str, status: int | None, payload: object, outcome: str) -> None:
    code = payload.get("code") if isinstance(payload, dict) else None
    _LOG.warning(
        "Bili live endpoint=%s http=%s api_code=%s outcome=%s",
        endpoint,
        status or "unavailable",
        code if type(code) is int else "unavailable",
        outcome,
    )


async def _live_request(
    client: AsyncClient, url: str, *args: Any, **kwargs: Any
) -> BiliResponse:
    endpoint = "nav" if url == _NAV else "getDanmuInfo"
    try:
        response = await request_json(client, url, *args, **kwargs)
    except (httpx.HTTPError, TimeoutError, OSError) as error:
        _diagnose(endpoint, None, None, type(error).__name__)
        raise
    if response.outcome is not BiliRequestOutcome.SUCCESS:
        _diagnose(endpoint, response.status, response.payload, response.outcome.value)
    return response


async def _device_cookie(
    client: AsyncClient, headers: dict[str, str], stats: BiliHttpStats
) -> str:
    outcome = BiliRequestOutcome.NETWORK_ERROR
    status = None
    try:
        async with client.stream(
            "GET",
            "https://www.bilibili.com/",
            headers=headers,
            follow_redirects=False,
            timeout=10,
        ) as response:
            status = response.status_code
            if response.status_code != HTTPStatus.OK:
                outcome = classify_bili_response(response.status_code, None)
                raise LiveSocketUnavailableError(outcome.value, _RISK_DELAY)
            outcome = BiliRequestOutcome.INCOMPLETE
            device = response.cookies.get("buvid3") or ""
            if not re.fullmatch(r"[A-Za-z0-9_.-]{12,128}", device):
                raise LiveSocketUnavailableError("missing_buvid", _RISK_DELAY)
            outcome = BiliRequestOutcome.SUCCESS
            return device
    except (httpx.HTTPError, httpx.CookieConflict) as error:
        raise LiveSocketUnavailableError("device_unavailable", _RISK_DELAY) from error
    finally:
        stats.record(BiliRequestKind.LIVE, outcome)
        if outcome is not BiliRequestOutcome.SUCCESS:
            _diagnose("homepage", status, None, outcome.value)


def _unavailable(response: BiliResponse) -> LiveSocketUnavailableError:
    retry = response.retry_after_seconds or 0
    if response.outcome in (
        BiliRequestOutcome.RISK_CONTROL,
        BiliRequestOutcome.AUTH_EXPIRED,
    ):
        retry = max(retry, _RISK_DELAY)
    return LiveSocketUnavailableError(response.outcome.value, retry)


def _signed_room_query(room: int, nav: dict[str, Any]) -> dict[str, str]:
    """Bind the numeric room query to the same verified nav response."""
    images = nav.get("wbi_img")
    parts = []
    for name in ("img_url", "sub_url"):
        url = images.get(name) if isinstance(images, dict) else None
        stem = (
            url.split("?", 1)[0].rsplit("/", 1)[-1].partition(".")[0]
            if isinstance(url, str)
            else ""
        )
        if not re.fullmatch(r"[0-9a-fA-F]{32}", stem):
            raise LiveSocketUnavailableError("nav_wbi_missing", _RISK_DELAY)
        parts.append(stem)
    source = "".join(parts)
    # WBI protocol permutation for the 32-character mixin.
    offsets = (
        46,
        47,
        18,
        2,
        53,
        8,
        23,
        32,
        15,
        50,
        10,
        31,
        58,
        3,
        45,
        35,
        27,
        43,
        5,
        49,
        33,
        9,
        42,
        19,
        29,
        28,
        14,
        39,
        12,
        38,
        41,
        13,
    )
    mixin = "".join(source[i] for i in offsets)
    query = {"id": str(room), "type": "0", "wts": str(int(time.time()))}
    message = (urlencode(query) + mixin).encode("ascii")
    query["w_rid"] = hashlib.md5(message, usedforsecurity=False).hexdigest()
    return query


async def _parameters(
    client: AsyncClient, room: int, stats: BiliHttpStats, cookie_store: BiliCookieStore
) -> tuple[str, bytes]:
    cookie = cookie_store.load()
    viewer_uid, buvid = _viewer(cookie)
    headers = {
        "Referer": f"https://live.bilibili.com/{room}",
        "User-Agent": "Mozilla/5.0",
        "Cookie": cookie,
    }
    nav = await _live_request(
        client,
        _NAV,
        BiliRequestKind.LIVE,
        stats,
        lambda payload: (
            payload["data"].get("isLogin") is True
            and type(payload["data"].get("mid")) is int
            and payload["data"]["mid"] == viewer_uid
        ),
        headers=headers,
        timeout=10,
        follow_redirects=False,
    )
    if nav.outcome is BiliRequestOutcome.INCOMPLETE:
        raise LiveSocketUnavailableError("login_unverified", _RISK_DELAY)
    if nav.outcome is not BiliRequestOutcome.SUCCESS:
        raise _unavailable(nav)
    if not buvid:
        buvid = await _device_cookie(client, headers, stats)
        if cookie_store.load() != cookie:
            raise LiveSocketUnavailableError("login_changed", _RISK_DELAY)
        headers["Cookie"] = f"{cookie}; buvid3={buvid}"
        cookie_store.save(headers["Cookie"])
    endpoint: tuple[str, str] | None = None

    def valid(payload: dict[str, Any]) -> bool:
        nonlocal endpoint
        endpoint = _endpoint(payload["data"])
        return endpoint is not None

    response = await _live_request(
        client,
        _INFO,
        BiliRequestKind.LIVE,
        stats,
        valid,
        params=_signed_room_query(room, nav.payload["data"]),
        headers=headers,
        timeout=10,
        follow_redirects=False,
    )
    if endpoint is None:
        raise _unavailable(response)
    url, token = endpoint
    auth = json.dumps(
        {
            "uid": viewer_uid,
            "buvid": buvid,
            "roomid": room,
            "protover": 2,
            "platform": "web",
            "type": 2,
            "key": token,
        }
    ).encode()
    return url, auth


def _check_auth(op: int, body: bytes) -> None:
    reply = json.loads(body) if op == _Op.ACCEPTED else None
    if (
        not isinstance(reply, dict)
        or type(reply.get("code")) is not int
        or reply["code"] != 0
    ):
        _diagnose("ws_auth", None, reply, "authentication_rejected")
        raise LiveSocketUnavailableError("authentication_rejected", _RISK_DELAY)


def _message(body: bytes, room: int) -> LiveEvent | None:
    message = json.loads(body)
    if not isinstance(message, dict) or message.get("cmd") not in ("LIVE", "PREPARING"):
        return None
    if str(message.get("roomid", room)) != str(room):
        return None
    return "LIVE" if message["cmd"] == "LIVE" else "PREPARING"


async def stream_live_events(  # noqa: PLR0913 - transport and login are injected separately
    client: AsyncClient,
    uid: int,
    room: int,
    heartbeat_seconds: int,
    *,
    stats: BiliHttpStats,
    cookie_store: BiliCookieStore,
) -> AsyncGenerator[LiveEvent, None]:
    # The broadcaster uid is not the viewer identity.
    if uid <= 0 or room <= 0 or heartbeat_seconds <= 0:
        raise ValueError("invalid_live_parameters")
    url, auth = await _parameters(client, room, stats, cookie_store)
    async with DirectLiveSocket(
        url,
        logger=_TRANSPORT_LOG,
        origin=Origin("https://live.bilibili.com"),
        max_size=_LIMIT,
        open_timeout=_AUTH_TIMEOUT,
        close_timeout=3,
        ping_interval=None,
    ) as ws:
        await asyncio.wait_for(ws.send(_packet(_Op.AUTH, auth)), timeout=_AUTH_TIMEOUT)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _AUTH_TIMEOUT
        beat_at = deadline
        authenticated = False
        while True:
            now = loop.time()
            if now >= deadline:
                raise TimeoutError
            if authenticated and now >= beat_at:
                await asyncio.wait_for(
                    ws.send(_packet(_Op.BEAT, b"[object Object]")), timeout=5
                )
                beat_at = loop.time() + heartbeat_seconds
            try:
                frame = await asyncio.wait_for(
                    ws.recv(), min(beat_at, deadline) - loop.time()
                )
            except TimeoutError:
                continue
            for op, body in _frames(frame):
                if not authenticated:
                    _check_auth(op, body)
                    authenticated = True
                    beat_at = loop.time()
                    deadline = beat_at + 2 * heartbeat_seconds
                    yield "authenticated"
                elif op == _Op.ACK:
                    deadline = loop.time() + 2 * heartbeat_seconds
                    yield "heartbeat"
                elif op == _Op.MESSAGE and (event := _message(body, room)):
                    yield event

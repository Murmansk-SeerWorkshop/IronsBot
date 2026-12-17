"""Offline regression checks, not evidence of a live connection."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import zlib
from contextlib import aclosing
from dataclasses import replace
from datetime import datetime
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from ironsbot.core.bilibili import BiliLiveSocketConfig
from ironsbot.core.platform import ActorRef, Platform, private_conversation_for_actor
from ironsbot.core.time import TZ_CN
from ironsbot.integrations.http.bilibili_live_ws import (
    _HEADER,
    _frames,
    _Op,
    _packet,
    _parameters,
    _signed_room_query,
    stream_live_events,
)
from ironsbot.services.bilibili.http_stats import (
    BiliHttpStats,
    BiliRequestKind,
    BiliRequestOutcome,
)
from ironsbot.services.bilibili.live_preview import LIVE_REMINDER_PREFERENCE
from ironsbot.services.bilibili.live_ws import (
    LiveSocketUnavailableError,
    eligible_rooms,
    run_live_sockets,
)
from tests.test_bilibili_live_monitor import UID, _monitor, _preview

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from ironsbot.services.bilibili.live_ws import LiveEvent

_VIEWER = 12340008
_NAV_DATA = {
    "isLogin": True,
    "mid": _VIEWER,
    "wbi_img": {
        "img_url": "https://example.org/0123456789abcdef0123456789abcdef.png",
        "sub_url": "https://example.org/fedcba9876543210fedcba9876543210.png",
    },
}
_SYNTHETIC = (
    f"SESSDATA=test-only-session; DedeUserID={_VIEWER}; buvid3=test-only-device"
)
_CONNECT = "ironsbot.integrations.http.bilibili_live_ws.DirectLiveSocket"


def _cookies(value: str = _SYNTHETIC) -> Mock:
    store = Mock()
    store.load.return_value = value
    return store


def _configure(monitor: Any, now: float) -> None:
    monitor.service.spawn = asyncio.create_task
    monitor.service.stats = BiliHttpStats()
    monitor.service.config = monitor.service.config.model_copy(
        update={
            "live_socket": BiliLiveSocketConfig(
                enabled=True,
                uids=[],
                trial_uid=UID,
                trial_start=datetime.fromtimestamp(now, TZ_CN),
                healthy_poll_seconds=600,
                heartbeat_seconds=30,
                reconnect_seconds=[1],
            ),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "status", "code"),
    [("nav", 429, None), ("getDanmuInfo", 200, -352), ("nav", 412, None)],
)
async def test_live_failure_diagnostics(
    endpoint: str, status: int, code: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav") and endpoint != "nav":
            return httpx.Response(200, json={"code": 0, "data": _NAV_DATA})
        if code is None:
            return httpx.Response(status, text="secret-body")
        return httpx.Response(status, json={"code": code, "message": "secret-body"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        with pytest.raises(LiveSocketUnavailableError):
            await _parameters(client, 123, BiliHttpStats(), _cookies())
    expected = code if code is not None else "unavailable"
    assert f"endpoint={endpoint} http={status} api_code={expected}" in caplog.text
    assert "secret-body" not in caplog.text
    assert "test-only" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 412])
async def test_missing_device_after_login(status: int) -> None:
    cookie = _SYNTHETIC.partition("; buvid3")[0]
    store = _cookies(cookie)

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bilibili.com":
            return httpx.Response(200, json={"code": 0, "data": _NAV_DATA})
        if request.url.host == "www.bilibili.com":
            return httpx.Response(
                status, headers={"Set-Cookie": "buvid3=test-only-device; Path=/"}
            )
        assert status == HTTPStatus.OK
        assert request.headers["Cookie"] == _SYNTHETIC
        return httpx.Response(200, json={"code": 0, "data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        with pytest.raises(LiveSocketUnavailableError):
            await _parameters(client, 123, BiliHttpStats(), store)
    if status == HTTPStatus.OK:
        store.save.assert_called_once_with(_SYNTHETIC)
    else:
        store.save.assert_not_called()


def test_signed_query_never_falls_back_to_unsigned() -> None:
    with pytest.raises(LiveSocketUnavailableError):
        _signed_room_query(123, {})
    with patch(
        "ironsbot.integrations.http.bilibili_live_ws.time.time", return_value=1700000000
    ):
        query = _signed_room_query(
            123, {"wbi_img": dict.fromkeys(("img_url", "sub_url"), "a" * 32 + ".png")}
        )
    assert query["w_rid"] == "50fcd3f8b68f4b9e5f0e29d728139a85"


def test_compressed_frames() -> None:
    body = zlib.compress(_packet(_Op.MESSAGE, b"{}") + _packet(_Op.ACK))
    header = _HEADER.pack(_HEADER.size + len(body), _HEADER.size, 2, 5, 1)
    assert list(_frames(header + body)) == [(_Op.MESSAGE, b"{}"), (_Op.ACK, b"")]
    with pytest.raises(ValueError, match="invalid"):
        list(_frames(header + body[:-1]))


@pytest.mark.asyncio
async def test_live_hint_verified_and_deduplicated(tmp_path: Path) -> None:
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0])
    await monitor.tick()
    room = monitor.store.account(UID).room_id
    await monitor.handle_signal(UID, room + 1, "LIVE")
    await monitor.handle_signal(UID + 1, room, "LIVE")
    fetch.assert_awaited_once()
    await monitor.handle_signal(UID, room, "LIVE")
    assert not messenger.calls
    clock[0] += 5
    fetch.return_value[UID] = replace(
        fetch.return_value[UID], live=True, live_time=int(clock[0])
    )
    await asyncio.gather(
        monitor.handle_signal(UID, room, "LIVE"), monitor.tick(shared_due=True)
    )
    assert len(messenger.calls) == 1
    clock[0] += 60
    monitor.socket_rooms[UID] = room
    monitor.socket_heartbeat[UID] = clock[0]
    fetch.reset_mock()
    await monitor.tick(shared_due=True)
    fetch.assert_not_awaited()
    clock[0] += 86400
    assert not eligible_rooms(monitor)
    await monitor.tick(shared_due=True)
    fetch.assert_awaited_once()
    assert len(messenger.calls) == 1


@pytest.mark.asyncio
async def test_reconnect_online_and_cancel(tmp_path: Path) -> None:
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0])
    fetch.return_value[UID] = replace(
        fetch.return_value[UID], live=True, live_time=int(clock[0])
    )
    await monitor.tick()
    started = asyncio.Event()
    closed = asyncio.Event()
    calls = []

    async def connect(
        uid: int, room: int, heartbeat: int
    ) -> AsyncGenerator[LiveEvent, None]:
        calls.append((uid, room, heartbeat))
        if len(calls) == 1:
            raise ConnectionError
        yield "authenticated"
        yield "heartbeat"
        yield "LIVE"
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    task = asyncio.create_task(run_live_sockets(monitor, connect))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert monitor.socket_rooms == {UID: 700002}
        assert not messenger.calls
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert closed.is_set()
    assert not monitor.socket_rooms
    assert not monitor.socket_heartbeat


@pytest.mark.asyncio
async def test_event_ahead_of_http_rechecks_once(tmp_path: Path) -> None:
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0])
    await monitor.tick()
    room = monitor.store.account(UID).room_id
    monitor.socket_rooms[UID] = room
    await monitor.handle_signal(UID, room, "LIVE")
    assert not messenger.calls
    fetch.reset_mock()
    clock[0] += 60
    monitor.socket_heartbeat[UID] = clock[0]
    await monitor.tick()
    fetch.assert_awaited_once_with([UID])
    clock[0] += 60
    monitor.socket_heartbeat[UID] = clock[0]
    await monitor.tick(shared_due=True)
    fetch.assert_awaited_once_with([UID])
    assert not messenger.calls


@pytest.mark.asyncio
async def test_transport_auth_heartbeat_room_and_events(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    stats = BiliHttpStats()
    ws = AsyncMock()
    ws.recv.side_effect = [
        _packet(_Op.ACCEPTED, b'{"code":0}'),
        _packet(_Op.ACK, b"\x00\x00\x00\x01"),
        _packet(_Op.MESSAGE, b'{"cmd":"IGNORED"}'),
        _packet(_Op.MESSAGE, b'{"cmd":"LIVE","roomid":456}'),
        _packet(_Op.MESSAGE, b'{"cmd":"LIVE","roomid":123}'),
        _packet(_Op.MESSAGE, b'{"cmd":"PREPARING","roomid":"123"}'),
    ]

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        assert request.headers["Cookie"] == _SYNTHETIC
        if request.url.host == "api.bilibili.com":
            assert request.url.path == "/x/web-interface/nav"
            return httpx.Response(200, json={"code": 0, "data": _NAV_DATA})
        assert request.url.host == "api.live.bilibili.com"
        assert request.url.params["id"] == "123"
        assert request.url.params["wts"].isdecimal()
        assert re.fullmatch("[0-9a-f]{32}", request.url.params["w_rid"])
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "token": "test-only-ws-token",
                    "host_list": [{"host": "test.bilibili.com", "wss_port": 443}],
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        with patch(_CONNECT) as open_ws:
            open_ws.return_value.__aenter__.return_value = ws
            async with aclosing(
                stream_live_events(
                    client, UID, 123, 30, stats=stats, cookie_store=_cookies()
                )
            ) as events:
                for expected in ("authenticated", "heartbeat", "LIVE", "PREPARING"):
                    assert await anext(events) == expected
            open_ws.return_value.__aexit__.assert_awaited_once()
            assert "Cookie" not in str(open_ws.call_args)
    auth, beat = ws.send.await_args_list
    op, body = next(_frames(auth.args[0]))
    assert op == _Op.AUTH
    assert json.loads(body)["uid"] == _VIEWER
    assert json.loads(body)["buvid"] == "test-only-device"
    assert json.loads(body)["key"] == "test-only-ws-token"
    assert b"test-only-session" not in body
    assert b"Cookie" not in body
    assert "test-only-" not in caplog.text
    assert str(_VIEWER) not in caplog.text
    assert str(json.loads(body)["roomid"]) == "123"
    assert next(_frames(beat.args[0]))[0] == _Op.BEAT
    assert stats.snapshot()[BiliRequestKind.LIVE] == {BiliRequestOutcome.SUCCESS: 2}


@pytest.mark.asyncio
async def test_risk_cooldown_without_connection() -> None:
    stats = BiliHttpStats()
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            429, headers={"Retry-After": "2400"}, json={"code": -352}
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with patch(_CONNECT) as open_ws:
            with pytest.raises(LiveSocketUnavailableError) as error:
                await anext(
                    stream_live_events(
                        client, UID, 123, 30, stats=stats, cookie_store=_cookies()
                    )
                )
            open_ws.assert_not_called()
    assert error.value.retry_after == 40 * 60
    assert stats.snapshot()[BiliRequestKind.LIVE] == {
        BiliRequestOutcome.RISK_CONTROL: 1
    }


@pytest.mark.asyncio
async def test_restart_does_not_replay_persisted_offline(tmp_path: Path) -> None:
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0])
    await monitor.tick()
    clock[0] += 100
    fetch.return_value[UID] = replace(
        fetch.return_value[UID], live=True, live_time=int(clock[0] - 15)
    )
    restarted = type(monitor)(
        monitor.service, monitor.store, fetch, monitor.delivery, clock=monitor.clock
    )
    await restarted.tick(startup=True)
    assert restarted.store.account(UID).status == 1
    assert not messenger.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        "",
        "DedeUserID=12",
        _SYNTHETIC + "; DedeUserID=2",
        _SYNTHETIC.replace(str(_VIEWER), "0"),
    ],
)
async def test_login_required_before_http(value: str) -> None:
    stats = BiliHttpStats()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP"))
    ) as client:
        with patch(_CONNECT) as open_ws, pytest.raises(LiveSocketUnavailableError):
            await anext(
                stream_live_events(
                    client, UID, 123, 30, stats=stats, cookie_store=_cookies(value)
                )
            )
        open_ws.assert_not_called()
    assert not stats.snapshot()[BiliRequestKind.LIVE]


@pytest.mark.asyncio
async def test_expired_login_retains_http_without_leaking_identity(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0])
    await monitor.tick()
    check = asyncio.Event()

    def failed(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.bilibili.com"
        check.set()
        return httpx.Response(200, json={"code": -101, "message": _SYNTHETIC})

    async with httpx.AsyncClient(transport=httpx.MockTransport(failed)) as client:
        connect = partial(
            stream_live_events,
            client,
            stats=monitor.service.stats,
            cookie_store=_cookies(),
        )
        with patch(_CONNECT) as socket:
            task = asyncio.create_task(run_live_sockets(monitor, connect))
            try:
                await asyncio.wait_for(check.wait(), 2)
                assert not monitor.socket_rooms
                fetch.reset_mock()
                clock[0] += 10
                await monitor.tick(shared_due=True)
                fetch.assert_awaited_once_with([UID])
                socket.assert_not_called()
                assert not messenger.calls
                assert "reason=auth_expired" in caplog.text
                assert "retry=900" in caplog.text
                assert str(_VIEWER) not in caplog.text
                assert "test-only-" not in caplog.text
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_login_renewal_and_no_redirect() -> None:
    store = _cookies()
    stats = BiliHttpStats()
    seen = []

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.bilibili.com"
        seen.append(request.headers["Cookie"])
        if len(seen) == 1:
            return httpx.Response(
                302, headers={"Location": "https://invalid.example.test"}
            )
        return httpx.Response(
            200, json={"code": 0, "data": {"isLogin": True, "mid": _VIEWER + 1}}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(serve), follow_redirects=True
    ) as client:
        with patch(_CONNECT) as open_ws:
            for value in (_SYNTHETIC, _SYNTHETIC.replace("session", "renewed")):
                store.load.return_value = value
                with pytest.raises(LiveSocketUnavailableError):
                    await anext(
                        stream_live_events(
                            client, UID, 123, 30, stats=stats, cookie_store=store
                        )
                    )
                assert seen[-1] == value
            open_ws.assert_not_called()
    assert len(seen) == store.load.call_count


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure"])
async def test_trace_ws_delivery_and_duplicate(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, outcome: str
) -> None:
    caplog.set_level(logging.INFO)
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0])
    await monitor.tick()
    if outcome == "failure":
        messenger.failed.update(monitor.service.targets.live_targets(UID))
    room = monitor.store.account(UID).room_id
    fetch.return_value[UID] = replace(
        fetch.return_value[UID], live=True, live_time=int(clock[0])
    )
    await monitor.handle_signal(UID, room, "LIVE")
    trace = re.search(r"Bili live ws trace=([a-f0-9]+)", caplog.text)
    assert trace is not None
    for stage in ("verification", "dispatch", "delivery"):
        assert f"Bili live {stage} trace={trace[1]}" in caplog.text
    assert (
        "succeeded=1 failed=0" if outcome == "success" else "succeeded=0 failed=1"
    ) in caplog.text
    clock[0] += 5
    await monitor.handle_signal(UID, room, "LIVE")
    assert "duplicate=True" in caplog.text
    assert len(messenger.calls) == 1


@pytest.mark.asyncio
async def test_trial_observes_without_delivery_targets(tmp_path: Path) -> None:
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0] + 1)
    targets = monitor.service.targets
    for target in targets.live_targets(UID):
        targets.preferences.set_category_muted(
            target, UID, LIVE_REMINDER_PREFERENCE, muted=True
        )
    await monitor.tick()
    fetch.assert_not_awaited()
    clock[0] += 1
    await monitor.tick()
    room = eligible_rooms(monitor, observe_trial=True)[UID]
    assert not eligible_rooms(monitor)
    await monitor.handle_signal(UID, room, "LIVE")
    fetch.assert_awaited_once_with([UID])
    assert not messenger.calls
    clock[0] += 86400
    assert not eligible_rooms(monitor, observe_trial=True)


@pytest.mark.asyncio
async def test_trial_window_and_unsubscribe_during_verification(tmp_path: Path) -> None:
    monitor, clock, fetch, messenger = _monitor(tmp_path)
    _configure(monitor, clock[0] + 1)
    await monitor.tick()
    assert not eligible_rooms(monitor)
    clock[0] += 1
    room = eligible_rooms(monitor)[UID]
    targets = monitor.service.targets
    target = targets.live_targets(UID)[0]

    def unsubscribe(_uids: list[int]) -> dict[int, Any]:
        targets.preferences.set_category_muted(
            target, UID, LIVE_REMINDER_PREFERENCE, muted=True
        )
        return {
            UID: replace(fetch.return_value[UID], live=True, live_time=int(clock[0]))
        }

    fetch.side_effect = unsubscribe
    fetch.reset_mock()
    await monitor.handle_signal(UID, room, "LIVE")
    assert not messenger.calls
    assert not eligible_rooms(monitor)
    targets.preferences.set_category_muted(
        target, UID, LIVE_REMINDER_PREFERENCE, muted=False
    )
    clock[0] += 86399
    assert eligible_rooms(monitor) == {UID: room}
    clock[0] += 1
    assert not eligible_rooms(monitor)
    await monitor.handle_signal(UID, room, "LIVE")
    fetch.assert_awaited_once_with([UID])


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.ONEBOT, Platform.QQ_OFFICIAL])
async def test_one_private_target_two_accounts(
    tmp_path: Path, platform: Platform
) -> None:
    monitor, clock, fetch, _ = _monitor(tmp_path)
    _configure(monitor, clock[0])
    targets = monitor.service.targets
    actor = ActorRef(platform, "test", account_id="bot")
    target = private_conversation_for_actor(actor)
    features = replace(
        targets.features,
        group_features={},
        actor_features={actor: frozenset({"bili_push"})},
    )
    other = UID + 1
    rule = next(iter(targets.configured_group_rules().values()))
    configured = replace(
        targets.configured_targets,
        group_rules={},
        private_rules={
            target: replace(rule, uids=frozenset({UID, other})),
        },
    )
    targets = replace(targets, features=features, configured_targets=configured)
    monitor.service.targets = targets
    for uid in (UID, other):
        targets.preferences.set_category_muted(
            target, uid, LIVE_REMINDER_PREFERENCE, muted=False
        )
    fetch.return_value[other] = replace(
        fetch.return_value[UID], uid=other, room_id=700003
    )
    await monitor.tick()
    fetch.assert_awaited_once_with([UID, other])
    assert eligible_rooms(monitor) == {UID: 700002}
    monitor.service.config = monitor.service.config.model_copy(
        update={"live_socket": BiliLiveSocketConfig(enabled=True, uids=[UID, other])}
    )
    assert eligible_rooms(monitor) == {UID: 700002, other: 700003}
    monitor.ingest(_preview())
    monitor.socket_rooms[UID] = 700002
    clock[0] += 600
    monitor.socket_heartbeat[UID] = clock[0]
    await monitor.tick(shared_due=True)
    fetch.assert_awaited_with([other])
    monitor.socket_rooms[other] = 700003
    clock[0] += 10
    monitor.socket_heartbeat[other] = clock[0]
    fetch.reset_mock()
    await monitor.tick(shared_due=True)
    fetch.assert_not_awaited()
    clock[0] += 60
    await monitor.tick(shared_due=True)
    fetch.assert_awaited_with([UID, other])

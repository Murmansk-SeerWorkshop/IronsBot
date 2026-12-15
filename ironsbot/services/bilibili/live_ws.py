# SPDX-License-Identifier: MIT
"""Application-owned live connections. Socket events are hints, never notices."""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from ironsbot.services.bilibili.live import BiliLiveMonitor

LiveEvent = Literal["authenticated", "heartbeat", "LIVE", "PREPARING"]
if TYPE_CHECKING:
    Connect = Callable[[int, int, int], AsyncGenerator[LiveEvent, None]]

logger = logging.getLogger(__name__)
TRIAL_SECONDS = 86400
_LONG_BACKOFF_SECONDS = 900


class LiveSocketUnavailableError(ConnectionError):
    """Only normalized diagnostics cross the HTTP boundary."""

    def __init__(self, reason: str, retry_after: float) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


def socket_uids(monitor: BiliLiveMonitor) -> set[int]:
    cfg = monitor.service.config.live_socket
    if not cfg.enabled:
        return set()
    if cfg.trial_start is not None:
        if cfg.trial_uid is None or cfg.uids:
            return set()
        elapsed = monitor.clock() - cfg.trial_start.timestamp()
        return {cfg.trial_uid} if 0 <= elapsed < TRIAL_SECONDS else set()
    return set(cfg.uids) if cfg.trial_uid is None else set()


def eligible_rooms(
    monitor: BiliLiveMonitor, *, observe_trial: bool = False
) -> dict[int, int]:
    targets = monitor.service.targets
    rooms = {}
    for uid in socket_uids(monitor).intersection(targets.monitored_uids()):
        if targets.live_targets(uid) or (
            observe_trial and uid == monitor.service.config.live_socket.trial_uid
        ):
            account = monitor.store.account(uid)
            if account.room_id > 0 and account.status is not None:
                rooms[uid] = account.room_id
    return rooms


async def _consume(
    monitor: BiliLiveMonitor, connect: Connect, uid: int, room: int
) -> None:
    cfg = monitor.service.config.live_socket
    async with aclosing(connect(uid, room, cfg.heartbeat_seconds)) as events:
        async for event in events:
            if eligible_rooms(monitor, observe_trial=True).get(uid) != room:
                return
            monitor.socket_counts[uid, event] += 1
            if event == "heartbeat":
                monitor.socket_rooms[uid] = room
                monitor.socket_heartbeat[uid] = monitor.clock()
            elif event in ("LIVE", "PREPARING"):
                monitor.service.stats.event("ws_event")
                await monitor.handle_signal(uid, room, event)
            count = monitor.socket_counts[uid, event]
            if event != "heartbeat" or count == 1 or count % 20 == 0:
                logger.info(
                    "Bili live socket uid=%d room=%d event=%s count=%d",
                    uid,
                    room,
                    event,
                    count,
                )


async def _watch(
    monitor: BiliLiveMonitor, connect: Connect, uid: int, room: int
) -> None:
    cfg = monitor.service.config.live_socket
    attempt = 0
    while eligible_rooms(monitor, observe_trial=True).get(uid) == room:
        connected_at = monitor.clock()
        minimum = 0.0
        reason = "closed"
        try:
            await _consume(monitor, connect, uid, room)
        except LiveSocketUnavailableError as error:
            reason, minimum = error.reason, error.retry_after
        except Exception as error:  # noqa: BLE001 - isolate transport errors, never print tokens
            reason = type(error).__name__
        finally:
            if monitor.socket_rooms.pop(uid, None) is not None and (
                monitor.clock() - connected_at >= 2 * cfg.heartbeat_seconds
            ):
                attempt = 0
            monitor.socket_heartbeat.pop(uid, None)
        monitor.socket_counts[uid, "disconnect"] += 1
        delays = cfg.reconnect_seconds
        retry = max(minimum, delays[min(attempt, len(delays) - 1)])
        if attempt >= len(delays):
            retry = max(retry, _LONG_BACKOFF_SECONDS)
        logger.warning(
            "Bili live socket uid=%d room=%d reason=%s retry=%ss fallback=http",
            uid,
            room,
            reason,
            retry,
        )
        await asyncio.sleep(retry)
        attempt += 1


async def run_live_sockets(monitor: BiliLiveMonitor, connect: Connect) -> None:
    cfg = monitor.service.config.live_socket
    if not cfg.enabled:
        return
    tasks: dict[int, tuple[int, asyncio.Task[None]]] = {}
    try:
        while True:
            now = monitor.clock()
            expiry = (
                cfg.trial_start.timestamp() + TRIAL_SECONDS if cfg.trial_start else None
            )
            if expiry is not None and now >= expiry:
                logger.info(
                    "Bili live trial expired uid=%d end=%d fallback=http",
                    cfg.trial_uid,
                    expiry,
                )
                return
            rooms = eligible_rooms(monitor, observe_trial=True)
            for uid, (room, task) in list(tasks.items()):
                if task.done() or rooms.get(uid) != room:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    del tasks[uid]
            for uid, room in rooms.items():
                if uid not in tasks:
                    tasks[uid] = (
                        room,
                        monitor.service.spawn(
                            _watch(monitor, connect, uid, room),
                            name=f"bilibili-live-ws-{uid}",
                        ),
                    )
            await asyncio.sleep(min(5, expiry - now) if expiry else 5)
    finally:
        for _, task in tasks.values():
            task.cancel()
        await asyncio.gather(
            *(task for _, task in tasks.values()), return_exceptions=True
        )

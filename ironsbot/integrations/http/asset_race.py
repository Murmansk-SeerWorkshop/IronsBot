# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ironsbot.services.seer.asset_diagnostics import asset_source
from ironsbot.services.seer.images import (
    ImageSourceError,
    ImageSourceStatusError,
    RetryableImageSourceError,
    is_retryable_image_error,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .asset_health import AssetHealth


class UnavailableRouteError(ImageSourceError):
    """No reliable mapping. Do not override a real upstream status."""


@dataclass(frozen=True)
class Route:
    name: str
    fetch: Callable[[], Awaitable[bytes]]


async def _attempt(
    route: Route, health: AssetHealth
) -> tuple[bytes | ImageSourceError, str]:
    outcome = None
    asset_source.set(route.name)
    try:
        data = await route.fetch()
    except ImageSourceError as error:
        if is_retryable_image_error(error):
            outcome = False
        return error, route.name
    else:
        outcome = True
        return data, asset_source.get()
    finally:
        health.finish(route.name, success=outcome)


def _priority(error: ImageSourceError) -> int:
    if isinstance(error, UnavailableRouteError):
        return -1
    if is_retryable_image_error(error):
        return 2
    return int(
        not isinstance(error, ImageSourceStatusError)
        or error.status_code not in {404, 410}
    )


async def race(  # noqa: C901, PLR0912 - keep lane ownership and cancellation together
    routes: list[Route],
    health: AssetHealth,
    *,
    second: float = 0.3,
    third: float = 0.8,
    hedge: bool = True,
) -> bytes:
    # Each deadline opens another lane. Failures refill open lanes immediately.
    clock = asyncio.get_running_loop().time
    start = clock()
    deadlines = [start + third, start + second] if hedge else []
    lanes = 1 + len(deadlines)
    pending: set[asyncio.Task[tuple[bytes | ImageSourceError, str]]] = set()
    remaining = iter(routes)
    failures: list[ImageSourceError] = []
    exhausted = False
    winner = None
    async with asyncio.TaskGroup() as group:
        while True:
            while deadlines and deadlines[-1] <= clock():
                deadlines.pop()
            while not exhausted and len(pending) < lanes - len(deadlines):
                route = next(remaining, None)
                if route is None:
                    exhausted = True
                elif health.begin(route.name):
                    pending.add(group.create_task(_attempt(route, health)))
            if not pending:
                break
            delay = (
                max(0, deadlines[-1] - clock()) if deadlines and not exhausted else None
            )
            done, pending = await asyncio.wait(
                pending, timeout=delay, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                result, source = task.result()
                if isinstance(result, bytes):
                    winner = result
                    asset_source.set(source)
                    break
                failures.append(result)
            if winner is not None:
                for task in pending:
                    task.cancel()
                break
    if winner is not None:
        return winner
    if failures:
        raise max(failures, key=_priority)
    # Keep one recovery path if every source is temporarily unavailable.
    if routes:
        result, source = await _attempt(routes[0], health)
        if isinstance(result, bytes):
            asset_source.set(source)
            return result
        raise result
    raise RetryableImageSourceError("素材来源暂时降级")

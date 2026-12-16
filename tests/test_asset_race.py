# SPDX-License-Identifier: MIT
import asyncio
from functools import partial

import pytest

from ironsbot.integrations.http.asset_health import AssetHealth
from ironsbot.integrations.http.asset_race import Route, UnavailableRouteError, race
from ironsbot.services.seer.asset_diagnostics import asset_source
from ironsbot.services.seer.images import ImageSourceError, ImageSourceStatusError


@pytest.mark.asyncio
async def test_three_lanes_start_from_one_deadline_and_cancel_losers() -> None:
    clock = asyncio.get_running_loop().time
    starts: dict[str, float] = {}
    stopped: set[str] = set()
    start = clock()

    async def read(name: str) -> bytes:
        starts[name] = clock() - start
        if name == "mirror":
            return b"checked"
        try:
            await asyncio.Event().wait()
        finally:
            stopped.add(name)
        raise AssertionError

    routes = [
        Route(name, partial(read, name))
        for name in ("raw", "official", "mirror", "extra")
    ]
    async with asyncio.timeout(3):
        assert await race(routes, AssetHealth()) == b"checked"
    assert list(starts) == ["raw", "official", "mirror"]
    assert starts["official"] >= 0.29  # noqa: PLR2004
    assert starts["mirror"] >= 0.79  # noqa: PLR2004
    assert stopped == {"raw", "official"}
    assert asset_source.get() == "mirror"


@pytest.mark.asyncio
async def test_fast_failure_refills_without_waiting_and_success_stops() -> None:
    calls: list[str] = []

    async def read(name: str) -> bytes:
        calls.append(name)
        if name == "raw":
            raise ImageSourceStatusError(404, "missing")
        if name == "bad":
            raise ImageSourceError("invalid")
        return b"checked"

    routes = [
        Route(name, partial(read, name)) for name in ("raw", "bad", "mirror", "extra")
    ]
    health = AssetHealth()
    async with asyncio.timeout(1):
        for _ in range(5):
            assert await race(routes, health, second=5, third=10) == b"checked"
    assert calls == ["raw", "bad", "mirror"] * 5
    assert not health.degraded("raw")
    assert not health.degraded("bad")


@pytest.mark.asyncio
async def test_unmapped_backup_preserves_missing_status() -> None:
    async def missing() -> bytes:
        raise ImageSourceStatusError(404, "missing")

    async def unmapped() -> bytes:
        raise UnavailableRouteError

    with pytest.raises(ImageSourceStatusError, match="404"):
        await race([Route("raw", missing), Route("unity", unmapped)], AssetHealth())

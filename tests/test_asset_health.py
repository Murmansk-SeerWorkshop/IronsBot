# SPDX-License-Identifier: MIT

import asyncio

import pytest

from ironsbot.app.lifecycle import TaskOwner
from ironsbot.integrations.http import asset_health


def test_source_isolation_and_validated_reset() -> None:
    health = asset_health.AssetHealth()
    for result in (False, False, True, False, None, False, None):
        assert health.begin("a")
        health.finish("a", success=result)
        assert not health.degraded("a")
    assert health.begin("a")
    health.finish("a", success=False)
    assert health.degraded("a")
    assert not health.begin("a")
    assert not health.degraded("b")
    assert health.begin("b")


def test_demand_probe_backoff_and_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100
    monkeypatch.setattr(asset_health, "monotonic", lambda: now)
    health = asset_health.AssetHealth()
    for _ in range(4):
        assert health.begin("a")
    for _ in range(3):
        health.finish("a", success=False)
    now += 1
    health.finish("a", success=False)
    for delay in (59, 120, 240, 480, 600, 600):
        now += delay - 1
        assert not health.begin("a")
        now += 1
        assert health.degraded("a")
        assert health.begin("a")
        assert not health.begin("a")
        health.finish("a", success=None)
        assert health.degraded("a")
        assert health.begin("a")
        health.finish("a", success=False)
    now += 600
    assert health.begin("a")
    health.finish("a", success=True)
    assert not health.degraded("a")
    assert health.begin("a")
    assert health.begin("a")


@pytest.mark.asyncio
async def test_background_probe_recovers_without_new_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = TaskOwner()
    health = asset_health.AssetHealth()
    health.spawn = owner.create
    now = 0.0
    monkeypatch.setattr(asset_health, "monotonic", lambda: now)
    delays: list[float] = []

    async def advance(seconds: float) -> None:
        nonlocal now
        now += seconds
        delays.append(seconds)

    async def check() -> bool:
        return len(delays) > 1

    monkeypatch.setattr(asyncio, "sleep", advance)
    health.remember("raw", check)
    for _ in range(3):
        health.finish("raw", success=False)
    assert len(owner.tasks) == 1
    await asyncio.gather(*owner.tasks)
    assert delays == [60, 120]
    assert not health.degraded("raw")

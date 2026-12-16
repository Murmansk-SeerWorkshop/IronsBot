# SPDX-License-Identifier: MIT
import asyncio
import hashlib
import threading
from dataclasses import replace

import httpx
import pytest

from ironsbot.integrations.http import official_seer_assets as art
from ironsbot.services.seer.images import (
    ImageSourceError,
    PublishedRenderAssetSnapshot,
    RetryableImageSourceError,
)

VERSION = "20261216000000"


def test_index_rejects_other_version() -> None:
    data = (
        b"OOY\0\x05\x001.5.2"
        + bytes(7)
        + b"\x0e\x00DefaultPackage\x0e\x00"
        + VERSION.encode()
        + bytes(8)
    )
    assert art.parse_index(data, VERSION) == {}
    with pytest.raises(ValueError, match=r"^$"):
        art.parse_index(data, "20261217000000")


@pytest.mark.asyncio
async def test_version_bound_resolution() -> None:
    blob = "1" * 40
    source = "repo@rev:newseer/assets/game/ui/autocard/s2chip/1.png#blob:" + blob
    row = ["2" * 32, 123, "3" * 64, 32, 32, "4" * 64]
    snapshot = PublishedRenderAssetSnapshot(
        {},
        "rev",
        frozenset(),
        package_version=VERSION,
        official_assets={"version": VERSION, "rows": {source: row}},
    )
    async with httpx.AsyncClient() as client:
        assets = art.OfficialSeerAssets(
            client, spawn=asyncio.create_task, source_getter=lambda *_: source
        )
        match = assets.resolve("pet_head", "1", snapshot, blob)
        assert match and match[0].name == row[0]
        indexed = replace(
            snapshot,
            official_assets={"version": VERSION, "locations": {match[1].path: row[:2]}},
        )
        located = assets.resolve("pet_head", "1", indexed, blob)
        assert located and located[0] == art.Bundle("2" * 32, 123, "", VERSION)
        assert not located[1].rgba and located[1].blob == blob
        assert assets.resolve("pet_head", "1", snapshot, "5" * 40) is None
        for changed in (
            replace(snapshot, official_assets={}),
            replace(snapshot, package_version="20261217000000"),
        ):
            fallback = assets.resolve("pet_head", "1", changed, blob)
            assert fallback and not fallback[0].name
            assert fallback[0].version == changed.package_version


@pytest.mark.asyncio
async def test_late_bundle_join(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    calls = []
    data = b"fixture"
    bundle = art.Bundle("bundle", len(data), hashlib.sha256(data).hexdigest(), VERSION)
    first = art.Texture("assets/a.png", "a", (1, 1), "a")
    second = replace(first, path="assets/b.png")

    def decode(_: bytearray, items: tuple[art.Texture, ...]) -> dict[str, bytes]:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(3)
        return {item.path: item.path.encode() for item in items}

    def respond(req: httpx.Request) -> httpx.Response:
        calls.append(req.url)
        return httpx.Response(200, content=data)

    monkeypatch.setattr(art, "_decode", decode)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assets = art.OfficialSeerAssets(client, spawn=asyncio.create_task)
        one = asyncio.create_task(assets.fetch(bundle, first))
        await asyncio.wait_for(started.wait(), 3)
        loop.call_soon(release.set)
        assert await assets.fetch(bundle, second) == second.path.encode()
        assert await one == first.path.encode()
        assert await assets.fetch(bundle, first) == first.path.encode()
        assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 429, 503])
async def test_health_errors(status: int) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status))
    ) as client:
        assets = art.OfficialSeerAssets(client, spawn=asyncio.create_task)
        with pytest.raises(ImageSourceError) as error:
            await assets.fetch(
                art.Bundle("bundle", 1, "a"), art.Texture("x", "x", (1, 1), "")
            )
        assert isinstance(error.value, RetryableImageSourceError) == (
            status != httpx.codes.NOT_FOUND
        )

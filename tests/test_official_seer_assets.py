# SPDX-License-Identifier: MIT
"""Official bundles must be shared and authenticated before decoding."""

import asyncio
import hashlib
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from ironsbot.app.lifecycle import TaskOwner
from ironsbot.integrations.http import official_seer_assets as assets
from ironsbot.services.seer.images import ImageSourceError, PublishedRenderAssetSnapshot


@pytest.mark.asyncio
async def test_soulmark_official_index_selects_texture_not_sprite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unity = pytest.importorskip("UnityPy")
    snapshot = PublishedRenderAssetSnapshot(
        {}, "release", frozenset(), package_version="20261230235853"
    )
    async with httpx.AsyncClient() as client:
        source = assets.OfficialSeerAssets(client, spawn=TaskOwner().create)
        match = source.resolve("soulmark_icon", "307", snapshot, None)
        assert match
        bundle, texture = match
        assert bundle.version == snapshot.package_version and not bundle.name
        assert source.resolve("soulmark_icon", "../307", snapshot, None) is None
        assert source.resolve("soulmark_icon", "307", snapshot, "bad") is None
    path = "assets/art/ui/assets/effecticon/307.png"
    assert texture.path == path

    class Texture2D:
        image = Image.new("RGBA", (3, 2), "blue")

    obj = SimpleNamespace(
        type=SimpleNamespace(name="Texture2D"), deref_parse_as_object=Texture2D
    )
    sprite = SimpleNamespace(type=SimpleNamespace(name="Sprite"))
    container = SimpleNamespace(items=lambda: [(path, sprite), (path, obj)])
    monkeypatch.setattr(unity.classes, "Texture2D", Texture2D)
    monkeypatch.setattr(unity, "load", lambda _: SimpleNamespace(container=container))
    assert path in assets._decode(bytearray(), (texture,))


def test_atlas_sprite_must_match_published_pixels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unity = pytest.importorskip("UnityPy")
    path = "assets/art/ui/assets/pettype/10.png"

    class Sprite:
        image = Image.new("RGBA", (3, 2), "blue")

    obj = SimpleNamespace(
        type=SimpleNamespace(name="Sprite"), deref_parse_as_object=Sprite
    )
    monkeypatch.setattr(unity.classes, "Sprite", Sprite)
    monkeypatch.setattr(unity, "load", lambda _: SimpleNamespace(container={path: obj}))
    digest = hashlib.sha256(Sprite.image.tobytes()).hexdigest()
    texture = assets.Texture(path, "0" * 40, Sprite.image.size, digest)
    assert path in assets._decode(bytearray(), (texture,))
    for invalid in (
        replace(texture, rgba="a" * 64),
        replace(texture, size=(2, 3)),
        replace(texture, rgba=""),
    ):
        assert not assets._decode(bytearray(), (invalid,))


@pytest.mark.asyncio
async def test_bundle_shared_across_keys_and_waiter_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    match = assets.official_texture("pet_body", "1400224")
    neighbor = assets.official_texture("pet_body", "1400207")
    assert match and neighbor
    real, first = match
    _, second = neighbor
    content = b"fixture"
    bundle = replace(
        real, size=len(content), sha256=hashlib.sha256(content).hexdigest()
    )
    monkeypatch.setitem(assets._CATALOG, bundle, (first, second))
    monkeypatch.setattr(
        assets,
        "_decode",
        lambda _, entries: {item.path: item.path.encode() for item in entries},
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        started.set()
        await release.wait()
        return httpx.Response(200, content=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        source = assets.OfficialSeerAssets(client, spawn=TaskOwner().create)
        abandoned = asyncio.create_task(source.fetch(bundle, first))
        await started.wait()
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        release.set()
        assert await source.fetch(bundle, second) == second.path.encode()
        assert await source.fetch(bundle, first) == first.path.encode()
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"x", b"x" * 128])
async def test_invalid_bundle_never_reaches_decoder(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    match = assets.official_texture("mintmark", "10001")
    assert match
    original, texture = match
    bundle = replace(original, size=1)

    def forbidden(*_args: object) -> None:
        pytest.fail("unverified bundle reached the decoder")

    monkeypatch.setattr(assets, "_decode", forbidden)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as client:
        with pytest.raises(ImageSourceError):
            await assets.OfficialSeerAssets(client, spawn=TaskOwner().create).fetch(
                bundle, texture
            )

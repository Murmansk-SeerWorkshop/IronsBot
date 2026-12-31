# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import hashlib
from functools import partial
from typing import TYPE_CHECKING

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from ironsbot.app.lifecycle import TaskOwner
from ironsbot.integrations.http.clients import HttpClients
from ironsbot.integrations.http.seer_images import HttpSeerImageSource
from ironsbot.integrations.seer_data.pet_display_data import _load_soulmark_icons
from ironsbot.integrations.storage.seer_assets import (
    SeerAssetStore,
    SeerAssetStoreLimits,
)
from ironsbot.integrations.storage.verified_file_cache import VerifiedFileCache
from ironsbot.services.seer.images import ImageSourceError, placeholder_image

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("legacy", [True, False])
def test_soulmark_mapping_uses_only_shared_ids(*, legacy: bool) -> None:
    engine = create_engine("sqlite://")
    expected = 307
    with Session(engine) as session:
        session.execute(
            text("""CREATE TABLE soulmark_icon (
            soulmark_id INTEGER, pet_id INTEGER, effect_id INTEGER, icon_id INTEGER,
            source TEXT, updated_at REAL)""")
        )
        session.execute(
            text("INSERT INTO soulmark_icon VALUES (321,300,999,307,'x',1)")
        )
        if legacy:
            for column in ("icon_png", "flash_icon_png", "unity_icon_png"):
                session.execute(text(f"ALTER TABLE soulmark_icon ADD {column} BLOB"))
        assert _load_soulmark_icons(session, 300, [321])[321].icon_id == expected
    engine.dispose()


def _store(
    client: httpx.AsyncClient, directory: Path
) -> tuple[SeerAssetStore, HttpClients]:
    clients = HttpClients(cache=client, origin=client, bilibili=client)
    cache = VerifiedFileCache(directory / "manifest", 1024 * 1024)
    clients.flash_manifest.persist = partial(cache.put, "index")
    clients.flash_manifest.restore = partial(cache.get, "index")
    source = HttpSeerImageSource(clients, asset_snapshot_getter=lambda: None)
    return SeerAssetStore(
        source,
        directory / "images",
        SeerAssetStoreLimits(65536, 1024 * 1024, 4, 300),
        spawn=TaskOwner().create,
    ), clients


@pytest.mark.asyncio
async def test_flash_verified_mirror_refresh_restart_and_withdrawal(
    tmp_path: Path,
) -> None:
    png = placeholder_image("pet_head")
    wrong = placeholder_image("pet_body")
    offline = False
    withdrawn = False
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if offline:
            raise httpx.ConnectError("offline")
        if request.url.path.endswith("/manifest.json"):
            entry = {
                "path": "effectIcon/307.png",
                "sha256": hashlib.sha256(png).hexdigest(),
                "swf_sha256": None,
            }
            return httpx.Response(
                200, json={"icons": {} if withdrawn else {"307": entry}}
            )
        assert request.url.path.endswith("/effectIcon/307.png")
        return httpx.Response(
            200,
            content=wrong if request.url.host == "raw.githubusercontent.com" else png,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        store, clients = _store(client, tmp_path)

        async def fetch() -> bytes:
            return await store.fetch("flash_soulmark_icon", "307", fallback=False)

        assert await asyncio.gather(fetch(), fetch()) == [png, png]
        assert await fetch() == png
        assert calls == [
            "https://raw.githubusercontent.com/Murmansk-SeerWorkshop/seer-flash-assets/main/manifest.json",
            "https://raw.githubusercontent.com/Murmansk-SeerWorkshop/seer-flash-assets/main/effectIcon/307.png",
            "https://cdn.jsdelivr.net/gh/Murmansk-SeerWorkshop/seer-flash-assets@main/effectIcon/307.png",
        ]
        offline = True
        store, clients = _store(client, tmp_path)
        assert await fetch() == png
        assert all(url.endswith("/manifest.json") for url in calls[3:])
        offline = False
        (cached,) = (tmp_path / "images").glob("*.bin")
        cached.write_bytes(wrong)
        store, clients = _store(client, tmp_path)
        assert await fetch() == png
        assert calls[-1].endswith("/effectIcon/307.png")
        png = placeholder_image("element_type")
        clients.flash_manifest._expires = 0
        assert await fetch() == png
        withdrawn = True
        clients.flash_manifest._expires = 0
        with pytest.raises(ImageSourceError):
            await fetch()


@pytest.mark.asyncio
async def test_flash_rejects_invalid_then_recovers(tmp_path: Path) -> None:
    png = placeholder_image("pet_head")
    entry = {"path": "effectIcon/307.png"}
    bad = True

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/manifest.json"):
            return httpx.Response(200, json={"icons": {"307": entry}})
        return httpx.Response(200, content=b"corrupt" if bad else png)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        store, clients = _store(client, tmp_path)

        async def fetch() -> bytes:
            return await store.fetch("flash_soulmark_icon", "307", fallback=False)

        with pytest.raises(ImageSourceError, match="SHA-256"):
            await fetch()
        entry.update(path="../307.png", sha256=hashlib.sha256(png).hexdigest())
        clients.flash_manifest._expires = 0
        with pytest.raises(ImageSourceError, match="清单"):
            await fetch()
        entry["path"] = "effectIcon/307.png"
        clients.flash_manifest._expires = 0
        with pytest.raises(ImageSourceError, match="校验失败"):
            await fetch()
        bad = False
        assert await fetch() == png

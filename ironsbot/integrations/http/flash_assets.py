# SPDX-License-Identifier: MIT
"""Resolve independently published Flash PNGs, never SWFs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

from httpx import HTTPError

from ironsbot.services.seer.images import (
    ImageSourceError,
    PreparedImageRequest,
    placeholder_image,
    validate_image_data,
)

from .asset_race import Route, race
from .seer_image_attempts import asset_attempt

if TYPE_CHECKING:
    from collections.abc import Callable

    from .clients import HttpClients

_REPO = "Murmansk-SeerWorkshop/seer-flash-assets"
_ROOTS = (
    ("flash-raw", f"https://raw.githubusercontent.com/{_REPO}/main/"),
    ("flash-jsdelivr", f"https://cdn.jsdelivr.net/gh/{_REPO}@main/"),
)
_MAX_BYTES = 4 * 1024 * 1024
_REFRESH_SECONDS = 300
_RETRY_SECONDS = 15


def _parse(data: bytes) -> dict[str, object]:
    try:
        icons = json.loads(data)["icons"]
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        message = "Flash 清单无效"
        raise ImageSourceError(message) from exc
    if not isinstance(icons, dict):
        message = "Flash 清单缺少图标表"
        raise ImageSourceError(message)
    return icons


async def _read(clients: HttpClients, label: str, url: str) -> bytes:
    try:
        with asset_attempt(label):
            async with (
                asyncio.timeout(8),
                clients.seer_asset_slots,
                clients.origin.stream("GET", url, follow_redirects=False) as response,
            ):
                response.raise_for_status()
                data = bytearray()
                async for block in response.aiter_bytes():
                    if len(data) + len(block) > _MAX_BYTES:
                        message = "Flash 素材过大"
                        raise ImageSourceError(message)
                    data.extend(block)
                return bytes(data)
    except (HTTPError, TimeoutError) as exc:
        message = "Flash 素材请求失败"
        raise ImageSourceError(message) from exc


async def _png(clients: HttpClients, label: str, url: str, digest: str) -> bytes:
    data = await _read(clients, label, url)
    if (
        not data.startswith(b"\x89PNG\r\n\x1a\n")
        or hashlib.sha256(data).hexdigest() != digest
    ):
        message = "Flash PNG 校验失败"
        raise ImageSourceError(message)
    validate_image_data(data)
    return data


class FlashManifest:
    """One refresh per client pool, shared across immutable render sessions."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._expires = 0.0
        self._icons: dict[str, object] | None = None
        self.restore: Callable[[], bytes | None] | None = None
        self.persist: Callable[[bytes], None] | None = None

    async def _refresh(self, clients: HttpClients) -> None:
        async with self._lock:
            if time.monotonic() < self._expires:
                return
            # Prefer main; a lagging CDN must not win a race against a fresh index.
            for label, root in _ROOTS:
                try:
                    data = await _read(clients, label, root + "manifest.json")
                    icons = _parse(data)
                except ImageSourceError:
                    continue
                self._icons = icons
                self._expires = time.monotonic() + _REFRESH_SECONDS
                if self.persist:
                    with suppress(OSError):
                        await asyncio.to_thread(self.persist, data)
                return
            if self._icons is None and self.restore:
                with suppress(OSError, ImageSourceError):
                    if saved := await asyncio.to_thread(self.restore):
                        self._icons = _parse(saved)
            self._expires = time.monotonic() + _RETRY_SECONDS

    def prepare(
        self, clients: HttpClients, key: str, *, fallback: bool
    ) -> PreparedImageRequest:
        substitute = (
            partial(placeholder_image, "flash_soulmark_icon") if fallback else None
        )

        async def resolve() -> PreparedImageRequest:
            if not re.fullmatch("[1-9][0-9]*", key):
                message = "Flash 图标 ID 无效"
                raise ImageSourceError(message)
            await self._refresh(clients)
            entry = (self._icons or {}).get(key)
            path = f"effectIcon/{key}.png"
            if not isinstance(entry, dict) or entry.get("path") != path:
                message = "Flash 清单未提供该图标"
                raise ImageSourceError(message)
            digest = entry.get("sha256")
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                message = "Flash 图标缺少有效 SHA-256"
                raise ImageSourceError(message)
            routes = [
                Route(label, partial(_png, clients, label, root + path, digest))
                for label, root in _ROOTS
            ]
            return PreparedImageRequest(
                f"{_REPO}:png:{digest}",
                partial(race, routes, clients.seer_health),
                fallback=substitute,
                sha256=digest,
            )

        async def fetch() -> bytes:
            return await (await resolve()).fetch()

        return PreparedImageRequest(_REPO, fetch, fallback=substitute, resolve=resolve)

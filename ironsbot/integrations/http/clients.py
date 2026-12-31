# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import logging
import ssl
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy

from hishel.httpx import AsyncCacheClient
from httpx import AsyncClient

from .asset_health import AssetHealth
from .flash_assets import FlashManifest

logger = logging.getLogger(__name__)

# HTTPX otherwise builds a fresh SSL context for every long-lived client.  The
# cache and origin clients use the same system trust store, so one immutable
# process-wide context avoids repeated CA bundle loading during startup.
_DEFAULT_TLS_CONTEXT = ssl.create_default_context()


def _cache_client() -> AsyncClient:
    return AsyncCacheClient(verify=_DEFAULT_TLS_CONTEXT)


def _origin_client() -> AsyncClient:
    return AsyncClient(verify=_DEFAULT_TLS_CONTEXT)


def _bilibili_client() -> AsyncClient:
    # Login state belongs to the explicit cookie store, not a shared HTTP jar.
    jar = CookieJar(policy=DefaultCookiePolicy(allowed_domains=()))
    return AsyncClient(verify=_DEFAULT_TLS_CONTEXT, cookies=jar)


@dataclass(slots=True)
class HttpClients:
    cache: AsyncClient = field(default_factory=_cache_client)
    origin: AsyncClient = field(default_factory=_origin_client)
    bilibili: AsyncClient = field(default_factory=_bilibili_client)
    # All render sessions share these limits. Unity reserves two additional slots.
    seer_asset_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(14), init=False
    )
    seer_health: AssetHealth = field(default_factory=AssetHealth, init=False)
    flash_manifest: FlashManifest = field(default_factory=FlashManifest, init=False)
    seer_blob_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(2), init=False
    )
    seer_mirror_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(2), init=False
    )

    async def close(self) -> None:
        for client in (self.cache, self.origin, self.bilibili):
            try:
                await client.aclose()
            except Exception:  # noqa: PERF203
                logger.exception("关闭 HTTP 客户端失败")

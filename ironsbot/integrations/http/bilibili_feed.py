# SPDX-License-Identifier: MIT
"""Use the regular origin client and request counters for every feed page."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from ironsbot.integrations.http.bilibili import (
    fetch_bili_feed,
    fetch_bili_space_feed,
    fetch_bili_update,
)
from ironsbot.services.bilibili.follow_feed import FeedProbe

if TYPE_CHECKING:
    from httpx import AsyncClient

    from ironsbot.core.bilibili import BiliFollowFeedConfig
    from ironsbot.services.bilibili.http_stats import BiliHttpStats
    from ironsbot.services.bilibili.service import BiliFeedResponse


def build_feed_probe(
    client: AsyncClient, config: BiliFollowFeedConfig, stats: BiliHttpStats
) -> FeedProbe:
    async def page(cookie: str, uid: int | None, offset: str) -> BiliFeedResponse:
        if uid is None:
            return await fetch_bili_feed(client, cookie, stats=stats, offset=offset)
        return await fetch_bili_space_feed(client, cookie, uid, offset, stats=stats)

    return FeedProbe(config, page, partial(fetch_bili_update, client, stats=stats))

# SPDX-License-Identifier: MIT
"""Configuration-driven content categories for Bilibili push delivery."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ironsbot.core.time import TZ_CN, clock_window_contains

from .live_preview import LIVE_PREVIEW_CATEGORY, parse_live_preview
from .parser import dynamic_content, item_pub_ts

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ironsbot.core.bilibili import (
        BiliAccountCategorySubscriptionConfig,
        BiliCategoryWindow,
    )


def _matches_window(window: BiliCategoryWindow, timestamp: int, content: str) -> bool:
    if timestamp <= 0:
        return False
    try:
        published = datetime.fromtimestamp(timestamp, tz=TZ_CN)
    except (OverflowError, OSError, ValueError):
        return False
    # Window times are normalized to HH:MM:SS; use the starting weekday.
    start_day = published.date()
    if window.start > window.end and published.time().isoformat() < window.end:
        start_day -= timedelta(days=1)
    weekday = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[start_day.weekday()]
    return (
        weekday in window.weekdays
        and clock_window_contains(
            published,
            start=window.start,
            end=window.end,
            error_message="invalid category window",
        )
        and any(
            re.search(p, content, re.IGNORECASE | re.DOTALL) for p in window.patterns
        )
    )


def classify_dynamic(
    item: Mapping[str, object],
    config: BiliAccountCategorySubscriptionConfig | None,
) -> tuple[str, ...]:
    """Return every configured category whose regex matches the dynamic text."""
    raw = dict(item)
    content = dynamic_content(raw)
    configured = tuple(
        category
        for category, definition in (config.categories.items() if config else ())
        if any(
            re.search(pattern, content, flags=re.IGNORECASE | re.DOTALL)
            for pattern in definition.patterns
        )
        or any(
            _matches_window(window, item_pub_ts(raw), content)
            for window in definition.windows
        )
    )
    if parse_live_preview(raw) is not None:
        return tuple(dict.fromkeys((*configured, LIVE_PREVIEW_CATEGORY)))
    return configured

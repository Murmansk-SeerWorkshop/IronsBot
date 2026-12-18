from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol

from ironsbot.services.bilibili.parser import (
    dynamic_body_hydration_reason,
    dynamic_content,
    dynamic_id,
    dynamic_image_urls,
    item_author_mid,
)

from .revisions import complete_display_body, complete_revision, valid_pictures

logger = logging.getLogger(__name__)
HTTP_OK = 200


class DynamicDetailResponse(Protocol):
    @property
    def status_code(self) -> int: ...

    @property
    def data(self) -> object: ...


DynamicDetailFetcher = Callable[[str, str], Awaitable[DynamicDetailResponse]]


def detail_item(response: DynamicDetailResponse) -> dict[str, Any] | None:
    payload = response.data if isinstance(response.data, Mapping) else {}
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    item = data.get("item") if isinstance(data, Mapping) else None
    return item if isinstance(item, dict) else None


def display_detail(item: dict[str, Any]) -> dict[str, Any] | None:
    """Drop unusable manifests without turning unknown media into a deletion."""
    if not complete_display_body(item):
        return None
    modules = item["modules"]
    dynamic = modules["module_dynamic"]
    major = dynamic.get("major")
    if not isinstance(major, dict):
        return item
    cleaned = dict(major)
    for name, field, key in (("draw", "items", "src"), ("opus", "pics", "url")):
        block = major.get(name)
        if not isinstance(block, dict) or field not in block:
            continue
        if not valid_pictures(block[field], key):
            cleaned[name] = {k: v for k, v in block.items() if k != field}
    updated = {**dynamic, "major": cleaned}
    return {**item, "modules": {**modules, "module_dynamic": updated}}


def preserve_feed_images(
    source: dict[str, Any], display: dict[str, Any]
) -> dict[str, Any]:
    if complete_revision(display) or dynamic_image_urls(display):
        return display
    feed = _feed_major(source)
    modules = display["modules"]
    dynamic = modules["module_dynamic"]
    major = dynamic.get("major")
    major = dict(major) if isinstance(major, dict) else {}
    for name, field, key in (("draw", "items", "src"), ("opus", "pics", "url")):
        block = feed.get(name)
        pictures = block.get(field) if isinstance(block, dict) else None
        if pictures and valid_pictures(pictures, key):
            existing = major.get(name)
            metadata = existing if isinstance(existing, dict) else {}
            major[name] = {**metadata, field: pictures}
            break
    else:
        return display
    return {
        **display,
        "_ironsbot_display_only": True,
        "modules": {**modules, "module_dynamic": {**dynamic, "major": major}},
    }


def _feed_major(source: dict[str, Any]) -> dict[str, Any]:
    modules = source.get("modules")
    dynamic = modules.get("module_dynamic") if isinstance(modules, dict) else None
    major = dynamic.get("major") if isinstance(dynamic, dict) else None
    if not isinstance(major, dict):
        return {}
    return major


def opus_body_without_media(item: dict[str, Any]) -> str | None:
    """Only a complete Opus summary can augment the original draw attachment."""
    modules = item.get("modules")
    dynamic = modules.get("module_dynamic") if isinstance(modules, dict) else None
    major = dynamic.get("major") if isinstance(dynamic, dict) else None
    opus = major.get("opus") if isinstance(major, dict) else None
    if not isinstance(opus, dict) or "pics" in opus:
        return None
    summary = opus.get("summary")
    if not isinstance(summary, dict) or summary.get("has_more"):
        return None
    text = summary.get("text")
    return text if isinstance(text, str) and text.strip() else None


def fill_empty_draw_body(item: dict[str, Any], body: str) -> dict[str, Any]:
    modules = item.get("modules")
    if not isinstance(modules, dict) or dynamic_content(item):
        return item
    dynamic = modules.get("module_dynamic")
    if not isinstance(dynamic, dict):
        return item
    major = dynamic.get("major")
    if not isinstance(major, dict) or not isinstance(major.get("draw"), dict):
        return item
    augmented = {**dynamic, "desc": {"text": body}}
    return {
        **item,
        "_ironsbot_display_only": True,
        "modules": {**modules, "module_dynamic": augmented},
    }


async def hydrate_dynamic_item(  # noqa: PLR0911 - validation exits preserve source
    item: dict[str, Any],
    *,
    cookie: str,
    fetch_detail: DynamicDetailFetcher,
) -> dict[str, Any]:
    """Fill a missing or truncated feed item with its Opus-style detail item."""

    item_id = dynamic_id(item)
    reason = dynamic_body_hydration_reason(item)
    if reason is None or not item_id:
        return item
    original_length = len(dynamic_content(item))

    try:
        response = await fetch_detail(cookie, item_id)
    except Exception:
        logger.exception("Bilibili dynamic detail request failed: %s", item_id)
        return item

    payload = response.data if isinstance(response.data, Mapping) else {}
    api_code = payload.get("code") if isinstance(payload, Mapping) else None
    resolved = detail_item(response)
    if response.status_code != HTTP_OK or api_code != 0 or resolved is None:
        logger.warning(
            "Bilibili dynamic detail unavailable: id=%s http=%s code=%s",
            item_id,
            response.status_code,
            api_code,
        )
        return item
    if dynamic_id(resolved) != item_id:
        logger.warning("Bilibili dynamic detail ID mismatch: expected=%s", item_id)
        return item
    author_mid = item_author_mid(item)
    if author_mid and item_author_mid(resolved) != author_mid:
        logger.warning(
            "Bilibili dynamic detail author mismatch: id=%s expected=%s",
            item_id,
            author_mid,
        )
        return item
    display = display_detail(resolved)
    if display is not None and len(dynamic_content(display)) > original_length:
        return preserve_feed_images(item, display)
    logger.warning("Bilibili dynamic detail rejected: id=%s reason=%s", item_id, reason)
    return item

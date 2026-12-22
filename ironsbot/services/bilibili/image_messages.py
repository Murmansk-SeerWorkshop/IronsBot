# SPDX-License-Identifier: MIT
"""Bilibili image formatting and closeable interactive media streams."""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from typing import TYPE_CHECKING, Any

from ironsbot.core.outbound import BinaryImagePart, OutboundMessage, RemoteImagePart
from ironsbot.services.bilibili.parser import dynamic_image_urls
from ironsbot.services.messaging.image_collage import ImageCollageError, _original_image

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from ironsbot.services.messaging.image_collage import (
        ImageCollageService,
        PreparedImage,
    )

_LOGGER = logging.getLogger(__name__)


async def _bounded_images(
    original: OutboundMessage, collage: ImageCollageService, *, combine: bool
) -> AsyncGenerator[OutboundMessage, None]:
    urls = tuple(
        part.url for part in original.parts if isinstance(part, RemoteImagePart)
    )
    transform = collage.output_filter
    assert transform is not None

    async def originals() -> AsyncGenerator[PreparedImage, None]:
        for url in urls:
            yield _original_image(url)

    stream = (
        collage.iter_prepared_urls(urls) if combine and len(urls) > 1 else originals()
    )
    try:
        async with aclosing(stream) as images:
            async for part in images:
                try:
                    binary = (
                        _original_image(
                            await collage.fetch_image(
                                part.url, collage.max_source_bytes
                            )
                        )
                        if part.url
                        else part
                    )
                    outputs = await asyncio.to_thread(transform, binary)
                except (ImageCollageError, TimeoutError, ConnectionError):
                    _LOGGER.warning(
                        "Bilibili dynamic image omitted: preparation failed"
                    )
                    continue
                for out in outputs:
                    yield OutboundMessage(
                        (
                            BinaryImagePart(
                                out.content or b"", out.content_type, out.filename
                            ),
                        )
                    )
    except (ImageCollageError, TimeoutError, ConnectionError):
        _LOGGER.warning("Bilibili image delivery omitted: preparation failed")


async def prepare_dynamic_image_message(
    item: dict[str, Any],
    collage: ImageCollageService | None,
    *,
    combine_images: bool = True,
) -> OutboundMessage | None:
    original = render_dynamic_image_message(item)
    if original and collage and collage.output_filter:
        bounded = [
            part
            async for message in _bounded_images(
                original, collage, combine=combine_images
            )
            for part in message.parts
        ]
        return OutboundMessage(tuple(bounded)) if bounded else None
    if original is None or collage is None or not combine_images:
        return original
    urls = tuple(
        part.url for part in original.parts if isinstance(part, RemoteImagePart)
    )
    if len(urls) <= 1:
        return original
    prepared = await collage.prepare_urls(urls)
    parts = tuple(
        RemoteImagePart(image.url)
        if image.url is not None
        else BinaryImagePart(
            image.content or b"",
            image.content_type,
            image.filename,
        )
        for image in prepared
    )
    return OutboundMessage(parts) if parts else None


async def iter_dynamic_image_messages(
    item: dict[str, Any],
    collage: ImageCollageService | None,
    *,
    combine_images: bool = True,
) -> AsyncGenerator[OutboundMessage, None]:
    """Yield each prepared media group without waiting for slower groups."""

    original = render_dynamic_image_message(item)
    if original is None:
        return
    urls = tuple(
        part.url for part in original.parts if isinstance(part, RemoteImagePart)
    )
    if collage and collage.output_filter:
        async with aclosing(
            _bounded_images(original, collage, combine=combine_images)
        ) as stream:
            async for message in stream:
                yield message
        return
    if collage is None or not combine_images or len(urls) <= 1:
        for part in original.parts:
            yield OutboundMessage((part,))
        return
    async with aclosing(collage.iter_prepared_urls(urls)) as images:
        async for image in images:
            part = (
                RemoteImagePart(image.url)
                if image.url is not None
                else BinaryImagePart(
                    image.content or b"", image.content_type, image.filename
                )
            )
            yield OutboundMessage((part,))


def render_dynamic_image_message(item: dict[str, Any]) -> OutboundMessage | None:
    """Render dynamic source images independently from text delivery."""

    try:
        parts = tuple(
            RemoteImagePart(url)
            for raw_url in dynamic_image_urls(item)
            if (url := raw_url.strip().rstrip("]"))
        )
    except (TypeError, ValueError, KeyError):
        _LOGGER.exception("failed to render Bilibili dynamic images")
        return None
    return OutboundMessage(tuple(parts)) if parts else None

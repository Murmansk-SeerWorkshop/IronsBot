# SPDX-License-Identifier: MIT
"""Limit dynamic image payloads before freezing their delivery order."""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from io import BytesIO
from typing import TYPE_CHECKING

from PIL import Image, ImageOps

from ironsbot.services.bilibili.gif_compression import byte_limit, render_dynamic_gif
from ironsbot.services.messaging.image_collage import (
    ImageCollageError,
    PreparedImage,
    _original_image,
)

if TYPE_CHECKING:
    from ironsbot.core.bilibili import BiliImageCompression

_LOGGER = logging.getLogger(__name__)
_MAX_PIXELS = 40_000_000
_JPEG_MAX_SIDE = 65_500


def _jpeg(image: Image.Image, config: BiliImageCompression, limit: int) -> bytes:
    current = image
    # JPEG encoders cannot represent a dimension above 65500 pixels.
    if max(image.size) > _JPEG_MAX_SIDE:
        current = image.copy()
        current.thumbnail((_JPEG_MAX_SIDE, _JPEG_MAX_SIDE), Image.Resampling.LANCZOS)
    while True:
        output = BytesIO()
        for quality in range(config.jpeg_quality, config.min_jpeg_quality - 1, -1):
            output.seek(0)
            output.truncate()
            current.save(output, "JPEG", quality=quality)
            if output.tell() <= limit:
                return output.getvalue()
        if current.size == (1, 1):
            raise ImageCollageError.source_too_large()
        scale = min(0.9, math.sqrt(limit / output.tell()) * 0.96)
        current = image.resize(
            (max(1, int(current.width * scale)), max(1, int(current.height * scale))),
            Image.Resampling.LANCZOS,
        )


def compress_dynamic(
    config: BiliImageCompression, part: PreparedImage
) -> tuple[PreparedImage, ...]:
    try:
        return _compress_one(config, part)
    except ImageCollageError as error:
        if not part.originals:
            error.size_bytes = len(part.content or b"")
            error.limit_bytes = byte_limit(config)
            raise
        _LOGGER.warning(
            "Bilibili collage fallback: original_mib=%.2f collage_mib=%.2f "
            "limit_mib=%.2f reason=%s selection=originals",
            sum(map(len, part.originals)) / 1024**2,
            len(part.content or b"") / 1024**2,
            byte_limit(config) / 1024**2,
            error.diagnostic_code,
        )
        return tuple(
            output
            for data in part.originals
            for output in compress_dynamic(
                config,
                replace(
                    _original_image(data), degradation_reason=error.diagnostic_code
                ),
            )
        )


def _compress_one(
    config: BiliImageCompression, part: PreparedImage
) -> tuple[PreparedImage, ...]:
    data = part.content
    if data is None:
        raise ImageCollageError.download_failed()
    limit = byte_limit(config)
    if len(data) <= limit:
        _LOGGER.info(
            "Bilibili image: send_type=image original_bytes=%d "
            "output_bytes=%d format=%s",
            len(data),
            len(data),
            part.content_type,
        )
        return (part,)
    try:
        with Image.open(BytesIO(data)) as source:
            if source.width * source.height > _MAX_PIXELS:
                error = ImageCollageError.invalid_dimensions()
                error.width, error.height = source.size
                raise error
            if getattr(source, "is_animated", False):
                try:
                    gif = render_dynamic_gif(config, (data,))
                except ImageCollageError as error:
                    _LOGGER.warning(
                        "Bilibili GIF fallback: original_bytes=%d reason=%s "
                        "previous=%s selection=static_first_frame",
                        len(data),
                        error.diagnostic_code,
                        part.degradation_reason,
                    )
                    part = replace(
                        part,
                        degradation_reason="gif_first_frame:" + error.diagnostic_code,
                    )
                    source.seek(0)
                else:
                    return (
                        replace(
                            part,
                            content=gif,
                            content_type="image/gif",
                            filename="dynamic.gif",
                        ),
                    )
            rgba = ImageOps.exif_transpose(source).convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        del rgba
        encoded = _jpeg(rgb, config, limit)
        _LOGGER.info(
            "Bilibili image: send_type=image original_bytes=%d "
            "output_bytes=%d format=image/jpeg",
            len(data),
            len(encoded),
        )
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageCollageError.decode_failed() from exc
    return (
        PreparedImage(
            content=encoded,
            content_type="image/jpeg",
            filename="dynamic-1.jpg",
            degradation_reason=part.degradation_reason,
        ),
    )

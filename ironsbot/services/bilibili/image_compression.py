# SPDX-License-Identifier: MIT
"""Limit dynamic image payloads before freezing their delivery order."""

from __future__ import annotations

import logging
import math
from io import BytesIO
from typing import TYPE_CHECKING

from PIL import Image, ImageOps

from ironsbot.services.messaging.image_collage import ImageCollageError, PreparedImage

if TYPE_CHECKING:
    from ironsbot.core.bilibili import BiliImageCompression

_LOGGER = logging.getLogger(__name__)
_MAX_PIXELS = 40_000_000
_LONG_RATIO = 5
_MAX_PARTS = 8


def _jpeg(image: Image.Image, config: BiliImageCompression, limit: int) -> bytes:
    current = image
    for _ in range(8):
        output = BytesIO()
        for quality in range(config.jpeg_quality, config.min_jpeg_quality - 1, -1):
            output.seek(0)
            output.truncate()
            current.save(output, "JPEG", quality=quality)
            if output.tell() <= limit:
                return output.getvalue()
        scale = min(0.9, math.sqrt(limit / output.tell()) * 0.96)
        current = image.resize(
            (max(1, int(current.width * scale)), max(1, int(current.height * scale))),
            Image.Resampling.LANCZOS,
        )
    raise ImageCollageError.source_too_large()


def compress_dynamic(
    config: BiliImageCompression, part: PreparedImage
) -> tuple[PreparedImage, ...]:
    data = part.content
    if data is None:
        raise ImageCollageError.download_failed()
    limit = config.max_size_mib * 1024 * 1024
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
            if source.width * source.height > _MAX_PIXELS or getattr(
                source, "is_animated", False
            ):
                raise ImageCollageError.source_too_large()
            rgba = ImageOps.exif_transpose(source).convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        del rgba
        count = min(_MAX_PARTS, math.ceil(rgb.height / (rgb.width * _LONG_RATIO)))
        parts = []
        for i in range(count):
            section = (
                rgb
                if count == 1
                else rgb.crop(
                    (
                        0,
                        i * rgb.height // count,
                        rgb.width,
                        (i + 1) * rgb.height // count,
                    )
                )
            )
            encoded = _jpeg(section, config, limit)
            _LOGGER.info(
                "Bilibili image: send_type=image original_bytes=%d "
                "output_bytes=%d format=image/jpeg part=%d/%d",
                len(data),
                len(encoded),
                i + 1,
                count,
            )
            parts.append(
                PreparedImage(
                    content=encoded,
                    content_type="image/jpeg",
                    filename=f"dynamic-{i + 1}.jpg",
                    degradation_reason=part.degradation_reason,
                )
            )
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageCollageError.decode_failed() from exc
    return tuple(parts)

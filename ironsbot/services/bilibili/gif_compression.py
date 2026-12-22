# SPDX-License-Identifier: MIT
"""Bounded GIF encoding for Bilibili dynamic images only."""

from __future__ import annotations

import logging
import math
from bisect import bisect_right
from contextlib import ExitStack
from io import BytesIO
from itertools import pairwise
from typing import TYPE_CHECKING

from PIL import Image

from ironsbot.services.messaging.image_collage import ImageCollageError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ironsbot.core.bilibili import BiliImageCompression

_LOGGER = logging.getLogger(__name__)
_MAX_FRAME_PIXELS = 40_000_000
_MAX_TOTAL_PIXELS = 100_000_000
_ALPHA_THRESHOLD = 128
_MAX_EVENTS = 10000
_STEPS = ((1.0, None, 256), (1.0, 12, 128), (0.75, 12, 128))


def byte_limit(config: BiliImageCompression) -> int:
    return min(5, config.max_size_mib) * 1024**2


def _ends(image: Image.Image) -> list[int]:
    ends: list[int] = []
    elapsed = 0
    for index in range(getattr(image, "n_frames", 1)):
        if index >= _MAX_EVENTS:
            raise ImageCollageError.source_too_large()
        image.seek(index)
        elapsed += max(10, int(image.info.get("duration") or 100))
        ends.append(elapsed)
    return ends


def _timeline(tracks: list[list[int]], fps: int | None) -> list[int]:
    duration = max(track[-1] for track in tracks)
    if (
        sum(math.ceil(duration / track[-1]) * len(track) for track in tracks)
        > _MAX_EVENTS
    ):
        raise ImageCollageError.source_too_large()
    changes = sorted(
        {
            offset + end
            for track in tracks
            for offset in range(0, duration, track[-1])
            for end in [0, *track[:-1]]
            if offset + end < duration
        }
    )
    if fps:
        count = max(2, math.ceil(duration * fps / 1000))
        if count < len(changes):
            changes = [changes[i * len(changes) // count] for i in range(count)]
    return [*changes, duration]


def _encode(
    images: Sequence[Image.Image],
    tracks: list[list[int]],
    times: list[int],
    scale: float,
    colors: int,
) -> bytes:
    sizes = [
        (math.ceil(im.width * scale), math.ceil(im.height * scale)) for im in images
    ]
    width = max(w for w, _ in sizes)
    height = sum(h for _, h in sizes)
    if width * height * (len(times) - 1) > _MAX_TOTAL_PIXELS:
        return b""
    frames: list[Image.Image] = []
    for t in times[:-1]:
        canvas = Image.new("RGBA", (width, height))
        y = 0
        for image, ends, size in zip(images, tracks, sizes, strict=True):
            image.seek(bisect_right(ends, t % ends[-1]))
            frame = image.convert("RGBA")
            if frame.size != size:
                frame = frame.resize(size, Image.Resampling.LANCZOS)
            canvas.paste(frame, ((width - size[0]) // 2, y))
            y += size[1]
        alpha = canvas.getchannel("A")
        has_alpha = any(alpha.histogram()[:_ALPHA_THRESHOLD])
        indexed = canvas.convert("RGB").quantize(
            min(colors, 255 if has_alpha else 256), method=Image.Quantize.FASTOCTREE
        )
        if has_alpha:
            indexed.paste(
                255,
                mask=alpha.point(
                    [255] * _ALPHA_THRESHOLD + [0] * (256 - _ALPHA_THRESHOLD)
                ),
            )
            indexed.info["transparency"] = 255
        frames.append(indexed)
    out = BytesIO()
    options = (
        {"loop": images[0].info.get("loop", 0)}
        if len(images) > 1 or "loop" in images[0].info
        else {}
    )
    frames[0].save(
        out,
        "GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[b - a for a, b in pairwise(times)],
        disposal=2,
        optimize=False,
        **options,
    )
    return out.getvalue()


def render_dynamic_gif(
    config: BiliImageCompression, image_bytes: Sequence[bytes]
) -> bytes:
    original = sum(map(len, image_bytes))
    try:
        with ExitStack() as stack:
            images = [
                stack.enter_context(Image.open(BytesIO(data))) for data in image_bytes
            ]
            if sum(im.width * im.height for im in images) > _MAX_FRAME_PIXELS:
                raise ImageCollageError.invalid_dimensions()
            tracks = [_ends(im) for im in images]
            for scale, fps, colors in _STEPS:
                times = _timeline(tracks, fps)
                encoded = _encode(images, tracks, times, scale, colors)
                _LOGGER.info(
                    "Bilibili GIF: images=%d original_bytes=%d output_bytes=%d "
                    "scale=%s fps_cap=%s colors=%d limit_bytes=%d",
                    len(images),
                    original,
                    len(encoded),
                    scale,
                    fps,
                    colors,
                    byte_limit(config),
                )
                if encoded and len(encoded) <= byte_limit(config):
                    with Image.open(BytesIO(encoded)) as check:
                        if getattr(check, "is_animated", False):
                            return encoded
    except (
        OSError,
        ValueError,
        EOFError,
        IndexError,
        Image.DecompressionBombError,
    ) as exc:
        raise ImageCollageError.decode_failed() from exc
    raise ImageCollageError.source_too_large()

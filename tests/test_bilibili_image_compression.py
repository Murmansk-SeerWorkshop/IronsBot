import logging
from functools import partial
from hashlib import shake_128
from io import BytesIO

import pytest
from PIL import Image

from ironsbot.core.bilibili import BiliImageCompression
from ironsbot.core.outbound import BinaryImagePart
from ironsbot.integrations.animated_collage import inspect_animation
from ironsbot.services.bilibili.gif_compression import (
    _timeline,
    byte_limit,
    render_dynamic_gif,
)
from ironsbot.services.bilibili.image_compression import compress_dynamic
from ironsbot.services.bilibili.media_preparation import prepare_shared_media
from ironsbot.services.messaging.image_collage import ImageCollageService, PreparedImage
from tests.test_bilibili_media_preparation import _URLS, item, render

MIB = 1024 * 1024
SIDE = 1400
DURATION = 200


def png(image: Image.Image) -> PreparedImage:
    out = BytesIO()
    image.save(out, "PNG", compress_level=0)
    return PreparedImage(content=out.getvalue())


def test_small_original() -> None:
    original = png(Image.new("RGB", (32, 32)))
    assert compress_dynamic(BiliImageCompression(), original)[0] is original


def test_invalid_composite_retries_only_whole_originals() -> None:
    originals = tuple(png(Image.new("RGB", (8, h))).content or b"" for h in (80, 4))
    bad = PreparedImage(content=bytes(MIB + 1), originals=originals)
    parts = compress_dynamic(BiliImageCompression(max_size_mib=1), bad)
    assert tuple(p.content for p in parts) == originals


@pytest.mark.parametrize("size", [(1024, 512), (300, 4801)])
def test_full_resolution_without_splitting(size: tuple[int, int]) -> None:
    (part,) = compress_dynamic(
        BiliImageCompression(max_size_mib=1), png(Image.new("RGB", size))
    )
    assert part.content and len(part.content) <= MIB
    assert part.content_type == "image/jpeg"
    with Image.open(BytesIO(part.content)) as im:
        assert im.size == size


def test_shrink_after_quality_floor() -> None:
    source = Image.frombytes(
        "RGB", (SIDE // 4, SIDE * 4), shake_128(b"pixels").digest(SIDE * SIDE * 3)
    )
    (part,) = compress_dynamic(BiliImageCompression(max_size_mib=1), png(source))
    assert part.content and len(part.content) <= MIB
    with Image.open(BytesIO(part.content)) as im:
        assert im.width < SIDE // 4
        assert im.width == pytest.approx(im.height / 16, abs=1)


def gif(width: int) -> bytes:
    out = BytesIO()
    Image.new("RGB", (width, 8)).save(
        out,
        "GIF",
        save_all=True,
        append_images=[Image.new("RGB", (width, 8), "red")],
        duration=DURATION,
    )
    return out.getvalue()


def test_large_animation_not_sent_as_file() -> None:
    config = BiliImageCompression(max_size_mib=32)
    assert byte_limit(config) == 5 * MIB
    (part,) = compress_dynamic(config, PreparedImage(content=gif(8) + bytes(5 * MIB)))
    assert part.content_type == "image/gif" and part.content
    with Image.open(BytesIO(part.content)) as im:
        assert im.size == (8, 8)
        assert im.info["duration"] == DURATION
        im.seek(1)


def test_no_upsampling() -> None:
    assert _timeline([[200, 400]], 12) == [0, 200, 400]
    fps = 12
    assert len(_timeline([list(range(20, 1001, 20))], fps)) == fps + 1
    data = render_dynamic_gif(BiliImageCompression(), (gif(8), gif(16)))
    with Image.open(BytesIO(data)) as im:
        assert im.size == (16, 16)
        assert im.convert("RGBA").getpixel((0, 0)) == (0, 0, 0, 0)
        im.seek(1)


@pytest.mark.asyncio
async def test_split_then_first_frame(caplog: pytest.LogCaptureFixture) -> None:
    size = (1100, 1100)
    frames = [
        Image.frombytes("L", size, shake_128(bytes([i])).digest(size[0] * size[1]))
        for i in range(3)
    ]
    out = BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=200)
    originals = {_URLS[0]: out.getvalue(), _URLS[1]: gif(8)}

    async def fetch(url: str, _limit: int) -> bytes:
        return originals[url]

    config = BiliImageCompression(max_size_mib=1)
    service = ImageCollageService(
        fetch,
        render,
        partial(render_dynamic_gif, config),
        inspect_animation,
        output_filter=partial(compress_dynamic, config),
    )
    with caplog.at_level(logging.INFO):
        result = await prepare_shared_media(item(), "1", service, None, combine=True)
    assert result
    part, second = result.parts
    assert isinstance(part, BinaryImagePart) and isinstance(second, BinaryImagePart)
    assert second.content == originals[_URLS[1]]
    assert part.content and len(part.content) <= MIB
    assert part.content_type == "image/jpeg"
    assert "gif_first_frame:source_too_large" in caplog.text
    assert "previous=source_too_large" in caplog.text
    assert "scale=0.75 fps_cap=12 colors=128" in caplog.text
    assert "original_bytes=" in caplog.text and "output_bytes=" in caplog.text

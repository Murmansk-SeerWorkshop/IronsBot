from hashlib import shake_128
from io import BytesIO

import pytest
from PIL import Image

from ironsbot.core.bilibili import BiliImageCompression
from ironsbot.services.bilibili.image_compression import compress_dynamic
from ironsbot.services.messaging.image_collage import PreparedImage

MIB = 1024 * 1024
SIDE = 1400


def png(image: Image.Image) -> PreparedImage:
    out = BytesIO()
    image.save(out, "PNG", compress_level=0)
    return PreparedImage(content=out.getvalue())


def test_small_original() -> None:
    original = png(Image.new("RGB", (32, 32)))
    assert compress_dynamic(BiliImageCompression(), original)[0] is original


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


def test_invalid_composite_retries_only_whole_originals() -> None:
    originals = tuple(png(Image.new("RGB", (8, h))).content or b"" for h in (80, 4))
    bad = PreparedImage(content=bytes(MIB + 1), originals=originals)
    parts = compress_dynamic(BiliImageCompression(max_size_mib=1), bad)
    assert tuple(p.content for p in parts) == originals

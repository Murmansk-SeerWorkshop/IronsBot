from hashlib import shake_128
from io import BytesIO

import pytest
from PIL import Image

from ironsbot.core.bilibili import BiliImageCompression
from ironsbot.services.bilibili.image_compression import compress_dynamic
from ironsbot.services.messaging.image_collage import ImageCollageError, PreparedImage

MIB = 1024 * 1024
SIDE = 1400


def png(image: Image.Image) -> PreparedImage:
    out = BytesIO()
    image.save(out, "PNG", compress_level=0)
    return PreparedImage(content=out.getvalue())


def test_small_original() -> None:
    original = png(Image.new("RGB", (32, 32)))
    assert compress_dynamic(BiliImageCompression(), original)[0] is original


@pytest.mark.parametrize(("size", "count"), [((1024, 512), 1), ((300, 1801), 2)])
def test_full_resolution_and_split(size: tuple[int, int], count: int) -> None:
    parts = compress_dynamic(
        BiliImageCompression(max_size_mib=1), png(Image.new("RGB", size))
    )
    assert len(parts) == count
    height = 0
    for part in parts:
        assert part.content and len(part.content) <= MIB
        assert part.content_type == "image/jpeg"
        with Image.open(BytesIO(part.content)) as im:
            assert im.width == size[0]
            height += im.height
    assert height == size[1]


def test_shrink_after_quality_floor() -> None:
    source = Image.frombytes(
        "RGB", (SIDE, SIDE), shake_128(b"pixels").digest(SIDE * SIDE * 3)
    )
    (part,) = compress_dynamic(BiliImageCompression(max_size_mib=1), png(source))
    assert part.content and len(part.content) <= MIB
    with Image.open(BytesIO(part.content)) as im:
        assert im.width == im.height < SIDE


def test_large_animation_not_sent_as_file() -> None:
    out = BytesIO()
    Image.new("RGB", (8, 8)).save(
        out, "GIF", save_all=True, append_images=[Image.new("RGB", (8, 8), "red")]
    )
    with pytest.raises(ImageCollageError):
        compress_dynamic(
            BiliImageCompression(max_size_mib=1),
            PreparedImage(content=out.getvalue() + bytes(MIB)),
        )

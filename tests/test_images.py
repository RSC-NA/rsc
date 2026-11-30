"""Pillow-backed image helpers.

None of this had coverage before, which meant a Pillow upgrade could only be
validated by hand.
"""

import io

from PIL import Image

from rsc.utils import images
from rsc.utils.utils import img_to_thumbnail, resize_image


def _png_bytes(size: tuple[int, int], color=(200, 30, 30), mode: str = "RGB") -> bytes:
    fill = color if mode == "RGB" else (*color, 255)
    with io.BytesIO() as buf:
        Image.new(mode, size, fill).save(buf, format="PNG")
        return buf.getvalue()


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


class TestFonts:
    def test_bundled_fonts_exist(self):
        assert images.RSC_FONT.is_file()
        assert images.RSC_FONT_BOLD.is_file()


class TestResizeImage:
    async def test_resizes_to_the_requested_dimensions(self):
        out = await resize_image(_png_bytes((512, 512)), 64, 32, "PNG")

        # Signature is (height, width); Pillow wants (width, height).
        assert _open(out).size == (32, 64)

    async def test_does_not_preserve_aspect_ratio(self):
        # Unlike img_to_thumbnail, resize stretches to exactly what was asked for.
        out = await resize_image(_png_bytes((400, 100)), 200, 200, "PNG")

        assert _open(out).size == (200, 200)

    async def test_upscales_as_well_as_shrinks(self):
        out = await resize_image(_png_bytes((32, 32)), 128, 128, "PNG")

        assert _open(out).size == (128, 128)

    async def test_converts_rgba_to_rgb_for_jpeg(self):
        # JPEG cannot hold an alpha channel; without the convert() this raises.
        out = await resize_image(_png_bytes((64, 64), mode="RGBA"), 32, 32, "JPEG")

        img = _open(out)
        assert img.format == "JPEG"
        assert img.mode == "RGB"
        assert img.size == (32, 32)

    async def test_keeps_alpha_for_png(self):
        out = await resize_image(_png_bytes((64, 64), mode="RGBA"), 32, 32, "PNG")

        img = _open(out)
        assert img.format == "PNG"
        assert img.mode == "RGBA"


class TestImgToThumbnail:
    async def test_shrinks_to_fit_the_box(self):
        out = await img_to_thumbnail(_png_bytes((512, 512)), 128, 128, "PNG")

        assert _open(out).size == (128, 128)

    async def test_honors_a_non_default_box(self):
        out = await img_to_thumbnail(_png_bytes((512, 512)), 32, 32, "PNG")

        assert _open(out).size == (32, 32)

    async def test_preserves_aspect_ratio(self):
        out = await img_to_thumbnail(_png_bytes((512, 256)), 128, 128, "PNG")

        assert _open(out).size == (128, 64)

    async def test_never_upscales(self):
        out = await img_to_thumbnail(_png_bytes((32, 32)), 128, 128, "PNG")

        assert _open(out).size == (32, 32)

    async def test_shrinks_the_payload_for_guild_emoji_upload(self):
        # rsc/admin/franchise.py uses this to squeeze a logo under the emoji
        # size cap, so the byte count has to actually come down.
        original = _png_bytes((512, 512), color=(12, 200, 87))
        out = await img_to_thumbnail(original, 128, 128, "PNG")

        assert len(out) < len(original)
        assert _open(out).format == "PNG"

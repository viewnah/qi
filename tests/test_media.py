"""图像归一化层(media.py)的用例。

两层:①不依赖 Pillow 的部分(嗅探、读尺寸、限内原样内联)在任何环境都必须对;
②需要 Pillow 的压缩行为,没装就跳过 —— 但**跳过不等于不管**:`test_missing_pillow_says_why`
专门钉住“没有 Pillow 时不许静默丢图,也不许假装成功”。
"""

from __future__ import annotations

import base64
import io
import struct

import pytest

from qi_agent import media

def _make_png(width: int = 1, height: int = 1, color: tuple = (200, 30, 30)) -> bytes:
    """手搓一张 PNG(不依赖 Pillow)—— 这些用例在裸环境里也要能跑。

    IHDR 里的宽高是真的,所以 `_dimensions()` 读到的是这张图的实际尺寸。
    """
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(color) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


#: 1x1 RGB PNG
PNG_1X1 = _make_png()

has_pillow = media.pillow_available()
needs_pillow = pytest.mark.skipif(not has_pillow, reason="需要 Pillow")


def _png(width: int, height: int, color=(200, 30, 30)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg(width: int, height: int) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


# ── 嗅探 ──────────────────────────────────────────────

def test_detect_png_jpeg_gif_webp_by_magic():
    assert media.detect_image_mime(PNG_1X1) == "image/png"
    assert media.detect_image_mime(b"\xff\xd8\xff\xe0" + b"\x00" * 20) == "image/jpeg"
    assert media.detect_image_mime(b"GIF89a" + b"\x00" * 20) == "image/gif"
    assert media.detect_image_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"


def test_detect_rejects_non_images():
    """文本文件绝不能被当成图 —— 否则每次 read 源码都会走图片路径。"""
    assert media.detect_image_mime(b"#!/usr/bin/env python\n") is None
    assert media.detect_image_mime(b"{\"json\": true}") is None
    assert media.detect_image_mime(b"") is None
    # 只差一个字节的近似头也要拒
    assert media.detect_image_mime(b"\x89PNG\r\n\x1a\r") is None


def test_detect_svg_from_text():
    assert media.detect_image_mime(b'<?xml version="1.0"?>\n<svg width="10"/>') == "image/svg+xml"


# ── 尺寸嗅探(不依赖 Pillow)──────────────────────────

def test_dimensions_from_png_header():
    assert media._dimensions(PNG_1X1, "image/png") == (1, 1)


@needs_pillow
def test_dimensions_from_jpeg_header():
    raw = _jpeg(321, 123)
    assert media._dimensions(raw, "image/jpeg") == (321, 123)


def test_dimensions_returns_zero_on_garbage():
    """读不出尺寸不能抛 —— 调用方据此退化成“按字节数判断”。"""
    assert media._dimensions(b"\xff\xd8\xff\xe0garbage", "image/jpeg") == (0, 0)
    assert media._dimensions(b"", "image/png") == (0, 0)


# ── 限内:原样内联(不依赖 Pillow 也要能跑)────────────

def test_small_image_passes_through():
    result = media.process_image(PNG_1X1, "image/png")
    assert result.ok
    assert result.mime_type == "image/png"
    assert result.data_b64 == base64.b64encode(PNG_1X1).decode("ascii")
    assert result.was_resized is False
    assert result.hints() == []


def test_block_shape_uses_camelcase_mimetype():
    """块形状必须与 pi/dsh 的 JSONL 一致(`mimeType`,不是 `mime_type`)。"""
    block = media.process_image(PNG_1X1, "image/png").block()
    assert block["type"] == "image"
    assert block["mimeType"] == "image/png"
    assert block["data"] == base64.b64encode(PNG_1X1).decode("ascii")
    assert "mime_type" not in block


def test_block_carries_dimensions():
    """块要带尺寸 —— 压缩摘要、TUI 回放、HTML 的 alt 都只能靠它说"那里有张多大的图"。"""
    block = media.process_image(PNG_1X1, "image/png").block()
    assert (block["width"], block["height"]) == (1, 1)


@needs_pillow
def test_mime_is_decided_by_magic_not_by_hint():
    """扩展名/提示说 PNG,但内容是 JPEG → 以文件头为准。

    headline 里常出现"我把截图存成 .png 但内容其实是 jpeg"(有的工具直接改后缀),
    信提示就会拿 JPEG 的字节去按 PNG 解,得到一个"图片坏了"的假警报。
    """
    result = media.process_image(_jpeg(4, 4), "image/png")
    assert result.ok
    assert result.mime_type == "image/jpeg"


def test_magic_wins_even_without_pillow(monkeypatch):
    """同一条规则在裸环境里也要成立(此时不解码,直接按文件头归类)。"""
    monkeypatch.setattr(media, "_PILLOW", None)
    monkeypatch.setattr(media, "_PILLOW_CHECKED", True)
    result = media.process_image(b"\xff\xd8\xff\xe0" + b"\x00" * 64, "image/png")
    assert result.ok
    assert result.mime_type == "image/jpeg"


def test_empty_payload_is_reported_not_crashed():
    result = media.process_image(b"", "image/png")
    assert not result.ok
    assert "no image data" in result.message.lower()


# ── 压缩(需要 Pillow)────────────────────────────────

@needs_pillow
def test_large_image_is_scaled_to_limits():
    limits = media.ImageLimits(max_width=200, max_height=200)
    result = media.process_image(_png(800, 600), "image/png", limits=limits)
    assert result.ok
    assert (result.width, result.height) == (200, 150)     # 等比
    assert (result.original_width, result.original_height) == (800, 600)
    assert result.was_resized is True


@needs_pillow
def test_resized_image_gets_dimension_note():
    """缩放说明是**坐标映射**的依据,不能省。"""
    limits = media.ImageLimits(max_width=100, max_height=100)
    result = media.process_image(_png(400, 400), "image/png", limits=limits)
    note = media.format_dimension_note(result.original_width, result.original_height,
                                       result.width, result.height)
    assert "original 400x400" in note
    assert "displayed at 100x100" in note
    assert "Multiply coordinates by 4.00" in note
    assert note in result.hints()


@needs_pillow
def test_size_cap_forces_further_compression():
    """尺寸没超但字节超了,一样要压 —— 两个上限是**并联**的。"""
    limits = media.ImageLimits(max_width=10_000, max_height=10_000, max_bytes=20_000)
    raw = _png(300, 300, color=(1, 2, 3))
    result = media.process_image(raw, "image/png", limits=limits)
    assert result.ok
    assert media._b64_len(len(base64.b64decode(result.data_b64))) < 20_000


@needs_pillow
def test_unsupported_format_is_converted_to_png():
    """BMP 不在内联白名单里 → 转 PNG,并留下“转过了”的说明。"""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (9, 9, 9)).save(buf, "BMP")
    result = media.process_image(buf.getvalue(), "image/bmp")
    assert result.ok
    assert result.mime_type == "image/png"
    assert any("converted from image/bmp" in h for h in result.hints())


@needs_pillow
def test_exif_orientation_is_applied_before_measuring():
    """竖拍照片:header 写 200x100,EXIF 说转 90° → 归一后应是 100x200。

    不校正的后果不是“图躺着”,而是**模型拿到的尺寸说明也是错的**,
    于是它算出的坐标映射整体错 90 度。
    """
    from PIL import Image

    image = Image.new("RGB", (200, 100), (5, 5, 5))
    exif = image.getexif()
    exif[274] = 6                                  # Orientation = Rotate 90 CW
    buf = io.BytesIO()
    image.save(buf, "JPEG", exif=exif)
    result = media.process_image(buf.getvalue(), "image/jpeg")
    assert result.ok
    assert (result.width, result.height) == (100, 200)


@needs_pillow
def test_transparent_image_gets_white_background_on_jpeg():
    """RGBA 转 JPEG 必须铺白;直接 convert("RGB") 会让透明区变黑。"""
    from PIL import Image

    image = Image.new("RGBA", (60, 60), (0, 0, 0, 0))
    payload = media._encode_jpeg(Image, image, 90)
    reopened = Image.open(io.BytesIO(payload)).convert("RGB")
    r, g, b = reopened.getpixel((30, 30))
    assert min(r, g, b) > 200                      # 白,不是黑


# ── 没有 Pillow 时的行为 ──────────────────────────────

def test_missing_pillow_says_why(monkeypatch):
    """没装 Pillow 又要压 → 明确说“装哪个包”,不静默丢图、不假装成功。"""
    monkeypatch.setattr(media, "_PILLOW", None)
    monkeypatch.setattr(media, "_PILLOW_CHECKED", True)
    limits = media.ImageLimits(max_width=1, max_height=1)   # 强制要求缩放
    # 用 header 说 10x10 的假 PNG 触发尺寸超限(不需要真的编码一张大图)
    fake = PNG_1X1[:16] + struct.pack(">II", 10, 10) + PNG_1X1[24:]
    result = media.process_image(fake, "image/png", limits=limits)
    assert not result.ok
    assert "Pillow is not installed" in result.message
    assert "qi-coding-agent[image]" in result.message


def test_missing_pillow_still_passes_small_images(monkeypatch):
    """小图不需要压缩 —— 没有 Pillow 也必须能读。pi 在这种情况下连图都读不了。"""
    monkeypatch.setattr(media, "_PILLOW", None)
    monkeypatch.setattr(media, "_PILLOW_CHECKED", True)
    result = media.process_image(PNG_1X1, "image/png")
    assert result.ok
    assert result.mime_type == "image/png"

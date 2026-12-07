"""图像处理:把工具拿到的图片变成 provider 收得下的内联块。

**为什么需要这一层。** 用户丢进 read 的截图可能是 4K Retina 全屏 PNG(8–15MB),
而主流 provider 的单图上限是 5MB(base64 后)。**超限不是这一轮坏,是整段对话坏** ——
pi 的注释写得很准:"Oversized images make the provider reject the whole conversation,
not just the offending turn, so normalize them once as they enter history."
所以归一化发生在**图片进入历史的那一刻**(工具返回时),而不是请求边界:
- 历史里存的就是已经压好的那份 → 每轮重放不必重复压缩,provider 前缀缓存不被打断;
- 唯一的压缩时机,压坏了当场就能在工具结果里说清楚。

**对齐 pi**(`dist/utils/image-process.js` / `image-resize-core.js` / `image-resize.js`):
  - 只认 `png / jpeg / gif / webp` 四种内联格式,其余(BMP、TIFF、SVG…)转 PNG;
  - 超过 `2000×2000` 或 `4.5MB`(base64 后)就压,默认 JPEG 质量 80;
  - 压不下来就**逐级缩到 1×1**,还不行才放弃(并明确告诉模型"图被省了,原因是大小");
  - 缩放过的图附一行 `[Image: original WxH, displayed at wxh. Multiply coordinates by s…]`
    —— 模型据此把"我在图上看到的位置"映射回原图坐标,不然它按缩略图坐标去点会全错;
  - 转格式也附一行说明,免得模型以为自己看到的是原图。

**Pillow 是可选依赖**(`pip install 'qi-coding-agent[image]'`)。没装时这一层仍然工作:
能嗅探格式、能读出尺寸(PNG/GIF/JPEG/WEBP 头部,不依赖 Pillow)、**在限内的图原样内联**;
只有"需要真的压"的时候才会说"装个 Pillow 吧"。这比 pi 更宽容 —— pi 没有 Photon 时
连小图都读不了,而"读个小图"不该需要装东西。
"""

from __future__ import annotations

import base64
import io
import struct
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "DEFAULT_LIMITS",
    "ImageLimits",
    "ProcessedImage",
    "SUPPORTED_MIME_TYPES",
    "detect_image_mime",
    "format_dimension_note",
    "is_supported_mime",
    "pillow_available",
    "process_image",
]

#: 能直接内联给 provider 的格式(与 pi 的白名单一致)。其余要转 PNG。
SUPPORTED_MIME_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")

#: 扩展名 → mime。只在**文件头嗅探不出来**时兜底用(有些格式没有 magic,如 SVG)。
_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jpe": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".heic": "image/heic",
    ".avif": "image/avif",
}

_NO_DATA = "[Image omitted: the block carries no image data.]"
_UNSUPPORTED = ("[Image omitted: could not convert this image to a supported inline format "
                "(png/jpeg/gif/webp).]")
_TOO_LARGE = ("[Image omitted: the image is larger than the inline limit "
              "({w}x{h}, {size}) and could not be resized below it.]")
_NEED_PILLOW = ("[Image omitted: the image needs resizing to fit the inline limit "
                "({w}x{h}, {size}) but Pillow is not installed. "
                "Install it with: pip install 'qi-coding-agent[image]']")


@dataclass(frozen=True)
class ImageLimits:
    """一张内联图的上限。对齐 pi 的 `DEFAULT_OPTIONS`。

    做成结构体而不是模块常量,是因为它**最终要按模型变**(Anthropic 单图 5MB、
    各家对长边要求不同)。现在统一用一份保守值 —— 保守值是**对所有模型都安全**的,
    按模型细化只是省流量,不影响正确性。
    """

    max_width: int = 2000
    max_height: int = 2000
    #: 4.5MB of **base64** payload —— 给 Anthropic 的 5MB 留余量(pi 同款)。
    max_bytes: int = int(4.5 * 1024 * 1024)
    jpeg_quality: int = 80


DEFAULT_LIMITS = ImageLimits()


@dataclass(frozen=True)
class ProcessedImage:
    """一次图像归一的结局。

    `ok=False` 时只有 `message` 有意义 —— 调用方应当把这句话**交给模型**
    (而不是当成工具崩溃),因为"图太大没送进去"是模型可以据此调整策略的信息
    (比如改用 grep 看代码、或让用户裁一下)。
    """

    ok: bool
    data_b64: str = ""
    mime_type: str = ""
    width: int = 0
    height: int = 0
    original_width: int = 0
    original_height: int = 0
    was_resized: bool = False
    converted_from: str = ""
    message: str = ""

    def hints(self) -> list[str]:
        """附在文本说明里的补充行(转格式 + 尺寸映射),顺序对齐 pi。"""
        out: list[str] = []
        if self.converted_from and self.converted_from != self.mime_type:
            out.append(f"[Image converted from {self.converted_from} to {self.mime_type}.]")
        note = format_dimension_note(self.original_width, self.original_height,
                                     self.width, self.height)
        if note:
            out.append(note)
        return out

    def block(self) -> dict[str, Any]:
        """内部图像块(`ChatMessage.content` / `ToolOutcome.blocks` 的元素)。

        键名用 `mimeType` 而不是 `mime_type`:这是**对话内容的通用形状**,
        dsh/pi 的 JSONL 里都是 `mimeType`,保持一致才好互读。

        `width`/`height` 是 qi 在这里额外带的:模型拿不到像素时(压缩摘要、TUI 回放、
        HTML 的 `alt`)唯一能说的就是"那里有张多大的图"。不带的话这些地方全变成
        `[图片 image/png]` —— 尺寸恰好是最有用的那一半信息。
        """
        block: dict[str, Any] = {"type": "image", "data": self.data_b64,
                                "mimeType": self.mime_type}
        if self.width and self.height:
            block["width"] = self.width
            block["height"] = self.height
        return block


def format_dimension_note(original_width: int, original_height: int,
                          width: int, height: int) -> str:
    """缩放说明。pi 的 `formatDimensionNote()` —— 不缩放就返回空串。"""
    if not (original_width and original_height and width and height):
        return ""
    if (original_width, original_height) == (width, height):
        return ""
    scale = original_width / width if width else 1.0
    return (f"[Image: original {original_width}x{original_height}, "
            f"displayed at {width}x{height}. Multiply coordinates by {scale:.2f} "
            f"to map to original image.]")


# ── 嗅探(不依赖 Pillow)─────────────────────────────

def detect_image_mime(raw: bytes) -> str | None:
    """按文件头判断图片类型;不是图片返回 None。

    **比扩展名可信**:用户在编辑器里把 `.png` 另存成 `.txt`、或者工具生成了一个
    没有扩展名的截图,靠名字会读成"乱码文本"喂给模型。文件头说它是什么,它才是。
    """
    head = raw[:16]
    if not head:
        return None
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if head.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    # SVG 是文本,XML 头可能带 BOM/空白/注释,只看前 1KB 里出现没出现 <svg
    if b"<svg" in raw[:1024].lower():
        return "image/svg+xml"
    return None


def is_supported_mime(mime_type: str) -> bool:
    return _base_mime(mime_type) in SUPPORTED_MIME_TYPES


def _base_mime(mime_type: str) -> str:
    return (mime_type or "").split(";")[0].strip().lower()


def mime_for_path(path_name: str) -> str:
    """扩展名 → mime(没有 magic 的格式,或文件头被截断时兜底)。"""
    from pathlib import Path

    return _MIME_BY_SUFFIX.get(Path(path_name).suffix.lower(), "")


def _dimensions(raw: bytes, mime_type: str) -> tuple[int, int]:
    """从文件头读尺寸,读不出返回 `(0, 0)`。**不依赖 Pillow。**

    read 工具用它来判断"要不要压" —— 没有这个,没装 Pillow 时只能拿字节数猜,
    而字节数小但尺寸大的 PNG(纯色大图)一样会撑爆 provider 的像素上限。
    """
    try:
        if mime_type == "image/png":
            # 8 字节签名 + 4 长度 + 4 "IHDR" + 宽 高
            return struct.unpack(">II", raw[16:24])
        if mime_type == "image/gif":
            return struct.unpack("<HH", raw[6:10])
        if mime_type == "image/jpeg":
            return _jpeg_dimensions(raw)
        if mime_type == "image/webp":
            return _webp_dimensions(raw)
    except (struct.error, IndexError):
        return (0, 0)
    return (0, 0)


def _jpeg_dimensions(raw: bytes) -> tuple[int, int]:
    i, n = 2, len(raw)
    while i + 9 < n:
        if raw[i] != 0xFF:
            i += 1
            continue
        marker = raw[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = struct.unpack(">H", raw[i + 2:i + 4])[0]
        # SOF0..SOF15,排除 DHT(C4) / JPG(CC) / DAC(CC)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", raw[i + 5:i + 9])
            return (width, height)
        i += 2 + seg_len
    return (0, 0)


def _webp_dimensions(raw: bytes) -> tuple[int, int]:
    chunk = raw[12:16]
    if chunk == b"VP8 ":
        w, h = struct.unpack("<HH", raw[26:30])
        return (w & 0x3FFF, h & 0x3FFF)
    if chunk == b"VP8L":
        bits = struct.unpack("<I", raw[21:25])[0]
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if chunk == b"VP8X":
        w = int.from_bytes(raw[24:27], "little") + 1
        h = int.from_bytes(raw[27:30], "little") + 1
        return (w, h)
    return (0, 0)


# ── Pillow(可选)──────────────────────────────────────

_PILLOW: Any = None
_PILLOW_CHECKED = False


def _pillow() -> Any:
    """惰性导入 Pillow;没装返回 None。

    惰性而不是模块级 try:不读图的人不该为它付一次 import(几十毫秒)。
    """
    global _PILLOW, _PILLOW_CHECKED
    if not _PILLOW_CHECKED:
        _PILLOW_CHECKED = True
        try:  # pragma: no cover - 取决于环境
            from PIL import Image, ImageOps  # type: ignore[import-not-found]

            _PILLOW = (Image, ImageOps)
        except Exception:  # noqa: BLE001 - 任何导入失败都按"没有"处理
            _PILLOW = None
    return _PILLOW


def pillow_available() -> bool:
    return _pillow() is not None


def _b64_len(byte_count: int) -> int:
    return (byte_count + 2) // 3 * 4


def _human(size: int) -> str:
    mb = size / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.1f}MB"
    return f"{size / 1024:.0f}KB"


# ── 主入口 ───────────────────────────────────────────

def process_image(raw: bytes, mime_type: str = "", *,
                  auto_resize: bool = True,
                  limits: ImageLimits = DEFAULT_LIMITS) -> ProcessedImage:
    """归一化一张图:定格式 → (必要时)转码 → (必要时)压到限内。

    `mime_type` 只是提示 —— 以文件头为准;两者冲突时文件头赢(见 `detect_image_mime`)。
    """
    if not raw:
        return ProcessedImage(ok=False, message=_NO_DATA)

    sniffed = detect_image_mime(raw)
    mime = sniffed or _base_mime(mime_type)
    if not mime.startswith("image/"):
        return ProcessedImage(ok=False, message=_UNSUPPORTED)

    pillow = _pillow()
    if pillow is not None:
        return _process_with_pillow(pillow, raw, mime, auto_resize=auto_resize, limits=limits)
    return _process_without_pillow(raw, mime, auto_resize=auto_resize, limits=limits)


def _process_without_pillow(raw: bytes, mime: str, *, auto_resize: bool,
                            limits: ImageLimits) -> ProcessedImage:
    """没有 Pillow:能原样内联就内联,不能就**说清楚为什么**(并给出装法)。"""
    width, height = _dimensions(raw, mime)
    encoded = _b64_len(len(raw))
    src = _base_mime(mime)
    if not is_supported_mime(src):
        return ProcessedImage(ok=False, message=f"{_UNSUPPORTED} (found {src})")
    fits = (encoded < limits.max_bytes
            and (not auto_resize or not width or (width <= limits.max_width
                                                 and height <= limits.max_height)))
    if fits:
        return ProcessedImage(ok=True, data_b64=base64.b64encode(raw).decode("ascii"),
                              mime_type=src, width=width, height=height,
                              original_width=width, original_height=height)
    # 需要压却没有工具:说清楚"缺什么",而不是让模型以为图坏了
    return ProcessedImage(ok=False, mime_type=src, original_width=width,
                          original_height=height, width=width, height=height,
                          message=_NEED_PILLOW.format(w=width, h=height, size=_human(encoded)))


def _process_with_pillow(pillow: Any, raw: bytes, mime: str, *, auto_resize: bool,
                         limits: ImageLimits) -> ProcessedImage:
    Image, ImageOps = pillow
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
    except Exception:  # noqa: BLE001 - 解码失败一律按"不支持的格式"报
        return ProcessedImage(ok=False, message=f"{_UNSUPPORTED} (decode failed)")

    converted_from = ""
    src = _base_mime(mime)
    # EXIF 方向:**必须在读尺寸之前摆正** —— 竖拍的手机照片 header 里存的是
    # 4000x3000,摆正后才是 3000x4000。不校正的话模型看到的图是躺着的,而它拿到的
    # 尺寸说明也是错的,坐标映射会整整错 90 度。
    try:
        image = ImageOps.exif_transpose(image) or image
    except Exception:  # noqa: BLE001 - 没有 EXIF / 解析失败:保持原样
        pass

    if not is_supported_mime(src):
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA")
        converted_from = src or "unknown"
        src = "image/png"
        # 转成 PNG 先算一次;后面若压不下来还会重新编码
        buf = io.BytesIO()
        image.save(buf, "PNG", optimize=True)
        raw = buf.getvalue()

    original_width, original_height = image.size
    encoded = _b64_len(len(raw))
    within_dims = (original_width <= limits.max_width and original_height <= limits.max_height)
    if (not auto_resize or within_dims) and encoded < limits.max_bytes:
        return ProcessedImage(ok=True, data_b64=base64.b64encode(raw).decode("ascii"),
                              mime_type=src, width=original_width, height=original_height,
                              original_width=original_width, original_height=original_height,
                              converted_from=converted_from)

    chosen = _shrink_to_fit(Image, image, limits)
    if chosen is None:
        return ProcessedImage(ok=False, mime_type=src, original_width=original_width,
                              original_height=original_height, converted_from=converted_from,
                              message=_TOO_LARGE.format(w=original_width, h=original_height,
                                                         size=_human(encoded)))
    data_b64, out_mime, width, height = chosen
    return ProcessedImage(ok=True, data_b64=data_b64, mime_type=out_mime,
                          width=width, height=height,
                          original_width=original_width, original_height=original_height,
                          was_resized=True, converted_from=converted_from)


def _shrink_to_fit(Image: Any, image: Any, limits: ImageLimits):
    """逐级压到限内;压不下来返回 None。

    策略照抄 pi 的 `resizeImageInProcess()`:
    1. 先按 `maxWidth/maxHeight` 等比缩;
    2. 同一尺寸下 PNG 与 JPEG(q=配置值)都试一次,**取小的**;
    3. 都不行再降 JPEG 质量(85/70/55/40);
    4. 还不行就每次缩到 75%,直到 1×1。

    为什么先比 PNG/JPEG 而不是无脑 JPEG:截图/线框图/终端输出这类**大色块 + 硬边**
    的内容,PNG 往往比 JPEG 更小且无损 —— 无条件转 JPEG 会让模型读小字时糊掉。
    """
    original_width, original_height = image.size
    width, height = original_width, original_height
    if width > limits.max_width:
        height = max(1, round(height * limits.max_width / width))
        width = limits.max_width
    if height > limits.max_height:
        width = max(1, round(width * limits.max_height / height))
        height = limits.max_height

    qualities = list(dict.fromkeys([limits.jpeg_quality, 85, 70, 55, 40]))
    while True:
        candidates: list[tuple[str, str]] = []       # (b64, mime),按优先级
        resized = image if (width, height) == image.size else image.resize(
            (width, height), Image.LANCZOS)
        try:
            png = _encode_png(Image, resized)
            jpeg = _encode_jpeg(Image, resized, limits.jpeg_quality)
            # 同尺寸下取小的那个当首选(见 docstring 第 2 步)
            first, second = ((jpeg, "image/jpeg"), (png, "image/png"))
            if len(png) < len(jpeg):
                first, second = ((png, "image/png"), (jpeg, "image/jpeg"))
            candidates = [first, second]
            for quality in qualities[1:]:
                candidates.append((_encode_jpeg(Image, resized, quality), "image/jpeg"))
        finally:
            if resized is not image:
                resized.close()

        for payload, out_mime in candidates:
            encoded = _b64_len(len(payload))
            if encoded < limits.max_bytes:
                return (base64.b64encode(payload).decode("ascii"), out_mime, width, height)

        if width == 1 and height == 1:
            return None
        next_width = 1 if width == 1 else max(1, int(width * 0.75))
        next_height = 1 if height == 1 else max(1, int(height * 0.75))
        if (next_width, next_height) == (width, height):
            return None
        width, height = next_width, next_height


def _encode_png(Image: Any, image: Any) -> bytes:
    buf = io.BytesIO()
    (image if image.mode in ("RGB", "RGBA", "L", "P") else image.convert("RGBA")).save(
        buf, "PNG", optimize=True)
    return buf.getvalue()


def _encode_jpeg(Image: Any, image: Any, quality: int) -> bytes:
    """JPEG 没有 alpha:透明区要**铺白**,不是直接丢通道。

    `convert("RGB")` 会把 RGBA 的透明像素变成它底下残留的颜色(通常全黑),
    截图里的圆角/阴影于是变成黑洞,模型按图判断配色会得出相反结论。
    """
    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.split()[-1])
        target = canvas
    else:
        target = image.convert("RGB")
    buf = io.BytesIO()
    target.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()

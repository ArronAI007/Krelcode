"""图片 token 的保守估算（纯函数）。

为什么需要：``core/tokens.py`` 的估算只算正文与 tool_calls，多模态会话会被系统性低估，
压缩因此触发偏晚，provider 直接拒绝请求（context_length_exceeded）。

约束（原则 II）：只能解析**调用方已持有**的字节；不读磁盘、不读时钟、不联网。
方向必须**保守**：宁可高估一点（多压一点），也不能低估（请求直接失败）。

计价口径（业界同量级，取安全侧）：

* 已知尺寸：``tokens = max(pixels / PIXELS_PER_TOKEN, MIN_PER_IMAGE)``，边长先按
  ``MAX_EDGE`` 裁切（各家都会把超长边缩到 ~1.5k）；
* 未知格式 / 解析失败：``MAX_PER_IMAGE``（上界常数，绝不计 0）。
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from typing import Optional, Tuple

__all__ = [
    "MAX_EDGE",
    "MAX_PER_IMAGE",
    "MIN_PER_IMAGE",
    "PIXELS_PER_TOKEN",
    "ImageTokenEstimate",
    "estimate_image_tokens",
    "image_size",
]

PIXELS_PER_TOKEN = 750
MIN_PER_IMAGE = 1_000
MAX_PER_IMAGE = 1_600
#: 超过这个边长的图片在各家 provider 侧都会被缩放到 ~1568 以内。
MAX_EDGE = 1_568
#: 计算值的硬上界（避免超大图给出离谱数字）。
MAX_COMPUTED = 3_300


@dataclass(frozen=True)
class ImageTokenEstimate:
    """单图估算结果（可解释）。"""

    media_type: str = ""
    pixels: Optional[int] = None
    tokens: int = MAX_PER_IMAGE
    basis: str = "upper_bound"


def image_size(data: bytes) -> Optional[Tuple[int, int]]:
    """解析图片宽高；无法识别返回 ``None``（不抛错）。"""
    if not data:
        return None
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            width = int.from_bytes(data[16:20], "big")
            height = int.from_bytes(data[20:24], "big")
            return _positive(width, height)
        if data[:6] in (b"GIF87a", b"GIF89a"):
            width = int.from_bytes(data[6:8], "little")
            height = int.from_bytes(data[8:10], "little")
            return _positive(width, height)
        if data[:2] == b"\xff\xd8":
            return _jpeg_size(data)
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _webp_size(data)
    except (IndexError, ValueError):
        return None
    return None


def estimate_image_tokens(
    media_type: str,
    data_b64: str,
    *,
    raw_bytes: Optional[bytes] = None,
) -> ImageTokenEstimate:
    """估算单张图片的 token（保守侧）。"""
    data = raw_bytes if raw_bytes is not None else _decode(data_b64)
    size = image_size(data) if data else None
    if size is None:
        return ImageTokenEstimate(
            media_type=str(media_type or ""),
            pixels=None,
            tokens=MAX_PER_IMAGE,
            basis="upper_bound",
        )
    original_pixels = size[0] * size[1]
    width, height = size
    long_edge = max(width, height)
    if long_edge > MAX_EDGE:
        # provider 会把超长边缩到 ~1.5k，按缩放后的面积计价（否则会高估数倍）
        scale = MAX_EDGE / float(long_edge)
        width = max(1, int(width * scale))
        height = max(1, int(height * scale))
    priced_pixels = width * height
    tokens = min(
        MAX_COMPUTED, max(priced_pixels // PIXELS_PER_TOKEN, MIN_PER_IMAGE))
    return ImageTokenEstimate(
        media_type=str(media_type or ""),
        # pixels 保留原图尺寸（可解释）；tokens 按缩放后面积计价
        pixels=original_pixels,
        tokens=int(tokens),
        basis="min" if tokens == MIN_PER_IMAGE else "pixels",
    )


def _decode(data_b64: str) -> bytes:
    text = str(data_b64 or "")
    if not text:
        return b""
    try:
        return base64.b64decode(text, validate=False)
    except (binascii.Error, ValueError):
        return b""


def _positive(width: int, height: int) -> Optional[Tuple[int, int]]:
    if width <= 0 or height <= 0:
        return None
    return width, height


def _jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    index = 2
    length = len(data)
    while index + 9 < length:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        segment = int.from_bytes(data[index + 2:index + 4], "big")
        # SOF0..SOF15，排除 DHT(C4)/JPG(C8)/DAC(CC)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[index + 5:index + 7], "big")
            width = int.from_bytes(data[index + 7:index + 9], "big")
            return _positive(width, height)
        index += 2 + max(2, segment)
    return None


def _webp_size(data: bytes) -> Optional[Tuple[int, int]]:
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return _positive(width, height)
    if chunk == b"VP8 " and len(data) >= 30:
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
        return _positive(width, height)
    if chunk == b"VP8L" and len(data) >= 25:
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return _positive(width, height)
    return None

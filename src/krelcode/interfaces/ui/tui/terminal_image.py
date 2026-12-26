"""Kitty/iTerm2 inline-image encoding with a readable terminal fallback."""

from __future__ import annotations

import base64
import binascii
import hashlib
import math
import struct
from dataclasses import dataclass
from typing import Optional

from .terminal_caps import ImageProtocol, TerminalCapabilities, get_capabilities


@dataclass(frozen=True)
class PixelSize:
    width: int
    height: int


@dataclass(frozen=True)
class RenderedImage:
    lines: tuple[str, ...]
    columns: int
    rows: int
    protocol: Optional[ImageProtocol] = None
    image_id: Optional[int] = None


def _decode(data_b64: str) -> bytes:
    try:
        return base64.b64decode(data_b64, validate=True)
    except (ValueError, binascii.Error):
        return b""


def image_dimensions(data_b64: str, media_type: str) -> Optional[PixelSize]:
    """Read dimensions from common inline-image headers without decoding pixels."""
    data = _decode(data_b64)
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return _valid_size(width, height)
    if data[:6] in {b"GIF87a", b"GIF89a"} and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return _valid_size(width, height)
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return _valid_size(width, height)
        if chunk == b"VP8 " and len(data) >= 30:
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
            return _valid_size(width, height)
    if media_type == "image/jpeg" or data.startswith(b"\xff\xd8"):
        return _jpeg_dimensions(data)
    return None


def _valid_size(width: int, height: int) -> Optional[PixelSize]:
    if width <= 0 or height <= 0:
        return None
    return PixelSize(width, height)


def _jpeg_dimensions(data: bytes) -> Optional[PixelSize]:
    index = 2
    while index + 9 <= len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        index += 2
        if marker in {0xD8, 0xD9}:
            continue
        if index + 2 > len(data):
            return None
        length = int.from_bytes(data[index:index + 2], "big")
        if length < 2 or index + length > len(data):
            return None
        if marker in {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        } and length >= 7:
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            return _valid_size(width, height)
        index += length
    return None


def image_cells(
    dimensions: Optional[PixelSize],
    max_width: int,
    max_height: Optional[int] = None,
    *,
    cell_width_px: int = 9,
    cell_height_px: int = 18,
) -> tuple[int, int]:
    width_limit = max(1, max_width)
    if dimensions is None:
        rows = 1 if max_height is None else max(1, max_height)
        return width_limit, rows
    width_scale = width_limit * cell_width_px / dimensions.width
    height_scale = (
        math.inf if max_height is None
        else max(1, max_height) * cell_height_px / dimensions.height
    )
    scale = min(width_scale, height_scale)
    columns = max(1, math.ceil(dimensions.width * scale / cell_width_px))
    rows = max(1, math.ceil(dimensions.height * scale / cell_height_px))
    if max_height is not None:
        rows = min(rows, max(1, max_height))
    return min(width_limit, columns), rows


def _stable_image_id(data_b64: str) -> int:
    digest = hashlib.sha256(data_b64.encode("ascii", "ignore")).digest()
    return int.from_bytes(digest[:4], "big") or 1


def encode_kitty(
    data_b64: str,
    *,
    columns: int,
    rows: int,
    image_id: int,
    move_cursor: bool = False,
) -> str:
    controls = ["a=T", "f=100", "q=2", f"c={columns}", f"r={rows}", f"i={image_id}"]
    if not move_cursor:
        controls.append("C=1")
    prefix = ",".join(controls)
    chunk_size = 4096
    if len(data_b64) <= chunk_size:
        return f"\x1b_G{prefix};{data_b64}\x1b\\"
    chunks: list[str] = []
    offset = 0
    first = True
    while offset < len(data_b64):
        chunk = data_b64[offset:offset + chunk_size]
        offset += chunk_size
        last = offset >= len(data_b64)
        if first:
            chunks.append(f"\x1b_G{prefix},m={0 if last else 1};{chunk}\x1b\\")
            first = False
        else:
            chunks.append(f"\x1b_Gm={0 if last else 1};{chunk}\x1b\\")
    return "".join(chunks)


def encode_iterm2(
    data_b64: str,
    *,
    columns: int,
    name: str = "",
    preserve_aspect_ratio: bool = True,
) -> str:
    size = len(_decode(data_b64))
    params = ["inline=1", f"size={size}", f"width={columns}"]
    if name:
        encoded_name = base64.b64encode(
            name.encode("utf-8")).decode("ascii")
        params.append(f"name={encoded_name}")
    if not preserve_aspect_ratio:
        params.append("preserveAspectRatio=0")
    return f"\x1b]1337;File={';'.join(params)}:{data_b64}\x07"


def render_image(
    data_b64: str,
    media_type: str,
    *,
    max_width: int,
    max_height: Optional[int] = None,
    name: str = "",
    capabilities: Optional[TerminalCapabilities] = None,
) -> RenderedImage:
    caps = get_capabilities() if capabilities is None else capabilities
    dimensions = image_dimensions(data_b64, media_type)
    columns, rows = image_cells(dimensions, max_width, max_height)
    if not data_b64 or caps.images is None:
        return RenderedImage(
            lines=(image_fallback(media_type, dimensions, name),),
            columns=1,
            rows=1,
        )
    if caps.images == "kitty":
        image_id = _stable_image_id(data_b64)
        sequence = encode_kitty(
            data_b64,
            columns=columns,
            rows=rows,
            image_id=image_id,
        )
        return RenderedImage(
            lines=(sequence, *("" for _ in range(rows - 1))),
            columns=columns,
            rows=rows,
            protocol="kitty",
            image_id=image_id,
        )
    sequence = encode_iterm2(
        data_b64, columns=columns, name=name)
    lines: tuple[str, ...]
    if rows == 1:
        lines = (sequence,)
    else:
        lines = (
            *("" for _ in range(rows - 1)),
            f"\x1b[{rows - 1}A{sequence}",
        )
    return RenderedImage(
        lines=lines,
        columns=columns,
        rows=rows,
        protocol="iterm2",
    )


def image_fallback(
    media_type: str,
    dimensions: Optional[PixelSize],
    name: str = "",
) -> str:
    detail = media_type or "image"
    if dimensions is not None:
        detail += f" {dimensions.width}×{dimensions.height}"
    if name:
        detail += f" · {name}"
    return f"[图片 {detail}]"


__all__ = [
    "PixelSize",
    "RenderedImage",
    "encode_iterm2",
    "encode_kitty",
    "image_cells",
    "image_dimensions",
    "image_fallback",
    "render_image",
]

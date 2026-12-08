"""图片与工具块的 token 估算（Wave A / US1）。"""

from __future__ import annotations

import base64
import json
import struct

from krelcode.core.image_tokens import (
    MAX_PER_IMAGE,
    MIN_PER_IMAGE,
    estimate_image_tokens,
    image_size,
)
from krelcode.core.messages import ImageBlock, ImageRef, Message, TextBlock
from krelcode.core.tokens import (
    estimate_message_tokens,
    estimate_text_tokens,
    estimate_tool_blocks_tokens,
)


def _png(width: int, height: int) -> str:
    header = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
    data = header + struct.pack(">II", width, height) + b"\x08\x06\x00\x00\x00"
    return base64.b64encode(data).decode()


def _jpeg(width: int, height: int) -> str:
    sof = b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(
        ">HH", height, width) + b"\x03" + b"\x00" * 9
    data = b"\xff\xd8" + sof + b"\xff\xd9"
    return base64.b64encode(data).decode()


def test_png_dimensions_are_parsed() -> None:
    data = base64.b64decode(_png(1024, 1024))
    assert image_size(data) == (1024, 1024)
    estimate = estimate_image_tokens("image/png", _png(1024, 1024))
    assert estimate.pixels == 1024 * 1024
    assert estimate.basis == "pixels"
    assert estimate.tokens >= 1000, "大图不得低于下界"


def test_jpeg_dimensions_are_parsed() -> None:
    estimate = estimate_image_tokens("image/jpeg", _jpeg(1600, 1200))
    assert estimate.pixels == 1600 * 1200
    assert estimate.basis == "pixels"
    # 小图走"下界"分支
    small = estimate_image_tokens("image/jpeg", _jpeg(800, 600))
    assert small.basis == "min"


def test_unknown_format_uses_upper_bound() -> None:
    estimate = estimate_image_tokens("image/tiff", "bm90LWFuLWltYWdl")
    assert estimate.basis == "upper_bound"
    assert estimate.tokens == MAX_PER_IMAGE


def test_small_image_uses_minimum() -> None:
    estimate = estimate_image_tokens("image/png", _png(16, 16))
    assert estimate.tokens == MIN_PER_IMAGE, "小图不得按 0 计价"
    assert estimate.basis == "min"


def test_huge_image_is_clamped() -> None:
    estimate = estimate_image_tokens("image/png", _png(8000, 8000))
    assert estimate.tokens <= 3_300, "超大图按 provider 缩放后计价"


def test_tool_blocks_counted_like_text() -> None:
    text = "工具输出正文" * 20
    as_text = estimate_tool_blocks_tokens([TextBlock(text)])
    as_image = estimate_tool_blocks_tokens(
        [ImageBlock(media_type="image/png", data_b64=_png(64, 64))])
    assert as_text == estimate_text_tokens(text)
    assert as_image >= MIN_PER_IMAGE, "块里的图片必须计价"


def test_text_only_estimate_unchanged() -> None:
    """SC-005 强版本：纯文本消息的估算与引入图片/块计价之前完全一致。"""
    message = Message.user("一段纯文本 prompt，没有任何附件")
    legacy = 4 + estimate_text_tokens(message.content or "")
    assert estimate_message_tokens(message) == legacy


def test_images_add_to_message_total() -> None:
    message = Message.user("看图", images=[ImageRef(
        media_type="image/png", data_b64=_png(1024, 1024))])
    legacy = 4 + estimate_text_tokens("看图")
    assert estimate_message_tokens(message) >= legacy + MIN_PER_IMAGE


def test_blocks_replace_content_without_double_count() -> None:
    """有 tool_blocks 时 wire 会忽略 content，估算也不得双计。"""
    text = "工具输出正文" * 20
    with_blocks = Message(
        role="tool", content=text, tool_call_id="c1",
        tool_blocks=[TextBlock(text)])
    assert estimate_message_tokens(with_blocks) == 4 + estimate_text_tokens(text)

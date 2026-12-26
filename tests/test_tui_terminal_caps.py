"""Terminal capability, OSC 8 and inline-image protocol tests."""

from __future__ import annotations

import base64

from krelcode.interfaces.ui.terminal_markdown import render_inline
from krelcode.interfaces.ui.tui.graphemes import display_width, strip_ansi
from krelcode.interfaces.ui.tui.terminal_caps import TerminalCapabilities, detect_capabilities, format_hyperlink, set_capabilities
from krelcode.interfaces.ui.tui.terminal_image import encode_kitty, image_dimensions, render_image


def test_capability_detection_covers_known_and_unknown_terminals() -> None:
    assert detect_capabilities(
        {"KITTY_WINDOW_ID": "1"},
        tmux_forwards_hyperlink=lambda: False,
    ).images == "kitty"
    assert detect_capabilities(
        {"TERM_PROGRAM": "iTerm.app"},
        tmux_forwards_hyperlink=lambda: False,
    ).images == "iterm2"
    screen = detect_capabilities(
        {"TERM": "screen-256color", "COLORTERM": "truecolor"},
        tmux_forwards_hyperlink=lambda: True,
    )
    assert screen.hyperlinks is False
    unknown = detect_capabilities(
        {"TERM": "xterm-256color"},
        tmux_forwards_hyperlink=lambda: False,
    )
    assert unknown.hyperlinks is False
    assert unknown.images is None


def test_osc8_hyperlink_and_markdown_follow_capabilities() -> None:
    set_capabilities(TerminalCapabilities(hyperlinks=True, true_color=True))
    try:
        link = format_hyperlink("文档", "https://example.com/a")
        assert link == (
            "\x1b]8;;https://example.com/a\x1b\\文档"
            "\x1b]8;;\x1b\\"
        )
        assert display_width(link) == 4
        rendered = render_inline("[文档](https://example.com/a)", enabled=True)
        assert rendered == link
    finally:
        set_capabilities(None)

    fallback = render_inline(
        "[文档](https://example.com/a)", enabled=False)
    assert fallback == "文档 (https://example.com/a)"


def test_kitty_image_is_zero_width_and_chunked() -> None:
    data = base64.b64encode(b"x" * 9000).decode("ascii")
    sequence = encode_kitty(
        data, columns=10, rows=4, image_id=7)
    assert sequence.count("\x1b_G") == 3
    assert ",c=10,r=4,i=7,C=1," in sequence
    assert display_width(sequence) == 0
    assert strip_ansi(sequence) == ""


def test_png_dimensions_and_image_fallback() -> None:
    png = (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (640).to_bytes(4, "big")
        + (480).to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
    )
    encoded = base64.b64encode(png).decode("ascii")
    dimensions = image_dimensions(encoded, "image/png")
    assert dimensions is not None
    assert (dimensions.width, dimensions.height) == (640, 480)
    rendered = render_image(
        encoded,
        "image/png",
        max_width=20,
        capabilities=TerminalCapabilities(),
    )
    assert rendered.lines == ("[图片 image/png 640×480]",)

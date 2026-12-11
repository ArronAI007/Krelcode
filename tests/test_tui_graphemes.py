"""Grapheme-aware terminal width, wrapping and selection primitives."""

from krelcode.ui.tui.graphemes import (
    clip_columns,
    display_width,
    grapheme_width,
    graphemes,
    render_cursor,
    slice_columns,
    strip_ansi,
    truncate_columns,
    wrap_columns,
)


def test_extended_grapheme_clusters_are_not_split() -> None:
    samples = {
        "👨‍👩‍👧‍👦": 2,
        "👍🏽": 2,
        "🇨🇳": 2,
        "1️⃣": 2,
        "e\u0301": 1,
        "\u1100\u1161\u11a8": 2,
    }
    for text, width in samples.items():
        assert graphemes(text) == [text]
        assert grapheme_width(text) == width


def test_two_regional_indicators_form_one_flag_and_pairs_reset() -> None:
    assert graphemes("🇨🇳🇺🇸") == ["🇨🇳", "🇺🇸"]


def test_ansi_does_not_affect_display_width_or_stripping() -> None:
    text = "\x1b[31m红色\x1b[0m 👨‍👩‍👧‍👦"
    assert display_width(text) == 7
    assert strip_ansi(text) == "红色 👨‍👩‍👧‍👦"


def test_truncate_and_slice_do_not_cut_cluster() -> None:
    family = "👨‍👩‍👧‍👦"
    assert truncate_columns(f"ab{family}cd", 3) == "ab…"
    before, selected, after = slice_columns(f"a{family}b", 1, 3)
    assert before == "a"
    assert selected == family
    assert after == "b"


def test_wrap_reopens_ansi_style_without_splitting_clusters() -> None:
    family = "👨‍👩‍👧‍👦"
    rows = wrap_columns(f"\x1b[31mab{family}c\x1b[0m", 2)
    assert [strip_ansi(row) for row in rows] == ["ab", family, "c"]
    assert all(row.startswith("\x1b[31m") for row in rows)


def test_horizontal_clip_preserves_active_style() -> None:
    clipped = clip_columns("\x1b[31mabcdef\x1b[0m", 2, 3)
    assert strip_ansi(clipped) == "cde"
    assert clipped.startswith("\x1b[31m")


def test_cursor_cell_follows_display_column() -> None:
    end = render_cursor("❯ /e", 4)
    assert strip_ansi(end) == "❯ /e "
    assert end.endswith("\x1b[7m \x1b[27m")

    middle = render_cursor("ab中文", 2)
    assert strip_ansi(middle) == "ab中文"
    assert "\x1b[7m中\x1b[27m" in middle

"""Generic TUI layout tree, clipping, scroll and cache tests."""

from __future__ import annotations

from krelcode.ui.tui.layout_tree import (
    HStack,
    LayoutRenderCache,
    ScrollView,
    StackEntry,
    VStack,
    render_layout,
)


class CountingText:
    def __init__(self, lines: tuple[str, ...]) -> None:
        self.lines = lines
        self.renders = 0

    def render(self, width: int) -> list[str]:
        self.renders += 1
        return list(self.lines)

    def invalidate(self) -> None:
        return None


def test_vstack_gap_allocates_and_clips_height() -> None:
    first = CountingText(("one", "two"))
    second = CountingText(("three",))
    frame = render_layout(
        VStack([
            StackEntry(first, shrink=0),
            StackEntry(second, shrink=0),
        ], gap=1),
        12,
        height=3,
    )
    assert frame.lines == ("one", "two", "")
    second_box = frame.locate(second)
    assert second_box is not None
    assert second_box.rect.y == 3


def test_vstack_grow_distributes_remaining_rows() -> None:
    top = CountingText(("top",))
    body = CountingText(("body",))
    stack = VStack([
        top,
        StackEntry(body, basis=1, grow=1),
    ])
    frame = render_layout(stack, 10, height=5)
    body_box = frame.locate(body)
    assert body_box is not None
    assert body_box.rect.height == 4


def test_hstack_composites_columns_and_clips_wide_text() -> None:
    left = CountingText(("ab",))
    right = CountingText(("中文",))
    frame = render_layout(HStack([
        StackEntry(left, shrink=0),
        StackEntry(right, shrink=0),
    ]), 4)
    assert frame.lines == ("ab中",)
    assert frame.root.children[1].rect.x == 2


def test_scrollview_clamps_and_can_follow_end() -> None:
    child = CountingText(tuple(f"row{index}" for index in range(8)))
    scroll = ScrollView(child)
    first = render_layout(scroll, 10, height=3)
    assert first.lines == ("row0", "row1", "row2")
    scroll.scroll_by(3)
    second = render_layout(scroll, 10, height=3)
    assert second.lines == ("row3", "row4", "row5")
    scroll.scroll_by(100)
    last = render_layout(scroll, 10, height=3)
    assert last.lines == ("row5", "row6", "row7")

    following = ScrollView(child, follow_end=True)
    tail = render_layout(following, 10, height=3)
    assert tail.lines == ("row5", "row6", "row7")


def test_render_cache_is_width_aware_and_hitboxes_are_clipped() -> None:
    child = CountingText(("abcdef",))
    stack = HStack([child])
    cache = LayoutRenderCache()
    frame = render_layout(stack, 3, cache=cache)
    render_layout(stack, 3, cache=cache)
    assert child.renders == 1
    render_layout(stack, 4, cache=cache)
    assert child.renders == 2
    hit = frame.hit_test(2, 0)
    assert hit is not None
    assert hit.component is child
    assert frame.hit_test(3, 0) is None

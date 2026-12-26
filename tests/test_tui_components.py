from __future__ import annotations

from krelcode.interfaces.ui.tui.components import Container, Text, Thinking, Transcript
from krelcode.interfaces.ui.tui.viewport import Viewport


def test_container_flattens_child_components() -> None:
    box = Container([Text(("a",)), Text(("b", "c"))])
    assert box.render(80) == ["a", "b", "c"]


def test_transcript_wraps_and_maps_thinking_click() -> None:
    thinking = {0: Thinking(0, "reason", False, False)}
    transcript = Transcript(["block", "abcdefgh"], thinking, {1: ("tool", "x")})
    lines, clicks = transcript.render(4)
    assert lines[0].startswith("▶ ✻ Thinking")
    assert clicks[0] == ("thinking", "0")
    assert lines[1:3] == ["abcd", "efgh"]
    assert clicks[1] == ("tool", "x")


def test_viewport_follows_end_and_scrolls() -> None:
    view = Viewport(content=[str(index) for index in range(10)], height=3)
    assert view.visible() == ["7", "8", "9"]
    view.scroll_by(-2)
    assert view.visible() == ["5", "6", "7"]
    view.scroll_to_end()
    assert view.visible() == ["7", "8", "9"]


def test_selection_controller_drag_and_order() -> None:
    from krelcode.interfaces.ui.tui.selection import SelectionController, SelectionPoint

    selection = SelectionController()
    selection.begin(SelectionPoint(2, 3))
    selection.drag(SelectionPoint(1, 1))
    assert selection.ordered() == (
        SelectionPoint(1, 1), SelectionPoint(2, 3))
    assert selection.finish(SelectionPoint(1, 1)) is True
    selection.clear()
    assert selection.ordered() is None


def test_transcript_role_rows_use_role_background():
    from krelcode.interfaces.ui.role_style import ROLE_ANSWER, ROLE_STYLES, ROLE_THINKING, ROLE_USER
    from krelcode.interfaces.ui.tui.components import Thinking

    lines, _ = Transcript(
        ["❯ 问题", "回答"],
        {},
        {},
        roles={0: ROLE_USER, 1: ROLE_ANSWER},
        color=True,
    ).render(20)
    assert ROLE_STYLES[ROLE_USER][0] in lines[0]
    assert ROLE_STYLES[ROLE_ANSWER][0] in lines[1]
    assert ROLE_STYLES[ROLE_USER][0] not in lines[1]

    thinking = Thinking(0, "推理正文", True, True).render(20)
    assert ROLE_STYLES[ROLE_THINKING][0] in thinking[0]
    assert any(
        ROLE_STYLES[ROLE_THINKING][0] in line for line in thinking[1:]
    )


def test_thinking_expanded_wraps_wide_lines() -> None:
    from krelcode.interfaces.ui.tui.graphemes import display_width
    lines = Thinking(0, "x" * 60, True, False).render(30)
    assert all(display_width(line) <= 30 for line in lines)

from __future__ import annotations

from krelcode.ui.tui.dock import BottomDock, InputDock, PanelDock, Status
from krelcode.ui.tui.overlay import OverlayStack, TextOverlay


def test_overlay_stack_routes_top_and_closes() -> None:
    stack = OverlayStack()
    help_overlay = TextOverlay("help", ("help",))
    stack.push(help_overlay)
    assert stack.active is True
    assert stack.render(80, 24) == ("help",)
    assert stack.handle_key("escape") == "close"
    assert stack.active is False


def test_bottom_dock_renders_panels_status_and_input() -> None:
    dock = BottomDock(
        panels=PanelDock(("panel",)),
        input=InputDock(
            text="hello",
            status=Status("status"),
            visible=True,
        ),
    )
    lines = dock.render(80, 24)
    assert "panel" in lines
    assert any("status" in line for line in lines)
    assert any("hello" in line for line in lines)
    assert dock.input.window.lines


def test_overlay_stack_restores_editor_focus() -> None:
    stack = OverlayStack()
    overlay = TextOverlay("help", ("help",))
    stack.push(overlay)
    assert stack.focus.current == "overlay"
    stack.remove("help")
    assert stack.focus.current == "editor"

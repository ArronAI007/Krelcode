from __future__ import annotations

from krelcode.interfaces.ui.tui.dock import BottomDock, InputDock, PanelDock, Status
from krelcode.interfaces.ui.tui.overlay import OverlayStack, TextOverlay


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


def test_overlay_stack_cleans_focus_when_top_self_closes() -> None:
    stack = OverlayStack()
    overlay = TextOverlay("help", ("help",))
    stack.push(overlay)
    overlay.close()
    assert stack.top is None
    assert stack.focus.current == "editor"


def test_overlay_stack_keeps_focus_depth_in_sync() -> None:
    stack = OverlayStack()
    stack.push(TextOverlay("a"))
    stack.push(TextOverlay("b"))
    stack.remove("b")
    assert stack.focus.current == "overlay"
    stack.remove("a")
    assert stack.focus.current == "editor"


def test_overlay_stack_active_uses_top_and_pop_restores_focus() -> None:
    stack = OverlayStack()
    stack.push(TextOverlay("help", ("help",)))
    assert stack.active is True
    assert stack.pop() is not None
    assert stack.active is False
    assert stack.focus.current == "editor"

"""Terminal UI primitives for the Krelcode REPL panel dock."""

from .controller import PanelController
from .layout import PanelHitbox, PanelLayout, render_panel_dock
from .layout_tree import (
    HStack,
    LayoutBox,
    LayoutFrame,
    LayoutRect,
    LayoutRenderCache,
    ScrollView,
    StackEntry,
    VStack,
    render_layout,
)
from .model import Panel, PanelItem
from .mouse import MouseEvent, parse_cursor_position, parse_sgr_mouse

__all__ = [
    "MouseEvent",
    "HStack",
    "LayoutBox",
    "LayoutFrame",
    "LayoutRect",
    "LayoutRenderCache",
    "Panel",
    "PanelController",
    "PanelHitbox",
    "PanelItem",
    "PanelLayout",
    "ScrollView",
    "StackEntry",
    "VStack",
    "parse_cursor_position",
    "parse_sgr_mouse",
    "parse_x10_mouse",
    "render_panel_dock",
    "render_layout",
]

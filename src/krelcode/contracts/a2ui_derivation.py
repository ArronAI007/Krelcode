"""Derivations over A2UI components."""

from __future__ import annotations

from .a2ui import A2UIComponent

__all__ = [
    "a2ui_component",
]

def a2ui_component(
    component_id: str,
    component: str,
    **props: object,
) -> A2UIComponent:
    return A2UIComponent(component_id, component, props)

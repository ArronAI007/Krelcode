"""Derivations over AG-UI events."""

from __future__ import annotations

from .agui import AGUIEvent

__all__ = [
    "agui_event",
]

def agui_event(
    event_type: str,
    *,
    event_id: str = "",
    cursor: str = "",
    **payload: object,
) -> AGUIEvent:
    return AGUIEvent(
        event_type,
        payload,
        event_id=event_id,
        cursor=cursor,
    )

"""Transcript scrollbar cells (pi's fullscreenScrollbar: auto/always/hidden)."""

from __future__ import annotations

TRACK = "\x1b[2m│\x1b[22m"
THUMB = "\x1b[7m│\x1b[27m"


def scrollbar_visible(mode: str, content_rows: int, height: int) -> bool:
    if mode == "hidden":
        return False
    return mode == "always" or content_rows > max(1, height)


def scrollbar_cell(top: int, content_rows: int, height: int, index: int) -> str:
    height = max(1, height)
    total = max(1, content_rows)
    if total <= height:
        return TRACK
    thumb = max(1, round(height * height / total))
    position = round((height - thumb) * (top / max(1, total - height)))
    position = max(0, min(height - thumb, position))
    return THUMB if position <= index < position + thumb else TRACK


__all__ = ["THUMB", "TRACK", "scrollbar_cell", "scrollbar_visible"]

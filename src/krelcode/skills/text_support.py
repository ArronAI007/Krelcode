"""Small text and path helpers shared by Skill discovery/loading."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, List, Tuple

MAX_RESOURCE_OUTPUT = 50_000


def inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def one_line(text: str) -> str:
    return " ".join(text.split())


def as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().lower()
    if lowered in {"true", "yes", "on", "1"}:
        return True
    if lowered in {"false", "no", "off", "0"}:
        return False
    return default


def metadata_tuple(value: object) -> Tuple[str, ...]:
    if value is None:
        return ()
    values: Iterable[object]
    if isinstance(value, str):
        values = re.split(r"[,;\n]", value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        values = (value,)
    return tuple(
        text for item in values
        if (text := str(item).strip())
    )


def render_lines(text: str, offset: int, limit: int) -> str:
    offset = max(1, offset)
    limit = max(1, min(limit, 2000))
    lines = text.splitlines()
    if not lines:
        return "（空文件）"
    if offset > len(lines):
        return f"offset={offset} 超出文件总行数 {len(lines)}"
    out: List[str] = []
    chars = 0
    last = offset - 1
    for i in range(offset - 1, min(offset - 1 + limit, len(lines))):
        line = lines[i]
        rendered = f"{i + 1:6d}→{line}"
        if chars + len(rendered) > MAX_RESOURCE_OUTPUT:
            break
        out.append(rendered)
        chars += len(rendered) + 1
        last = i + 1
    note = ""
    if last < len(lines):
        note = (
            f"\n[显示第 {offset}-{last} 行，共 {len(lines)} 行；"
            f"继续读取 offset={last + 1}]")
    return "\n".join(out) + note


__all__ = [
    "as_bool",
    "inside",
    "metadata_tuple",
    "one_line",
    "render_lines",
]

"""Read-only bind plan for bubblewrap system roots.

Lives outside ``sandbox.py`` (frozen by the size ratchet) and deduplicates by
literal path: on usr-merged Linux ``/bin`` resolves into ``/usr``, but skipping
it leaves ``/bin/sh`` missing inside the namespace.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

__all__ = ["bubblewrap_system_binds"]


def bubblewrap_system_binds(roots: Iterable[str]) -> tuple[list[str], list[Path]]:
    args: list[str] = []
    bind_roots: list[Path] = []
    seen: set[str] = set()
    for raw in roots:
        if raw in {"/dev", "/proc"} or raw in seen:
            continue
        root = Path(raw)
        if not root.exists():
            continue
        seen.add(raw)
        bind_roots.append(root)
        args += ["--ro-bind", str(root), str(root)]
    return args, bind_roots

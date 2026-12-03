"""Path normalisation helpers for contract-level code.

Contracts may *name* a ``Path`` in a type annotation, but they must not
manipulate one: ``resolve()``, ``expanduser()`` and string normalisation are
execution semantics (they touch the filesystem and the environment). Keeping
them here lets the contract layer stay IO-free while every adapter shares one
normalisation rule.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

__all__ = [
    "as_path",
    "empty_path",
    "normalize_path",
    "resolve_path_text",
    "stable_project_id",
]


def empty_path() -> Path:
    """Return ``Path(".")`` without constructing one in the contract layer."""
    return Path(".")


def as_path(value: object) -> Path:
    """Coerce a caller-supplied value into a ``Path`` without touching disk."""
    return value if isinstance(value, Path) else Path(str(value))


def normalize_path(value: object) -> Path:
    """Expand ``~`` and return a Path (no resolution, no IO)."""
    return as_path(value).expanduser()


def resolve_path_text(value: object) -> str:
    """Return the resolved absolute path as text (reads the filesystem)."""
    return str(as_path(value).expanduser().resolve())


def stable_project_id(workspace_root: object, explicit: str = "") -> str:
    """Return the stable project identity for a workspace root.

    An explicit id wins; otherwise the resolved absolute path is hashed so the
    same checkout always maps to the same attribution identity without leaking
    the path itself.
    """
    source = explicit or resolve_path_text(workspace_root)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return digest[:32]

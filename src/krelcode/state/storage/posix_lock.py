"""Best-effort POSIX advisory lock that stays importable on Windows.

``fcntl`` is POSIX-only; importing it lazily through ``importlib`` keeps the
Windows type-check and runtime paths clean (the lock is simply skipped there).
"""

from __future__ import annotations

import importlib
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

__all__ = ["exclusive_file_lock", "lock_fd", "unlock_fd"]


def _call(flag_name: str, descriptor: int) -> None:
    try:
        module = importlib.import_module("fcntl")
    except ImportError:
        return
    flock = getattr(module, "flock", None)
    flag = getattr(module, flag_name, None)
    if callable(flock) and flag is not None:
        try:
            flock(descriptor, flag)
        except OSError:
            return


def lock_fd(descriptor: int) -> None:
    _call("LOCK_EX", descriptor)


def unlock_fd(descriptor: int) -> None:
    _call("LOCK_UN", descriptor)


@contextmanager
def exclusive_file_lock(path: Path | None) -> Iterator[None]:
    """Lock a sibling ``.lock`` file for the duration of the context."""
    if path is None:
        yield
        return
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        lock_fd(descriptor)
        yield
    finally:
        unlock_fd(descriptor)
        os.close(descriptor)
